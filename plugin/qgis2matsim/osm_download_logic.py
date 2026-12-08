"""Lógica pura de la descarga directa de OSM con OSMnx (Hito 15).

Sin Qt, sin PyQGIS y **sin importar osmnx**: el paquete es pesado (arrastra
geopandas, shapely y networkx) y el plugin debe cargar sin él. Este módulo
solo clasifica los errores de la descarga en mensajes accionables y genera
nombres de archivo seguros; el import perezoso de OSMnx vive en
`osm_download.py` (dentro de ``run()``, en el hilo de la tarea).
"""

from __future__ import annotations

import re
import unicodedata

#: Prefijo del `.osm.xml` descargado: ``<carpeta>/osm_descargado_<slug>.osm.xml``.
DOWNLOAD_PREFIX = "osm_descargado_"

#: Marcas de que OSMnx no está instalado (ImportError del import perezoso).
_IMPORT_MARKERS = (
    "no module named osmnx",
    "no module named 'osmnx'",
    "no module named \"osmnx\"",
    "import of osmnx halted",
)

#: Códigos HTTP de Overpass: el servidor existe pero no respondió.
_OVERPASS_HTTP_MARKERS = (" 502", " 504", "http 502", "http 504",
                          "bad gateway", "gateway timeout")

#: Señales de red/proxy/TLS (se buscan en minúsculas).
_NETWORK_MARKERS = (
    "connection", "getaddrinfo", "name or service", "name resolution",
    "timeout", "timed out", "max retries", "ssl:", "ssl error",
    "certificate_verify_failed", "proxy", "network is unreachable",
    "connection aborted", "connection reset", "internet")

#: Overpass caído o saturado (sin código HTTP explícito).
_OVERPASS_MARKERS = ("overpass",)

#: `InsufficientResponseError` de OSMnx por LUGAR: el geocoder no devolvió
#: nada para el nombre (típico de un place mal escrito). Mensaje REAL de
#: OSMnx 2.x: «Nominatim geocoder returned 0 results for query ...».
_PLACE_MARKERS = ("nominatim", "geocoder returned 0 results")

#: `InsufficientResponseError` de OSMnx por GRAFO vacío: Overpass respondió
#: pero sin elementos para esa área/tipo de red. Mensaje REAL de OSMnx 2.x:
#: «No data elements in server response: ...».
_NODATA_MARKERS = ("no data elements", "too few results", "empty response")

#: Área excesiva: el polígono/extensión no cabe en una consulta razonable.
_AREA_MARKERS = (
    "large area", "area too large", "too much area", "area is too")

#: Geometría del polígono inválida.
_POLYGON_MARKERS = (
    "invalid", "empty", "self-intersect", "self intersect", "non-simple",
    "non simple", "not a polygon", "not a valid")

_NETWORK_MESSAGE = (
    "Sin conexión a internet (o un proxy bloquea la descarga): revisa la "
    "red y vuelve a intentarlo.")
_OVERPASS_MESSAGE = (
    "El servidor de Overpass no respondió: reintenta en unos minutos.")
_AREA_MESSAGE = (
    "El área es demasiado grande: acota el polígono o la extensión y vuelve "
    "a intentarlo.")
_POLYGON_MESSAGE = (
    "El polígono no es válido: revisa la geometría (autointersecciones o "
    "vértices duplicados) y vuelve a intentarlo.")
_PLACE_MESSAGE = (
    "No se encontró el lugar indicado: revisa el nombre (p. ej. «Rosario, "
    "Santa Fe, Argentina») o usa la extensión del mapa / la capa de "
    "polígono.")
_NODATA_MESSAGE = (
    "OSMnx no obtuvo datos para esa área: comprueba que hay vías en la zona "
    "elegida y vuelve a intentarlo (o acota el área).")
_IMPORT_MESSAGE = (
    "OSMnx no está instalado: usa «Instalar OSMnx» del asistente de "
    "configuración.")


def _contains(text: str, markers) -> bool:
    return any(marker in text for marker in markers)


def classify_download_error(message, subject: str = "de OSM") -> str:
    """Mensaje accionable a partir del texto de una excepción de descarga.

    El orden importa: un ``ImportError`` de OSMnx no debe confundirse con un
    fallo de red, y un ``HTTP 504`` de Overpass tampoco (el texto suele traer
    además ``timeout``). Por eso se comprueban primero el import y los códigos
    HTTP explícitos, después la red, y solo al final la palabra «overpass»
    suelta. ``subject`` (default «de OSM») solo se usa en la rama genérica:
    la descarga del JAR de pt2matsim reutiliza el clasificador con
    ``subject="del JAR de pt2matsim"``.
    """
    text = str(message or "").lower()
    if _contains(text, _IMPORT_MARKERS):
        return _IMPORT_MESSAGE
    if _contains(text, _OVERPASS_HTTP_MARKERS):
        return _OVERPASS_MESSAGE
    if _contains(text, _NETWORK_MARKERS):
        return _NETWORK_MESSAGE
    if _contains(text, _OVERPASS_MARKERS):
        return _OVERPASS_MESSAGE
    if _contains(text, _PLACE_MARKERS):
        return _PLACE_MESSAGE
    if _contains(text, _NODATA_MARKERS):
        return _NODATA_MESSAGE
    if _contains(text, _AREA_MARKERS):
        return _AREA_MESSAGE
    if _contains(text, _POLYGON_MARKERS):
        return _POLYGON_MESSAGE
    tail = " ".join(str(message or "").split())
    if len(tail) > 300:
        tail = "…" + tail[-300:]
    return (f"La descarga {subject} falló: " + tail) if tail \
        else f"La descarga {subject} falló sin un mensaje del servidor."


def slugify_source(text) -> str:
    """Nombre de archivo seguro (ASCII, sin separadores) para el destino.

    Los acentos se descomponen y se descartan; todo lo que no sea letra,
    dígito, ``_`` o ``-`` se convierte en ``_``. Un texto vacío (o solo
    símbolos) devuelve ``"descarga"``, de modo que el destino nunca queda
    sin nombre.
    """
    value = unicodedata.normalize("NFKD", str(text or ""))
    value = value.encode("ascii", "ignore").decode("ascii")
    value = re.sub(r"[^A-Za-z0-9_-]+", "_", value)
    value = re.sub(r"_+", "_", value).strip("_-")
    # Re-strip tras el recorte: un corte en un separador dejaría «name_».
    return value[:60].strip("_-") or "descarga"


__all__ = ["DOWNLOAD_PREFIX", "classify_download_error", "slugify_source"]
