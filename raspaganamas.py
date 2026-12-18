"""
Conexión de la despensa con RASPAGANAMAS.PY.

Variables de entorno (en Render, servicio despensa_thiago):
    RASPAGANAMAS_URL      = https://raspaganamas.onrender.com
    RASPAGANAMAS_API_KEY  = la misma clave que API_KEY_VENDEDOR en RASPAGANAMAS
"""
import os
from urllib.parse import quote

import requests

TIMEOUT = 20


def _url_base():
    # Se lee en cada llamada, para que funcione aunque load_dotenv() se ejecute después del import
    return os.environ.get("RASPAGANAMAS_URL", "https://raspaganamas.onrender.com").rstrip("/")


def _comprobante_valido(url):
    valor = str(url or "").strip()
    return valor if valor.startswith(("https://", "http://")) and valor.lower() != "none" else None


class RaspaganamasError(Exception):
    """Error que se muestra al usuario de la despensa."""


def _cabeceras():
    clave = os.environ.get("RASPAGANAMAS_API_KEY", "").strip()
    if not clave:
        raise RaspaganamasError("Falta la variable RASPAGANAMAS_API_KEY en el servidor.")
    return {"X-Api-Key": clave, "Content-Type": "application/json"}


def _json_seguro(respuesta):
    try:
        return respuesta.json()
    except ValueError:
        return {}


def crear_pedido(vendedor, cliente, contacto, cantidad, producto="raspadita", comprobante_url=None):
    """
    Crea el pedido en RASPAGANAMAS. Queda pendiente de pago.
    Devuelve el código del pedido (guárdalo en la venta).
    El enlace del juego solo se habilita cuando confirmas la transferencia.
    """
    try:
        r = requests.post(
            f"{_url_base()}/api/vendedor/pedidos",
            json={
                "vendedor": vendedor,
                "producto": producto,
                "cantidad": int(cantidad),
                "cliente": cliente,
                "contacto": contacto,
                "comprobante_url": comprobante_url,
            },
            headers=_cabeceras(),
            timeout=TIMEOUT,
        )
    except requests.RequestException as e:
        raise RaspaganamasError("No se pudo conectar con RASPAGANAMAS.") from e

    datos = _json_seguro(r)
    if r.status_code != 200:
        raise RaspaganamasError(datos.get("error", f"RASPAGANAMAS respondió con error {r.status_code}."))
    codigo = datos.get("codigo")
    if not codigo:
        raise RaspaganamasError("RASPAGANAMAS no devolvió el código del pedido.")
    return codigo


def adjuntar_comprobante(codigo, comprobante_url):
    try:
        r = requests.put(
            f"{_url_base()}/api/vendedor/pedidos/{quote(codigo, safe='')}/comprobante",
            json={"comprobante_url": comprobante_url},
            headers=_cabeceras(),
            timeout=TIMEOUT,
        )
    except requests.RequestException as e:
        raise RaspaganamasError("No se pudo conectar con RASPAGANAMAS.") from e
    datos = _json_seguro(r)
    if r.status_code != 200:
        raise RaspaganamasError(datos.get("error", "No se pudo adjuntar el comprobante."))
    return datos


def confirmar_pedido(codigo, referencia, vendedor="despensa_thiago"):
    try:
        r = requests.post(
            f"{_url_base()}/api/vendedor/pedidos/{quote(codigo, safe='')}/confirmar",
            json={"vendedor": vendedor, "referencia": referencia},
            headers=_cabeceras(),
            timeout=TIMEOUT,
        )
    except requests.RequestException as e:
        raise RaspaganamasError("No se pudo conectar con RASPAGANAMAS.") from e
    datos = _json_seguro(r)
    if r.status_code != 200:
        raise RaspaganamasError(datos.get("error", "No se pudo confirmar el pedido."))
    return datos


def estado_pedido(codigo):
    """
    Devuelve un diccionario con 'codigo', 'estado' y 'enlace'.
    estado: 'pendiente', 'pagado' o 'anulado'.
    enlace: solo viene cuando el pago está confirmado; si no, es None.
    """
    try:
        r = requests.get(
            f"{_url_base()}/api/vendedor/pedidos/{codigo}",
            headers=_cabeceras(),
            timeout=TIMEOUT,
        )
    except requests.RequestException as e:
        raise RaspaganamasError("No se pudo conectar con RASPAGANAMAS.") from e

    if r.status_code == 404:
        raise RaspaganamasError("RASPAGANAMAS no encontró ese pedido.")
    if r.status_code != 200:
        raise RaspaganamasError(f"No se pudo consultar el pedido ({r.status_code}).")
    datos = _json_seguro(r)
    if isinstance(datos, dict):
        datos["comprobante_url"] = _comprobante_valido(datos.get("comprobante_url"))
    return datos
