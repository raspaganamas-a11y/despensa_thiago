from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
import os
import re
import secrets
from threading import Lock
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
from flask import (
    Flask,
    flash,
    jsonify,
    redirect,
    render_template,
    Response,
    request,
    session,
    url_for,
)
from flask_sqlalchemy import SQLAlchemy
import requests
from raspaganamas import adjuntar_comprobante, confirmar_pedido, crear_pedido, estado_pedido, RaspaganamasError
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

load_dotenv()

app = Flask(__name__)

# --- SUPABASE CONFIGURATION ---
database_url = os.getenv('SUPABASE_DB_URL')
if not database_url:
  raise RuntimeError('Falta configurar SUPABASE_DB_URL en el entorno o en el archivo .env.')
if database_url.startswith('postgres://'):
  database_url = database_url.replace('postgres://', 'postgresql://', 1)
if database_url.startswith('postgresql://'):
  database_url = database_url.replace(
      'postgresql://', 'postgresql+psycopg2://', 1
  )

secret_key = os.getenv('SECRET_KEY')
if not secret_key:
  raise RuntimeError('Falta configurar SECRET_KEY en el entorno o en el archivo .env.')

app.config['SQLALCHEMY_DATABASE_URI'] = database_url
app.config['SECRET_KEY'] = secret_key
app.config['UPLOAD_FOLDER'] = 'static/uploads'

os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
db = SQLAlchemy(app)
COMPROBANTES_LOCAL_DIR = os.path.abspath(
  os.getenv('COMPROBANTES_LOCAL_DIR', '').strip()
  or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'comprobantes_locales')
)

# Las columnas de fecha de la aplicación son TIMESTAMP WITHOUT TIME ZONE.
ZONA_ARGENTINA = ZoneInfo('America/Argentina/Buenos_Aires')
UMBRAL_MAYORISTA = 12
CODIGO_COCA_COLA_VIDRIO = '7840058000361'
CODIGO_PROMOCION_TRES_UNIDADES = '7840050008655'
PROMOCION_CANTIDAD = Decimal('3')
PROMOCION_PRECIO_GRUPO = Decimal('10000')
# Bebidas de vidrio 1,5 LT que se retornan (Coca-Cola, Sprite, Fanta, etc.).
# Todos los códigos que empiezan con este prefijo se tratan como botella de vidrio.
PREFIJOS_BOTELLA_VIDRIO = ('78400580003',)


def obtener_ahora_py():
  # Las columnas operativas no tienen zona horaria y deben guardar la hora local.
  return datetime.now(ZONA_ARGENTINA).replace(tzinfo=None)


def subtotal_mayorista(carrito):
  return sum(
      item['subtotal']
      for item in carrito
      if float(item['cantidad']) >= UMBRAL_MAYORISTA
  )


def calcular_subtotal_item(codigo, cantidad, precio):
  codigo = str(codigo or '').strip()
  cantidad = Decimal(str(cantidad))
  precio = Decimal(str(precio))
  if codigo != CODIGO_PROMOCION_TRES_UNIDADES or cantidad < PROMOCION_CANTIDAD:
    return cantidad * precio

  grupos = cantidad // PROMOCION_CANTIDAD
  cantidad_restante = cantidad - grupos * PROMOCION_CANTIDAD
  precio_grupo = min(precio * PROMOCION_CANTIDAD, PROMOCION_PRECIO_GRUPO)
  return grupos * precio_grupo + cantidad_restante * precio


def descuento_promocion_item(codigo, cantidad, precio):
  subtotal_regular = Decimal(str(cantidad)) * Decimal(str(precio))
  subtotal_especial = calcular_subtotal_item(codigo, cantidad, precio)
  return max(Decimal('0'), subtotal_regular - subtotal_especial)


def es_coca_cola_vidrio(item):
  codigo = str(item.get('codigo') or '').strip()
  return (
      codigo == CODIGO_COCA_COLA_VIDRIO
      or codigo.startswith(PREFIJOS_BOTELLA_VIDRIO)
      or (item.get('nombre') or '').strip().casefold() == 'coca cola vidr. 1,5lt'
  )


@app.template_filter('formato_stock')
def formato_stock_filtro(valor):
  if valor is None:
    return '0'
  try:
    d = Decimal(str(valor))
  except (InvalidOperation, TypeError, ValueError):
    try:
      d = Decimal(str(float(valor)))
    except Exception:
      return str(valor)
  if d == d.to_integral_value():
    return f'{int(d)}'
  d_redondeado = d.quantize(Decimal('0.001'), rounding=ROUND_HALF_UP)
  texto = f'{d_redondeado:f}'.rstrip('0').rstrip('.')
  return texto or '0'


# --- MODELOS DE BASE DE DATOS (MAPUEADOS A SUPABASE) ---
class Usuario(db.Model):
  __tablename__ = 'usuario'
  id = db.Column(db.Integer, primary_key=True)
  username = db.Column(db.String(50), unique=True, nullable=False)
  password = db.Column(db.String(200), nullable=False)
  rol = db.Column(db.String(20), nullable=False)


class LogLogin(db.Model):
  __tablename__ = 'log_login'
  id = db.Column(db.Integer, primary_key=True)
  username = db.Column(db.String(50), nullable=False)
  rol = db.Column(db.String(20), nullable=False)
  fecha_hora = db.Column(db.DateTime, default=obtener_ahora_py)


class Producto(db.Model):
  __tablename__ = 'productos'  # Coincide con la tabla creada en Supabase
  id = db.Column(db.Integer, primary_key=True)
  codigo_barras = db.Column(db.String(50), unique=True, nullable=False)
  nombre = db.Column(db.String(100), nullable=False)
  precio_venta = db.Column(db.Numeric, nullable=False)
  costo = db.Column(db.Numeric, nullable=False)
  stock = db.Column(db.Numeric, nullable=False, default=0)
  imagen = db.Column(db.String(200), default='default.png')


class Venta(db.Model):
  __tablename__ = 'ventas'  # Coincide con la tabla creada en Supabase
  id = db.Column(db.Integer, primary_key=True)
  fecha = db.Column(db.DateTime, default=obtener_ahora_py)
  cajero = db.Column(db.String(50), default='Sistema')
  rol_cajero = db.Column(db.String(50), default='cajero')
  cliente = db.Column(db.String(100), default='Cliente Ocasional')
  documento = db.Column(db.String(50), default='Sin cédula/RUC')
  total = db.Column(db.Numeric, nullable=False)
  costo_total = db.Column(db.Numeric, default=0)
  efectivo_recibido = db.Column(db.Numeric, default=0)
  monto_efectivo = db.Column(db.Numeric, nullable=True)
  monto_tarjeta = db.Column(db.Numeric, nullable=True)
  total_original = db.Column(db.Numeric, nullable=True)
  ajuste_monto = db.Column(db.Numeric, nullable=True)
  vuelto = db.Column(db.Numeric, default=0)
  metodo_pago = db.Column(db.String(50), default='Efectivo')
  numero_voucher = db.Column(db.String(50), nullable=True)
  fecha_pago_fiado = db.Column(db.Date, nullable=True)
  detalle = db.Column(db.Text, nullable=False)
  estado = db.Column(db.String(20), nullable=False, default='activa', server_default='activa')
  motivo_anulacion = db.Column(db.Text)
  anulada_por = db.Column(db.String(50))
  anulada_en = db.Column(db.DateTime)


class AuditoriaMetodoPago(db.Model):
  __tablename__ = 'auditoria_metodos_pago'
  id = db.Column(db.Integer, primary_key=True)
  venta_id = db.Column(db.Integer, db.ForeignKey('ventas.id'), nullable=False, index=True)
  fecha = db.Column(db.DateTime, nullable=False, default=obtener_ahora_py)
  usuario = db.Column(db.String(50), nullable=False)
  metodo_anterior = db.Column(db.String(50), nullable=False)
  metodo_nuevo = db.Column(db.String(50), nullable=False)
  efectivo_anterior = db.Column(db.Numeric)
  tarjeta_anterior = db.Column(db.Numeric)
  efectivo_nuevo = db.Column(db.Numeric)
  tarjeta_nuevo = db.Column(db.Numeric)


class DetalleVenta(db.Model):
  __tablename__ = 'detalle_ventas'
  id = db.Column(db.Integer, primary_key=True)
  created_at = db.Column(db.DateTime(timezone=True), nullable=False, server_default=db.func.now())
  venta_id = db.Column(db.Integer, nullable=False)
  producto_id = db.Column(db.Integer, nullable=False)
  cantidad = db.Column(db.Numeric, nullable=False)


class CierreCaja(db.Model):
  __tablename__ = 'arqueos_caja'  # Coincide con la tabla creada en Supabase
  id = db.Column(db.Integer, primary_key=True)
  fecha = db.Column(db.DateTime, default=obtener_ahora_py)
  usuario = db.Column(db.String(50), nullable=False)
  efectivo_sistema = db.Column(db.Numeric, default=0.0)
  efectivo_real = db.Column(db.Numeric, default=0.0)
  total_boucher = db.Column(db.Numeric, default=0.0)
  total_transferencia = db.Column(db.Numeric, default=0.0)
  diferencia = db.Column(db.Numeric, default=0.0)
  observacion = db.Column(db.Text)


class MovimientoStock(db.Model):
  __tablename__ = 'movimientos_stock'
  id = db.Column(db.Integer, primary_key=True)
  fecha = db.Column(db.DateTime, nullable=False, default=obtener_ahora_py)
  producto_id = db.Column(db.Integer, nullable=True)
  codigo_barras = db.Column(db.String(50), nullable=False)
  producto = db.Column(db.String(100), nullable=False)
  tipo = db.Column(db.String(30), nullable=False)
  cantidad = db.Column(db.Numeric, nullable=False)
  stock_anterior = db.Column(db.Numeric, nullable=False)
  stock_nuevo = db.Column(db.Numeric, nullable=False)
  motivo = db.Column(db.Text)
  usuario = db.Column(db.String(50), nullable=False)


class MovimientoCaja(db.Model):
  __tablename__ = 'movimientos_caja'
  id = db.Column(db.Integer, primary_key=True)
  fecha = db.Column(db.DateTime, nullable=False, default=obtener_ahora_py)
  tipo = db.Column(db.String(10), nullable=False)
  monto = db.Column(db.Numeric, nullable=False)
  concepto = db.Column(db.String(200), nullable=False)
  usuario = db.Column(db.String(50), nullable=False)
  estado = db.Column(db.String(20), nullable=False, default='activo', server_default='activo')
  motivo_anulacion = db.Column(db.Text)
  anulado_por = db.Column(db.String(50))
  anulado_en = db.Column(db.DateTime)
  proveedor_id = db.Column(db.Integer)
  medio_pago = db.Column(db.String(20), nullable=True)  # 'efectivo' | 'tarjeta' | 'transferencia' (ambos digitales; NULL = efectivo)
  rubro_contable = db.Column(db.String(50), nullable=True)
  pendiente_contable = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
  rubro_modificado_por = db.Column(db.String(50), nullable=True)
  rubro_modificado_en = db.Column(db.DateTime, nullable=True)


class SolicitudAnulacion(db.Model):
  __tablename__ = 'solicitudes_anulacion'
  id = db.Column(db.Integer, primary_key=True)
  tipo_objeto = db.Column(db.String(30), nullable=False, index=True)
  objeto_id = db.Column(db.Integer, nullable=False, index=True)
  solicitante = db.Column(db.String(50), nullable=False)
  motivo = db.Column(db.Text, nullable=False)
  fecha_solicitud = db.Column(db.DateTime, nullable=False, default=obtener_ahora_py)
  estado = db.Column(db.String(20), nullable=False, default='pendiente', index=True)
  respuesta_soporte = db.Column(db.Text)
  resuelta_por = db.Column(db.String(50))
  resuelta_en = db.Column(db.DateTime)


class SolicitudPanelComercial(db.Model):
  __tablename__ = 'solicitudes_panel_comercial'
  id = db.Column(db.Integer, primary_key=True)
  username = db.Column(db.String(50), nullable=False, index=True)
  motivo = db.Column(db.Text, nullable=False)
  estado = db.Column(db.String(20), nullable=False, default='pendiente', index=True)
  solicitada_en = db.Column(db.DateTime, nullable=False, default=obtener_ahora_py)
  resuelta_por = db.Column(db.String(50))
  resuelta_en = db.Column(db.DateTime)
  respuesta = db.Column(db.Text)


class PagoFiado(db.Model):
  __tablename__ = 'pagos_fiado'
  id = db.Column(db.Integer, primary_key=True)
  venta_id = db.Column(db.Integer, db.ForeignKey('ventas.id'), nullable=False, index=True)
  movimiento_caja_id = db.Column(
      db.Integer, db.ForeignKey('movimientos_caja.id'), nullable=False, unique=True
  )
  monto = db.Column(db.Numeric, nullable=False)
  fecha = db.Column(db.DateTime, nullable=False, default=obtener_ahora_py)
  usuario = db.Column(db.String(50), nullable=False)


INGRESO_EFECTIVO = db.and_(
  MovimientoCaja.tipo == 'ingreso',
  db.or_(MovimientoCaja.medio_pago.is_(None), MovimientoCaja.medio_pago == 'efectivo'),
)
EGRESO_EFECTIVO = db.and_(
  MovimientoCaja.tipo == 'egreso',
  db.or_(MovimientoCaja.medio_pago.is_(None), MovimientoCaja.medio_pago == 'efectivo'),
)


class BotellaPendiente(db.Model):
  __tablename__ = 'botellas_pendientes'
  id = db.Column(db.Integer, primary_key=True)
  venta_id = db.Column(db.Integer, db.ForeignKey('ventas.id'), nullable=False, index=True)
  cantidad = db.Column(db.Numeric, nullable=False)
  devueltas = db.Column(db.Numeric, nullable=False, default=0, server_default='0')
  fecha = db.Column(db.DateTime, nullable=False, default=obtener_ahora_py)
  usuario = db.Column(db.String(50), nullable=False)
  ultima_devolucion_en = db.Column(db.DateTime)
  ultima_devolucion_por = db.Column(db.String(50))


class TicketSoporte(db.Model):
  __tablename__ = 'tickets_soporte'
  id = db.Column(db.Integer, primary_key=True)
  creado_en = db.Column(db.DateTime, nullable=False, default=obtener_ahora_py)
  usuario = db.Column(db.String(50), nullable=False)
  rol_usuario = db.Column(db.String(20), nullable=False)
  asunto = db.Column(db.String(120), nullable=False)
  descripcion = db.Column(db.Text, nullable=False)
  estado = db.Column(db.String(20), nullable=False, default='abierto', server_default='abierto')
  respuesta = db.Column(db.Text)
  respondido_por = db.Column(db.String(50))
  respondido_en = db.Column(db.DateTime)
  interacciones = db.relationship(
      'InteraccionTicketSoporte',
      back_populates='ticket',
      cascade='all, delete-orphan',
      order_by='InteraccionTicketSoporte.creado_en',
  )


class InteraccionTicketSoporte(db.Model):
  __tablename__ = 'interacciones_tickets_soporte'
  id = db.Column(db.Integer, primary_key=True)
  ticket_id = db.Column(
      db.Integer, db.ForeignKey('tickets_soporte.id'), nullable=False, index=True
  )
  creado_en = db.Column(db.DateTime, nullable=False, default=obtener_ahora_py)
  usuario = db.Column(db.String(50), nullable=False)
  rol_usuario = db.Column(db.String(20), nullable=False)
  mensaje = db.Column(db.Text, nullable=False)
  captura = db.Column(db.LargeBinary)
  captura_tipo = db.Column(db.String(20))
  tiene_captura = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
  ticket = db.relationship('TicketSoporte', back_populates='interacciones')


class ConversacionSoporte(db.Model):
  __tablename__ = 'conversaciones_soporte'
  id = db.Column(db.Integer, primary_key=True)
  usuario = db.Column(db.String(50), nullable=False, unique=True, index=True)
  rol_usuario = db.Column(db.String(20), nullable=False)
  creado_en = db.Column(db.DateTime, nullable=False, default=obtener_ahora_py)
  actualizado_en = db.Column(db.DateTime, nullable=False, default=obtener_ahora_py)
  mensajes = db.relationship(
      'MensajeSoporte',
      back_populates='conversacion',
      cascade='all, delete-orphan',
      order_by='MensajeSoporte.creado_en',
  )


class MensajeSoporte(db.Model):
  __tablename__ = 'mensajes_soporte'
  id = db.Column(db.Integer, primary_key=True)
  conversacion_id = db.Column(
      db.Integer,
      db.ForeignKey('conversaciones_soporte.id'),
      nullable=False,
      index=True,
  )
  creado_en = db.Column(db.DateTime, nullable=False, default=obtener_ahora_py)
  usuario = db.Column(db.String(50), nullable=False)
  rol_usuario = db.Column(db.String(20), nullable=False)
  mensaje = db.Column(db.Text, nullable=False)
  conversacion = db.relationship(
      'ConversacionSoporte',
      back_populates='mensajes',
  )


class NoticiaSistema(db.Model):
  __tablename__ = 'noticias_sistema'
  id = db.Column(db.Integer, primary_key=True)
  titulo = db.Column(db.String(120), nullable=False)
  mensaje = db.Column(db.Text, nullable=False)
  creado_en = db.Column(db.DateTime, nullable=False, default=obtener_ahora_py)
  activo = db.Column(db.Boolean, nullable=False, default=True, server_default='true')


class EstadoLecturaSoporte(db.Model):
  __tablename__ = 'estado_lectura_soporte'
  rol = db.Column(db.String(20), primary_key=True)
  ultimo_mensaje_id = db.Column(db.Integer, nullable=False, default=0)
  ultima_interaccion_id = db.Column(db.Integer, nullable=False, default=0)
  ultimo_ticket_id = db.Column(db.Integer, nullable=False, default=0)


class EstadoNotificacionSoporte(db.Model):
  __tablename__ = 'estado_notificacion_soporte'
  username = db.Column(db.String(50), primary_key=True)
  ultimo_mensaje_id = db.Column(db.Integer, nullable=False, default=0)
  ultima_interaccion_id = db.Column(db.Integer, nullable=False, default=0)


class EstadoPresenciaSoporte(db.Model):
  __tablename__ = 'estado_presencia_soporte'
  id = db.Column(db.Integer, primary_key=True)
  en_linea = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
  ultima_vez_en_linea = db.Column(db.DateTime)


class EstadoServicioEmergencia(db.Model):
  __tablename__ = 'estado_servicio_emergencia'
  id = db.Column(db.Integer, primary_key=True)
  activo = db.Column(db.Boolean, nullable=False, default=True, server_default='true')
  actualizado_en = db.Column(db.DateTime)


class EstadoMantenimientoSistema(db.Model):
  __tablename__ = 'estado_mantenimiento_sistema'
  id = db.Column(db.Integer, primary_key=True)
  activo = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
  actualizado_en = db.Column(db.DateTime)
  actualizado_por = db.Column(db.String(50))


class Proveedor(db.Model):
  __tablename__ = 'proveedores'
  id = db.Column(db.Integer, primary_key=True)
  nombre = db.Column(db.String(120), nullable=False, unique=True)
  ruc = db.Column(db.String(30))
  telefono = db.Column(db.String(50))
  direccion = db.Column(db.String(200))
  activo = db.Column(db.Boolean, nullable=False, default=True, server_default='true')
  creado_en = db.Column(db.DateTime, nullable=False, default=obtener_ahora_py)


PREFIJO_GASTO_ADMIN = 'Gasto administrativo - '
CATEGORIAS_GASTO_ADMIN = {
    'servicios_personales': 'Servicios personales',
    'servicios_basicos': 'Servicios básicos',
    'mantenimiento_sistema': 'Mantenimiento de sistema',
    'gastos_operativos': 'Gastos operativos',
    'inversion_mercaderia': 'Inversión de mercadería',
}


def obtener_ultimos_ids_soporte():
  return {
      'ultimo_mensaje_id': db.session.query(db.func.max(MensajeSoporte.id)).filter(
          MensajeSoporte.rol_usuario != 'admin_sistema'
      ).scalar() or 0,
      'ultima_interaccion_id': db.session.query(
          db.func.max(InteraccionTicketSoporte.id)
      ).filter(
          InteraccionTicketSoporte.rol_usuario != 'admin_sistema'
      ).scalar() or 0,
      'ultimo_ticket_id': db.session.query(db.func.max(TicketSoporte.id)).filter(
          TicketSoporte.rol_usuario != 'admin_sistema'
      ).scalar() or 0,
  }


HORAS_PLAZO_ANULACION = 24


def anulacion_dentro_del_plazo(fecha):
  return obtener_ahora_py() <= fecha + timedelta(hours=HORAS_PLAZO_ANULACION)


def preparar_anulacion_venta(venta, motivo, usuario, permitir_sin_detalle=False):
  if venta.estado != 'activa':
    return False, 'Esta venta ya fue anulada.', 'warning'

  devoluciones_botellas = db.session.query(
      db.func.coalesce(db.func.sum(BotellaPendiente.devueltas), 0)
  ).filter(BotellaPendiente.venta_id == venta.id).scalar()
  if devoluciones_botellas:
    return False, 'No se puede anular: ya se registraron devoluciones de botellas.', 'danger'

  pagos_registrados = db.session.query(
      db.func.coalesce(db.func.sum(PagoFiado.monto), 0)
  ).join(
      MovimientoCaja, PagoFiado.movimiento_caja_id == MovimientoCaja.id
  ).filter(
      PagoFiado.venta_id == venta.id,
      MovimientoCaja.estado == 'activo',
  ).scalar()
  if pagos_registrados:
    return False, 'Anula primero los cobros de fiado asociados a esta venta.', 'danger'

  detalles = DetalleVenta.query.filter_by(venta_id=venta.id).all()
  if not detalles:
    if not permitir_sin_detalle:
      return False, 'Esta venta no tiene detalle de productos; confirma la anulación sin ajustar stock.', 'warning'
    venta.estado = 'anulada'
    venta.motivo_anulacion = (
        f'{motivo} (anulada sin ajuste de stock: venta sin detalle histórico)'
    )[:2000]
    venta.anulada_por = usuario
    venta.anulada_en = obtener_ahora_py()
    return True, 'Venta anulada sin modificar el stock; revisa el inventario si corresponde.', 'warning'

  productos = {}
  for detalle in detalles:
    producto = Producto.query.filter_by(
        id=detalle.producto_id
    ).with_for_update().first()
    if not producto:
      return False, 'No se puede anular: uno de los productos de la venta ya no existe.', 'danger'
    productos[producto.id] = producto

  for detalle in detalles:
    producto = productos[detalle.producto_id]
    stock_anterior = float(producto.stock)
    producto.stock = stock_anterior + float(detalle.cantidad)
    db.session.add(MovimientoStock(
        producto_id=producto.id,
        codigo_barras=producto.codigo_barras,
        producto=producto.nombre,
        tipo='anulacion_venta',
        cantidad=detalle.cantidad,
        stock_anterior=stock_anterior,
        stock_nuevo=float(producto.stock),
        motivo=f'Anulación de venta #{venta.id}: {motivo}',
        usuario=usuario,
    ))

  venta.estado = 'anulada'
  venta.motivo_anulacion = motivo
  venta.anulada_por = usuario
  venta.anulada_en = obtener_ahora_py()
  return True, 'Venta anulada; el stock fue devuelto al inventario.', 'success'


def solicitudes_anulacion_para(ventas=(), movimientos=()):
  resultado = {}
  ids_ventas = [venta.id for venta in ventas]
  ids_movimientos = [movimiento.id for movimiento in movimientos]
  consultas = []
  if ids_ventas:
    consultas.append(SolicitudAnulacion.query.filter(
        SolicitudAnulacion.tipo_objeto == 'venta',
        SolicitudAnulacion.objeto_id.in_(ids_ventas),
    ))
  if ids_movimientos:
    consultas.append(SolicitudAnulacion.query.filter(
        SolicitudAnulacion.tipo_objeto == 'movimiento_caja',
        SolicitudAnulacion.objeto_id.in_(ids_movimientos),
    ))
  for consulta in consultas:
    for solicitud in consulta.order_by(
        SolicitudAnulacion.fecha_solicitud.desc()
    ).all():
      clave = f'{solicitud.tipo_objeto}:{solicitud.objeto_id}'
      resultado.setdefault(clave, solicitud)
  return resultado


def anulaciones_directas_disponibles(ventas=(), movimientos=()):
  return {
      **{
          f'venta:{venta.id}': anulacion_dentro_del_plazo(venta.fecha)
          for venta in ventas
      },
      **{
          f'movimiento_caja:{movimiento.id}': anulacion_dentro_del_plazo(
              movimiento.fecha
          )
          for movimiento in movimientos
      },
  }


def obtener_ultimos_ids_respuesta_soporte(username):
  return {
      'ultimo_mensaje_id': db.session.query(
          db.func.max(MensajeSoporte.id)
      ).join(
          ConversacionSoporte,
          MensajeSoporte.conversacion_id == ConversacionSoporte.id,
      ).filter(
          ConversacionSoporte.usuario == username,
          MensajeSoporte.rol_usuario == 'admin_sistema',
      ).scalar() or 0,
      'ultima_interaccion_id': db.session.query(
          db.func.max(InteraccionTicketSoporte.id)
      ).join(
          TicketSoporte,
          InteraccionTicketSoporte.ticket_id == TicketSoporte.id,
      ).filter(
          TicketSoporte.usuario == username,
          InteraccionTicketSoporte.rol_usuario == 'admin_sistema',
      ).scalar() or 0,
  }


def actualizar_columnas_operativas():
  columnas = {
      'ventas': {
          'estado': "VARCHAR(20) NOT NULL DEFAULT 'activa'",
          'motivo_anulacion': 'TEXT',
          'anulada_por': 'VARCHAR(50)',
          'anulada_en': 'TIMESTAMP WITHOUT TIME ZONE',
          'monto_efectivo': 'NUMERIC',
          'monto_tarjeta': 'NUMERIC',
          'total_original': 'NUMERIC',
          'ajuste_monto': 'NUMERIC',
      },
      'movimientos_caja': {
          'estado': "VARCHAR(20) NOT NULL DEFAULT 'activo'",
          'motivo_anulacion': 'TEXT',
          'anulado_por': 'VARCHAR(50)',
          'anulado_en': 'TIMESTAMP WITHOUT TIME ZONE',
          'proveedor_id': 'INTEGER',
          'medio_pago': 'VARCHAR(20)',
          'rubro_contable': 'VARCHAR(50)',
          'pendiente_contable': "BOOLEAN NOT NULL DEFAULT FALSE",
          'rubro_modificado_por': 'VARCHAR(50)',
          'rubro_modificado_en': 'TIMESTAMP WITHOUT TIME ZONE',
      },
  }
  inspector = db.inspect(db.engine)
  with db.engine.begin() as conn:
    for tabla, definiciones in columnas.items():
      existentes = {columna['name'] for columna in inspector.get_columns(tabla)}
      for nombre, tipo in definiciones.items():
        if nombre not in existentes:
          conn.execute(db.text(
              f'ALTER TABLE "{tabla}" ADD COLUMN "{nombre}" {tipo}'
          ))
          existentes.add(nombre)
    if db.engine.dialect.name == 'postgresql':
      identidad = conn.execute(db.text(
          "SELECT is_identity, column_default "
          "FROM information_schema.columns "
          "WHERE table_schema = current_schema() "
          "AND table_name = 'detalle_ventas' AND column_name = 'id'"
      )).first()
      if identidad and identidad.is_identity == 'NO' and identidad.column_default is None:
        conn.execute(db.text(
            'ALTER TABLE "detalle_ventas" '
            'ALTER COLUMN "id" ADD GENERATED BY DEFAULT AS IDENTITY'
        ))
    conn.execute(db.text(
        'CREATE INDEX IF NOT EXISTS "idx_ventas_estado_fecha" '
        'ON "ventas" ("estado", "fecha")'
    ))
    conn.execute(db.text(
        'CREATE INDEX IF NOT EXISTS "idx_arqueos_caja_fecha" '
        'ON "arqueos_caja" ("fecha")'
    ))
    conn.execute(db.text(
        'CREATE INDEX IF NOT EXISTS "idx_movimientos_caja_estado_fecha" '
        'ON "movimientos_caja" ("estado", "fecha")'
    ))


# --- Préstamos Personales ---
class PrestamoPersonal(db.Model):
  __tablename__ = 'prestamos_personales'
  id = db.Column(db.Integer, primary_key=True)
  numero_solicitud = db.Column(db.String(50), unique=True, nullable=False)
  cedula = db.Column(db.String(30), nullable=False)
  nombre = db.Column(db.String(100), nullable=False)
  apellido = db.Column(db.String(100), nullable=False)
  monto_aprobado = db.Column(db.Numeric, nullable=False)
  interes = db.Column(db.Numeric, nullable=False, default=0, server_default='0')
  total_a_pagar = db.Column(db.Numeric, nullable=False, default=0, server_default='0')
  comision = db.Column(db.Numeric, nullable=False, default=0, server_default='0')
  fecha_pagos = db.Column(db.Date, nullable=False)
  tipo = db.Column(db.String(20), nullable=False, default='nuevo', server_default='nuevo')
  operacion_origen = db.Column(db.String(50), nullable=True)
  estado = db.Column(db.String(20), nullable=False, default='aprobada', server_default='aprobada')
  creado_en = db.Column(db.DateTime, default=obtener_ahora_py)
  documentos = db.relationship('DocumentoPrestamo', back_populates='prestamo', cascade='all, delete-orphan')


ESTADOS_PRESTAMO = ('aprobada', 'pagada', 'cancelada')
TIPOS_PRESTAMO = ('nuevo', 'renovacion')
ROLES_PRESTAMOS = ('admin_sistema', 'administrador', 'gerente_general')


def _puede_prestamos():
  return session.get('rol') in ROLES_PRESTAMOS


def actualizar_columnas_prestamos():
  sentencias = [
      'ALTER TABLE "prestamos_personales" ADD COLUMN IF NOT EXISTS "interes" NUMERIC NOT NULL DEFAULT 0',
      'ALTER TABLE "prestamos_personales" ADD COLUMN IF NOT EXISTS "total_a_pagar" NUMERIC NOT NULL DEFAULT 0',
      'ALTER TABLE "prestamos_personales" ADD COLUMN IF NOT EXISTS "comision" NUMERIC NOT NULL DEFAULT 0',
      "ALTER TABLE \"prestamos_personales\" ADD COLUMN IF NOT EXISTS \"tipo\" VARCHAR(20) NOT NULL DEFAULT 'nuevo'",
      'ALTER TABLE "prestamos_personales" ADD COLUMN IF NOT EXISTS "operacion_origen" VARCHAR(50)',
      "ALTER TABLE \"prestamos_personales\" ADD COLUMN IF NOT EXISTS \"estado\" VARCHAR(20) NOT NULL DEFAULT 'aprobada'",
      'UPDATE "prestamos_personales" SET "total_a_pagar" = "monto_aprobado" + "interes" '
      'WHERE "total_a_pagar" = 0 AND "monto_aprobado" > 0',
  ]
  with db.engine.begin() as conn:
    for sentencia in sentencias:
      conn.execute(db.text(sentencia))


def _leer_monto(valor, nombre, positivo=False):
  try:
    monto = Decimal((valor or '').strip() or '0')
  except (InvalidOperation, ValueError):
    raise ValueError(f'{nombre} no es válido.')
  if not monto.is_finite() or monto < 0 or (positivo and monto == 0):
    raise ValueError(f'{nombre} debe ser {"mayor a 0" if positivo else "0 o mayor"}.')
  return monto


def _validar_prestamo(form):
  cedula = (form.get('cedula') or '').strip()
  nombre = (form.get('nombre') or '').strip()
  apellido = (form.get('apellido') or '').strip()
  if not (cedula and nombre and apellido):
    raise ValueError('Completa cédula, nombre y apellido.')
  capital = _leer_monto(form.get('monto_aprobado'), 'El capital', positivo=True)
  interes = _leer_monto(form.get('interes'), 'El interés')
  comision = _leer_monto(form.get('comision'), 'La comisión')
  try:
    fecha_pagos = datetime.strptime(form.get('fecha_pagos') or '', '%Y-%m-%d').date()
  except ValueError:
    raise ValueError('La fecha de pagos no es válida.')
  tipo = form.get('tipo') or 'nuevo'
  if tipo not in TIPOS_PRESTAMO:
    raise ValueError('Selecciona un tipo de operación válido.')
  operacion_origen = (form.get('operacion_origen') or '').strip() or None
  if tipo == 'renovacion' and not operacion_origen:
    raise ValueError('Indica la operación que se renueva.')
  if tipo != 'renovacion':
    operacion_origen = None
  return {
      'cedula': cedula,
      'nombre': nombre,
      'apellido': apellido,
      'monto_aprobado': capital,
      'interes': interes,
      'comision': comision,
      'total_a_pagar': capital + interes,
      'fecha_pagos': fecha_pagos,
      'tipo': tipo,
      'operacion_origen': operacion_origen,
  }


def _siguiente_numero_operacion():
  maximo = db.session.query(db.func.max(PrestamoPersonal.id)).scalar() or 0
  return f'OP-{maximo + 1:05d}'


@app.route('/prestamos', methods=['GET', 'POST'])
def prestamos():
  if 'user_id' not in session:
    return redirect(url_for('login'))
  if not _puede_prestamos():
    flash('⚠️ Acceso restringido a Préstamos Personales.', 'danger')
    return redirect(url_for('index'))

  if request.method == 'POST':
    try:
      datos = _validar_prestamo(request.form)
    except ValueError as error:
      flash(str(error), 'danger')
      return redirect(url_for('prestamos'))
    datos['numero_solicitud'] = _siguiente_numero_operacion()
    db.session.add(PrestamoPersonal(**datos))
    db.session.commit()
    flash(f"Operación {datos['numero_solicitud']} registrada como aprobada.", 'success')
    return redirect(url_for('prestamos'))

  q = (request.args.get('q') or '').strip()
  consulta = PrestamoPersonal.query
  if q:
    like = f'%{q}%'
    consulta = consulta.filter(db.or_(
        PrestamoPersonal.numero_solicitud.ilike(like),
        PrestamoPersonal.cedula.ilike(like),
        PrestamoPersonal.apellido.ilike(like),
    ))
  lista = consulta.order_by(PrestamoPersonal.id.desc()).all()
  activos = [p for p in lista if p.estado != 'cancelada']
  resumen = {
      'capital': sum((Decimal(p.monto_aprobado or 0) for p in activos), Decimal('0')),
      'comision': sum((Decimal(p.comision or 0) for p in activos), Decimal('0')),
      'aprobadas': sum(1 for p in lista if p.estado == 'aprobada'),
  }
  return render_template('prestamos.html', prestamos=lista, q=q, resumen=resumen, siguiente_numero=_siguiente_numero_operacion())


@app.route('/prestamos/<int:id>/estado', methods=['POST'])
def cambiar_estado_prestamo(id):
  if 'user_id' not in session or not _puede_prestamos():
    return redirect(url_for('index'))
  estado = request.form.get('estado', '')
  if estado not in ESTADOS_PRESTAMO:
    flash('Estado no válido.', 'danger')
    return redirect(url_for('prestamos'))
  prestamo = db.session.get(PrestamoPersonal, id)
  if not prestamo:
    flash('Operación no encontrada.', 'danger')
    return redirect(url_for('prestamos'))
  prestamo.estado = estado
  db.session.commit()
  flash(f'Operación {prestamo.numero_solicitud} marcada como {estado}.', 'success')
  return redirect(url_for('prestamos'))


@app.route('/prestamos/<int:id>/borrar', methods=['POST'])
def borrar_prestamo(id):
  if 'user_id' not in session or not _puede_prestamos():
    return redirect(url_for('index'))
  prestamo = db.session.get(PrestamoPersonal, id)
  if prestamo:
    db.session.delete(prestamo)
    db.session.commit()
    flash('Operación eliminada.', 'success')
  else:
    flash('Operación no encontrada.', 'danger')
  return redirect(url_for('prestamos'))



ALLOWED_DOC_EXT = {'pdf', 'png', 'jpg', 'jpeg', 'webp', 'doc', 'docx', 'xls', 'xlsx'}
MAX_DOC_BYTES = 5 * 1024 * 1024
MIME_DOC = {
    'pdf': 'application/pdf',
    'png': 'image/png',
    'jpg': 'image/jpeg',
    'jpeg': 'image/jpeg',
    'webp': 'image/webp',
    'doc': 'application/msword',
    'docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'xls': 'application/vnd.ms-excel',
    'xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
}


class DocumentoPrestamo(db.Model):
  __tablename__ = 'documentos_prestamos'
  id = db.Column(db.Integer, primary_key=True)
  prestamo_id = db.Column(db.Integer, db.ForeignKey('prestamos_personales.id'), nullable=False, index=True)
  nombre_archivo = db.Column(db.String(200), nullable=False)
  tipo_archivo = db.Column(db.String(100), nullable=False)
  contenido = db.Column(db.LargeBinary, nullable=False)
  subido_por = db.Column(db.String(50), nullable=False)
  subido_en = db.Column(db.DateTime, default=obtener_ahora_py)
  prestamo = db.relationship('PrestamoPersonal', back_populates='documentos')


@app.route('/prestamos/<int:id>/editar', methods=['POST'])
def editar_prestamo(id):
  if 'user_id' not in session or not _puede_prestamos():
    return redirect(url_for('index'))
  prestamo = db.session.get(PrestamoPersonal, id)
  if not prestamo:
    flash('Operación no encontrada.', 'danger')
    return redirect(url_for('prestamos'))
  try:
    datos = _validar_prestamo(request.form)
  except ValueError as error:
    flash(str(error), 'danger')
    return redirect(url_for('prestamos'))
  for campo, valor in datos.items():
    setattr(prestamo, campo, valor)
  db.session.commit()
  flash(f'Operación {prestamo.numero_solicitud} actualizada.', 'success')
  return redirect(url_for('prestamos'))


@app.route('/prestamos/<int:id>/documentos', methods=['POST'])
def subir_documento_prestamo(id):
  if 'user_id' not in session or not _puede_prestamos():
    return redirect(url_for('index'))
  prestamo = db.session.get(PrestamoPersonal, id)
  if not prestamo:
    flash('Operación no encontrada.', 'danger')
    return redirect(url_for('prestamos'))
  archivo = request.files.get('archivo')
  if not archivo or not archivo.filename:
    flash('Selecciona un archivo para adjuntar.', 'danger')
    return redirect(url_for('prestamos'))
  nombre = secure_filename(archivo.filename) or 'documento'
  extension = os.path.splitext(nombre)[1].lower().lstrip('.')
  if extension not in ALLOWED_DOC_EXT:
    flash('Formato no permitido. Usa PDF, imagen, Word o Excel.', 'danger')
    return redirect(url_for('prestamos'))
  contenido = archivo.stream.read(MAX_DOC_BYTES + 1)
  if len(contenido) > MAX_DOC_BYTES:
    flash('El archivo supera 5 MB.', 'danger')
    return redirect(url_for('prestamos'))
  db.session.add(DocumentoPrestamo(
      prestamo_id=prestamo.id,
      nombre_archivo=nombre,
      tipo_archivo=MIME_DOC[extension],
      contenido=contenido,
      subido_por=session['username'],
  ))
  db.session.commit()
  flash(f'Documento adjuntado a {prestamo.numero_solicitud}.', 'success')
  return redirect(url_for('prestamos'))


@app.route('/prestamos/documentos/<int:doc_id>')
def ver_documento_prestamo(doc_id):
  if 'user_id' not in session or not _puede_prestamos():
    return redirect(url_for('index'))
  doc = db.session.get(DocumentoPrestamo, doc_id)
  if not doc:
    flash('Documento no encontrado.', 'danger')
    return redirect(url_for('prestamos'))
  return Response(
      doc.contenido,
      mimetype=doc.tipo_archivo,
      headers={
          'Content-Disposition': f'attachment; filename="{doc.nombre_archivo}"',
          'X-Content-Type-Options': 'nosniff',
      },
  )


@app.route('/prestamos/documentos/<int:doc_id>/borrar', methods=['POST'])
def borrar_documento_prestamo(doc_id):
  if 'user_id' not in session or not _puede_prestamos():
    return redirect(url_for('index'))
  doc = db.session.get(DocumentoPrestamo, doc_id)
  if doc:
    db.session.delete(doc)
    db.session.commit()
    flash('Documento eliminado.', 'success')
  else:
    flash('Documento no encontrado.', 'danger')
  return redirect(url_for('prestamos'))



with app.app_context():
  db.create_all()
  actualizar_columnas_operativas()
  actualizar_columnas_prestamos()
  if not db.session.get(EstadoPresenciaSoporte, 1):
    db.session.add(EstadoPresenciaSoporte(id=1, en_linea=False))
    db.session.commit()
  if not db.session.get(EstadoServicioEmergencia, 1):
    db.session.add(EstadoServicioEmergencia(
        id=1,
        activo=True,
        actualizado_en=obtener_ahora_py(),
    ))
    db.session.commit()
  if not db.session.get(EstadoMantenimientoSistema, 1):
    db.session.add(EstadoMantenimientoSistema(id=1, activo=False))
    db.session.commit()
  if not NoticiaSistema.query.first():
    db.session.add(NoticiaSistema(
        titulo='Actualización de inventario',
        mensaje='En inventario ya puedes ver el siguiente correlativo COD. N.',
    ))
    db.session.commit()
  if not Usuario.query.filter_by(username='admin').first():
    initial_admin_password = os.getenv('INITIAL_ADMIN_PASSWORD')
    if not initial_admin_password:
      raise RuntimeError(
          'Falta configurar INITIAL_ADMIN_PASSWORD para crear el usuario administrador inicial.'
      )
    admin_user = Usuario(
        username='admin',
        password=generate_password_hash(initial_admin_password),
        rol='admin_sistema',
    )
    db.session.add(admin_user)
    db.session.commit()
  if not EstadoLecturaSoporte.query.filter_by(rol='admin_sistema').first():
    db.session.add(EstadoLecturaSoporte(
        rol='admin_sistema', **obtener_ultimos_ids_soporte()
    ))
    db.session.commit()
  for usuario in Usuario.query.filter(
      Usuario.rol.in_(['administrador', 'gerente_general', 'cajero'])
  ).all():
    if not EstadoNotificacionSoporte.query.filter_by(
        username=usuario.username
    ).first():
      db.session.add(EstadoNotificacionSoporte(
          username=usuario.username,
          **obtener_ultimos_ids_respuesta_soporte(usuario.username),
      ))
  db.session.commit()


_CIERRE_CHECK_INTERVAL_SECONDS = 60
_cierre_check_lock = Lock()
_ultimo_chequeo_cierre = 0.0


# --- FUNCIÓN PARA VERIFICAR Y HACER CIERRE AUTOMÁTICO A LAS 00:00 ---
def verificar_cierre_automatico():
  global _ultimo_chequeo_cierre
  if monotonic() - _ultimo_chequeo_cierre < _CIERRE_CHECK_INTERVAL_SECONDS:
    return
  if not _cierre_check_lock.acquire(blocking=False):
    return

  try:
    if monotonic() - _ultimo_chequeo_cierre < _CIERRE_CHECK_INTERVAL_SECONDS:
      return
    with app.app_context():
      hoy_py = obtener_ahora_py().date()
      ultimo_cierre = CierreCaja.query.order_by(CierreCaja.fecha.desc()).first()

      if ultimo_cierre and ultimo_cierre.fecha.date() < hoy_py:
        inicio_hoy = datetime.combine(hoy_py, datetime.min.time())
        ventas_desde_cierre = db.session.query(
            db.func.count(Venta.id),
            db.func.coalesce(db.func.sum(db.case(
                (Venta.metodo_pago == 'Efectivo', Venta.total),
                (
                    Venta.metodo_pago == 'Efectivo + Tarjeta / QR',
                    db.func.coalesce(Venta.monto_efectivo, 0),
                ),
                else_=0,
            )), 0),
            db.func.coalesce(db.func.sum(db.case(
                (
                    Venta.metodo_pago == 'Tarjeta / QR',
                    Venta.total,
                ),
                (
                    Venta.metodo_pago == 'Efectivo + Tarjeta / QR',
                    db.func.coalesce(Venta.monto_tarjeta, 0),
                ),
                else_=0,
            )), 0),
        ).filter(
            Venta.fecha > ultimo_cierre.fecha,
            Venta.fecha < inicio_hoy,
            Venta.estado == 'activa',
        ).one()
        cantidad_ventas, efectivo_periodo, tarjetas_periodo = ventas_desde_cierre
        (
            ingresos_periodo,
            egresos_periodo,
            ingresos_digitales_periodo,
            egresos_digitales_periodo,
        ) = db.session.query(
            db.func.coalesce(db.func.sum(db.case(
                (INGRESO_EFECTIVO, MovimientoCaja.monto),
                else_=0,
            )), 0),
            db.func.coalesce(db.func.sum(db.case(
                (EGRESO_EFECTIVO, MovimientoCaja.monto),
                else_=0,
            )), 0),
            db.func.coalesce(db.func.sum(db.case(
                (
                    db.and_(
                        MovimientoCaja.tipo == 'ingreso',
                        MovimientoCaja.medio_pago.in_(['tarjeta', 'transferencia']),
                    ),
                    MovimientoCaja.monto,
                ),
                else_=0,
            )), 0),
            db.func.coalesce(db.func.sum(db.case(
                (
                    db.and_(
                        MovimientoCaja.tipo == 'egreso',
                        MovimientoCaja.medio_pago.in_(['tarjeta', 'transferencia']),
                    ),
                    MovimientoCaja.monto,
                ),
                else_=0,
            )), 0),
        ).filter(
            MovimientoCaja.fecha > ultimo_cierre.fecha,
            MovimientoCaja.fecha < inicio_hoy,
            MovimientoCaja.estado == 'activo',
        ).one()
        movimientos_periodo = MovimientoCaja.query.filter(
            MovimientoCaja.fecha > ultimo_cierre.fecha,
            MovimientoCaja.fecha < inicio_hoy,
            MovimientoCaja.estado == 'activo',
        ).count()
        if cantidad_ventas or movimientos_periodo or Decimal(ultimo_cierre.efectivo_real or 0) != 0:
          efectivo_cierre = (
              Decimal(ultimo_cierre.efectivo_real or 0)
              + Decimal(efectivo_periodo or 0)
              + Decimal(ingresos_periodo or 0)
              - Decimal(egresos_periodo or 0)
          )
          cierre_auto = CierreCaja(
              fecha=inicio_hoy,
              usuario='Sistema (Automático)',
              efectivo_sistema=efectivo_cierre,
              efectivo_real=efectivo_cierre,
              total_boucher=(
                  Decimal(tarjetas_periodo or 0)
                  + Decimal(ingresos_digitales_periodo or 0)
                  - Decimal(egresos_digitales_periodo or 0)
              ),
              total_transferencia=0,
              diferencia=0.0,
              observacion=f'🔒 Cierre automático de medianoche del día {(hoy_py - timedelta(days=1)).strftime("%d/%m/%Y")}'
          )
          db.session.add(cierre_auto)
          db.session.commit()
  except Exception:
    app.logger.exception('No se pudo verificar el cierre automático de caja.')
  finally:
    _ultimo_chequeo_cierre = monotonic()
    _cierre_check_lock.release()


@app.before_request
def antes_de_cada_peticion():
  verificar_cierre_automatico()
  if request.endpoint == 'static':
    return None
  mantenimiento = db.session.get(EstadoMantenimientoSistema, 1)
  if mantenimiento and mantenimiento.activo:
    puede_administrar = (
        session.get('rol') == 'admin_sistema'
        and request.endpoint in {'soporte', 'alternar_mantenimiento_sistema'}
    )
    puede_autenticar_soporte = (
        request.endpoint == 'login' and request.method == 'POST'
    )
    puede_cerrar_sesion = request.endpoint == 'logout'
    if not puede_administrar and not puede_autenticar_soporte and not puede_cerrar_sesion:
      return render_template(
          'mantenimiento_sistema.html',
          actualizado_en=mantenimiento.actualizado_en,
      ), 503


@app.route('/login', methods=['GET', 'POST'])
def login():
  if request.method == 'POST':
    username = request.form.get('username')
    password = request.form.get('password')
    user = Usuario.query.filter_by(username=username).first()

    if user and check_password_hash(user.password, password):
      session['user_id'] = user.id
      session['username'] = user.username
      session['rol'] = user.rol

      nuevo_log = LogLogin(username=user.username, rol=user.rol)
      db.session.add(nuevo_log)
      db.session.commit()

      flash(f'👋 ¡Bienvenido, {user.username}!', 'success')
      mantenimiento = db.session.get(EstadoMantenimientoSistema, 1)
      if mantenimiento and mantenimiento.activo and user.rol == 'admin_sistema':
        return redirect(url_for('soporte'))
      return redirect(url_for('index'))
    else:
      flash('❌ Usuario o contraseña incorrectos.', 'danger')
  mantenimiento = db.session.get(EstadoMantenimientoSistema, 1)
  if mantenimiento and mantenimiento.activo:
    return render_template(
        'mantenimiento_sistema.html',
        actualizado_en=mantenimiento.actualizado_en,
    ), 503
  return render_template('login.html')


@app.route('/logout')
def logout():
  session.clear()
  flash('🔒 Sesión cerrada correctamente.', 'info')
  return redirect(url_for('login'))


@app.route('/soporte/presencia', methods=['POST'])
def alternar_estado_soporte():
  if 'user_id' not in session:
    return redirect(url_for('login'))
  if session.get('rol') != 'admin_sistema':
    flash('⚠️ Solo el área de Soporte puede cambiar su estado en línea.', 'danger')
    return redirect(url_for('soporte'))

  estado = db.session.get(EstadoPresenciaSoporte, 1)
  if not estado:
    estado = EstadoPresenciaSoporte(id=1, en_linea=False)
    db.session.add(estado)
  estado.en_linea = not estado.en_linea
  if estado.en_linea:
    estado.ultima_vez_en_linea = obtener_ahora_py()
  db.session.commit()
  mensaje = 'Soporte está en línea.' if estado.en_linea else 'Soporte se marcó como desconectado.'
  flash(mensaje, 'success' if estado.en_linea else 'secondary')
  return redirect(url_for('soporte', _anchor='estado-presencia'))


@app.route('/soporte/alerta-emergencia', methods=['POST'])
def alternar_servicio_emergencia():
  if 'user_id' not in session:
    return redirect(url_for('login'))
  if session.get('rol') != 'admin_sistema':
    flash('⚠️ Solo el área de Soporte puede cambiar el servicio de emergencia.', 'danger')
    return redirect(url_for('soporte'))

  estado = db.session.get(EstadoServicioEmergencia, 1)
  if not estado:
    estado = EstadoServicioEmergencia(id=1, activo=True)
    db.session.add(estado)
  estado.activo = not estado.activo
  estado.actualizado_en = obtener_ahora_py()
  db.session.commit()
  mensaje = (
      'La alerta de emergencia está habilitada.'
      if estado.activo
      else 'La alerta de emergencia está fuera de servicio.'
  )
  flash(mensaje, 'success' if estado.activo else 'secondary')
  return redirect(url_for('soporte', _anchor='control-alerta-emergencia'))


@app.route('/soporte/mantenimiento', methods=['POST'])
def alternar_mantenimiento_sistema():
  if 'user_id' not in session:
    return redirect(url_for('login'))
  if session.get('rol') != 'admin_sistema':
    flash('Solo el área de Soporte puede activar o desactivar el mantenimiento.', 'danger')
    return redirect(url_for('soporte'))

  token_formulario = request.form.get('csrf_token', '')
  token_sesion = session.get('_emergency_csrf', '')
  if not token_sesion or not secrets.compare_digest(token_formulario, token_sesion):
    flash('Solicitud no valida. Recarga Soporte e intentalo nuevamente.', 'danger')
    return redirect(url_for('soporte', _anchor='mantenimiento-sistema'))

  estado = db.session.get(EstadoMantenimientoSistema, 1)
  if not estado:
    estado = EstadoMantenimientoSistema(id=1, activo=False)
    db.session.add(estado)
  estado.activo = not estado.activo
  estado.actualizado_en = obtener_ahora_py()
  estado.actualizado_por = session['username']
  db.session.commit()
  if estado.activo:
    flash('Modo mantenimiento activado. El sistema quedó suspendido para los demás usuarios.', 'warning')
  else:
    flash('Mantenimiento desactivado. El sistema vuelve a estar disponible.', 'success')
  return redirect(url_for('soporte', _anchor='mantenimiento-sistema'))


@app.route('/soporte', methods=['GET', 'POST'])
def soporte():
  if 'user_id' not in session:
    return redirect(url_for('login'))

  rol = session.get('rol')
  if rol not in {'admin_sistema', 'administrador', 'gerente_general', 'cajero'}:
    flash('⚠️ No tienes permiso para acceder a soporte.', 'danger')
    return redirect(url_for('index'))

  if request.method == 'POST':
    accion_permiso_comercial = request.form.get('accion_permiso_comercial')
    if accion_permiso_comercial == 'solicitar':
      if rol != 'administrador':
        flash('Solo un Administrador puede solicitar acceso al Panel Comercial.', 'danger')
        return redirect(url_for('soporte', _anchor='permisos-panel-comercial'))
      motivo = request.form.get('motivo_permiso_comercial', '').strip()
      if not motivo or len(motivo) > 1000:
        flash('Escribe el motivo de la solicitud (hasta 1000 caracteres).', 'danger')
        return redirect(url_for('soporte', _anchor='permisos-panel-comercial'))
      solicitud_pendiente = SolicitudPanelComercial.query.filter_by(
          username=session['username'], estado='pendiente'
      ).first()
      if solicitud_pendiente:
        flash('Ya tienes una solicitud de acceso pendiente.', 'warning')
      else:
        db.session.add(SolicitudPanelComercial(
            username=session['username'], motivo=motivo
        ))
        db.session.commit()
        flash('Solicitud enviada al Gerente General y a Soporte.', 'success')
      return redirect(url_for('soporte', _anchor='permisos-panel-comercial'))

    if accion_permiso_comercial == 'resolver':
      if rol not in {'gerente_general', 'admin_sistema'}:
        flash('No tienes permiso para resolver solicitudes de Panel Comercial.', 'danger')
        return redirect(url_for('soporte', _anchor='permisos-panel-comercial'))
      solicitud = SolicitudPanelComercial.query.filter_by(
          id=request.form.get('solicitud_id', type=int)
      ).with_for_update().first_or_404()
      if solicitud.estado != 'pendiente':
        flash('Esta solicitud ya fue resuelta.', 'warning')
        return redirect(url_for('soporte', _anchor='permisos-panel-comercial'))
      decision = request.form.get('decision', '')
      respuesta = request.form.get('respuesta_permiso_comercial', '').strip()
      if decision not in {'aprobar', 'rechazar'}:
        flash('Selecciona si deseas aprobar o rechazar la solicitud.', 'danger')
        return redirect(url_for('soporte', _anchor='permisos-panel-comercial'))
      if decision == 'rechazar' and not respuesta:
        flash('Indica el motivo del rechazo.', 'danger')
        return redirect(url_for('soporte', _anchor='permisos-panel-comercial'))
      usuario_solicitante = Usuario.query.filter_by(
          username=solicitud.username
      ).first()
      if decision == 'aprobar' and (not usuario_solicitante or usuario_solicitante.rol != 'administrador'):
        flash('El usuario ya no tiene el rol Administrador; no se puede conceder el acceso.', 'warning')
        return redirect(url_for('soporte', _anchor='permisos-panel-comercial'))
      solicitud.estado = 'aprobada' if decision == 'aprobar' else 'rechazada'
      solicitud.respuesta = respuesta or 'Acceso al Panel Comercial aprobado.'
      solicitud.resuelta_por = session['username']
      solicitud.resuelta_en = obtener_ahora_py()
      db.session.commit()
      flash(
          f"Acceso al Panel Comercial {'concedido' if decision == 'aprobar' else 'rechazado'} para {solicitud.username}.",
          'success' if decision == 'aprobar' else 'info',
      )
      return redirect(url_for('soporte', _anchor='permisos-panel-comercial'))

    if request.form.get('accion') == 'resolver_solicitud_anulacion':
      if rol != 'admin_sistema':
        flash('⚠️ Solo Soporte puede resolver solicitudes de anulación.', 'danger')
        return redirect(url_for('soporte', _anchor='solicitudes-anulacion'))
      solicitud = SolicitudAnulacion.query.filter_by(
          id=request.form.get('solicitud_id', type=int)
      ).with_for_update().first_or_404()
      if solicitud.estado != 'pendiente':
        flash('⚠️ Esta solicitud ya fue resuelta.', 'warning')
        return redirect(url_for('soporte', _anchor='solicitudes-anulacion'))

      decision = request.form.get('decision', '')
      respuesta = request.form.get('respuesta_soporte', '').strip()
      if decision not in {'aprobar', 'rechazar'}:
        flash('❌ Selecciona si deseas aprobar o rechazar la solicitud.', 'danger')
        return redirect(url_for('soporte', _anchor='solicitudes-anulacion'))
      if decision == 'rechazar' and not respuesta:
        flash('❌ Escribe el motivo del rechazo.', 'danger')
        return redirect(url_for('soporte', _anchor='solicitudes-anulacion'))
      if len(respuesta) > 2000:
        flash('❌ La respuesta no puede superar los 2000 caracteres.', 'danger')
        return redirect(url_for('soporte', _anchor='solicitudes-anulacion'))

      if decision == 'aprobar':
        if solicitud.tipo_objeto == 'venta':
          objeto = Venta.query.filter_by(
              id=solicitud.objeto_id
          ).with_for_update().first()
          if not objeto:
            flash('❌ No se encontró la venta solicitada.', 'danger')
            return redirect(url_for('soporte', _anchor='solicitudes-anulacion'))
          correcta, mensaje, categoria = preparar_anulacion_venta(
              objeto,
              f'{solicitud.motivo} (aprobada por Soporte)',
              session['username'],
              permitir_sin_detalle=True,
          )
          if not correcta:
            flash(mensaje, categoria)
            return redirect(url_for('soporte', _anchor='solicitudes-anulacion'))
        elif solicitud.tipo_objeto == 'producto':
          objeto = db.session.get(Producto, solicitud.objeto_id)
          if not objeto:
            flash('⚠️ El producto ya no existe.', 'warning')
            return redirect(url_for('soporte', _anchor='solicitudes-anulacion'))
          eliminar_producto_con_baja(
              objeto,
              session['username'],
              f'{solicitud.motivo} (aprobada por Soporte)',
          )
        else:
          objeto = MovimientoCaja.query.filter_by(
              id=solicitud.objeto_id
          ).with_for_update().first()
          if not objeto or objeto.estado != 'activo':
            flash('⚠️ El movimiento no existe o ya fue anulado.', 'warning')
            return redirect(url_for('soporte', _anchor='solicitudes-anulacion'))
          objeto.estado = 'anulado'
          objeto.motivo_anulacion = f'{solicitud.motivo} (aprobada por Soporte)'
          objeto.anulado_por = session['username']
          objeto.anulado_en = obtener_ahora_py()
        solicitud.estado = 'aprobada'
        solicitud.respuesta_soporte = respuesta or 'Solicitud aprobada y operación anulada.'
      else:
        solicitud.estado = 'rechazada'
        solicitud.respuesta_soporte = respuesta
      solicitud.resuelta_por = session['username']
      solicitud.resuelta_en = obtener_ahora_py()
      db.session.commit()
      resultado = 'aprobada' if decision == 'aprobar' else 'rechazada'
      flash(f'✅ Solicitud #{solicitud.id} {resultado}.', 'success')
      return redirect(url_for('soporte', _anchor='solicitudes-anulacion'))

    accion_noticia = request.form.get('accion_noticia')
    if accion_noticia:
      if rol != 'admin_sistema':
        flash('⚠️ Solo el administrador del sistema puede gestionar noticias.', 'danger')
        return redirect(url_for('soporte'))
      if accion_noticia == 'alternar':
        noticia = NoticiaSistema.query.get_or_404(
            request.form.get('noticia_id', type=int)
        )
        noticia.activo = not noticia.activo
        db.session.commit()
        estado_noticia = 'activada' if noticia.activo else 'desactivada'
        flash(f'✅ Noticia {estado_noticia}.', 'success')
        return redirect(url_for('soporte', _anchor='noticias'))
      if accion_noticia in {'crear', 'editar'}:
        titulo = request.form.get('titulo_noticia', '').strip()
        mensaje = request.form.get('mensaje_noticia', '').strip()
        if not titulo or not mensaje or len(titulo) > 120 or len(mensaje) > 2000:
          flash('❌ Completa título y mensaje (hasta 120 y 2000 caracteres).', 'danger')
          return redirect(url_for('soporte', _anchor='noticias'))
        if accion_noticia == 'crear':
          noticia = NoticiaSistema(titulo=titulo, mensaje=mensaje)
          db.session.add(noticia)
        else:
          noticia = NoticiaSistema.query.get_or_404(
              request.form.get('noticia_id', type=int)
          )
          noticia.titulo = titulo
          noticia.mensaje = mensaje
        noticia.activo = request.form.get('activo') == 'on'
        db.session.commit()
        flash('✅ Noticia guardada.', 'success')
        return redirect(url_for('soporte', _anchor='noticias'))
      flash('❌ Acción de noticias no reconocida.', 'danger')
      return redirect(url_for('soporte', _anchor='noticias'))

    if request.form.get('accion') == 'enviar_mensaje_directo':
      mensaje = request.form.get('mensaje_directo', '').strip()
      if not mensaje:
        flash('❌ Escribe un mensaje para el área de soporte.', 'danger')
        return redirect(url_for('soporte', _anchor='mensajeria'))
      if len(mensaje) > 2000:
        flash('❌ El mensaje no puede superar los 2000 caracteres.', 'danger')
        return redirect(url_for('soporte', _anchor='mensajeria'))

      if rol == 'admin_sistema':
        conversacion_id = request.form.get('conversacion_id', type=int)
        if not conversacion_id:
          flash('❌ Selecciona una conversación para responder.', 'danger')
          return redirect(url_for('soporte', _anchor='mensajeria'))
        conversacion = ConversacionSoporte.query.filter_by(
            id=conversacion_id
        ).first_or_404()
      else:
        conversacion = ConversacionSoporte.query.filter_by(
            usuario=session['username']
        ).first()
        if not conversacion:
          conversacion = ConversacionSoporte(
              usuario=session['username'],
              rol_usuario=rol,
          )
          db.session.add(conversacion)
          db.session.flush()

      ahora = obtener_ahora_py()
      conversacion.actualizado_en = ahora
      db.session.add(MensajeSoporte(
          conversacion_id=conversacion.id,
          usuario=session['username'],
          rol_usuario=rol,
          mensaje=mensaje,
          creado_en=ahora,
      ))
      db.session.commit()
      flash('✅ Mensaje enviado al área de soporte.', 'success')
      return redirect(url_for('soporte', _anchor='mensajeria'))

    if rol == 'admin_sistema':
      ticket_id = request.form.get('ticket_id', type=int)
      ticket = TicketSoporte.query.get_or_404(ticket_id)
      estado = request.form.get('estado', '')
      respuesta = request.form.get('respuesta', '').strip()
      if estado not in {
          'abierto', 'en_proceso', 'condicionado', 'rechazado', 'resuelto'
      }:
        flash('❌ Selecciona un estado válido para el ticket.', 'danger')
        return redirect(url_for('soporte'))
      if len(respuesta) > 2000:
        flash('❌ La respuesta no puede superar los 2000 caracteres.', 'danger')
        return redirect(url_for('soporte'))
      if estado in {'condicionado', 'rechazado'} and not respuesta:
        flash('❌ Escribe el detalle solicitado o el motivo del rechazo.', 'danger')
        return redirect(url_for('soporte'))
      if estado == 'resuelto' and not respuesta and not ticket.respuesta:
        flash('❌ Escribe una respuesta antes de resolver el ticket.', 'danger')
        return redirect(url_for('soporte'))
      estado_anterior = ticket.estado
      ticket.estado = estado
      if respuesta:
        ticket.respuesta = respuesta
        ticket.respondido_por = session['username']
        ticket.respondido_en = obtener_ahora_py()
        ticket.interacciones.append(InteraccionTicketSoporte(
            usuario=session['username'],
            rol_usuario=rol,
            mensaje=respuesta,
        ))
      elif estado != estado_anterior:
        db.session.add(InteraccionTicketSoporte(
            ticket_id=ticket.id,
            usuario=session['username'],
            rol_usuario=rol,
            mensaje=(
                'El estado del ticket cambió a '
                f'"{estado.replace("_", " ").capitalize()}".'
            ),
        ))
      db.session.commit()
      flash(f'✅ Ticket #{ticket.id} actualizado.', 'success')
      return redirect(url_for('soporte'))

    ticket_id = request.form.get('ticket_id', type=int)
    if ticket_id is not None:
      ticket = TicketSoporte.query.filter_by(
          id=ticket_id,
          usuario=session['username'],
      ).first_or_404()
      if ticket.estado != 'condicionado':
        flash('⚠️ Solo puedes ampliar tickets que estén condicionados.', 'warning')
        return redirect(url_for('soporte'))

      mensaje = request.form.get('mensaje', '').strip()
      captura = request.files.get('captura')
      contenido_captura = None
      extension = None
      if captura and captura.filename:
        extension = os.path.splitext(secure_filename(captura.filename))[1].lower()
        if extension not in {'.png', '.jpg', '.jpeg', '.webp'}:
          flash('❌ La captura debe ser PNG, JPG o WEBP.', 'danger')
          return redirect(url_for('soporte'))
        contenido_captura = captura.stream.read(5 * 1024 * 1024 + 1)
        if len(contenido_captura) > 5 * 1024 * 1024:
          flash('❌ La captura no puede superar los 5 MB.', 'danger')
          return redirect(url_for('soporte'))
      if len(mensaje) > 2000:
        flash('❌ El detalle no puede superar los 2000 caracteres.', 'danger')
        return redirect(url_for('soporte'))
      if not mensaje and not contenido_captura:
        flash('❌ Escribe más detalles o adjunta una captura de pantalla.', 'danger')
        return redirect(url_for('soporte'))

      tipo_captura = None
      if contenido_captura:
        firma_valida = (
            extension == '.png' and contenido_captura.startswith(b'\x89PNG\r\n\x1a\n')
            or extension in {'.jpg', '.jpeg'} and contenido_captura.startswith(b'\xff\xd8\xff')
            or extension == '.webp'
            and contenido_captura.startswith(b'RIFF')
            and contenido_captura[8:12] == b'WEBP'
        )
        if not firma_valida:
          flash('❌ El archivo no parece ser una imagen PNG, JPG o WEBP válida.', 'danger')
          return redirect(url_for('soporte'))
        tipo_captura = {
            '.png': 'image/png',
            '.jpg': 'image/jpeg',
            '.jpeg': 'image/jpeg',
            '.webp': 'image/webp',
        }[extension]

      ticket.interacciones.append(InteraccionTicketSoporte(
          usuario=session['username'],
          rol_usuario=rol,
          mensaje=mensaje or 'Se adjuntó una captura de pantalla.',
          captura=contenido_captura,
          captura_tipo=tipo_captura,
          tiene_captura=bool(contenido_captura),
      ))
      ticket.estado = 'abierto'
      ticket.respuesta = None
      ticket.respondido_por = None
      ticket.respondido_en = None
      db.session.commit()
      flash(f'✅ Se agregó información al ticket #{ticket.id}; volvió a la bandeja del administrador.', 'success')
      return redirect(url_for('soporte'))

    asunto = request.form.get('asunto', '').strip()
    descripcion = request.form.get('descripcion', '').strip()
    if not asunto or not descripcion:
      flash('❌ Completa el asunto y la descripción del problema.', 'danger')
      return redirect(url_for('soporte'))
    if len(asunto) > 120 or len(descripcion) > 2000:
      flash('❌ El asunto admite hasta 120 caracteres y la descripción hasta 2000.', 'danger')
      return redirect(url_for('soporte'))

    ticket = TicketSoporte(
        usuario=session['username'],
        rol_usuario=rol,
        asunto=asunto,
        descripcion=descripcion,
    )
    db.session.add(ticket)
    db.session.commit()
    flash('✅ Ticket enviado al administrador del sistema.', 'success')
    return redirect(url_for('soporte'))

  ticket_busqueda = request.args.get('ticket', '').strip()
  ticket_id_busqueda = None
  if ticket_busqueda:
    if (
        not ticket_busqueda.isascii()
        or not ticket_busqueda.isdecimal()
        or not 1 <= int(ticket_busqueda) <= 2147483647
    ):
      flash('❌ El número de ticket debe ser un entero positivo válido.', 'warning')
      ticket_busqueda = ''
    else:
      ticket_id_busqueda = int(ticket_busqueda)

  consulta_tickets_soporte = TicketSoporte.query.options(
      db.selectinload(TicketSoporte.interacciones).defer(
          InteraccionTicketSoporte.captura
      )
  )
  if rol == 'admin_sistema':
    estado_lectura = EstadoLecturaSoporte.query.filter_by(
        rol='admin_sistema'
    ).first()
    if estado_lectura:
      for nombre, valor in obtener_ultimos_ids_soporte().items():
        setattr(estado_lectura, nombre, valor)
      db.session.commit()
  else:
    estado_notificacion = EstadoNotificacionSoporte.query.filter_by(
        username=session['username']
    ).first()
    if not estado_notificacion:
      estado_notificacion = EstadoNotificacionSoporte(
          username=session['username'],
          **obtener_ultimos_ids_respuesta_soporte(session['username']),
      )
      db.session.add(estado_notificacion)
    else:
      for nombre, valor in obtener_ultimos_ids_respuesta_soporte(
          session['username']
      ).items():
        setattr(estado_notificacion, nombre, valor)
    db.session.commit()
    consulta_tickets_soporte = consulta_tickets_soporte.filter_by(
        usuario=session['username']
    )
  if ticket_id_busqueda is not None:
    consulta_tickets_soporte = consulta_tickets_soporte.filter_by(
        id=ticket_id_busqueda
    )
  tickets = consulta_tickets_soporte.order_by(
      TicketSoporte.creado_en.desc()
  ).all()
  if rol == 'admin_sistema':
    conversaciones = ConversacionSoporte.query.options(
        db.selectinload(ConversacionSoporte.mensajes)
    ).order_by(ConversacionSoporte.actualizado_en.desc()).all()
  else:
    conversacion_usuario = ConversacionSoporte.query.filter_by(
        usuario=session['username']
    ).options(
        db.selectinload(ConversacionSoporte.mensajes)
    ).first()
    conversaciones = [conversacion_usuario] if conversacion_usuario else []
  consulta_solicitudes = SolicitudAnulacion.query
  if rol != 'admin_sistema':
    consulta_solicitudes = consulta_solicitudes.filter_by(
        solicitante=session['username']
    )
  solicitudes_anulacion = consulta_solicitudes.order_by(
      SolicitudAnulacion.fecha_solicitud.desc()
  ).all()
  consulta_permisos_comerciales = SolicitudPanelComercial.query
  if rol not in {'admin_sistema', 'gerente_general'}:
    consulta_permisos_comerciales = consulta_permisos_comerciales.filter_by(
        username=session['username']
    )
  solicitudes_permiso_comercial = consulta_permisos_comerciales.order_by(
      SolicitudPanelComercial.solicitada_en.desc()
  ).all()
  acceso_panel_comercial = bool(
      rol == 'administrador'
      and SolicitudPanelComercial.query.filter_by(
          username=session['username'], estado='aprobada'
      ).first()
  )
  return render_template(
      'soporte.html',
      tickets=tickets,
      solicitudes_anulacion=solicitudes_anulacion,
      ticket_busqueda=ticket_busqueda,
      es_admin_sistema=rol == 'admin_sistema',
      puede_resolver_permiso_comercial=rol in {'admin_sistema', 'gerente_general'},
      solicitudes_permiso_comercial=solicitudes_permiso_comercial,
      acceso_panel_comercial=acceso_panel_comercial,
      estado_mantenimiento=db.session.get(EstadoMantenimientoSistema, 1),
      conversaciones=conversaciones,
      noticias=(
          NoticiaSistema.query.order_by(
              NoticiaSistema.creado_en.desc(), NoticiaSistema.id.desc()
          ).all()
          if rol == 'admin_sistema'
          else NoticiaSistema.query.filter_by(activo=True).order_by(
              NoticiaSistema.creado_en.desc(), NoticiaSistema.id.desc()
          ).all()
      ),
  )


@app.route('/soporte/actividad')
def soporte_actividad():
  rol = session.get('rol')
  if 'user_id' not in session or rol not in {'admin_sistema', 'administrador', 'gerente_general', 'cajero'}:
    return jsonify({'error': 'no autorizado'}), 401
  usuario = session['username']
  es_admin = rol == 'admin_sistema'

  consulta_mensajes = db.session.query(MensajeSoporte.id).join(
      ConversacionSoporte, MensajeSoporte.conversacion_id == ConversacionSoporte.id
  )
  consulta_interacciones = db.session.query(InteraccionTicketSoporte.id).join(
      TicketSoporte, InteraccionTicketSoporte.ticket_id == TicketSoporte.id
  )
  consulta_tickets = db.session.query(
      TicketSoporte.id, TicketSoporte.estado, TicketSoporte.respondido_en
  )
  if not es_admin:
    consulta_mensajes = consulta_mensajes.filter(ConversacionSoporte.usuario == usuario)
    consulta_interacciones = consulta_interacciones.filter(TicketSoporte.usuario == usuario)
    consulta_tickets = consulta_tickets.filter(TicketSoporte.usuario == usuario)

  partes = [
      str(max((fila[0] for fila in consulta_mensajes), default=0)),
      str(max((fila[0] for fila in consulta_interacciones), default=0)),
  ]
  for ticket_id, estado, respondido_en in consulta_tickets.all():
    partes.append(f"{ticket_id}:{estado}:{respondido_en.isoformat() if respondido_en else ''}")
  firma = hashlib.md5('|'.join(partes).encode('utf-8')).hexdigest()
  no_leidos = 0
  if es_admin:
    estado_lectura = EstadoLecturaSoporte.query.filter_by(
        rol='admin_sistema'
    ).first()
    if estado_lectura:
      no_leidos = (
          MensajeSoporte.query.filter(
              MensajeSoporte.rol_usuario != 'admin_sistema',
              MensajeSoporte.id > estado_lectura.ultimo_mensaje_id,
          ).count()
          + InteraccionTicketSoporte.query.filter(
              InteraccionTicketSoporte.rol_usuario != 'admin_sistema',
              InteraccionTicketSoporte.id > estado_lectura.ultima_interaccion_id,
          ).count()
          + TicketSoporte.query.filter(
              TicketSoporte.rol_usuario != 'admin_sistema',
              TicketSoporte.id > estado_lectura.ultimo_ticket_id,
          ).count()
      )
  else:
    estado_notificacion = EstadoNotificacionSoporte.query.filter_by(
        username=usuario
    ).first()
    if not estado_notificacion:
      estado_notificacion = EstadoNotificacionSoporte(
          username=usuario,
          **obtener_ultimos_ids_respuesta_soporte(usuario),
      )
      db.session.add(estado_notificacion)
      db.session.commit()
    else:
      no_leidos = (
          db.session.query(MensajeSoporte.id).join(
              ConversacionSoporte,
              MensajeSoporte.conversacion_id == ConversacionSoporte.id,
          ).filter(
              ConversacionSoporte.usuario == usuario,
              MensajeSoporte.rol_usuario == 'admin_sistema',
              MensajeSoporte.id > estado_notificacion.ultimo_mensaje_id,
          ).count()
          + db.session.query(InteraccionTicketSoporte.id).join(
              TicketSoporte,
              InteraccionTicketSoporte.ticket_id == TicketSoporte.id,
          ).filter(
              TicketSoporte.usuario == usuario,
              InteraccionTicketSoporte.rol_usuario == 'admin_sistema',
              InteraccionTicketSoporte.id > estado_notificacion.ultima_interaccion_id,
          ).count()
      )
  return jsonify({'firma': firma, 'no_leidos': no_leidos})


@app.route('/soporte/capturas/<int:interaccion_id>')
def ver_captura_soporte(interaccion_id):
  if 'user_id' not in session:
    return redirect(url_for('login'))

  interaccion = InteraccionTicketSoporte.query.options(
      db.undefer(InteraccionTicketSoporte.captura)
  ).get_or_404(interaccion_id)
  if (
      session.get('rol') != 'admin_sistema'
      and interaccion.ticket.usuario != session.get('username')
  ):
    flash('⚠️ No tienes permiso para ver esta captura.', 'danger')
    return redirect(url_for('soporte'))
  if not interaccion.tiene_captura or not interaccion.captura:
    flash('⚠️ Este mensaje no tiene una captura adjunta.', 'warning')
    return redirect(url_for('soporte'))
  return Response(
      interaccion.captura,
      mimetype=interaccion.captura_tipo,
      headers={
          'Content-Disposition': 'inline',
          'X-Content-Type-Options': 'nosniff',
      },
  )


@app.before_request
def limitar_acceso_contador():
  if session.get('rol') != 'gerente_general':
    return None
  endpoints_permitidos = {
      'panel_gerencial', 'panel_comercial', 'panel_inversiones',
      'editar_movimiento_panel_contable',
      'actualizar_rubro_egreso_contable', 'logout', 'static',
      'enviar_alerta_emergencia', 'soporte',
      'prestamos', 'cambiar_estado_prestamo', 'editar_prestamo', 'borrar_prestamo', 'subir_documento_prestamo', 'ver_documento_prestamo', 'borrar_documento_prestamo',
  }
  if request.endpoint not in endpoints_permitidos:
    flash('Tu acceso está limitado a los paneles de Contabilidad, Comercial e Inversiones.', 'warning')
    return redirect(url_for('panel_gerencial'))


@app.route('/')
def index():
  if 'user_id' not in session:
    return redirect(url_for('login'))
  if session.get('rol') == 'gerente_general':
    return redirect(url_for('panel_gerencial'))

  total_productos = Producto.query.count()
  hoy_py = obtener_ahora_py().date()
  
  inicio_hoy = datetime.combine(hoy_py, datetime.min.time())
  inicio_manana = inicio_hoy + timedelta(days=1)
  ultimo_cierre_hoy = CierreCaja.query.filter(
      CierreCaja.fecha >= inicio_hoy,
      CierreCaja.fecha < inicio_manana,
  ).order_by(CierreCaja.fecha.desc()).first()
  if ultimo_cierre_hoy:
    total_ventas_hoy, ingresos_hoy = db.session.query(
        db.func.count(Venta.id),
        db.func.coalesce(db.func.sum(Venta.total), 0),
    ).filter(
        Venta.fecha > ultimo_cierre_hoy.fecha,
        Venta.estado == 'activa',
    ).one()
  else:
    total_ventas_hoy, ingresos_hoy = db.session.query(
        db.func.count(Venta.id),
        db.func.coalesce(db.func.sum(Venta.total), 0),
    ).filter(
        Venta.fecha >= inicio_hoy,
        Venta.fecha < inicio_manana,
        Venta.estado == 'activa',
    ).one()

  logs_logins = LogLogin.query.order_by(LogLogin.fecha_hora.desc()).limit(10).all()

  return render_template(
      'index.html',
      total_productos=total_productos,
      ingresos_hoy=ingresos_hoy,
      ventas_hoy=total_ventas_hoy,
      logs_logins=logs_logins,
      noticias=NoticiaSistema.query.filter_by(activo=True).order_by(
          NoticiaSistema.creado_en.desc(), NoticiaSistema.id.desc()
      ).all(),
  )


@app.route('/gerencia')
def panel_gerencial():
  if 'user_id' not in session:
    return redirect(url_for('login'))
  if session.get('rol') not in {'gerente_general', 'admin_sistema'}:
    flash('No tienes permiso para acceder al panel gerencial.', 'danger')
    return redirect(url_for('index'))

  ahora = obtener_ahora_py()
  hoy = ahora.date()
  inicio_hoy = datetime.combine(hoy, datetime.min.time())
  fin_hoy = inicio_hoy + timedelta(days=1)
  inicio_mes = datetime(hoy.year, hoy.month, 1)
  fin_mes = (
      datetime(hoy.year + 1, 1, 1)
      if hoy.month == 12 else datetime(hoy.year, hoy.month + 1, 1)
  )
  ventas_hoy = Venta.query.filter(
      Venta.fecha >= inicio_hoy,
      Venta.fecha < fin_hoy,
      Venta.estado == 'activa',
  ).order_by(Venta.fecha.desc()).all()
  ventas_mes = Venta.query.filter(
      Venta.fecha >= inicio_mes,
      Venta.fecha < fin_mes,
      Venta.estado == 'activa',
  ).order_by(Venta.fecha.desc()).all()

  def resumir_ventas(ventas):
    resumen = {
        'tickets': len(ventas),
        'ventas': Decimal('0'),
        'efectivo': Decimal('0'),
        'digital': Decimal('0'),
        'fiado': Decimal('0'),
        'consumo': Decimal('0'),
        'costo': Decimal('0'),
        'margen_bruto': Decimal('0'),
    }
    for venta in ventas:
      total = Decimal(str(venta.total or 0))
      costo = Decimal(str(venta.costo_total or 0))
      metodo = venta.metodo_pago or ''
      resumen['ventas'] += total
      resumen['costo'] += costo
      resumen['margen_bruto'] += total - costo
      if metodo == 'Efectivo':
        resumen['efectivo'] += total
      elif metodo == 'Tarjeta / QR':
        resumen['digital'] += total
      elif metodo == 'Efectivo + Tarjeta / QR':
        resumen['efectivo'] += Decimal(str(venta.monto_efectivo or 0))
        resumen['digital'] += Decimal(str(venta.monto_tarjeta or 0))
      elif 'fiado' in metodo.lower():
        resumen['fiado'] += total
      elif metodo == 'P/CONSUMO':
        resumen['consumo'] += total
    return resumen

  resumen_hoy = resumir_ventas(ventas_hoy)
  resumen_mes = resumir_ventas(ventas_mes)
  consumos_hoy = [
      venta for venta in ventas_hoy if venta.metodo_pago == 'P/CONSUMO'
  ]
  consumos_mes = [
      venta for venta in ventas_mes if venta.metodo_pago == 'P/CONSUMO'
  ]
  movimientos_hoy = MovimientoCaja.query.filter(
      MovimientoCaja.fecha >= inicio_hoy,
      MovimientoCaja.fecha < fin_hoy,
      MovimientoCaja.estado == 'activo',
  ).order_by(MovimientoCaja.fecha.desc()).all()
  movimientos_mes = MovimientoCaja.query.filter(
      MovimientoCaja.fecha >= inicio_mes,
      MovimientoCaja.fecha < fin_mes,
      MovimientoCaja.estado == 'activo',
  ).order_by(MovimientoCaja.fecha.desc()).all()

  def resumir_movimientos(movimientos):
    resumen = {
        'ingreso': Decimal('0'), 'egreso': Decimal('0'),
        'efectivo_ingreso': Decimal('0'), 'digital_ingreso': Decimal('0'),
        'efectivo_egreso': Decimal('0'), 'digital_egreso': Decimal('0'),
    }
    for movimiento in movimientos:
      tipo = movimiento.tipo
      monto = Decimal(str(movimiento.monto or 0))
      if tipo not in {'ingreso', 'egreso'}:
        continue
      resumen[tipo] += monto
      canal = 'digital' if movimiento.medio_pago in {'tarjeta', 'transferencia'} else 'efectivo'
      resumen[f'{canal}_{tipo}'] += monto
    return resumen

  movimientos_resumen_hoy = resumir_movimientos(movimientos_hoy)
  movimientos_resumen_mes = resumir_movimientos(movimientos_mes)
  egresos_pendientes = MovimientoCaja.query.filter_by(
      tipo='egreso', estado='activo', pendiente_contable=True
  ).order_by(MovimientoCaja.fecha.asc(), MovimientoCaja.id.asc()).all()

  def clasificar_gasto(movimiento):
    concepto = (movimiento.concepto or '').strip()
    if movimiento.pendiente_contable:
      return 'Pendiente de clasificar'
    if movimiento.rubro_contable == 'otros':
      return 'Otros egresos'
    if movimiento.rubro_contable in CATEGORIAS_GASTO_ADMIN:
      return CATEGORIAS_GASTO_ADMIN[movimiento.rubro_contable]
    if concepto.startswith(PREFIJO_GASTO_ADMIN):
      detalle_categoria = concepto[len(PREFIJO_GASTO_ADMIN):]
      return detalle_categoria.split(':', 1)[0].strip() or 'Gasto operativo'
    if movimiento.proveedor_id or concepto.lower().startswith('pago a proveedor:'):
      return 'Pagos a proveedores'
    if 'efectivizaci' in concepto.lower() or 'cambio de medio' in concepto.lower():
      return 'Efectivizaciones y cambios de medio'
    return 'Otros egresos'

  totales_gasto = {}
  for movimiento in movimientos_mes:
    if movimiento.tipo != 'egreso' or movimiento.pendiente_contable:
      continue
    categoria = clasificar_gasto(movimiento)
    totales_gasto[categoria] = (
        totales_gasto.get(categoria, Decimal('0'))
        + Decimal(str(movimiento.monto or 0))
    )
  egresos_clasificados_mes = [
      movimiento for movimiento in movimientos_mes
      if movimiento.tipo == 'egreso' and not movimiento.pendiente_contable
  ]
  total_egresos_clasificados = sum(
      (Decimal(str(m.monto or 0)) for m in egresos_clasificados_mes),
      Decimal('0'),
  )
  gastos_por_categoria = [
      {
          'categoria': categoria,
          'monto': monto,
          'porcentaje': (monto * Decimal('100') / total_egresos_clasificados)
          if total_egresos_clasificados else Decimal('0'),
      }
      for categoria, monto in sorted(
          totales_gasto.items(), key=lambda elemento: elemento[1], reverse=True
      )
  ]
  egresos_mes = [m for m in movimientos_mes if m.tipo == 'egreso']
  egresos_clasificados_mes = [m for m in egresos_mes if not m.pendiente_contable]
  ingresos_mes = [m for m in movimientos_mes if m.tipo == 'ingreso']
  gastos_operativos_mes = sum(
      (Decimal(str(m.monto or 0)) for m in egresos_mes
       if (m.concepto or '').startswith(PREFIJO_GASTO_ADMIN)
       and m.rubro_contable != 'inversion_mercaderia'
       and clasificar_gasto(m) != CATEGORIAS_GASTO_ADMIN.get('inversion_mercaderia')),
      Decimal('0'),
  )

  dias_mes = {}
  for venta in ventas_mes:
    clave = venta.fecha.date()
    dias_mes.setdefault(clave, []).append(venta)
  ingresos_diarios_mes = [
      {
          'fecha': fecha,
          'resumen': resumir_ventas(ventas_del_dia),
      }
      for fecha, ventas_del_dia in sorted(dias_mes.items(), reverse=True)
  ]

  libro_contable = []
  for venta in ventas_mes:
    if venta.metodo_pago == 'P/CONSUMO':
      tipo_libro = 'P/CONSUMO'
      medio_libro = 'Consumo interno'
    elif 'fiado' in (venta.metodo_pago or '').lower():
      tipo_libro = 'Venta fiada'
      medio_libro = 'Fiado'
    else:
      tipo_libro = 'Venta de mercadería'
      medio_libro = venta.metodo_pago or 'Efectivo'
    libro_contable.append({
        'fecha': venta.fecha, 'tipo': tipo_libro,
        'concepto': venta.detalle or f'Venta #{venta.id}',
        'medio': medio_libro, 'usuario': venta.cajero or 'Sistema',
        'monto': Decimal(str(venta.total or 0)), 'origen': 'venta',
        'editable': False,
    })

  categorias_ingreso = {
      'capital': 'Capital', 'inversion': 'Inversión',
      'prestamo': 'Préstamo', 'otro': 'Otro ingreso',
  }
  pagos_fiado_ids = {
      fila[0] for fila in db.session.query(PagoFiado.movimiento_caja_id).filter(
          PagoFiado.movimiento_caja_id.isnot(None)
      ).all()
  }
  egresos_contables = []
  for movimiento in movimientos_mes:
    concepto = (movimiento.concepto or '').strip()
    lower_concepto = concepto.lower()
    linked_or_paired = (
        movimiento.id in pagos_fiado_ids or movimiento.proveedor_id is not None
        or 'cambio entre medios' in lower_concepto
        or 'efectivizaci' in lower_concepto
    )
    editable = movimiento.estado == 'activo' and not linked_or_paired
    categoria = 'otro'
    detalle = concepto
    if movimiento.tipo == 'egreso':
      if concepto.startswith(PREFIJO_GASTO_ADMIN):
        resto = concepto[len(PREFIJO_GASTO_ADMIN):]
        nombre_categoria, separador, detalle_categoria = resto.partition(':')
        categoria = next((key for key, value in CATEGORIAS_GASTO_ADMIN.items()
                          if value == nombre_categoria.strip()), 'otros')
        detalle = detalle_categoria.strip() if separador else resto.strip()
      elif concepto.lower().startswith('pago a proveedor:'):
        categoria, detalle = 'proveedores', concepto.split(':', 1)[-1].strip()
      else:
        categoria = 'otros'
    elif movimiento.tipo == 'ingreso':
      for clave, etiqueta in categorias_ingreso.items():
        prefijo = f'Ingreso administrativo - {etiqueta}:'
        if concepto.startswith(prefijo):
          categoria, detalle = clave, concepto[len(prefijo):].strip()
          break

    if movimiento.tipo == 'egreso':
      egresos_contables.append({
          'movimiento': movimiento,
          'categoria': categoria,
          'editable': editable,
      })

    medio = movimiento.medio_pago or 'efectivo'
    medio = 'Tarjeta / QR' if medio == 'tarjeta' else 'Transferencia' if medio == 'transferencia' else 'Efectivo'
    libro_contable.append({
        'fecha': movimiento.fecha,
        'tipo': 'Ingreso de caja' if movimiento.tipo == 'ingreso' else 'Egreso de caja',
        'concepto': concepto, 'medio': medio, 'usuario': movimiento.usuario,
        'monto': Decimal(str(movimiento.monto or 0)), 'origen': 'caja',
        'id': movimiento.id, 'editable': editable,
        'categoria': categoria, 'detalle': detalle,
        'pendiente': bool(movimiento.tipo == 'egreso' and movimiento.pendiente_contable),
    })
  egresos_clasificados_vista = [
      {
          'movimiento': fila['movimiento'],
          'categoria': clasificar_gasto(fila['movimiento']),
          'editable': fila['editable'],
      }
      for fila in egresos_contables
      if not fila['movimiento'].pendiente_contable
  ]
  rubro_filtro_egresos = request.args.get('rubro', '').strip()
  egresos_edicion_vista = (
      [
        fila for fila in egresos_clasificados_vista
        if fila['categoria'] == rubro_filtro_egresos
      ]
      if rubro_filtro_egresos else egresos_clasificados_vista
  )
  editar_egresos_abierto = bool(rubro_filtro_egresos) or request.args.get('editar_egresos') == '1'
  libro_contable.sort(key=lambda fila: fila['fecha'], reverse=True)

  filas_productos = db.session.query(
      Producto.nombre.label('nombre'),
      Producto.codigo_barras.label('codigo_barras'),
      db.func.sum(DetalleVenta.cantidad).label('cantidad'),
  ).join(
      DetalleVenta, DetalleVenta.producto_id == Producto.id
  ).join(
      Venta, Venta.id == DetalleVenta.venta_id
  ).filter(
      Venta.fecha >= inicio_mes,
      Venta.fecha < fin_mes,
      Venta.estado == 'activa',
  ).group_by(
      Producto.id, Producto.nombre, Producto.codigo_barras
  ).order_by(
      db.func.sum(DetalleVenta.cantidad).desc(), Producto.nombre.asc()
  ).limit(10).all()
  productos_mas_vendidos = [{
      'nombre': fila.nombre,
      'codigo_barras': fila.codigo_barras,
      'cantidad': fila.cantidad,
  } for fila in filas_productos]

  return render_template(
      'panel_gerencial.html',
      hoy=hoy,
      nombre_mes=inicio_mes.strftime('%m/%Y'),
      resumen_hoy=resumen_hoy,
      resumen_mes=resumen_mes,
      movimientos_resumen_hoy=movimientos_resumen_hoy,
      movimientos_resumen_mes=movimientos_resumen_mes,
      gastos_por_categoria=gastos_por_categoria,
      egresos_pendientes=egresos_pendientes,
      egresos_pendientes_total=sum(
          (Decimal(str(m.monto or 0)) for m in egresos_pendientes), Decimal('0')
      ),
      egresos_clasificados_mes=egresos_clasificados_mes,
      egresos_clasificados_vista=egresos_clasificados_vista,
      egresos_edicion_vista=egresos_edicion_vista,
      rubro_filtro_egresos=rubro_filtro_egresos,
      editar_egresos_abierto=editar_egresos_abierto,
      total_egresos_clasificados=total_egresos_clasificados,
      gastos_mayores=sorted(egresos_mes, key=lambda m: Decimal(str(m.monto or 0)), reverse=True)[:10],
      egresos_detallados=egresos_mes,
      egresos_contables=egresos_contables,
      ingresos_recientes=ingresos_mes[:10],
      movimientos_mes=movimientos_mes[:50],
      ingresos_diarios_mes=ingresos_diarios_mes,
      libro_contable=libro_contable,
      categorias_gasto=CATEGORIAS_GASTO_ADMIN,
      categorias_ingreso=categorias_ingreso,
      productos_mas_vendidos=productos_mas_vendidos,
      consumos_mes=consumos_mes[:50],
      gastos_operativos_mes=gastos_operativos_mes,
      resultado_despues_egresos_hoy=(
          resumen_hoy['ventas'] - movimientos_resumen_hoy['egreso']
          - resumen_hoy['consumo']
      ),
      resultado_despues_egresos_mes=(
          resumen_mes['ventas'] - movimientos_resumen_mes['egreso']
          - resumen_mes['consumo']
      ),
  )


@app.route('/inversiones')
def panel_inversiones():
  if 'user_id' not in session:
    return redirect(url_for('login'))
  if session.get('rol') not in {'gerente_general', 'admin_sistema'}:
    flash('No tienes permiso para acceder al panel de inversiones.', 'danger')
    return redirect(url_for('index'))

  hoy = obtener_ahora_py().date()
  inicio_mes = datetime(hoy.year, hoy.month, 1)
  fin_mes = (
      datetime(hoy.year + 1, 1, 1)
      if hoy.month == 12 else datetime(hoy.year, hoy.month + 1, 1)
  )
  inversiones_mes = MovimientoCaja.query.filter(
      MovimientoCaja.fecha >= inicio_mes,
      MovimientoCaja.fecha < fin_mes,
      MovimientoCaja.tipo == 'egreso',
      MovimientoCaja.estado == 'activo',
      db.or_(
          MovimientoCaja.rubro_contable == 'inversion_mercaderia',
          MovimientoCaja.concepto.startswith(
              f"{PREFIJO_GASTO_ADMIN}{CATEGORIAS_GASTO_ADMIN['inversion_mercaderia']}:"
          ),
      ),
      MovimientoCaja.pendiente_contable.is_(False),
  ).order_by(MovimientoCaja.fecha.desc(), MovimientoCaja.id.desc()).all()
  egresos_conciliados_mes = MovimientoCaja.query.filter(
      MovimientoCaja.fecha >= inicio_mes,
      MovimientoCaja.fecha < fin_mes,
      MovimientoCaja.tipo == 'egreso',
      MovimientoCaja.estado == 'activo',
      MovimientoCaja.pendiente_contable.is_(False),
  ).all()
  colores_rubros = {
      'Servicios personales': '#7c3aed',
      'Servicios básicos': '#0d6efd',
      'Mantenimiento de sistema': '#fd7e14',
      'Gastos operativos': '#ffc107',
      'Pagos a proveedores': '#0dcaf0',
      'Otros egresos': '#6c757d',
  }
  totales_otros_egresos = {}
  prefijo_inversion = (
      f"{PREFIJO_GASTO_ADMIN}"
      f"{CATEGORIAS_GASTO_ADMIN['inversion_mercaderia']}:"
  )
  for movimiento in egresos_conciliados_mes:
    concepto = (movimiento.concepto or '').strip()
    rubro = movimiento.rubro_contable
    if rubro == 'inversion_mercaderia' or concepto.startswith(prefijo_inversion):
      continue
    if rubro in CATEGORIAS_GASTO_ADMIN:
      nombre_rubro = CATEGORIAS_GASTO_ADMIN[rubro]
    elif rubro in {'proveedores', 'pagos_proveedores'} or movimiento.proveedor_id or concepto.lower().startswith('pago a proveedor:'):
      nombre_rubro = 'Pagos a proveedores'
    elif concepto.startswith(PREFIJO_GASTO_ADMIN):
      nombre_rubro = concepto[len(PREFIJO_GASTO_ADMIN):].partition(':')[0].strip() or 'Otros egresos'
    elif rubro and rubro != 'otros':
      nombre_rubro = rubro.replace('_', ' ').capitalize()
    else:
      nombre_rubro = 'Otros egresos'
    if nombre_rubro == CATEGORIAS_GASTO_ADMIN['inversion_mercaderia']:
      continue
    totales_otros_egresos[nombre_rubro] = (
        totales_otros_egresos.get(nombre_rubro, Decimal('0'))
        + Decimal(str(movimiento.monto or 0))
    )
  total_otros_egresos = sum(totales_otros_egresos.values(), Decimal('0'))
  rubros_otros_egresos = [
      {
          'nombre': nombre,
          'total': total,
          'porcentaje': total * Decimal('100') / total_otros_egresos,
          'color': colores_rubros.get(nombre, '#6c757d'),
      }
      for nombre, total in sorted(
          totales_otros_egresos.items(), key=lambda item: item[1], reverse=True
      )
      if total > 0 and total_otros_egresos > 0
  ]
  total_inversion = sum(
      (Decimal(str(movimiento.monto or 0)) for movimiento in inversiones_mes),
      Decimal('0'),
  )
  ventas_total = Decimal(str(db.session.query(
      db.func.coalesce(db.func.sum(Venta.total), 0)
  ).filter(
      Venta.fecha >= inicio_mes,
      Venta.fecha < fin_mes,
      Venta.estado == 'activa',
      db.func.coalesce(Venta.metodo_pago, '') != 'P/CONSUMO',
  ).scalar() or 0))
  saldo_tras_inversion = ventas_total - total_inversion
  porcentaje_inversion = (
      total_inversion * Decimal('100') / ventas_total
      if ventas_total else Decimal('0')
  )
  porcentaje_saldo = Decimal('100') - porcentaje_inversion if ventas_total else Decimal('0')
  progreso_inversion = min(max(porcentaje_inversion, Decimal('0')), Decimal('100'))

  return render_template(
      'panel_inversion.html',
      hoy=hoy,
      nombre_mes=inicio_mes.strftime('%m/%Y'),
      inversiones_mes=inversiones_mes,
      rubros_otros_egresos=rubros_otros_egresos,
      total_otros_egresos=total_otros_egresos,
      total_inversion=total_inversion,
      ventas_total=ventas_total,
      saldo_tras_inversion=saldo_tras_inversion,
      porcentaje_inversion=porcentaje_inversion,
      porcentaje_saldo=porcentaje_saldo,
      progreso_inversion=progreso_inversion,
  )


@app.route('/comercial')
def panel_comercial():
  if 'user_id' not in session:
    return redirect(url_for('login'))
  rol = session.get('rol')
  permiso_aprobado = bool(
      rol == 'administrador'
      and SolicitudPanelComercial.query.filter_by(
          username=session.get('username'), estado='aprobada'
      ).first()
  )
  if rol not in {'gerente_general', 'admin_sistema'} and not permiso_aprobado:
    flash('No tienes permiso para acceder al panel comercial.', 'danger')
    return redirect(url_for('index'))

  ahora = obtener_ahora_py()
  hoy = ahora.date()
  inicio_hoy = datetime.combine(hoy, datetime.min.time())
  fin_hoy = inicio_hoy + timedelta(days=1)
  inicio_mes = datetime(hoy.year, hoy.month, 1)
  fin_mes = (
      datetime(hoy.year + 1, 1, 1)
      if hoy.month == 12 else datetime(hoy.year, hoy.month + 1, 1)
  )
  productos = Producto.query.all()
  lista_comercial = []
  for producto in productos:
    precio = float(producto.precio_venta)
    costo = float(producto.costo)
    ganancia = precio - costo
    lista_comercial.append({
        'nombre': producto.nombre,
        'costo': costo,
        'precio': precio,
        'ganancia': ganancia,
        'porcentaje': (ganancia / costo * 100) if costo > 0 else 0,
        'margen': (ganancia / precio * 100) if precio > 0 else 0,
        'stock': float(producto.stock),
    })

  nombres_meses = ['Ene', 'Feb', 'Mar', 'Abr', 'May', 'Jun', 'Jul', 'Ago', 'Sep', 'Oct', 'Nov', 'Dic']
  indice_actual = hoy.year * 12 + (hoy.month - 1)
  indice_inicio = indice_actual - 11
  inicio_comparativa = datetime(indice_inicio // 12, indice_inicio % 12 + 1, 1)
  ventas_comparativa = Venta.query.filter(
      Venta.fecha >= inicio_comparativa, Venta.estado == 'activa',
  ).all()

  def acumulador_mensual_vacio():
    return {
        'ventas': 0, 'total': Decimal('0'), 'costo': Decimal('0'),
        'efectivo': Decimal('0'), 'tarjeta': Decimal('0'),
        'fiado': Decimal('0'), 'consumo': Decimal('0'),
    }

  acumulados = {}
  for venta in ventas_comparativa:
    clave = (venta.fecha.year, venta.fecha.month)
    acumulado = acumulados.setdefault(clave, acumulador_mensual_vacio())
    total = Decimal(venta.total or 0)
    medio = venta.metodo_pago or ''
    acumulado['ventas'] += 1
    acumulado['total'] += total
    acumulado['costo'] += Decimal(venta.costo_total or 0)
    if medio == 'Efectivo':
      acumulado['efectivo'] += total
    elif medio == 'Tarjeta / QR':
      acumulado['tarjeta'] += total
    elif medio == 'Efectivo + Tarjeta / QR':
      acumulado['efectivo'] += Decimal(venta.monto_efectivo or 0)
      acumulado['tarjeta'] += Decimal(venta.monto_tarjeta or 0)
    elif 'fiado' in medio.lower():
      acumulado['fiado'] += total
    elif medio == 'P/CONSUMO':
      acumulado['consumo'] += total

  comparativa_meses = []
  fila_anterior = None
  for offset in range(12):
    indice = indice_inicio + offset
    anio_fila, mes_fila = indice // 12, indice % 12 + 1
    acumulado = acumulados.get((anio_fila, mes_fila), acumulador_mensual_vacio())
    primer_dia = datetime(anio_fila, mes_fila, 1).date()
    siguiente_mes = datetime(anio_fila + (mes_fila == 12), mes_fila % 12 + 1, 1)
    ultimo_dia = (siguiente_mes - timedelta(days=1)).date()
    fila = {
        'etiqueta': f"{nombres_meses[mes_fila - 1]} {anio_fila}",
        'ventas': acumulado['ventas'],
        'total': acumulado['total'],
        'efectivo': acumulado['efectivo'],
        'tarjeta': acumulado['tarjeta'],
        'fiado': acumulado['fiado'],
        'consumo': acumulado['consumo'],
        'ganancia': acumulado['total'] - acumulado['costo'],
        'variacion': None,
        'url': url_for('reportes', desde=primer_dia.isoformat(), hasta=ultimo_dia.isoformat()),
    }
    if fila_anterior is not None and fila_anterior['total'] > 0:
      fila['variacion'] = float((fila['total'] - fila_anterior['total']) / fila_anterior['total'] * 100)
    comparativa_meses.append(fila)
    fila_anterior = fila

  productos_mes = db.session.query(
      Producto.id.label('id'), Producto.nombre.label('nombre'),
      Producto.codigo_barras.label('codigo'), Producto.stock.label('stock'),
      Producto.precio_venta.label('precio'),
      db.func.sum(DetalleVenta.cantidad).label('cantidad'),
  ).join(
      DetalleVenta, DetalleVenta.producto_id == Producto.id
  ).join(
      Venta, Venta.id == DetalleVenta.venta_id
  ).filter(
      Venta.fecha >= inicio_mes, Venta.fecha < fin_mes,
      Venta.estado == 'activa', Venta.metodo_pago != 'P/CONSUMO',
  ).group_by(
      Producto.id, Producto.nombre, Producto.codigo_barras,
      Producto.stock, Producto.precio_venta,
  ).order_by(
      db.func.sum(DetalleVenta.cantidad).desc(), Producto.nombre.asc()
  ).limit(20).all()

  ventas_hoy = db.session.query(
      db.func.coalesce(db.func.sum(Venta.total), 0)
  ).filter(
      Venta.fecha >= inicio_hoy, Venta.fecha < fin_hoy,
      Venta.estado == 'activa',
      db.func.coalesce(Venta.metodo_pago, '') != 'P/CONSUMO',
  ).scalar() or 0

  nombres_top = {fila.nombre.casefold(): fila for fila in productos_mes}
  ingresos_productos = {nombre: Decimal('0') for nombre in nombres_top}
  ventas_mes = Venta.query.filter(
      Venta.fecha >= inicio_mes, Venta.fecha < fin_mes,
      Venta.estado == 'activa', Venta.metodo_pago != 'P/CONSUMO',
  ).all()
  patron_item = re.compile(
      r'(?P<cantidad>[\d.,]+)x\s+(?P<nombre>.+?)\s+\(Gs\.\s*(?P<monto>[\d,]+)\)',
      re.IGNORECASE,
  )
  for venta in ventas_mes:
    coincidencias = list(patron_item.finditer(venta.detalle or ''))
    subtotal_lineas = sum(
        (Decimal(m.group('monto').replace(',', '')) for m in coincidencias),
        Decimal('0'),
    )
    if subtotal_lineas <= 0:
      continue
    factor_ajuste = Decimal(str(venta.total or 0)) / subtotal_lineas
    for coincidencia in coincidencias:
      nombre = coincidencia.group('nombre').strip().casefold()
      if nombre in ingresos_productos:
        importe_linea = Decimal(coincidencia.group('monto').replace(',', ''))
        ingresos_productos[nombre] += importe_linea * factor_ajuste

  productos_mas_vendidos = [{
      'nombre': fila.nombre,
      'codigo': fila.codigo,
      'cantidad': Decimal(str(fila.cantidad or 0)),
      'stock': Decimal(str(fila.stock or 0)),
      'importe': ingresos_productos[fila.nombre.casefold()] or (
          Decimal(str(fila.precio or 0)) * Decimal(str(fila.cantidad or 0))
      ),
  } for fila in productos_mes]

  dias_periodo = 14
  inicio_actual = hoy - timedelta(days=dias_periodo - 1)
  inicio_anterior = inicio_actual - timedelta(days=dias_periodo)
  fin_tendencia = datetime.combine(hoy + timedelta(days=1), datetime.min.time())
  filas_tendencia = db.session.query(
      Venta.fecha, DetalleVenta.cantidad,
  ).join(
      DetalleVenta, DetalleVenta.venta_id == Venta.id
  ).filter(
      Venta.fecha >= datetime.combine(inicio_anterior, datetime.min.time()),
      Venta.fecha < fin_tendencia,
      Venta.estado == 'activa', Venta.metodo_pago != 'P/CONSUMO',
  ).all()
  unidades_por_dia = {}
  for fecha_venta, cantidad in filas_tendencia:
    dia = fecha_venta.date()
    unidades_por_dia[dia] = unidades_por_dia.get(dia, Decimal('0')) + Decimal(str(cantidad or 0))

  dias_actuales = [inicio_actual + timedelta(days=i) for i in range(dias_periodo)]
  dias_previos = [inicio_anterior + timedelta(days=i) for i in range(dias_periodo)]
  unidades_actuales = [float(unidades_por_dia.get(dia, 0)) for dia in dias_actuales]
  unidades_previas = [float(unidades_por_dia.get(dia, 0)) for dia in dias_previos]
  total_actual = sum(unidades_actuales)
  total_previo = sum(unidades_previas)
  if total_previo:
    variacion = (total_actual - total_previo) * 100 / total_previo
  else:
    variacion = None if total_actual else 0.0
  tendencia = 'alza' if total_actual > total_previo else 'baja' if total_actual < total_previo else 'estable'

  permiso_aprobado = bool(
      rol == 'administrador'
      and SolicitudPanelComercial.query.filter_by(
          username=session.get('username'), estado='aprobada'
      ).first()
  )
  return render_template(
      'panel_comercial.html',
      hoy=hoy,
      nombre_mes=inicio_mes.strftime('%m/%Y'),
      ventas_hoy=ventas_hoy,
      umbral_venta_diaria=100000,
      productos_mas_vendidos=productos_mas_vendidos,
      total_unidades_mes=sum((p['cantidad'] for p in productos_mas_vendidos), Decimal('0')),
      tendencia=tendencia,
      variacion=variacion,
      total_actual=total_actual,
      total_previo=total_previo,
      etiquetas_tendencia=[f'D-{dias_periodo - 1 - i}' if i < dias_periodo - 1 else 'Hoy' for i in range(dias_periodo)],
      unidades_actuales=unidades_actuales,
      unidades_previas=unidades_previas,
      lista_comercial=lista_comercial,
      comparativa_meses=comparativa_meses,
      permiso_aprobado=permiso_aprobado,
      rol=rol,
  )


@app.route('/gerencia/movimientos/<int:movimiento_id>/editar', methods=['POST'])
def editar_movimiento_panel_contable(movimiento_id):
  if 'user_id' not in session:
    return redirect(url_for('login'))
  if session.get('rol') not in {'gerente_general', 'admin_sistema'}:
    flash('No tienes permiso para modificar movimientos contables.', 'danger')
    return redirect(url_for('index'))

  movimiento = db.session.get(MovimientoCaja, movimiento_id)
  if not movimiento:
    flash('No se encontró el movimiento de caja.', 'danger')
    return redirect(url_for('panel_gerencial'))
  concepto_actual = (movimiento.concepto or '').lower()
  pago_fiado = PagoFiado.query.filter_by(movimiento_caja_id=movimiento.id).first()
  if movimiento.estado != 'activo' or pago_fiado or movimiento.proveedor_id is not None or any(
      marcador in concepto_actual
      for marcador in ('cambio entre medios', 'efectivizaci')
  ):
    flash('Este movimiento está vinculado a otra operación y no se puede editar desde el panel contable.', 'warning')
    return redirect(url_for('panel_gerencial'))

  detalle = request.form.get('detalle', '').strip()
  medio = request.form.get('medio_pago', '')
  if not detalle or len(detalle) > 150:
    flash('Escribe un detalle de hasta 150 caracteres.', 'danger')
    return redirect(url_for('panel_gerencial'))
  if medio not in {'efectivo', 'tarjeta', 'transferencia'}:
    flash('Selecciona un medio de pago válido.', 'danger')
    return redirect(url_for('panel_gerencial'))
  try:
    monto = Decimal(request.form.get('monto', '').strip())
  except (InvalidOperation, AttributeError):
    flash('Ingresa un monto válido.', 'danger')
    return redirect(url_for('panel_gerencial'))
  if not monto.is_finite() or monto <= 0 or monto != monto.to_integral_value():
    flash('El monto debe ser un número entero de guaraníes mayor que cero.', 'danger')
    return redirect(url_for('panel_gerencial'))

  categoria = request.form.get('categoria', '')
  if movimiento.tipo == 'egreso':
    if categoria in CATEGORIAS_GASTO_ADMIN:
      movimiento.concepto = f'{PREFIJO_GASTO_ADMIN}{CATEGORIAS_GASTO_ADMIN[categoria]}: {detalle}'[:200]
    elif categoria == 'otros':
      movimiento.concepto = detalle[:200]
    else:
      flash('Selecciona un rubro de egreso válido.', 'danger')
      return redirect(url_for('panel_gerencial'))
  else:
    categorias_ingreso = {
        'capital': 'Capital', 'inversion': 'Inversión',
        'prestamo': 'Préstamo', 'otro': 'Otro ingreso',
    }
    if categoria in categorias_ingreso:
      movimiento.concepto = f'Ingreso administrativo - {categorias_ingreso[categoria]}: {detalle}'[:200]
    elif categoria == 'libre':
      movimiento.concepto = detalle[:200]
    else:
      flash('Selecciona un rubro de ingreso válido.', 'danger')
      return redirect(url_for('panel_gerencial'))

  if movimiento.tipo == 'egreso':
    movimiento.rubro_contable = categoria
    movimiento.pendiente_contable = False
    movimiento.rubro_modificado_por = session['username']
    movimiento.rubro_modificado_en = obtener_ahora_py()
  movimiento.monto = monto
  movimiento.medio_pago = medio
  db.session.commit()
  flash('Movimiento actualizado en el libro contable.', 'success')
  return redirect(url_for('panel_gerencial'))


@app.route('/gerencia/egresos/<int:movimiento_id>/rubro', methods=['POST'])
def actualizar_rubro_egreso_contable(movimiento_id):
  if 'user_id' not in session:
    return redirect(url_for('login'))
  if session.get('rol') not in {'gerente_general', 'admin_sistema'}:
    flash('No tienes permiso para clasificar egresos.', 'danger')
    return redirect(url_for('index'))

  movimiento = db.session.get(MovimientoCaja, movimiento_id)
  if not movimiento or movimiento.tipo != 'egreso' or movimiento.estado != 'activo':
    flash('El egreso no está disponible para modificar su rubro.', 'warning')
    return redirect(url_for('panel_gerencial'))
  concepto_actual = (movimiento.concepto or '').strip()
  lower_concepto = concepto_actual.lower()
  pago_fiado = PagoFiado.query.filter_by(movimiento_caja_id=movimiento.id).first()
  if (pago_fiado or movimiento.proveedor_id is not None
      or 'cambio entre medios' in lower_concepto
      or 'efectivizaci' in lower_concepto):
    flash('Este egreso está vinculado a otra operación y su rubro está protegido.', 'warning')
    return redirect(url_for('panel_gerencial'))

  categoria = request.form.get('categoria', '')
  if categoria not in CATEGORIAS_GASTO_ADMIN and categoria != 'otros':
    flash('Selecciona un rubro de egreso válido.', 'danger')
    return redirect(url_for('panel_gerencial'))

  detalle = concepto_actual
  if concepto_actual.startswith(PREFIJO_GASTO_ADMIN):
    resto = concepto_actual[len(PREFIJO_GASTO_ADMIN):]
    _, separador, detalle_existente = resto.partition(':')
    if separador:
      detalle = detalle_existente.strip()
  if categoria in CATEGORIAS_GASTO_ADMIN:
    movimiento.concepto = f'{PREFIJO_GASTO_ADMIN}{CATEGORIAS_GASTO_ADMIN[categoria]}: {detalle}'[:200]
  else:
    movimiento.concepto = detalle[:200]

  movimiento.rubro_contable = categoria
  movimiento.pendiente_contable = False
  movimiento.rubro_modificado_por = session['username']
  movimiento.rubro_modificado_en = obtener_ahora_py()
  db.session.commit()
  flash('Rubro del egreso actualizado y conciliado.', 'success')
  rubro_filtro = request.form.get('rubro_filtro', '').strip()
  destino = url_for('panel_gerencial', rubro=rubro_filtro, editar_egresos='1')
  return redirect(f'{destino}#editarEgresos')


@app.context_processor
def contexto_alerta_emergencia():
  if session.get('user_id') and not session.get('_emergency_csrf'):
    session['_emergency_csrf'] = secrets.token_urlsafe(32)
  egresos_pendientes_contables = 0
  if session.get('rol') == 'gerente_general':
    egresos_pendientes_contables = MovimientoCaja.query.filter_by(
        tipo='egreso', estado='activo', pendiente_contable=True
    ).count()
  estado_soporte = (
      db.session.get(EstadoPresenciaSoporte, 1)
      if session.get('user_id')
      else None
  )
  estado_emergencia = (
      db.session.get(EstadoServicioEmergencia, 1)
      if session.get('user_id')
      else None
  )
  tiene_acceso_panel_comercial = bool(
      session.get('rol') == 'administrador'
      and SolicitudPanelComercial.query.filter_by(
          username=session.get('username'), estado='aprobada'
      ).first()
  )
  return {
      'estado_soporte': estado_soporte,
      'estado_emergencia': estado_emergencia,
      'egresos_pendientes_contables': egresos_pendientes_contables,
      'tiene_acceso_panel_comercial': tiene_acceso_panel_comercial,
  }


@app.route('/alerta-emergencia', methods=['POST'])
def enviar_alerta_emergencia():
  if 'user_id' not in session:
    return redirect(url_for('login'))
  estado_emergencia = db.session.get(EstadoServicioEmergencia, 1)
  if not estado_emergencia or not estado_emergencia.activo:
    flash('⚠️ La alerta de emergencia está fuera de servicio. Contacta al área de Soporte.', 'warning')
    return redirect(url_for('caja') if request.form.get('origen') == 'caja' else url_for('index'))
  token_formulario = request.form.get('csrf_token', '')
  token_sesion = session.get('_emergency_csrf', '')
  if not token_sesion or not secrets.compare_digest(token_formulario, token_sesion):
    flash('❌ No se envió la alerta: la página expiró o la solicitud no es válida. Recarga e inténtalo nuevamente.', 'danger')
    return redirect(url_for('caja') if request.form.get('origen') == 'caja' else url_for('index'))

  origen = request.form.get('origen')
  destino = url_for('caja') if origen == 'caja' else url_for('index')
  crm_url = os.getenv(
      'WHATSAPP_CRM_EMERGENCY_URL',
      'https://gestion-financiera-ia.onrender.com/api/alerta-emergencia',
  ).strip()
  crm_key = os.getenv('WHATSAPP_CRM_EMERGENCY_KEY', '').strip()
  mensaje = (
      'ALERTA DE EMERGENCIA - Despensa y Bodega Thiago. '
      f'El usuario {session.get("username", "desconocido")} solicita ayuda. '
      f'Fecha y hora: {obtener_ahora_py().strftime("%d/%m/%Y %H:%M:%S")}.'
  )
  ubicacion = os.getenv('EMERGENCY_BUSINESS_LOCATION', '').strip()
  if ubicacion:
    mensaje += f' Ubicacion del negocio: {ubicacion}.'

  if not crm_key or not crm_url.startswith('https://'):
    flash(
        '❌ No se pudo enviar la alerta: configura WHATSAPP_CRM_EMERGENCY_KEY '
        'y una URL HTTPS válida en Render.',
        'danger',
    )
    return redirect(destino)

  solicitud_crm = Request(
      crm_url,
      data=json.dumps({'mensaje': mensaje}).encode(),
      headers={
          'X-Emergency-Key': crm_key,
          'Content-Type': 'application/json',
      },
      method='POST',
  )
  try:
    with urlopen(solicitud_crm, timeout=90) as respuesta:
      resultado_crm = json.loads(respuesta.read().decode())
    if not isinstance(resultado_crm, dict):
      raise ValueError('Respuesta inválida de la API CRM.')
    enviados = int(resultado_crm.get('enviados', 0))
    fallidos = int(resultado_crm.get('fallidos', 0))
    if enviados and not fallidos:
      flash(
          f'🚨 Alerta de emergencia enviada por WhatsApp a {enviados} contacto(s).',
          'success',
      )
    elif enviados:
      flash(
          f'⚠️ Alerta de WhatsApp enviada a {enviados} contacto(s), '
          f'pero falló para {fallidos} contacto(s).',
          'warning',
      )
    else:
      flash(
          '❌ El CRM no confirmó el envío de la alerta por WhatsApp. '
          'Revisa los registros del servicio CRM en Render.',
          'danger',
      )
  except HTTPError as error:
    app.logger.error(
        'La API de WhatsApp CRM respondió HTTP %s.',
        error.code,
    )
    if error.code == 401:
      flash(
          '❌ El CRM rechazó la alerta (HTTP 401). '
          'WHATSAPP_CRM_EMERGENCY_KEY en la despensa debe coincidir '
          'exactamente con CRM_EMERGENCY_API_KEY en el CRM.',
          'danger',
      )
    else:
      flash(
          f'❌ La API de WhatsApp CRM respondió HTTP {error.code}. '
          'Revisa los registros del servicio CRM en Render.',
          'danger',
      )
  except (URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError) as error:
    app.logger.error(
        'No se pudo completar la alerta WhatsApp mediante el CRM: %s',
        error,
    )
    flash(
        '❌ No se pudo conectar con la API de WhatsApp CRM. '
        'Revisa que el servicio esté activo y que la URL termine en '
        '/api/alerta-emergencia.',
        'danger',
    )
  return redirect(destino)


@app.route('/usuarios', methods=['GET', 'POST'])
def usuarios():
  if session.get('rol') not in ['admin_sistema', 'administrador']:
    flash('⚠️ No tienes permisos.', 'danger')
    return redirect(url_for('index'))

  if request.method == 'POST':
    username = request.form.get('username')
    password = generate_password_hash(request.form.get('password'))
    rol = request.form.get('rol')

    if Usuario.query.filter_by(username=username).first():
      flash('⚠️ El nombre de usuario ya existe.', 'warning')
    else:
      nuevo_u = Usuario(username=username, password=password, rol=rol)
      db.session.add(nuevo_u)
      db.session.commit()
      flash('✅ Usuario creado exitosamente.', 'success')
    return redirect(url_for('usuarios'))

  lista_usuarios = Usuario.query.all()
  return render_template('usuarios.html', usuarios=lista_usuarios)


@app.route('/usuarios/editar/<int:id>', methods=['GET', 'POST'])
def editar_usuario(id):
  if session.get('rol') != 'admin_sistema':
    flash('⚠️ Solo el Administrador del Sistema.', 'danger')
    return redirect(url_for('index'))

  usuario = Usuario.query.get_or_404(id)
  if request.method == 'POST':
    usuario.username = request.form.get('username')
    nuevo_pass = request.form.get('password')
    if nuevo_pass:
      usuario.password = generate_password_hash(nuevo_pass)
    usuario.rol = request.form.get('rol')
    db.session.commit()
    flash('✅ Usuario actualizado.', 'success')
    return redirect(url_for('usuarios'))

  return render_template('editar_usuario.html', usuario=usuario)


@app.route('/usuarios/eliminar/<int:id>')
def eliminar_usuario(id):
  if session.get('rol') != 'admin_sistema':
    flash('⚠️ Solo el Administrador del Sistema.', 'danger')
    return redirect(url_for('index'))

  usuario = Usuario.query.get_or_404(id)
  if usuario.username == 'admin':
    flash('❌ No se puede eliminar al admin principal.', 'danger')
  else:
    db.session.delete(usuario)
    db.session.commit()
    flash('🗑️ Usuario eliminado.', 'info')

  return redirect(url_for('usuarios'))


@app.route('/caja', methods=['GET', 'POST'])
def caja():
  if 'user_id' not in session:
    return redirect(url_for('login'))

  if 'carrito' not in session:
    session['carrito'] = []

  carrito_actualizado = False
  for item in session['carrito']:
    subtotal = float(calcular_subtotal_item(
        item.get('codigo'), item['cantidad'], item['precio']
    ))
    descuento_promo = float(descuento_promocion_item(
        item.get('codigo'), item['cantidad'], item['precio']
    ))
    if item.get('subtotal') != subtotal or item.get('descuento_promocion') != descuento_promo:
      item['subtotal'] = subtotal
      item['descuento_promocion'] = descuento_promo
      carrito_actualizado = True
  if carrito_actualizado:
    session.modified = True

  ultimo_vuelto = session.pop('ultimo_vuelto', None)
  ultimo_efectivo = session.pop('ultimo_efectivo', None)
  ultimo_total = session.pop('ultimo_total', None)
  ultimo_ticket_id = session.pop('ultimo_ticket_id', None)
  felicitacion_ticket_1000 = session.pop('felicitacion_ticket_1000', False)

  ultimo_comprobante = None
  lineas_comprobante = []
  ajustes_comprobante = []
  venta_comprobante = (
      db.session.get(Venta, ultimo_ticket_id)
      if isinstance(ultimo_ticket_id, int) else None
  )
  if venta_comprobante:
    ajustes_comprobante = [
        fragmento.strip()
        for fragmento in (venta_comprobante.detalle or '').split(' | ')
        if fragmento.strip().lower().startswith((
            'promo 3 unidades:', 'descuento mayorista',
            'ajuste manual del total:',
        ))
    ]
    patron_linea_comprobante = re.compile(
        r'(?P<cantidad>[\d.,]+)x\s+(?P<nombre>.+?)\s+'
        r'\(Gs\.\s*(?P<subtotal>[\d,]+)\)',
        re.IGNORECASE,
    )
    for linea in patron_linea_comprobante.finditer(venta_comprobante.detalle or ''):
      try:
        cantidad_linea = Decimal(linea.group('cantidad').replace(',', ''))
        subtotal_linea = Decimal(linea.group('subtotal').replace(',', ''))
      except InvalidOperation:
        continue
      lineas_comprobante.append({
          'cantidad': cantidad_linea,
          'producto': linea.group('nombre').strip(),
          'subtotal': subtotal_linea,
      })
    ultimo_comprobante = venta_comprobante
  
  imagen_ultimo = session.get('imagen_ultimo', 'default.png')

  if request.method == 'POST':
    accion = request.form.get('accion')

    if accion == 'registrar_cambio_medio_pago':
      medios = {
          'efectivo': ('efectivo', 'efectivo'),
          'digital': ('tarjeta', 'tarjeta / transferencia / QR'),
      }
      medio_recibido = request.form.get('medio_recibido', '')
      medio_entregado = request.form.get('medio_entregado', '')
      cliente = request.form.get('cliente_cambio_medio', '').strip()
      observacion = request.form.get('observacion_cambio_medio', '').strip()
      if medio_recibido not in medios or medio_entregado not in medios:
        flash('Selecciona medios de pago válidos para ambos importes.', 'danger')
        return redirect(url_for('caja'))
      try:
        monto_recibido = Decimal(request.form.get('monto_recibido', '').strip())
        monto_entregado = Decimal(request.form.get('monto_entregado', '').strip())
      except (InvalidOperation, AttributeError):
        flash('Ingresa importes válidos para registrar el cambio.', 'danger')
        return redirect(url_for('caja'))
      if any(
          not monto.is_finite() or monto <= 0 or monto != monto.to_integral_value()
          for monto in (monto_recibido, monto_entregado)
      ):
        flash('Los importes deben ser guaraníes enteros mayores que cero.', 'danger')
        return redirect(url_for('caja'))
      if len(cliente) > 80 or len(observacion) > 100:
        flash('El cliente admite 80 caracteres y la observación 100.', 'danger')
        return redirect(url_for('caja'))

      detalle = (
          f'Cambio entre medios - {cliente or "Sin nombre"}; '
          f'recibido por {medios[medio_recibido][1]} Gs. {monto_recibido:,.0f}; '
          f'entregado por {medios[medio_entregado][1]} Gs. {monto_entregado:,.0f}'
      )
      if observacion:
        detalle += f'; Observación: {observacion}'
      db.session.add(MovimientoCaja(
          tipo='ingreso',
          monto=monto_recibido,
          concepto=detalle[:200],
          usuario=session['username'],
          medio_pago=medios[medio_recibido][0],
      ))
      db.session.add(MovimientoCaja(
          tipo='egreso',
          monto=monto_entregado,
          concepto=detalle[:200],
          usuario=session['username'],
          medio_pago=medios[medio_entregado][0],
      ))
      db.session.commit()
      flash('Cambio registrado. Los importes se reflejarán en el canal de pago correspondiente.', 'success')
      return redirect(url_for('caja'))

    elif accion == 'registrar_efectivizacion':
      cliente = request.form.get('cliente_efectivizacion', '').strip()
      observacion = request.form.get('observacion_efectivizacion', '').strip()
      try:
        efectivo_recibido = Decimal(
            request.form.get('efectivo_efectivizacion', '').strip()
        )
        fondo_tarjeta = Decimal(
            request.form.get('tarjeta_efectivizacion', '').strip()
        )
      except (InvalidOperation, AttributeError):
        flash('Ingresa importes válidos para registrar la efectivización.', 'danger')
        return redirect(url_for('caja'))

      if (
          not efectivo_recibido.is_finite()
          or efectivo_recibido <= 0
          or efectivo_recibido != efectivo_recibido.to_integral_value()
          or not fondo_tarjeta.is_finite()
          or fondo_tarjeta <= 0
          or fondo_tarjeta != fondo_tarjeta.to_integral_value()
      ):
        flash('Los importes deben ser guaraníes enteros mayores que cero.', 'danger')
        return redirect(url_for('caja'))
      if len(cliente) > 80 or len(observacion) > 100:
        flash('El cliente admite 80 caracteres y la observación 100.', 'danger')
        return redirect(url_for('caja'))

      concepto = (
          f'Efectivización de cliente - {cliente or "Sin nombre"}; '
          f'efectivo recibido Gs. {efectivo_recibido:,.0f}; '
          f'fondo de tarjeta utilizado Gs. {fondo_tarjeta:,.0f}'
      )
      if observacion:
        concepto += f'; Observación: {observacion}'
      db.session.add(MovimientoCaja(
          tipo='ingreso',
          monto=efectivo_recibido,
          concepto=concepto[:200],
          usuario=session['username'],
          medio_pago='efectivo',
      ))
      db.session.add(MovimientoCaja(
          tipo='egreso',
          monto=fondo_tarjeta,
          concepto=f'Efectivizacion de cliente - fondo de tarjeta utilizado; {concepto}'[:200],
          usuario=session['username'],
          medio_pago='tarjeta',
      ))
      db.session.commit()
      flash(
          'Efectivización registrada: el efectivo recibido se sumó a Caja. '
          'El uso del fondo de tarjeta quedó anotado en el movimiento.',
          'success',
      )
      return redirect(url_for('caja'))

    elif accion == 'registrar_efectivizacion_inversa':
      cliente = request.form.get('cliente_efectivizacion_inversa', '').strip()
      observacion = request.form.get('observacion_efectivizacion_inversa', '').strip()
      try:
        transferencia_recibida = Decimal(
            request.form.get('transferencia_efectivizacion', '').strip()
        )
        efectivo_entregado = Decimal(
            request.form.get('efectivo_entregado_efectivizacion', '').strip()
        )
      except (InvalidOperation, AttributeError):
        flash('Ingresa importes válidos para registrar la operación.', 'danger')
        return redirect(url_for('caja'))

      if (
          not transferencia_recibida.is_finite()
          or transferencia_recibida <= 0
          or transferencia_recibida != transferencia_recibida.to_integral_value()
          or not efectivo_entregado.is_finite()
          or efectivo_entregado <= 0
          or efectivo_entregado != efectivo_entregado.to_integral_value()
      ):
        flash('Los importes deben ser guaraníes enteros mayores que cero.', 'danger')
        return redirect(url_for('caja'))
      if len(cliente) > 80 or len(observacion) > 100:
        flash('El cliente admite 80 caracteres y la observación 100.', 'danger')
        return redirect(url_for('caja'))

      detalle = f'{cliente or "Sin nombre"}; transferencia recibida Gs. {transferencia_recibida:,.0f}; efectivo entregado Gs. {efectivo_entregado:,.0f}'
      if observacion:
        detalle += f'; Observación: {observacion}'
      db.session.add(MovimientoCaja(
          tipo='ingreso',
          monto=transferencia_recibida,
          concepto=f'Efectivizacion inversa - transferencia recibida - {detalle}'[:200],
          usuario=session['username'],
          medio_pago='tarjeta',
      ))
      db.session.add(MovimientoCaja(
          tipo='egreso',
          monto=efectivo_entregado,
          concepto=f'Efectivizacion inversa - efectivo entregado - {detalle}'[:200],
          usuario=session['username'],
          medio_pago='efectivo',
      ))
      db.session.commit()
      flash(
          'Operación registrada: el efectivo entregado se descontó de Caja y la transferencia quedó anotada para el arqueo.',
          'success',
      )
      return redirect(url_for('caja'))

    elif accion == 'agregar':
      codigo = request.form.get('codigo')
      producto = Producto.query.filter_by(codigo_barras=codigo).first()

      if producto:
        if float(producto.stock) <= 0:
          flash(f'❌ ¡STOCK AGOTADO! No hay unidades de "{producto.nombre}" en inventario.', 'danger')
        else:
          session['imagen_ultimo'] = producto.imagen

          encontrado = False
          for item in session['carrito']:
            if item['codigo'] == codigo:
              if item['cantidad'] + 1 <= float(producto.stock):
                item['cantidad'] += 1
                item['subtotal'] = float(calcular_subtotal_item(
                    item['codigo'], item['cantidad'], item['precio']
                ))
                item['descuento_promocion'] = float(descuento_promocion_item(
                    item['codigo'], item['cantidad'], item['precio']
                ))
                encontrado = True
              else:
                flash(f'⚠️ Stock máximo alcanzado para {producto.nombre}', 'warning')
              break

          if not encontrado:
            session['carrito'].append({
                'codigo': producto.codigo_barras,
                'nombre': producto.nombre,
                'precio': float(producto.precio_venta),
                'costo': float(producto.costo),
                'cantidad': 1,
                'subtotal': float(producto.precio_venta),
                'descuento_promocion': 0,
            })
          session.modified = True
      else:
        flash('❌ Producto no encontrado.', 'danger')

    elif accion == 'actualizar_cantidad':
      codigo = request.form.get('codigo')
      nueva_cant = float(request.form.get('cantidad', 1))
      prod = Producto.query.filter_by(codigo_barras=codigo).first()

      if prod and nueva_cant <= float(prod.stock) and nueva_cant > 0:
        for item in session['carrito']:
          if item['codigo'] == codigo:
            item['cantidad'] = nueva_cant
            item['subtotal'] = float(calcular_subtotal_item(
                item['codigo'], nueva_cant, item['precio']
            ))
            item['descuento_promocion'] = float(descuento_promocion_item(
                item['codigo'], nueva_cant, item['precio']
            ))
            break
        session.modified = True
        flash('✅ Cantidad actualizada.', 'success')
      else:
        flash('❌ Cantidad no válida o supera el stock.', 'danger')

    elif accion == 'quitar':
      codigo_quitar = request.form.get('codigo')
      session['carrito'] = [
          item for item in session['carrito'] if item['codigo'] != codigo_quitar
      ]
      session.modified = True

    elif accion == 'cerrar_venta':
      if not session['carrito']:
        flash('⚠️ El carrito está vacío.', 'warning')
        return redirect(url_for('caja'))

      try:
        descuento_mayorista = int(request.form.get('descuento_mayorista') or 0)
      except ValueError:
        flash('❌ El descuento debe ser un importe válido en guaraníes.', 'danger')
        return redirect(url_for('caja'))
      alcance_descuento = request.form.get('alcance_descuento', 'mayorista')
      if descuento_mayorista < 0:
        flash('❌ El descuento no puede ser negativo.', 'danger')
        return redirect(url_for('caja'))

      alcance_descuento = alcance_descuento if alcance_descuento in {
          'mayorista', 'carrito'
      } else ''
      subtotal_bruto = sum(item['subtotal'] for item in session['carrito'])
      base_descuento = (
          subtotal_mayorista(session['carrito'])
          if alcance_descuento == 'mayorista'
          else subtotal_bruto
          if alcance_descuento == 'carrito'
          else 0
      )
      if descuento_mayorista and not subtotal_mayorista(session['carrito']):
        flash(
            f'⚠️ El descuento mayorista está disponible cuando un producto alcanza {UMBRAL_MAYORISTA} unidades.',
            'warning',
        )
        return redirect(url_for('caja'))
      if descuento_mayorista and not alcance_descuento:
        flash('❌ Selecciona dónde aplicar el descuento mayorista.', 'danger')
        return redirect(url_for('caja'))
      if descuento_mayorista > base_descuento:
        flash('❌ El descuento supera el importe al que se puede aplicar.', 'danger')
        return redirect(url_for('caja'))

      session['descuento_mayorista'] = descuento_mayorista
      session['alcance_descuento'] = alcance_descuento

      cliente = request.form.get('cliente', 'Cliente Ocasional')
      cliente = cliente.strip() if cliente else ''
      documento = request.form.get('documento', 'Sin cédula/RUC')
      metodo_pago = request.form.get('metodo_pago', 'Efectivo')
      botella_pendiente = request.form.get('botella_pendiente') == 'si'
      if metodo_pago not in {
          'Efectivo', 'Tarjeta / QR', 'Efectivo + Tarjeta / QR',
          'Fiado', 'P/CONSUMO',
      }:
        flash('❌ Selecciona un medio de pago válido.', 'danger')
        return redirect(url_for('caja'))
      if metodo_pago == 'P/CONSUMO':
        if not botella_pendiente:
          cliente = 'P/CONSUMO'
      elif cliente.casefold() == 'p/consumo':
        metodo_pago = 'P/CONSUMO'
        if not botella_pendiente:
          cliente = 'P/CONSUMO'
      numero_voucher = request.form.get('numero_voucher')
      fecha_pago_fiado_str = request.form.get('fecha_pago_fiado')
      fecha_pago_fiado = None

      if metodo_pago == 'Fiado':
        if not cliente or cliente.strip() in ['', 'Cliente Ocasional']:
          flash('⚠️ Debe ingresar el nombre del cliente para registrar un fiado.', 'danger')
          return redirect(url_for('caja'))
        if not fecha_pago_fiado_str:
          flash('⚠️ Indica la fecha límite de pago para registrar el fiado.', 'danger')
          return redirect(url_for('caja'))
        try:
          fecha_pago_fiado = datetime.strptime(fecha_pago_fiado_str, '%Y-%m-%d').date()
        except ValueError:
          flash('❌ La fecha límite de pago no es válida.', 'danger')
          return redirect(url_for('caja'))
      elif metodo_pago in {'Tarjeta / QR', 'Efectivo + Tarjeta / QR'}:
        if not cliente or cliente.casefold() == 'cliente ocasional':
          flash('⚠️ Debe ingresar el nombre del cliente para pagos con tarjeta o transferencia.', 'danger')
          return redirect(url_for('caja'))
        if not numero_voucher:
          flash('⚠️ Debe ingresar el número de voucher/transacción para tarjetas o QR.', 'danger')
          return redirect(url_for('caja'))

      coca_vidrio_vendida = sum(
          (Decimal(str(item['cantidad'])) for item in session['carrito']
           if es_coca_cola_vidrio(item)),
          Decimal('0'),
      )
      cantidad_botellas_pendientes = Decimal('0')
      if botella_pendiente:
        if coca_vidrio_vendida <= 0:
          flash('❌ Solo se pueden registrar botellas pendientes al vender bebidas de vidrio 1,5 LT.', 'danger')
          return redirect(url_for('caja'))
        if not cliente or cliente.casefold() in {'cliente ocasional', 'p/consumo'}:
          flash('⚠️ Ingresa el nombre del cliente para registrar la botella pendiente.', 'danger')
          return redirect(url_for('caja'))
        try:
          cantidad_botellas_pendientes = Decimal(
              request.form.get('cantidad_botellas_pendientes', '').strip()
          )
        except (InvalidOperation, AttributeError):
          flash('❌ Ingresa una cantidad válida de botellas pendientes.', 'danger')
          return redirect(url_for('caja'))
        if (
            not cantidad_botellas_pendientes.is_finite()
            or cantidad_botellas_pendientes <= 0
            or cantidad_botellas_pendientes != cantidad_botellas_pendientes.to_integral_value()
            or cantidad_botellas_pendientes > coca_vidrio_vendida
        ):
          flash('❌ La cantidad pendiente debe ser un número entero entre 1 y las unidades de Coca Cola vendidas.', 'danger')
          return redirect(url_for('caja'))

      subtotal_bruto_decimal = sum(
          (
              calcular_subtotal_item(
                  item['codigo'], item['cantidad'], item['precio']
              )
              for item in session['carrito']
          ),
          Decimal('0'),
      )
      total_original = subtotal_bruto_decimal - Decimal(descuento_mayorista)
      try:
        total_solicitado = Decimal(
            request.form.get('monto_final', str(total_original)).strip()
        )
      except (InvalidOperation, AttributeError):
        flash('❌ El monto final debe ser un importe válido.', 'danger')
        return redirect(url_for('caja'))
      if not total_solicitado.is_finite() or total_solicitado <= 0:
        flash('❌ El monto final debe ser mayor que cero.', 'danger')
        return redirect(url_for('caja'))
      total_venta = total_solicitado
      ajuste_monto = total_venta - total_original

      try:
        efectivo_ingresado = Decimal(
            request.form.get('efectivo_recibido', '').strip() or '0'
        )
      except (InvalidOperation, AttributeError):
        flash('❌ Ingresa un monto de efectivo válido.', 'danger')
        return redirect(url_for('caja'))
      if not efectivo_ingresado.is_finite() or efectivo_ingresado < 0:
        flash('❌ El monto de efectivo no puede ser negativo.', 'danger')
        return redirect(url_for('caja'))

      monto_efectivo = Decimal('0')
      monto_tarjeta = Decimal('0')
      if metodo_pago == 'Efectivo':
        monto_efectivo = total_venta
        if efectivo_ingresado < total_venta:
          flash('❌ Efectivo recibido menor al total.', 'danger')
          return redirect(url_for('caja'))
        vuelto = efectivo_ingresado - total_venta
      elif metodo_pago == 'Tarjeta / QR':
        monto_tarjeta = total_venta
      elif metodo_pago == 'Efectivo + Tarjeta / QR':
        if efectivo_ingresado <= 0 or efectivo_ingresado >= total_venta:
          flash('❌ El efectivo debe ser mayor que cero y menor que el total; la diferencia se cobrará por tarjeta/QR.', 'danger')
          return redirect(url_for('caja'))
        monto_efectivo = efectivo_ingresado
        monto_tarjeta = total_venta - monto_efectivo

      costo_venta = sum(item['costo'] * item['cantidad'] for item in session['carrito'])

      productos_venta = {}
      for item in session['carrito']:
        producto = Producto.query.filter_by(codigo_barras=item['codigo']).with_for_update().first()
        if not producto or float(producto.stock) < item['cantidad']:
          flash(
              f'❌ Stock insuficiente para {item["nombre"]}. Actualiza el carrito antes de cobrar.',
              'danger',
          )
          return redirect(url_for('caja'))
        productos_venta[item['codigo']] = producto

      if metodo_pago != 'Efectivo':
        vuelto = 0

      detalle_textos = []
      for item in session['carrito']:
        prod = productos_venta[item['codigo']]
        stock_anterior = float(prod.stock)
        prod.stock = stock_anterior - item['cantidad']
        db.session.add(MovimientoStock(
            producto_id=prod.id,
            codigo_barras=prod.codigo_barras,
            producto=prod.nombre,
            tipo='venta',
            cantidad=-item['cantidad'],
            stock_anterior=stock_anterior,
            stock_nuevo=float(prod.stock),
            motivo='Venta de caja',
            usuario=session['username'],
        ))
        detalle_item = (
            f"{item['cantidad']}x {item['nombre']} (Gs. {item['subtotal']:,.0f})"
        )
        descuento_promo = descuento_promocion_item(
            item['codigo'], item['cantidad'], item['precio']
        )
        if descuento_promo:
          detalle_item += f' | Promo 3 unidades: -Gs. {descuento_promo:,.0f}'
        detalle_textos.append(detalle_item)

      detalle_final = ' | '.join(detalle_textos)
      if descuento_mayorista:
        etiqueta_alcance = (
            'productos mayoristas'
            if alcance_descuento == 'mayorista'
            else 'total de la compra'
        )
        detalle_final += (
            f' | Descuento mayorista ({etiqueta_alcance}): '
            f'-Gs. {descuento_mayorista:,.0f}'
        )
      if ajuste_monto:
        signo_ajuste = '+' if ajuste_monto > 0 else '-'
        etiqueta_ajuste = 'Ajuste manual del total'
        detalle_final += (
            f' | {etiqueta_ajuste}: {signo_ajuste}Gs. '
            f'{abs(ajuste_monto):,.0f} (total previo Gs. {total_original:,.0f})'
        )

      nueva_venta = Venta(
          cajero=session['username'],
          rol_cajero=session['rol'],
          cliente=cliente,
          documento=documento,
          total=total_venta,
          costo_total=costo_venta,
          efectivo_recibido=(
              efectivo_ingresado
              if metodo_pago in {'Efectivo', 'Efectivo + Tarjeta / QR'}
              else 0
              if metodo_pago == 'P/CONSUMO'
              else total_venta
          ),
          monto_efectivo=monto_efectivo,
          monto_tarjeta=monto_tarjeta,
          total_original=total_original,
          ajuste_monto=ajuste_monto,
          vuelto=vuelto,
          metodo_pago=metodo_pago,
          numero_voucher=numero_voucher,
          fecha_pago_fiado=fecha_pago_fiado,
          detalle=detalle_final,
      )
      db.session.add(nueva_venta)
      db.session.flush()
      for item in session['carrito']:
        db.session.add(DetalleVenta(
            venta_id=nueva_venta.id,
            producto_id=productos_venta[item['codigo']].id,
            cantidad=item['cantidad'],
        ))
      if cantidad_botellas_pendientes:
        db.session.add(BotellaPendiente(
            venta_id=nueva_venta.id,
            cantidad=cantidad_botellas_pendientes,
            usuario=session['username'],
        ))
      db.session.commit()

      if nueva_venta.id == 1000:
        session['felicitacion_ticket_1000'] = True
      session['carrito'] = []
      session.pop('descuento_mayorista', None)
      session.pop('alcance_descuento', None)
      session['imagen_ultimo'] = 'default.png'
      session['ultimo_vuelto'] = float(vuelto)
      session['ultimo_efectivo'] = (
          float(efectivo_ingresado)
          if metodo_pago in {'Efectivo', 'Efectivo + Tarjeta / QR'}
          else 0
          if metodo_pago == 'P/CONSUMO'
          else float(total_venta)
      )
      session['ultimo_total'] = float(total_venta)
      session['ultimo_ticket_id'] = nueva_venta.id
      session.modified = True

      flash('✅ ¡Venta cobrada con éxito!', 'success')
      return redirect(url_for('caja'))

    return redirect(url_for('caja'))

  carrito = session.get('carrito', [])
  total_carrito = sum(item['subtotal'] for item in carrito)
  subtotal_productos_mayoristas = subtotal_mayorista(carrito)
  descuento_guardado = session.get('descuento_mayorista', 0)
  alcance_guardado = session.get('alcance_descuento', 'mayorista')
  base_descuento_guardado = (
      subtotal_productos_mayoristas
      if alcance_guardado == 'mayorista'
      else total_carrito
      if alcance_guardado == 'carrito'
      else 0
  )
  descuento_aplicado = (
      descuento_guardado
      if 0 <= descuento_guardado <= base_descuento_guardado
      and subtotal_productos_mayoristas > 0
      else 0
  )
  total_sin_redondear = total_carrito - descuento_aplicado
  total_con_descuento = total_sin_redondear
  return render_template(
      'caja.html',
      carrito=carrito,
      cantidad_coca_vidrio=sum(
          float(item['cantidad']) for item in carrito
          if es_coca_cola_vidrio(item)
      ),
      total_carrito=total_carrito,
      total_con_descuento=total_con_descuento,
      descuento_aplicado=descuento_aplicado,
      descuento_guardado=descuento_guardado,
      alcance_guardado=alcance_guardado,
      subtotal_productos_mayoristas=subtotal_productos_mayoristas,
      umbral_mayorista=UMBRAL_MAYORISTA,
      ultimo_vuelto=ultimo_vuelto,
      ultimo_efectivo=ultimo_efectivo,
      ultimo_total=ultimo_total,
      ultimo_comprobante=ultimo_comprobante,
      lineas_comprobante=lineas_comprobante,
      ajustes_comprobante=ajustes_comprobante,
      felicitacion_ticket_1000=felicitacion_ticket_1000,
      imagen_ultimo=imagen_ultimo,
      noticias=NoticiaSistema.query.filter_by(activo=True).order_by(
          NoticiaSistema.creado_en.desc(), NoticiaSistema.id.desc()
      ).all(),
  )


@app.route('/ventas/<int:venta_id>/ticket')
def imprimir_ticket_venta(venta_id):
  if 'user_id' not in session:
    return redirect(url_for('login'))

  venta = Venta.query.get_or_404(venta_id)
  roles_administrativos = {'admin_sistema', 'administrador', 'gerente_general'}
  if (
      session.get('rol') not in roles_administrativos
      and venta.cajero != session.get('username')
  ):
    flash('No tienes permiso para imprimir este ticket.', 'danger')
    return redirect(url_for('caja'))

  lineas = []
  patron_linea = re.compile(
      r'(?P<cantidad>[\d.,]+)x\s+(?P<nombre>.+?)\s+'
      r'\(Gs\.\s*(?P<subtotal>[\d,]+)\)',
      re.IGNORECASE,
  )
  for coincidencia in patron_linea.finditer(venta.detalle or ''):
    try:
      cantidad = Decimal(coincidencia.group('cantidad').replace(',', ''))
      subtotal = Decimal(coincidencia.group('subtotal').replace(',', ''))
    except InvalidOperation:
      continue
    lineas.append({
        'cantidad': cantidad,
        'producto': coincidencia.group('nombre').strip(),
        'subtotal': subtotal,
        'precio_unitario': subtotal / cantidad if cantidad else Decimal('0'),
    })

  ajustes = [
      fragmento.strip()
      for fragmento in (venta.detalle or '').split(' | ')
      if fragmento.strip().lower().startswith((
          'promo 3 unidades:', 'descuento mayorista',
          'ajuste manual del total:',
      ))
  ]
  return render_template(
      'ticket_venta.html', venta=venta, lineas=lineas, ajustes=ajustes,
  )


@app.route('/ventas/<int:venta_id>/metodo-pago', methods=['POST'])
def modificar_metodo_pago_venta(venta_id):
  if 'user_id' not in session:
    return redirect(url_for('login'))
  if session.get('rol') not in ['admin_sistema', 'administrador', 'gerente_general']:
    flash('Solo un administrador puede modificar el método de cobro.', 'danger')
    return redirect(url_for('reportes'))

  venta = Venta.query.filter_by(id=venta_id).with_for_update().first_or_404()
  metodos_editables = {'Efectivo', 'Tarjeta / QR', 'Efectivo + Tarjeta / QR'}
  if venta.estado != 'activa' or venta.metodo_pago not in metodos_editables:
    flash('Solo se puede modificar el método de cobro de ventas activas pagadas en efectivo o tarjeta/QR.', 'warning')
    return redirect(url_for('reportes'))

  metodo_pago = request.form.get('metodo_pago', '').strip()
  if metodo_pago not in metodos_editables:
    flash('Selecciona un método de cobro válido.', 'danger')
    return redirect(url_for('reportes'))

  total = Decimal(str(venta.total))
  if metodo_pago == 'Efectivo':
    monto_efectivo = total
    monto_tarjeta = Decimal('0')
    venta.efectivo_recibido = total
    venta.vuelto = Decimal('0')
  elif metodo_pago == 'Tarjeta / QR':
    monto_efectivo = Decimal('0')
    monto_tarjeta = total
    venta.efectivo_recibido = total
    venta.vuelto = Decimal('0')
  else:
    try:
      monto_efectivo = Decimal(request.form.get('monto_efectivo', '').strip())
    except (InvalidOperation, AttributeError):
      flash('Ingresa cuánto se pagó en efectivo para el pago mixto.', 'danger')
      return redirect(url_for('reportes'))
    if (
        not monto_efectivo.is_finite()
        or monto_efectivo <= 0
        or monto_efectivo >= total
    ):
      flash('En un pago mixto, el efectivo debe ser mayor que cero y menor que el total.', 'danger')
      return redirect(url_for('reportes'))
    monto_tarjeta = total - monto_efectivo
    venta.efectivo_recibido = monto_efectivo
    venta.vuelto = Decimal('0')

  db.session.add(AuditoriaMetodoPago(
      venta_id=venta.id,
      fecha=obtener_ahora_py(),
      usuario=session['username'],
      metodo_anterior=venta.metodo_pago,
      metodo_nuevo=metodo_pago,
      efectivo_anterior=venta.monto_efectivo,
      tarjeta_anterior=venta.monto_tarjeta,
      efectivo_nuevo=monto_efectivo,
      tarjeta_nuevo=monto_tarjeta,
  ))
  venta.metodo_pago = metodo_pago
  venta.monto_efectivo = monto_efectivo
  venta.monto_tarjeta = monto_tarjeta
  db.session.commit()
  flash(f'Método de cobro de la venta #{venta.id} actualizado.', 'success')

  parametros = {
      'desde': request.form.get('desde', '').strip(),
      'hasta': request.form.get('hasta', '').strip(),
  }
  ticket = request.form.get('ticket', '').strip()
  if ticket:
    parametros['ticket'] = ticket
  return redirect(url_for('reportes', **parametros))


@app.route('/ventas/<int:venta_id>/anular', methods=['POST'])
def anular_venta(venta_id):
  if 'user_id' not in session:
    return redirect(url_for('login'))
  if session.get('rol') not in ['admin_sistema', 'administrador', 'gerente_general']:
    flash('⚠️ Solo un administrador puede anular ventas.', 'danger')
    return redirect(url_for('reportes'))

  motivo = request.form.get('motivo_anulacion', '').strip()
  if not motivo:
    flash('❌ Debes indicar el motivo para anular la venta.', 'danger')
    return redirect(url_for('arqueo_caja'))

  venta = Venta.query.filter_by(id=venta_id).with_for_update().first_or_404()
  if venta.estado != 'activa':
    flash('⚠️ Esta venta ya fue anulada.', 'warning')
    return redirect(url_for('arqueo_caja'))
  if not anulacion_dentro_del_plazo(venta.fecha):
    flash('⏰ El plazo de anulación directa de 24 horas venció. Solicita la anulación desde Soporte.', 'warning')
    return redirect(url_for('arqueo_caja'))
  puede_anular_sin_detalle = request.form.get('anular_sin_ajuste_stock') == 'si'
  correcta, mensaje, categoria = preparar_anulacion_venta(
      venta, motivo, session['username'], puede_anular_sin_detalle
  )
  if not correcta:
    flash(mensaje, categoria)
    return redirect(url_for('arqueo_caja'))
  db.session.commit()
  flash(f'✅ Venta #{venta.id}: {mensaje}', categoria)
  return redirect(url_for('arqueo_caja'))


@app.route('/movimientos-caja/<int:movimiento_id>/anular', methods=['POST'])
def anular_movimiento_caja(movimiento_id):
  if 'user_id' not in session:
    return redirect(url_for('login'))
  if session.get('rol') not in ['admin_sistema', 'administrador', 'gerente_general']:
    flash('⚠️ Solo un administrador puede anular movimientos de caja.', 'danger')
    return redirect(url_for('reportes'))

  motivo = request.form.get('motivo_anulacion', '').strip()
  if not motivo:
    flash('❌ Debes indicar el motivo para anular el movimiento de caja.', 'danger')
    return redirect(url_for('arqueo_caja'))

  movimiento = MovimientoCaja.query.filter_by(
      id=movimiento_id
  ).with_for_update().first_or_404()
  if movimiento.estado != 'activo':
    flash('⚠️ Este movimiento de caja ya fue anulado.', 'warning')
    return redirect(url_for('arqueo_caja'))
  if not anulacion_dentro_del_plazo(movimiento.fecha):
    flash('⏰ El plazo de anulación directa de 24 horas venció. Solicita la anulación desde Soporte.', 'warning')
    return redirect(url_for('arqueo_caja'))
  movimiento.estado = 'anulado'
  movimiento.motivo_anulacion = motivo
  movimiento.anulado_por = session['username']
  movimiento.anulado_en = obtener_ahora_py()
  db.session.commit()
  flash(f'✅ Movimiento de caja #{movimiento.id} anulado.', 'success')
  return redirect(url_for('arqueo_caja'))


@app.route('/anulaciones/solicitar', methods=['POST'])
def solicitar_anulacion():
  if 'user_id' not in session:
    return redirect(url_for('login'))
  if session.get('rol') not in {'admin_sistema', 'administrador', 'gerente_general'}:
    flash('⚠️ Solo un administrador puede solicitar una anulación.', 'danger')
    return redirect(url_for('soporte'))

  tipo_objeto = request.form.get('tipo_objeto', '')
  objeto_id = request.form.get('objeto_id', type=int)
  motivo = request.form.get('motivo', '').strip()
  destino = request.form.get('destino', 'reportes')
  if destino not in {'reportes', 'arqueo_caja'}:
    destino = 'reportes'
  if tipo_objeto not in {'venta', 'movimiento_caja'} or not objeto_id:
    flash('❌ No se identificó la operación que quieres anular.', 'danger')
    return redirect(url_for(destino))
  if not motivo or len(motivo) > 2000:
    flash('❌ Indica el motivo de la solicitud (máximo 2000 caracteres).', 'danger')
    return redirect(url_for(destino))

  objeto = (
      Venta.query.filter_by(id=objeto_id).with_for_update().first()
      if tipo_objeto == 'venta'
      else MovimientoCaja.query.filter_by(id=objeto_id).with_for_update().first()
  )
  estado_activo = (
      objeto is not None
      and (objeto.estado == 'activa' if tipo_objeto == 'venta' else objeto.estado == 'activo')
  )
  if not estado_activo:
    flash('⚠️ La operación no existe o ya está anulada.', 'warning')
    return redirect(url_for(destino))
  if anulacion_dentro_del_plazo(objeto.fecha):
    flash('⚠️ Todavía está dentro de las 24 horas; puedes anularla directamente.', 'warning')
    return redirect(url_for(destino))
  solicitud_pendiente = SolicitudAnulacion.query.filter_by(
      tipo_objeto=tipo_objeto,
      objeto_id=objeto_id,
      estado='pendiente',
  ).first()
  if solicitud_pendiente:
    flash('ℹ️ Ya hay una solicitud de anulación pendiente para esta operación.', 'info')
    return redirect(url_for(destino))

  db.session.add(SolicitudAnulacion(
      tipo_objeto=tipo_objeto,
      objeto_id=objeto_id,
      solicitante=session['username'],
      motivo=motivo,
  ))
  db.session.commit()
  flash('✅ Solicitud enviada a Soporte para revisión.', 'success')
  return redirect(url_for(destino))


@app.route('/fiados/<int:venta_id>/pagar', methods=['POST'])
def registrar_pago_fiado(venta_id):
  if 'user_id' not in session:
    return redirect(url_for('login'))
  if session.get('rol') not in ['admin_sistema', 'administrador', 'gerente_general']:
    flash('⚠️ No tienes permiso para registrar cobros de fiado.', 'danger')
    return redirect(url_for('caja'))

  venta = Venta.query.filter_by(id=venta_id).with_for_update().first_or_404()
  if venta.estado != 'activa' or venta.metodo_pago != 'Fiado':
    flash('⚠️ Solo se pueden cobrar ventas fiadas activas.', 'warning')
    return redirect(url_for('reportes'))

  try:
    monto = Decimal(request.form.get('monto', '').strip())
  except (InvalidOperation, AttributeError):
    flash('❌ Ingresa un monto válido para el cobro.', 'danger')
    return redirect(url_for('reportes'))
  if not monto.is_finite() or monto <= 0:
    flash('❌ El monto del cobro debe ser mayor que cero.', 'danger')
    return redirect(url_for('reportes'))

  total_pagado = db.session.query(
      db.func.coalesce(db.func.sum(PagoFiado.monto), 0)
  ).join(
      MovimientoCaja, PagoFiado.movimiento_caja_id == MovimientoCaja.id
  ).filter(
      PagoFiado.venta_id == venta.id,
      MovimientoCaja.estado == 'activo',
  ).scalar()
  saldo = Decimal(venta.total) - Decimal(total_pagado)
  if saldo <= 0:
    flash('✅ Esta cuenta ya está pagada.', 'info')
    return redirect(url_for('reportes'))
  if monto > saldo:
    flash(
        f'❌ El cobro supera el saldo pendiente de Gs. {saldo:,.0f}.',
        'danger',
    )
    return redirect(url_for('reportes'))

  movimiento = MovimientoCaja(
      tipo='ingreso',
      monto=monto,
      concepto=f'Cobro de fiado: {venta.cliente} - venta #{venta.id}'[:200],
      usuario=session['username'],
  )
  db.session.add(movimiento)
  db.session.flush()
  db.session.add(PagoFiado(
      venta_id=venta.id,
      movimiento_caja_id=movimiento.id,
      monto=monto,
      usuario=session['username'],
  ))
  db.session.commit()
  flash(
      f'✅ Cobro de Gs. {monto:,.0f} registrado y sumado a caja para {venta.cliente}.',
      'success',
  )
  return _redirigir_reportes(request.form)


@app.route('/fiados/cliente/<int:venta_id>/pagar', methods=['POST'])
def registrar_pago_cuenta_fiado(venta_id):
  if 'user_id' not in session:
    return redirect(url_for('login'))
  if session.get('rol') not in ['admin_sistema', 'administrador', 'gerente_general']:
    flash('⚠️ No tienes permiso para registrar cobros de fiado.', 'danger')
    return redirect(url_for('caja'))

  venta_referencia = Venta.query.filter_by(
      id=venta_id,
      estado='activa',
      metodo_pago='Fiado',
  ).with_for_update().first_or_404()
  nombre_cliente = (venta_referencia.cliente or '').strip()
  documento = (venta_referencia.documento or '').strip()
  ventas_cliente = Venta.query.filter(
      Venta.estado == 'activa',
      Venta.metodo_pago == 'Fiado',
      db.func.lower(db.func.trim(Venta.cliente)) == nombre_cliente.casefold(),
      db.func.coalesce(Venta.documento, '') == documento,
  ).order_by(
      Venta.fecha_pago_fiado.asc(),
      Venta.fecha.asc(),
      Venta.id.asc(),
  ).with_for_update().all()

  try:
    if 'monto_efectivo' in request.form or 'monto_tarjeta' in request.form:
      monto_efectivo = Decimal(request.form.get('monto_efectivo', '').strip() or '0')
      monto_tarjeta = Decimal(request.form.get('monto_tarjeta', '').strip() or '0')
    else:
      # Compatibilidad: formulario antiguo con un solo campo "monto" (efectivo)
      monto_efectivo = Decimal(request.form.get('monto', '').strip() or '0')
      monto_tarjeta = Decimal('0')
  except (InvalidOperation, AttributeError):
    flash('❌ Ingresa montos válidos para el cobro.', 'danger')
    return redirect(url_for('reportes'))
  if (
      not monto_efectivo.is_finite()
      or not monto_tarjeta.is_finite()
      or monto_efectivo < 0
      or monto_tarjeta < 0
  ):
    flash('❌ Los montos pagados no pueden ser negativos.', 'danger')
    return redirect(url_for('reportes'))
  monto = monto_efectivo + monto_tarjeta

  fecha_nueva_str = request.form.get('fecha_pago_fiado', '').strip()
  fecha_nueva = None
  if fecha_nueva_str:
    try:
      fecha_nueva = datetime.strptime(fecha_nueva_str, '%Y-%m-%d').date()
    except ValueError:
      flash('❌ La nueva fecha de pago no es válida.', 'danger')
      return redirect(url_for('reportes'))
    if fecha_nueva < obtener_ahora_py().date():
      flash('❌ La nueva fecha debe ser hoy o posterior.', 'danger')
      return redirect(url_for('reportes'))

  ids_seleccionados = request.form.getlist('venta_ids')
  if not ids_seleccionados or any(
      not venta_id.isascii()
      or not venta_id.isdecimal()
      or len(venta_id) > 10
      or int(venta_id) > 2147483647
      for venta_id in ids_seleccionados
  ):
    flash('❌ Marca al menos una venta válida para abonar.', 'danger')
    return redirect(url_for('reportes'))
  ids_seleccionados = {int(venta_id) for venta_id in ids_seleccionados}
  ids_cliente = {venta.id for venta in ventas_cliente}
  if not ids_seleccionados.issubset(ids_cliente):
    flash('❌ Una o más ventas seleccionadas no pertenecen a esta cuenta.', 'danger')
    return redirect(url_for('reportes'))

  pagos_por_venta = dict(db.session.query(
      PagoFiado.venta_id,
      db.func.coalesce(db.func.sum(PagoFiado.monto), 0),
  ).join(
      MovimientoCaja, PagoFiado.movimiento_caja_id == MovimientoCaja.id
  ).filter(
      PagoFiado.venta_id.in_([venta.id for venta in ventas_cliente]),
      MovimientoCaja.estado == 'activo',
  ).group_by(PagoFiado.venta_id).all())

  saldos = []
  for venta in ventas_cliente:
    if venta.id not in ids_seleccionados:
      continue
    pagado = Decimal(str(pagos_por_venta.get(venta.id, 0)))
    saldo = max(Decimal('0'), Decimal(venta.total) - pagado)
    if saldo:
      saldos.append((venta, saldo))
  saldo_total = sum((saldo for _, saldo in saldos), Decimal('0'))

  if monto > saldo_total:
    flash(
        f'❌ El pago supera la deuda total de {nombre_cliente}: Gs. {saldo_total:,.0f}.',
        'danger',
    )
    return redirect(url_for('reportes'))
  if monto == 0 and not fecha_nueva:
    flash('❌ Ingresa un pago o una nueva fecha de vencimiento para las ventas seleccionadas.', 'danger')
    return redirect(url_for('reportes'))

  restante = {'efectivo': monto_efectivo, 'tarjeta': monto_tarjeta}
  for venta, saldo in saldos:
    for medio in ('efectivo', 'tarjeta'):
      if saldo <= 0:
        break
      disponible = restante[medio]
      if disponible <= 0:
        continue
      monto_aplicado = min(disponible, saldo)
      etiqueta = 'Cobro de fiado' if medio == 'efectivo' else 'Cobro de fiado (tarjeta / QR)'
      movimiento = MovimientoCaja(
          tipo='ingreso',
          monto=monto_aplicado,
          medio_pago=medio,
          concepto=f'{etiqueta}: {nombre_cliente} - venta #{venta.id}'[:200],
          usuario=session['username'],
      )
      db.session.add(movimiento)
      db.session.flush()
      db.session.add(PagoFiado(
          venta_id=venta.id,
          movimiento_caja_id=movimiento.id,
          monto=monto_aplicado,
          usuario=session['username'],
      ))
      restante[medio] -= monto_aplicado
      saldo -= monto_aplicado
    if saldo > 0 and fecha_nueva:
      venta.fecha_pago_fiado = fecha_nueva

  db.session.commit()
  if monto:
    mensaje = (
        f'✅ Se registró el pago de Gs. {monto:,.0f} para {nombre_cliente}; '
        f'(efectivo Gs. {monto_efectivo:,.0f}, tarjeta/QR Gs. {monto_tarjeta:,.0f}); '
        'se aplicó a las ventas seleccionadas, empezando por la más antigua.'
    )
  else:
    mensaje = f'✅ Se actualizó el vencimiento de la deuda de {nombre_cliente}.'
  if fecha_nueva and saldo_total > monto:
    mensaje += (
        f' El saldo restante de las ventas seleccionadas vence el '
        f'{fecha_nueva.strftime("%d/%m/%Y")}.'
    )
  flash(mensaje, 'success')
  return _redirigir_reportes(request.form)


@app.route('/botellas-pendientes/<int:botella_id>/devolver', methods=['POST'])
def registrar_devolucion_botellas(botella_id):
  if 'user_id' not in session:
    return redirect(url_for('login'))
  if session.get('rol') not in ['admin_sistema', 'administrador', 'gerente_general']:
    flash('⚠️ Solo un administrador puede registrar devoluciones de botellas.', 'danger')
    return redirect(url_for('reportes'))

  pendiente = BotellaPendiente.query.filter_by(
      id=botella_id
  ).with_for_update().first_or_404()
  venta = Venta.query.filter_by(id=pendiente.venta_id).with_for_update().first_or_404()
  saldo = Decimal(pendiente.cantidad) - Decimal(pendiente.devueltas)
  if venta.estado != 'activa' or saldo <= 0:
    flash('⚠️ Este registro ya no tiene botellas pendientes.', 'warning')
    return redirect(url_for('reportes'))

  try:
    cantidad_devuelta = Decimal(
        request.form.get('cantidad_devuelta', '').strip()
    )
  except (InvalidOperation, AttributeError):
    flash('❌ Ingresa una cantidad válida de botellas devueltas.', 'danger')
    return redirect(url_for('reportes'))
  if (
      not cantidad_devuelta.is_finite()
      or cantidad_devuelta <= 0
      or cantidad_devuelta != cantidad_devuelta.to_integral_value()
      or cantidad_devuelta > saldo
  ):
    flash(
        f'❌ La devolución debe ser un número entero entre 1 y {saldo:g} botellas.',
        'danger',
    )
    return redirect(url_for('reportes'))

  pendiente.devueltas = Decimal(pendiente.devueltas) + cantidad_devuelta
  pendiente.ultima_devolucion_en = obtener_ahora_py()
  pendiente.ultima_devolucion_por = session['username']
  db.session.commit()
  flash(
      f'✅ Se registró la devolución de {cantidad_devuelta:g} botella(s).',
      'success',
  )
  return _redirigir_reportes(request.form)


@app.route('/buscar_productos')
def buscar_productos():
  if 'user_id' not in session:
    return {'productos': []}
  
  query = request.args.get('q', '').strip()
  if not query:
    return {'productos': []}

  resultados = Producto.query.filter(
      (Producto.nombre.ilike(f'%{query}%')) | 
      (Producto.codigo_barras.ilike(f'%{query}%'))
  ).limit(10).all()

  lista = [{
      'codigo': p.codigo_barras,
      'nombre': p.nombre,
      'precio': float(p.precio_venta),
      'stock': float(p.stock)
  } for p in resultados]

  return {'productos': lista}


@app.route('/arqueo_caja', methods=['GET', 'POST'])
def arqueo_caja():
  if 'user_id' not in session:
    return redirect(url_for('login'))

  hoy_py = obtener_ahora_py().date()
  
  inicio_hoy = datetime.combine(hoy_py, datetime.min.time())
  inicio_manana = inicio_hoy + timedelta(days=1)
  ultimo_cierre = CierreCaja.query.order_by(CierreCaja.fecha.desc()).first()
  saldo_anterior_caja = (
      Decimal(ultimo_cierre.efectivo_real or 0)
      if ultimo_cierre
      else Decimal('0')
  )
  if ultimo_cierre:
    filtro_ventas_fecha = Venta.fecha > ultimo_cierre.fecha
    filtro_movimientos_fecha = MovimientoCaja.fecha > ultimo_cierre.fecha
  else:
    filtro_ventas_fecha = db.and_(
        Venta.fecha >= inicio_hoy,
        Venta.fecha < inicio_manana,
    )
    filtro_movimientos_fecha = db.and_(
        MovimientoCaja.fecha >= inicio_hoy,
        MovimientoCaja.fecha < inicio_manana,
    )

  efectivo_ventas, total_tarjetas_calculado, total_fiados_calculado, total_consumos_calculado = db.session.query(
      db.func.coalesce(db.func.sum(db.case(
          (Venta.metodo_pago == 'Efectivo', Venta.total),
          (
              Venta.metodo_pago == 'Efectivo + Tarjeta / QR',
              db.func.coalesce(Venta.monto_efectivo, 0),
          ),
          else_=0,
      )), 0),
      db.func.coalesce(db.func.sum(db.case(
          (Venta.metodo_pago == 'Tarjeta / QR', Venta.total),
          (
              Venta.metodo_pago == 'Efectivo + Tarjeta / QR',
              db.func.coalesce(Venta.monto_tarjeta, 0),
          ),
          else_=0,
      )), 0),
      db.func.coalesce(db.func.sum(db.case(
          (
              db.func.lower(Venta.metodo_pago).like('%fiado%'),
              Venta.total,
          ),
          else_=0,
      )), 0),
      db.func.coalesce(db.func.sum(db.case(
          (Venta.metodo_pago == 'P/CONSUMO', Venta.total),
          else_=0,
      )), 0),
  ).filter(
      filtro_ventas_fecha,
      Venta.estado == 'activa',
  ).one()
  ingresos_movimientos, egresos_movimientos = db.session.query(
      db.func.coalesce(db.func.sum(db.case(
          (INGRESO_EFECTIVO, MovimientoCaja.monto),
          else_=0,
      )), 0),
      db.func.coalesce(db.func.sum(db.case(
          (EGRESO_EFECTIVO, MovimientoCaja.monto),
          else_=0,
      )), 0),
  ).filter(
      filtro_movimientos_fecha,
      MovimientoCaja.estado == 'activo',
  ).one()
  ingresos_digitales_calculado = db.session.query(
      db.func.coalesce(db.func.sum(MovimientoCaja.monto), 0)
  ).filter(
      filtro_movimientos_fecha,
      MovimientoCaja.estado == 'activo',
      MovimientoCaja.tipo == 'ingreso',
      MovimientoCaja.medio_pago.in_(['tarjeta', 'transferencia']),
  ).scalar()
  egresos_digitales_calculado = db.session.query(
      db.func.coalesce(db.func.sum(MovimientoCaja.monto), 0)
  ).filter(
      filtro_movimientos_fecha,
      MovimientoCaja.estado == 'activo',
      MovimientoCaja.tipo == 'egreso',
      MovimientoCaja.medio_pago.in_(['tarjeta', 'transferencia']),
  ).scalar()
  total_tarjetas_calculado = (
      Decimal(total_tarjetas_calculado or 0)
      + Decimal(ingresos_digitales_calculado or 0)
      - Decimal(egresos_digitales_calculado or 0)
  )

  movimiento_actual_caja = (
      Decimal(efectivo_ventas or 0)
      + Decimal(ingresos_movimientos or 0)
      - Decimal(egresos_movimientos or 0)
  )
  efectivo_sistema_calculado = (
      saldo_anterior_caja + movimiento_actual_caja
  ).quantize(Decimal('1'), rounding=ROUND_HALF_UP)

  if request.method == 'POST':
    if request.form.get('accion') == 'movimiento_caja':
      if session.get('rol') not in ['admin_sistema', 'administrador', 'gerente_general']:
        flash('⚠️ Solo un administrador puede registrar ingresos o retiros de caja.', 'danger')
        return redirect(url_for('arqueo_caja'))

      tipo = request.form.get('tipo', '')
      concepto = request.form.get('concepto', '').strip()
      try:
        monto = Decimal(request.form.get('monto', '').strip())
      except (InvalidOperation, AttributeError):
        flash('❌ Ingresa un monto válido para el movimiento de caja.', 'danger')
        return redirect(url_for('arqueo_caja'))

      if tipo not in {'ingreso', 'egreso'}:
        flash('❌ Selecciona si el movimiento es un ingreso o un egreso.', 'danger')
        return redirect(url_for('arqueo_caja'))
      if (
          not monto.is_finite()
          or monto <= 0
          or monto != monto.to_integral_value()
      ):
        flash('❌ El monto debe ser un número entero de guaraníes mayor que cero.', 'danger')
        return redirect(url_for('arqueo_caja'))
      if not concepto:
        flash('❌ Describe el motivo del movimiento de caja.', 'danger')
        return redirect(url_for('arqueo_caja'))

      db.session.add(MovimientoCaja(
          tipo=tipo,
          monto=monto,
          concepto=concepto,
          usuario=session['username'],
          pendiente_contable=(tipo == 'egreso'),
      ))
      db.session.commit()
      flash('Egreso registrado y enviado a Modificaciones para clasificacion contable.' if tipo == 'egreso' else 'Movimiento de caja registrado.', 'success')
      return redirect(url_for('arqueo_caja'))

    try:
      efectivo_real = Decimal(request.form.get('efectivo_real', '').strip())
    except (InvalidOperation, AttributeError):
      flash('❌ Ingresa importes válidos para registrar el cierre de caja.', 'danger')
      return redirect(url_for('arqueo_caja'))
    if (
        not efectivo_real.is_finite()
        or efectivo_real < 0
        or efectivo_real != efectivo_real.to_integral_value()
    ):
      flash('❌ Ingresa importes enteros de guaraníes iguales o mayores que cero.', 'danger')
      return redirect(url_for('arqueo_caja'))

    efectivo_sistema = efectivo_sistema_calculado
    total_boucher = Decimal(total_tarjetas_calculado or 0).quantize(
        Decimal('1'), rounding=ROUND_HALF_UP
    )
    observacion = request.form.get('observacion', '')

    diferencia = efectivo_real - efectivo_sistema

    nuevo_cierre = CierreCaja(
        usuario=session['username'],
        efectivo_sistema=efectivo_sistema,
        efectivo_real=efectivo_real,
        total_boucher=total_boucher,
        total_transferencia=0,
        diferencia=diferencia,
        observacion=observacion
    )
    db.session.add(nuevo_cierre)
    db.session.commit()

    flash('✅ Arqueo y Cierre de caja registrado exitosamente. Los ingresos del día se han reiniciado.', 'success')
    return redirect(url_for('arqueo_caja'))

  historial_cierres = CierreCaja.query.order_by(CierreCaja.fecha.desc()).all()
  historial_movimientos = MovimientoCaja.query.filter(
      MovimientoCaja.fecha >= inicio_hoy,
      MovimientoCaja.fecha < inicio_manana,
  ).order_by(MovimientoCaja.fecha.desc()).all()
  ventas_del_dia = Venta.query.filter(
      Venta.fecha >= inicio_hoy,
      Venta.fecha < inicio_manana,
  ).order_by(Venta.fecha.desc()).all()

  return render_template(
      'arqueo_caja.html',
      efectivo_sugerido=efectivo_sistema_calculado,
      saldo_anterior_caja=saldo_anterior_caja,
      movimiento_actual_caja=movimiento_actual_caja,
      tarjetas_sugerido=total_tarjetas_calculado,
      fiados_sugerido=total_fiados_calculado,
      consumos_sugerido=total_consumos_calculado,
      historial_cierres=historial_cierres,
      historial_movimientos=historial_movimientos,
      ventas_del_dia=ventas_del_dia,
      solicitudes_anulacion=solicitudes_anulacion_para(
          ventas_del_dia, historial_movimientos
      ),
      anulaciones_directas_disponibles=anulaciones_directas_disponibles(
          ventas_del_dia, historial_movimientos
      ),
      noticias=NoticiaSistema.query.filter_by(activo=True).order_by(
          NoticiaSistema.creado_en.desc(), NoticiaSistema.id.desc()
      ).all(),
  )


@app.route('/administracion', methods=['GET', 'POST'])
def administracion():
  if 'user_id' not in session:
    return redirect(url_for('login'))
  if session.get('rol') not in ['admin_sistema', 'administrador', 'gerente_general']:
    flash('⚠️ Solo un administrador puede administrar proveedores y pagos.', 'danger')
    return redirect(url_for('index'))

  if request.method == 'POST':
    accion = request.form.get('accion')
    if accion == 'crear_proveedor':
      nombre = request.form.get('nombre', '').strip()
      if not nombre:
        flash('❌ El nombre del proveedor es obligatorio.', 'danger')
        return redirect(url_for('administracion'))
      if Proveedor.query.filter(db.func.lower(Proveedor.nombre) == nombre.lower()).first():
        flash('⚠️ Ya existe un proveedor con ese nombre.', 'warning')
        return redirect(url_for('administracion'))

      db.session.add(Proveedor(
          nombre=nombre,
          ruc=request.form.get('ruc', '').strip() or None,
          telefono=request.form.get('telefono', '').strip() or None,
          direccion=request.form.get('direccion', '').strip() or None,
      ))
      db.session.commit()
      flash('✅ Proveedor registrado.', 'success')
      return redirect(url_for('administracion'))

    if accion == 'registrar_ingreso':
      categorias = {
          'capital': 'Capital',
          'inversion': 'Inversión',
          'prestamo': 'Préstamo',
          'otro': 'Otro ingreso',
      }
      categoria = request.form.get('categoria', '')
      detalle = request.form.get('detalle', '').strip()
      if categoria not in categorias:
        flash('❌ Selecciona una categoría de ingreso válida.', 'danger')
        return redirect(url_for('administracion'))
      if not detalle or len(detalle) > 150:
        flash('❌ Describe el origen del ingreso (hasta 150 caracteres).', 'danger')
        return redirect(url_for('administracion'))
      try:
        monto = Decimal(request.form.get('monto', '').strip())
      except (InvalidOperation, AttributeError):
        flash('❌ Ingresa un monto válido para el ingreso.', 'danger')
        return redirect(url_for('administracion'))
      if not monto.is_finite() or monto <= 0:
        flash('❌ El monto del ingreso debe ser mayor que cero.', 'danger')
        return redirect(url_for('administracion'))

      db.session.add(MovimientoCaja(
          tipo='ingreso',
          monto=monto,
          concepto=f'Ingreso administrativo - {categorias[categoria]}: {detalle}',
          usuario=session['username'],
      ))
      db.session.commit()
      flash('✅ Ingreso registrado y sumado al efectivo de caja.', 'success')
      return redirect(url_for('administracion'))

    if accion == 'registrar_gasto_operativo':
      categoria = request.form.get('categoria_gasto', '')
      detalle = request.form.get('detalle_gasto', '').strip()
      if categoria not in CATEGORIAS_GASTO_ADMIN:
        flash('Selecciona una categoría de gasto válida.', 'danger')
        return redirect(url_for('administracion'))
      if not detalle or len(detalle) > 150:
        flash('Describe el gasto en hasta 150 caracteres.', 'danger')
        return redirect(url_for('administracion'))
      try:
        monto = Decimal(request.form.get('monto_gasto', '').strip())
      except (InvalidOperation, AttributeError):
        flash('Ingresa un monto válido para el gasto.', 'danger')
        return redirect(url_for('administracion'))
      if not monto.is_finite() or monto <= 0:
        flash('El monto del gasto debe ser mayor que cero.', 'danger')
        return redirect(url_for('administracion'))

      db.session.add(MovimientoCaja(
          tipo='egreso',
          monto=monto,
          concepto=f'{PREFIJO_GASTO_ADMIN}{CATEGORIAS_GASTO_ADMIN[categoria]}: {detalle}'[:200],
          usuario=session['username'],
          pendiente_contable=True,
      ))
      db.session.commit()
      flash('Gasto registrado como egreso de caja y para el cálculo de ganancia neta.', 'success')
      return redirect(url_for('administracion'))

    if accion == 'pagar_proveedor':
      try:
        monto = Decimal(request.form.get('monto', '').strip())
      except (InvalidOperation, AttributeError):
        flash('❌ Ingresa un monto válido para el pago.', 'danger')
        return redirect(url_for('administracion'))
      if not monto.is_finite() or monto <= 0:
        flash('❌ El monto del pago debe ser mayor que cero.', 'danger')
        return redirect(url_for('administracion'))

      proveedor = Proveedor.query.filter_by(
          id=request.form.get('proveedor_id'),
          activo=True,
      ).first()
      if not proveedor:
        flash('❌ Selecciona un proveedor válido.', 'danger')
        return redirect(url_for('administracion'))

      referencia = request.form.get('referencia', '').strip()
      concepto = f'Pago a proveedor: {proveedor.nombre}'
      if referencia:
        concepto += f' — {referencia}'
      db.session.add(MovimientoCaja(
          tipo='egreso',
          monto=monto,
          concepto=concepto[:200],
          usuario=session['username'],
          proveedor_id=proveedor.id,
      ))
      db.session.commit()
      flash('✅ Pago registrado como salida de caja.', 'success')
      return redirect(url_for('administracion'))

    flash('❌ Acción de administración no reconocida.', 'danger')
    return redirect(url_for('administracion'))

  proveedores = Proveedor.query.order_by(Proveedor.nombre).all()
  pagos = MovimientoCaja.query.filter(
      MovimientoCaja.proveedor_id.isnot(None)
  ).order_by(MovimientoCaja.fecha.desc()).limit(100).all()
  ingresos_administrativos = MovimientoCaja.query.filter(
      MovimientoCaja.proveedor_id.is_(None),
      MovimientoCaja.tipo == 'ingreso',
      MovimientoCaja.concepto.startswith('Ingreso administrativo - '),
  ).order_by(MovimientoCaja.fecha.desc()).limit(100).all()
  ahora = obtener_ahora_py()
  inicio_mes = datetime(ahora.year, ahora.month, 1)
  fin_mes = (
      datetime(ahora.year + 1, 1, 1)
      if ahora.month == 12 else datetime(ahora.year, ahora.month + 1, 1)
  )
  gastos_operativos = MovimientoCaja.query.filter(
      MovimientoCaja.tipo == 'egreso',
      MovimientoCaja.concepto.startswith(PREFIJO_GASTO_ADMIN),
  ).order_by(MovimientoCaja.fecha.desc()).limit(100).all()
  gastos_operativos_mes = db.session.query(
      db.func.coalesce(db.func.sum(MovimientoCaja.monto), 0)
  ).filter(
      MovimientoCaja.tipo == 'egreso',
      MovimientoCaja.estado == 'activo',
      MovimientoCaja.concepto.startswith(PREFIJO_GASTO_ADMIN),
      MovimientoCaja.fecha >= inicio_mes,
      MovimientoCaja.fecha < fin_mes,
  ).scalar() or 0
  ventas_activas_mes = Venta.query.filter(
      Venta.estado == 'activa',
      Venta.fecha >= inicio_mes,
      Venta.fecha < fin_mes,
  ).all()
  total_ventas_mes = sum(float(venta.total) for venta in ventas_activas_mes)
  margen_bruto_mes = total_ventas_mes - sum(
      float(venta.costo_total or 0) for venta in ventas_activas_mes
  )
  ganancia_neta_mes = margen_bruto_mes - float(gastos_operativos_mes)
  porcentaje_ganancia_neta_mes = (
      ganancia_neta_mes / total_ventas_mes * 100 if total_ventas_mes else 0
  )
  return render_template(
      'administracion.html',
      proveedores=proveedores,
      pagos=pagos,
      ingresos_administrativos=ingresos_administrativos,
      gastos_operativos=gastos_operativos,
      gastos_operativos_mes=gastos_operativos_mes,
      total_ventas_mes=total_ventas_mes,
      margen_bruto_mes=margen_bruto_mes,
      ganancia_neta_mes=ganancia_neta_mes,
      porcentaje_ganancia_neta_mes=porcentaje_ganancia_neta_mes,
  )


@app.route('/inventario', methods=['GET', 'POST'])
def inventario():
  rol = session.get('rol')
  if rol not in ['admin_sistema', 'administrador', 'gerente_general', 'cajero']:
    flash('⚠️ Acceso restringido.', 'danger')
    return redirect(url_for('caja'))

  if request.method == 'POST':
    if rol not in ['admin_sistema', 'administrador', 'gerente_general']:
      flash('⚠️ El usuario cajero solo puede consultar el inventario.', 'danger')
      return redirect(url_for('inventario'))

    codigo = request.form.get('codigo_barras')
    nombre = request.form.get('nombre')
    precio = float(request.form.get('precio_venta'))
    costo = float(request.form.get('costo'))
    stock = float(request.form.get('stock'))

    imagen_nombre = 'default.png'
    if 'imagen' in request.files:
      file = request.files['imagen']
      if file.filename != '':
        filename = secure_filename(file.filename)
        file.save(os.path.join(app.config['UPLOAD_FOLDER'], filename))
        imagen_nombre = filename

    existe = Producto.query.filter_by(codigo_barras=codigo).first()
    if existe:
      flash('⚠️ El código de barras ya existe.', 'warning')
    else:
      nuevo_prod = Producto(
          codigo_barras=codigo,
          nombre=nombre,
          precio_venta=precio,
          costo=costo,
          stock=stock,
          imagen=imagen_nombre,
      )
      db.session.add(nuevo_prod)
      db.session.flush()
      if stock:
        db.session.add(MovimientoStock(
            producto_id=nuevo_prod.id,
            codigo_barras=nuevo_prod.codigo_barras,
            producto=nuevo_prod.nombre,
            tipo='stock_inicial',
            cantidad=stock,
            stock_anterior=0,
            stock_nuevo=stock,
            motivo='Alta de producto',
            usuario=session['username'],
        ))
      db.session.commit()
      flash('✅ Producto guardado.', 'success')
    return redirect(url_for('inventario'))

  busqueda = request.args.get('q', '').strip()
  solo_sin_stock = request.args.get('stock') == '0'
  consulta_productos = Producto.query
  if busqueda:
    consulta_productos = consulta_productos.filter(
        (Producto.nombre.ilike(f'%{busqueda}%')) |
        (Producto.codigo_barras.ilike(f'%{busqueda}%'))
    )
  if solo_sin_stock:
    consulta_productos = consulta_productos.filter(Producto.stock == 0)
  prioridad_stock = db.case(
      (Producto.stock <= 0, 0),
      (Producto.stock < 2, 1),
      else_=2,
  )
  productos = consulta_productos.order_by(
      prioridad_stock,
      Producto.stock.asc(),
      Producto.nombre.asc(),
  ).all()
  correlativos_cod = [
      int(coincidencia.group(1))
      for (codigo,) in Producto.query.with_entities(Producto.codigo_barras).all()
      if codigo
      and (coincidencia := re.fullmatch(
          r'COD\.\s*([0-9]+)', codigo.strip(), re.IGNORECASE
      ))
  ]
  siguiente_codigo = f'COD. {max(correlativos_cod, default=0) + 1}'
  productos_sin_stock = sum(1 for producto in productos if float(producto.stock) <= 0)
  productos_por_terminarse = sum(
      1 for producto in productos if 0 < float(producto.stock) < 2
  )
  
  total_stock = sum(float(p.stock) for p in productos)
  total_costo_unitarios = sum(float(p.costo) for p in productos)
  total_precio_unitarios = sum(float(p.precio_venta) for p in productos)
  total_ganancia_inventario = sum((float(p.precio_venta) - float(p.costo)) * float(p.stock) for p in productos)

  hoy_inventario = obtener_ahora_py().date()
  try:
    fecha_stock_desde = datetime.strptime(
        request.args.get('stock_desde', ''), '%Y-%m-%d'
    ).date() if request.args.get('stock_desde') else hoy_inventario
    fecha_stock_hasta = datetime.strptime(
        request.args.get('stock_hasta', ''), '%Y-%m-%d'
    ).date() if request.args.get('stock_hasta') else fecha_stock_desde
  except ValueError:
    flash('Fecha inválida; se muestran los movimientos de hoy.', 'warning')
    fecha_stock_desde = fecha_stock_hasta = hoy_inventario
  if fecha_stock_hasta < fecha_stock_desde:
    fecha_stock_desde, fecha_stock_hasta = fecha_stock_hasta, fecha_stock_desde
  if (fecha_stock_hasta - fecha_stock_desde).days > 730:
    flash('El rango de stock máximo es de 2 años.', 'warning')
    fecha_stock_hasta = fecha_stock_desde + timedelta(days=730)
  movimientos_stock = MovimientoStock.query.filter(
      MovimientoStock.fecha >= datetime.combine(fecha_stock_desde, datetime.min.time()),
      MovimientoStock.fecha < datetime.combine(
          fecha_stock_hasta + timedelta(days=1), datetime.min.time()
      ),
  ).order_by(MovimientoStock.fecha.desc(), MovimientoStock.id.desc()).all()
  reporte_stock_abierto = (
      'stock_desde' in request.args or 'stock_hasta' in request.args
  )

  return render_template(
      'inventario.html', 
      productos=productos,
      siguiente_codigo=siguiente_codigo,
      busqueda=busqueda,
      solo_sin_stock=solo_sin_stock,
      productos_sin_stock=productos_sin_stock,
      productos_por_terminarse=productos_por_terminarse,
      total_stock=total_stock,
      total_costo_unitarios=total_costo_unitarios,
      total_precio_unitarios=total_precio_unitarios,
      total_ganancia_inventario=total_ganancia_inventario,
      fecha_stock_desde=fecha_stock_desde,
      fecha_stock_hasta=fecha_stock_hasta,
      movimientos_stock=movimientos_stock,
      reporte_stock_abierto=reporte_stock_abierto,
      puede_editar_inventario=rol in ['admin_sistema', 'administrador', 'gerente_general'],
  )


@app.route('/inventario/editar/<int:id>', methods=['GET', 'POST'])
def editar_producto(id):
  if session.get('rol') not in ['admin_sistema', 'administrador', 'gerente_general']:
    flash('⚠️ Sin permisos.', 'danger')
    return redirect(url_for('index'))

  producto = Producto.query.get_or_404(id)
  if request.method == 'POST':
    codigo_barras = request.form.get('codigo_barras', '').strip()
    if not codigo_barras:
      flash('❌ El código de barras no puede quedar vacío.', 'danger')
      return redirect(url_for('editar_producto', id=producto.id))
    codigo_existente = Producto.query.filter_by(
        codigo_barras=codigo_barras
    ).first()
    if codigo_existente and codigo_existente.id != producto.id:
      flash('❌ Ese código de barras ya está asignado a otro producto.', 'danger')
      return redirect(url_for('editar_producto', id=producto.id))

    stock_anterior = float(producto.stock)
    producto.codigo_barras = codigo_barras
    producto.nombre = request.form.get('nombre')
    producto.precio_venta = float(request.form.get('precio_venta'))
    producto.costo = float(request.form.get('costo'))
    producto.stock = float(request.form.get('stock'))
    diferencia_stock = float(producto.stock) - stock_anterior
    if diferencia_stock:
      db.session.add(MovimientoStock(
          producto_id=producto.id,
          codigo_barras=producto.codigo_barras,
          producto=producto.nombre,
          tipo='ajuste',
          cantidad=diferencia_stock,
          stock_anterior=stock_anterior,
          stock_nuevo=float(producto.stock),
          motivo='Ajuste manual de inventario',
          usuario=session['username'],
      ))

    if 'imagen' in request.files:
      file = request.files['imagen']
      if file.filename != '':
        filename = secure_filename(file.filename)
        file.save(os.path.join(app.config['UPLOAD_FOLDER'], filename))
        producto.imagen = filename

    db.session.commit()
    flash('✅ Producto actualizado.', 'success')
    return redirect(url_for('inventario'))

  return render_template('editar_producto.html', producto=producto)


def eliminar_producto_con_baja(producto, usuario, motivo):
  stock_actual = float(producto.stock)
  if stock_actual:
    db.session.add(MovimientoStock(
        producto_id=producto.id,
        codigo_barras=producto.codigo_barras,
        producto=producto.nombre,
        tipo='baja',
        cantidad=-stock_actual,
        stock_anterior=stock_actual,
        stock_nuevo=0,
        motivo=motivo,
        usuario=usuario,
    ))
  db.session.delete(producto)


@app.route('/inventario/eliminar/<int:id>')
def eliminar_producto(id):
  flash('⚠️ Eliminar un producto requiere autorización de Soporte. Usa "Solicitar borrado".', 'warning')
  return redirect(url_for('inventario'))


@app.route('/inventario/<int:id>/solicitar-eliminacion', methods=['POST'])
def solicitar_eliminacion_producto(id):
  if 'user_id' not in session:
    return redirect(url_for('login'))
  if session.get('rol') not in ['admin_sistema', 'administrador', 'gerente_general']:
    flash('⚠️ No tienes permiso para solicitar la eliminación de productos.', 'danger')
    return redirect(url_for('inventario'))
  producto = db.session.get(Producto, id)
  if not producto:
    flash('❌ El producto no existe.', 'danger')
    return redirect(url_for('inventario'))
  motivo = request.form.get('motivo', '').strip()
  if not motivo or len(motivo) > 1500:
    flash('❌ Indica el motivo de la eliminación (hasta 1500 caracteres).', 'danger')
    return redirect(url_for('inventario'))
  pendiente = SolicitudAnulacion.query.filter_by(
      tipo_objeto='producto', objeto_id=id, estado='pendiente'
  ).first()
  if pendiente:
    flash('ℹ️ Ya existe una solicitud pendiente para eliminar este producto.', 'info')
    return redirect(url_for('inventario'))
  db.session.add(SolicitudAnulacion(
      tipo_objeto='producto',
      objeto_id=id,
      solicitante=session['username'],
      motivo=f'Eliminar producto "{producto.nombre}" ({producto.codigo_barras}): {motivo}',
  ))
  db.session.commit()
  flash('✅ Solicitud de eliminación enviada a Soporte para autorización.', 'success')
  return redirect(url_for('inventario'))



def _redirigir_reportes(form):
  desde = form.get('fecha_reporte', '').strip()
  hasta = form.get('fecha_hasta', '').strip() or desde
  if desde:
    return redirect(url_for('reportes', desde=desde, hasta=hasta))
  return redirect(url_for('reportes'))


@app.route('/reportes')
def reportes():
  if session.get('rol') not in ['admin_sistema', 'administrador', 'gerente_general', 'cajero']:
    flash('⚠️ Sección restringida.', 'danger')
    return redirect(url_for('caja'))

  hoy_py = obtener_ahora_py().date()
  desde_str = request.args.get('desde', '').strip()
  hasta_str = request.args.get('hasta', '').strip()
  fecha_str = request.args.get('fecha', '').strip()  # compatibilidad con enlaces antiguos
  if not desde_str and fecha_str:
    desde_str = hasta_str = fecha_str
  try:
    fecha_reporte = datetime.strptime(desde_str, '%Y-%m-%d').date() if desde_str else hoy_py
    fecha_hasta = datetime.strptime(hasta_str, '%Y-%m-%d').date() if hasta_str else fecha_reporte
  except ValueError:
    flash('⚠️ Fecha inválida; se muestran los movimientos de hoy.', 'warning')
    fecha_reporte = fecha_hasta = hoy_py
  if fecha_hasta < fecha_reporte:
    fecha_reporte, fecha_hasta = fecha_hasta, fecha_reporte
  if (fecha_hasta - fecha_reporte).days > 730:
    flash('⚠️ El rango máximo es de 2 años; se ajustó la fecha final.', 'warning')
    fecha_hasta = fecha_reporte + timedelta(days=730)

  mes_productos_str = request.args.get('mes_productos', '').strip()
  try:
    mes_productos_fecha = (
        datetime.strptime(mes_productos_str, '%Y-%m').date()
        if mes_productos_str else hoy_py
    )
  except ValueError:
    flash('Mes invalido para el ranking; se muestra el mes actual.', 'warning')
    mes_productos_fecha = hoy_py
  inicio_mes_productos = mes_productos_fecha.replace(day=1)
  fin_mes_productos = (
      inicio_mes_productos.replace(year=inicio_mes_productos.year + 1, month=1)
      if inicio_mes_productos.month == 12
      else inicio_mes_productos.replace(month=inicio_mes_productos.month + 1)
  )
  inicio_mes_productos_dt = datetime.combine(
      inicio_mes_productos, datetime.min.time()
  )
  fin_mes_productos_dt = datetime.combine(
      fin_mes_productos, datetime.min.time()
  )
  nombres_meses_productos = [
      'enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio',
      'julio', 'agosto', 'septiembre', 'octubre', 'noviembre', 'diciembre',
  ]
  mes_productos_texto = (
      f"{nombres_meses_productos[inicio_mes_productos.month - 1]} "
      f"{inicio_mes_productos.year}"
  )
  filas_productos_mas_vendidos = db.session.query(
      Producto.nombre.label('nombre'),
      Producto.codigo_barras.label('codigo_barras'),
      db.func.sum(DetalleVenta.cantidad).label('cantidad_vendida'),
      db.func.count(db.func.distinct(DetalleVenta.venta_id)).label('tickets'),
  ).join(
      DetalleVenta, DetalleVenta.producto_id == Producto.id
  ).join(
      Venta, Venta.id == DetalleVenta.venta_id
  ).filter(
      Venta.fecha >= inicio_mes_productos_dt,
      Venta.fecha < fin_mes_productos_dt,
      Venta.estado == 'activa',
  ).group_by(
      Producto.id, Producto.nombre, Producto.codigo_barras
  ).order_by(
      db.func.sum(DetalleVenta.cantidad).desc(), Producto.nombre.asc()
  ).limit(10).all()
  productos_mas_vendidos = [{
      'nombre': fila.nombre,
      'codigo_barras': fila.codigo_barras,
      'cantidad': fila.cantidad_vendida,
      'tickets': fila.tickets,
  } for fila in filas_productos_mas_vendidos]

  ticket_filtro = request.args.get('ticket', '').strip()
  ticket_id = None
  if ticket_filtro:
    if (
        not ticket_filtro.isascii()
        or not ticket_filtro.isdecimal()
        or len(ticket_filtro) > 10
        or not 1 <= int(ticket_filtro) <= 2147483647
    ):
      flash('⚠️ El número de ticket debe ser un número entero positivo válido.', 'warning')
      ticket_filtro = ''
    else:
      ticket_id = int(ticket_filtro)

  inicio_dia = datetime.combine(fecha_reporte, datetime.min.time())
  fin_dia = datetime.combine(fecha_hasta, datetime.min.time()) + timedelta(days=1)
  if ticket_id:
    ventas = Venta.query.filter_by(id=ticket_id).all()
  else:
    ventas = Venta.query.filter(
        Venta.fecha >= inicio_dia,
        Venta.fecha < fin_dia,
    ).order_by(Venta.fecha.desc()).all()
  ids_ventas_reporte = [venta.id for venta in ventas]
  historial_metodos_pago = {}
  if ids_ventas_reporte:
    cambios_metodo_pago = AuditoriaMetodoPago.query.filter(
        AuditoriaMetodoPago.venta_id.in_(ids_ventas_reporte)
    ).order_by(AuditoriaMetodoPago.fecha.desc(), AuditoriaMetodoPago.id.desc()).all()
    for cambio in cambios_metodo_pago:
      historial_metodos_pago.setdefault(cambio.venta_id, []).append(cambio)
  ids_ventas_con_detalle = set(
      venta_id
      for (venta_id,) in db.session.query(
          DetalleVenta.venta_id
      ).filter(
          DetalleVenta.venta_id.in_(ids_ventas_reporte)
      ).distinct().all()
  ) if ids_ventas_reporte else set()
  ventas_sin_detalle = set(ids_ventas_reporte) - ids_ventas_con_detalle
  movimientos_caja = MovimientoCaja.query.filter(
      MovimientoCaja.fecha >= inicio_dia,
      MovimientoCaja.fecha < fin_dia,
  ).order_by(MovimientoCaja.fecha.desc()).all()
  ventas_activas = [venta for venta in ventas if venta.estado == 'activa']
  movimientos_caja_activos = [
      movimiento for movimiento in movimientos_caja
      if movimiento.estado == 'activo'
  ]
  total_recaudado = sum(float(v.total) for v in ventas_activas)
  total_costos = sum(float(v.costo_total) for v in ventas_activas)
  margen_bruto = total_recaudado - total_costos
  gastos_operativos = [
      movimiento for movimiento in movimientos_caja_activos
      if movimiento.tipo == 'egreso'
      and movimiento.concepto.startswith(PREFIJO_GASTO_ADMIN)
  ]
  total_gastos_operativos = sum(float(movimiento.monto) for movimiento in gastos_operativos)
  ganancia_neta = margen_bruto - total_gastos_operativos
  porcentaje_margen_neto = (
      ganancia_neta / total_recaudado * 100 if total_recaudado else 0
  )

  total_efectivo = sum(
      float(v.total) if v.metodo_pago == 'Efectivo'
      else float(v.monto_efectivo or 0)
      for v in ventas_activas
      if v.metodo_pago in {'Efectivo', 'Efectivo + Tarjeta / QR'}
  )
  total_tarjeta = sum(
      float(v.total) if v.metodo_pago == 'Tarjeta / QR'
      else float(v.monto_tarjeta or 0)
      for v in ventas_activas
      if v.metodo_pago in {'Tarjeta / QR', 'Efectivo + Tarjeta / QR'}
  )
  total_fiado = sum(float(v.total) for v in ventas_activas if v.metodo_pago == 'Fiado')
  ventas_consumo = [
      venta for venta in ventas_activas if venta.metodo_pago == 'P/CONSUMO'
  ]
  total_consumo = sum(float(venta.total) for venta in ventas_consumo)

  ventas_fiadas = Venta.query.filter(
      Venta.metodo_pago == 'Fiado',
      Venta.estado == 'activa',
  ).order_by(Venta.fecha_pago_fiado.asc(), Venta.fecha.asc()).all()
  ids_ventas_fiadas = [venta.id for venta in ventas_fiadas]
  pagos_por_venta = {}
  cantidades_por_venta = {}
  if ids_ventas_fiadas:
    pagos = db.session.query(
        PagoFiado.venta_id,
        db.func.sum(PagoFiado.monto),
  ).join(
        MovimientoCaja, PagoFiado.movimiento_caja_id == MovimientoCaja.id
  ).filter(
        PagoFiado.venta_id.in_(ids_ventas_fiadas),
        MovimientoCaja.estado == 'activo',
  ).group_by(PagoFiado.venta_id).all()
    pagos_por_venta = {venta_id: Decimal(monto) for venta_id, monto in pagos}

    detalles_fiados = db.session.query(
        DetalleVenta.venta_id,
        DetalleVenta.cantidad,
        Producto.nombre,
    ).outerjoin(
        Producto, DetalleVenta.producto_id == Producto.id
    ).filter(
        DetalleVenta.venta_id.in_(ids_ventas_fiadas)
    ).all()
    for venta_id, cantidad, nombre_producto in detalles_fiados:
      if venta_id not in cantidades_por_venta:
        cantidades_por_venta[venta_id] = {'total': 0.0, 'articulos': []}
      cantidades_por_venta[venta_id]['total'] += float(cantidad)
      cantidades_por_venta[venta_id]['articulos'].append(
          f'{cantidad:g} x {nombre_producto or "Producto eliminado"}'
      )

  hoy = obtener_ahora_py().date()
  cuentas_fiado = {}
  for venta in ventas_fiadas:
    pagado = pagos_por_venta.get(venta.id, Decimal('0'))
    saldo = Decimal(venta.total) - pagado
    if saldo <= 0:
      continue
    nombre_cliente = (venta.cliente or 'Cliente sin nombre').strip()
    clave_cliente = (nombre_cliente.casefold(), (venta.documento or '').strip())
    cuenta = cuentas_fiado.setdefault(clave_cliente, {
        'cliente': nombre_cliente,
        'documento': venta.documento,
        'ventas': [],
        'total_ventas': Decimal('0'),
        'total_pagado': Decimal('0'),
        'saldo_total': Decimal('0'),
        'vence_hoy': False,
        'vencida': False,
    })
    fecha_pago = venta.fecha_pago_fiado
    estado_pago = (
        'Sin fecha' if not fecha_pago
        else 'Vencido' if fecha_pago < hoy
        else 'Vence hoy' if fecha_pago == hoy
        else 'Pendiente'
    )
    cuenta['vence_hoy'] = cuenta['vence_hoy'] or estado_pago == 'Vence hoy'
    cuenta['vencida'] = cuenta['vencida'] or estado_pago == 'Vencido'
    cantidades = cantidades_por_venta.get(venta.id, {'total': 0.0, 'articulos': []})
    cuenta['total_ventas'] += Decimal(venta.total)
    cuenta['total_pagado'] += pagado
    cuenta['saldo_total'] += saldo
    cuenta['ventas'].append({
        'venta': venta,
        'pagado': pagado,
        'saldo': saldo,
        'estado_pago': estado_pago,
        'cantidad_total': cantidades['total'],
        'articulos': cantidades['articulos'],
    })
  cuentas_fiado = sorted(
      cuentas_fiado.values(),
      key=lambda cuenta: (
          not cuenta['vencida'],
          not cuenta['vence_hoy'],
          min(
              (item['venta'].fecha_pago_fiado or datetime.max.date())
              for item in cuenta['ventas']
          ),
          cuenta['cliente'].casefold(),
      ),
  )
  total_deuda_fiado = sum(
      (cuenta['saldo_total'] for cuenta in cuentas_fiado),
      Decimal('0'),
  )
  cantidad_fiados_vencidos = sum(
      sum(item['estado_pago'] == 'Vencido' for item in cuenta['ventas'])
      for cuenta in cuentas_fiado
  )
  cantidad_fiados_hoy = sum(
      sum(item['estado_pago'] == 'Vence hoy' for item in cuenta['ventas'])
      for cuenta in cuentas_fiado
  )

  botellas_pendientes = db.session.query(
      BotellaPendiente, Venta
  ).join(
      Venta, BotellaPendiente.venta_id == Venta.id
  ).filter(
      Venta.estado == 'activa',
      BotellaPendiente.cantidad > BotellaPendiente.devueltas,
  ).order_by(
      BotellaPendiente.fecha.asc(),
  ).all()
  total_botellas_pendientes = sum(
      (
          Decimal(pendiente.cantidad) - Decimal(pendiente.devueltas)
          for pendiente, _venta in botellas_pendientes
      ),
      Decimal('0'),
  )

  total_ingresos_caja = sum(
      float(m.monto) for m in movimientos_caja_activos
      if m.tipo == 'ingreso' and m.medio_pago in (None, 'efectivo')
  )
  total_egresos_caja = sum(
      float(m.monto) for m in movimientos_caja_activos
      if m.tipo == 'egreso' and m.medio_pago in (None, 'efectivo')
  )
  balance_caja = total_efectivo + total_ingresos_caja - total_egresos_caja

  # ---- Textos del período y atajos ----
  if fecha_reporte == fecha_hasta:
    periodo_texto = fecha_reporte.strftime('%d/%m/%Y')
  else:
    periodo_texto = f"{fecha_reporte.strftime('%d/%m/%Y')} al {fecha_hasta.strftime('%d/%m/%Y')}"
  primer_dia_mes = hoy_py.replace(day=1)
  mes_ant_fin = primer_dia_mes - timedelta(days=1)
  mes_ant_ini = mes_ant_fin.replace(day=1)
  atajos = {
      'hoy': url_for('reportes', desde=hoy_py.isoformat(), hasta=hoy_py.isoformat()),
      'mes_actual': url_for('reportes', desde=primer_dia_mes.isoformat(), hasta=hoy_py.isoformat()),
      'mes_anterior': url_for('reportes', desde=mes_ant_ini.isoformat(), hasta=mes_ant_fin.isoformat()),
      'ultimos_30': url_for('reportes', desde=(hoy_py - timedelta(days=29)).isoformat(), hasta=hoy_py.isoformat()),
  }

  return render_template(
      'reportes.html',
      ventas=ventas,
      historial_metodos_pago=historial_metodos_pago,
      total_recaudado=total_recaudado,
      margen_bruto=margen_bruto,
      total_gastos_operativos=total_gastos_operativos,
      ganancia_neta=ganancia_neta,
      porcentaje_margen_neto=porcentaje_margen_neto,
      total_efectivo=total_efectivo,
      total_tarjeta=total_tarjeta,
      total_fiado=total_fiado,
      ventas_consumo=ventas_consumo,
      total_consumo=total_consumo,
      productos_mas_vendidos=productos_mas_vendidos,
      mes_productos=mes_productos_fecha.strftime('%Y-%m'),
      mes_productos_texto=mes_productos_texto,
      puede_editar_reportes=session.get('rol') in ['admin_sistema', 'administrador', 'gerente_general'],
      cuentas_fiado=cuentas_fiado,
      total_deuda_fiado=total_deuda_fiado,
      fecha_hoy_fiado=hoy,
      cantidad_fiados_vencidos=cantidad_fiados_vencidos,
      cantidad_fiados_hoy=cantidad_fiados_hoy,
      botellas_pendientes=botellas_pendientes,
      total_botellas_pendientes=total_botellas_pendientes,
      fecha_reporte=fecha_reporte,
      fecha_hasta=fecha_hasta,
      periodo_texto=periodo_texto,
      atajos=atajos,
      ticket_filtro=ticket_filtro,
      ventas_sin_detalle=ventas_sin_detalle,
      solicitudes_anulacion=solicitudes_anulacion_para(
          ventas, movimientos_caja
      ),
      anulaciones_directas_disponibles=anulaciones_directas_disponibles(
          ventas, movimientos_caja
      ),
      movimientos_caja=movimientos_caja,
      total_ingresos_caja=total_ingresos_caja,
      total_egresos_caja=total_egresos_caja,
      balance_caja=balance_caja,
  )


def _supabase_storage_headers(api_key, content_type=None):
  """Headers compatibles con claves sb_secret_* y claves JWT antiguas."""
  headers = {'apikey': api_key}
  if api_key and not api_key.startswith(('sb_secret_', 'sb_publishable_')):
    headers['Authorization'] = f'Bearer {api_key}'
  if content_type:
    headers['Content-Type'] = content_type
  return headers


def _supabase_response_error(respuesta):
  """Incluye status y cuerpo del rechazo sin registrar la clave secreta."""
  detalle = (getattr(respuesta, 'text', '') or '').strip()
  if not detalle:
    detalle = 'sin detalle en la respuesta'
  return f'status_code={respuesta.status_code}; detalle={detalle[:500]}'


def _guardar_comprobante_local(contenido, extension, motivo='fallback'):
  """Guarda el comprobante con un nombre generado, nunca con el nombre del usuario."""
  try:
    os.makedirs(COMPROBANTES_LOCAL_DIR, exist_ok=True)
    nombre = f"{obtener_ahora_py().strftime('%Y%m%d%H%M%S')}-{secrets.token_urlsafe(12)}{extension}"
    destino = os.path.join(COMPROBANTES_LOCAL_DIR, nombre)
    with open(destino, 'wb') as salida:
      salida.write(contenido)
    referencia = f'local://{nombre}'
    app.logger.warning('Comprobante guardado localmente: origen=%s referencia=%s', motivo, referencia)
    return referencia
  except Exception as exc:
    app.logger.exception('No se pudo guardar el comprobante localmente: %s', exc)
    return None


def subir_comprobante_raspaganamas(archivo):
  """Sube un comprobante a Storage y devuelve su URL pública; nunca propaga errores."""
  if not archivo or not getattr(archivo, 'filename', ''):
    return None, None
  extension = os.path.splitext(archivo.filename)[1].lower()
  tipos = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.webp': 'image/webp', '.pdf': 'application/pdf'}
  if extension not in tipos:
    return None, 'El comprobante debe ser JPG, PNG, WEBP o PDF.'
  base_url = os.environ.get('SUPABASE_URL', '').strip().rstrip('/')
  api_key = (os.environ.get('SUPABASE_SERVICE_ROLE_KEY', '').strip()
             or os.environ.get('SUPABASE_KEY', '').strip())
  bucket = os.environ.get('SUPABASE_BUCKET', 'comprobantes').strip().strip('/') or 'comprobantes'
  if (not base_url or base_url.lower() == 'none'
      or not base_url.startswith(('https://', 'http://')) or not api_key):
    try:
      contenido_local = archivo.read(5 * 1024 * 1024 + 1)
    except Exception:
      contenido_local = b''
    if contenido_local and len(contenido_local) <= 5 * 1024 * 1024:
      return _guardar_comprobante_local(contenido_local, extension, 'Storage no configurado'), None
    return None, None
  try:
    contenido = archivo.read(5 * 1024 * 1024 + 1)
    if len(contenido) > 5 * 1024 * 1024:
      return None, 'El comprobante no puede superar los 5 MB.'
    ruta = f"pedidos/{obtener_ahora_py().strftime('%Y%m%d%H%M%S')}-{secrets.token_urlsafe(8)}{extension}"
    respuesta = requests.post(
        f'{base_url}/storage/v1/object/{bucket}/{ruta}',
        data=contenido,
        headers={**_supabase_storage_headers(api_key, tipos[extension]), 'x-upsert': 'false'},
        timeout=15,
    )
    if respuesta.status_code not in (200, 201):
      detalle = _supabase_response_error(respuesta)
      app.logger.warning('Supabase Storage rechazó la subida: %s', detalle)
      return _guardar_comprobante_local(contenido, extension, 'rechazo de Storage'), None
    url_firmada = None
    error_firma = 'status_code=0; detalle=Supabase no devolvió una URL firmada'
    try:
      firmada = requests.post(
          f'{base_url}/storage/v1/object/sign/{bucket}/{ruta}',
          json={'expiresIn': 604800},
          headers=_supabase_storage_headers(api_key, 'application/json'),
          timeout=15,
      )
      if firmada.status_code in (200, 201):
        datos_firmada = firmada.json()
        url_firmada = datos_firmada.get('signedURL') or datos_firmada.get('signedUrl')
        if isinstance(url_firmada, str) and url_firmada.startswith('/'):
          url_firmada = f'{base_url}{url_firmada}'
        if not isinstance(url_firmada, str) or not url_firmada.startswith(('https://', 'http://')):
          error_firma = _supabase_response_error(firmada)
          url_firmada = None
      else:
        error_firma = _supabase_response_error(firmada)
    except requests.RequestException as exc:
      error_firma = f'error={type(exc).__name__}: {str(exc)[:240]}'
      url_firmada = None
    except Exception as exc:
      error_firma = f'error={type(exc).__name__}: {str(exc)[:240]}'
      url_firmada = None
    if url_firmada:
      return url_firmada, None
    url_publica = f'{base_url}/storage/v1/object/public/{bucket}/{ruta}'
    error_publico = 'status_code=0; detalle=respuesta pública no accesible'
    try:
      with requests.get(url_publica, headers={'Range': 'bytes=0-0'}, timeout=10, stream=True) as comprobacion:
        if comprobacion.status_code in (200, 206):
          return url_publica, None
        error_publico = _supabase_response_error(comprobacion)
    except requests.RequestException as exc:
      error_publico = f'error={type(exc).__name__}: {str(exc)[:240]}'
    except Exception as exc:
      error_publico = f'error={type(exc).__name__}: {str(exc)[:240]}'
    app.logger.warning(
      'Storage no devolvió URL accesible; se usará copia local: firma=%s público=%s',
      error_firma, error_publico,
    )
    return _guardar_comprobante_local(contenido, extension, 'URL Storage no accesible'), None
  except requests.RequestException as exc:
    detalle = f'error={type(exc).__name__}: {str(exc)[:240]}'
    app.logger.exception('Error de red subiendo comprobante a Supabase Storage')
    if 'contenido' in locals() and contenido:
      return _guardar_comprobante_local(contenido, extension, 'error de red de Storage'), None
    return None, None
  except Exception as exc:
    detalle = f'error={type(exc).__name__}: {str(exc)[:240]}'
    app.logger.exception('Error inesperado subiendo comprobante a Supabase Storage')
    if 'contenido' in locals() and contenido:
      return _guardar_comprobante_local(contenido, extension, 'error inesperado de Storage'), None
    return None, None


def listar_pedidos_raspaganamas():
  """Consulta las ventas del vendedor y devuelve una lista segura para la vista."""
  base_url = os.environ.get('RASPAGANAMAS_URL', '').strip().rstrip('/')
  api_key = os.environ.get('RASPAGANAMAS_API_KEY', '').strip()
  if not base_url or not api_key:
    return []

  try:
    solicitud = Request(
        f'{base_url}/api/vendedor/pedidos?vendedor=despensa_thiago',
        headers={'X-Api-Key': api_key, 'Accept': 'application/json'},
        method='GET',
    )
    with urlopen(solicitud, timeout=10) as respuesta:
      datos = json.loads(respuesta.read().decode('utf-8'))
    if isinstance(datos, dict):
      datos = datos.get('pedidos', datos.get('data', []))
    if not isinstance(datos, list):
      return []
    campos = ('codigo', 'cliente', 'cantidad', 'importe', 'estado', 'enlace', 'comprobante_url')
    return [
        {
            **{campo: pedido.get(campo) for campo in campos},
            'comprobante_url': (
                pedido.get('comprobante_url')
                if isinstance(pedido.get('comprobante_url'), str)
                and pedido.get('comprobante_url').strip().lower().startswith(('https://', 'http://'))
                and pedido.get('comprobante_url').strip().lower() != 'none'
                else None
            ),
        }
        for pedido in datos
        if isinstance(pedido, dict)
    ]
  except Exception:
    return []


@app.route('/raspaganamas')
def raspaganamas_pagina():
  if not session.get('user_id'):
    return redirect(url_for('login'))
  codigo = request.args.get('codigo', '').strip()
  mensaje = request.args.get('mensaje')
  estado = None
  if codigo:
    try:
      estado = estado_pedido(codigo)
    except RaspaganamasError as e:
      mensaje = str(e)
  ventas_realizadas = listar_pedidos_raspaganamas()
  return render_template(
      'raspaganamas.html',
      codigo=codigo,
      estado=estado,
      mensaje=mensaje,
      ventas_realizadas=ventas_realizadas,
  )


@app.route('/raspaganamas/pedidos/<codigo>/comprobante', methods=['POST'])
def raspaganamas_adjuntar_comprobante(codigo):
  if not session.get('user_id'):
    return redirect(url_for('login'))
  comprobante_url, error = subir_comprobante_raspaganamas(request.files.get('comprobante'))
  if error:
    return redirect(url_for('raspaganamas_pagina', mensaje=error))
  try:
    adjuntar_comprobante(codigo, comprobante_url)
  except RaspaganamasError as e:
    return redirect(url_for('raspaganamas_pagina', mensaje=str(e)))
  return redirect(url_for('raspaganamas_pagina', mensaje='Comprobante adjuntado al pedido.'))


@app.route('/raspaganamas/pedidos/<codigo>/confirmar', methods=['POST'])
def raspaganamas_confirmar_pedido(codigo):
  if not session.get('user_id'):
    return redirect(url_for('login'))
  referencia = request.form.get('referencia', '').strip()
  if not referencia:
    return redirect(url_for('raspaganamas_pagina', mensaje='Indica la referencia de la transferencia.'))
  try:
    confirmar_pedido(codigo, referencia, vendedor='despensa_thiago')
  except RaspaganamasError as e:
    return redirect(url_for('raspaganamas_pagina', mensaje=str(e)))
  return redirect(url_for('raspaganamas_pagina', mensaje='Pedido confirmado y enlace del juego habilitado.'))


@app.route('/raspaganamas/vender', methods=['POST'])
def raspaganamas_vender():
  if not session.get('user_id'):
    return redirect(url_for('login'))
  try:
    cantidad = int(request.form.get('cantidad', '0') or 0)
    comprobante_url, comprobante_error = subir_comprobante_raspaganamas(request.files.get('comprobante'))
    codigo = crear_pedido(
      vendedor="despensa_thiago",
      cliente=request.form.get('cliente', '').strip(),
      contacto=request.form.get('contacto', '').strip(),
      cantidad=cantidad,
      producto=request.form.get('producto', 'raspadita'),
      comprobante_url=comprobante_url,
    )
  except (RaspaganamasError, ValueError) as e:
    return redirect(url_for('raspaganamas_pagina', mensaje=str(e)))
  mensaje = 'Pedido creado. Confirma la transferencia para habilitar el enlace.'
  if comprobante_error:
    mensaje += f' {comprobante_error}'
  return redirect(url_for(
    'raspaganamas_pagina',
    codigo=codigo,
    mensaje=mensaje,
  ))


if __name__ == '__main__':
  app.run(host='0.0.0.0', port=5000, debug=True)
