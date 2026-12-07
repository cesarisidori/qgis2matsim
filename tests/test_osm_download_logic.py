"""Tests puros de `qgis2matsim/osm_download_logic.py` (sin QGIS ni OSMnx)."""

import pytest

from qgis2matsim import osm_download_logic as odl


@pytest.mark.parametrize("message,expected", [
    # ImportError del import perezoso dentro de run().
    ("No module named 'osmnx'", "OSMnx no está instalado"),
    ("ModuleNotFoundError: No module named 'osmnx'", "OSMnx no está instalado"),
    # Overpass con código HTTP explícito.
    ("HTTP 504 Gateway Timeout from Overpass API",
     "El servidor de Overpass no respondió"),
    ("Server returned HTTP 502 Bad Gateway",
     "El servidor de Overpass no respondió"),
    # Red/proxy: aunque el mensaje mencione el host de Overpass.
    ("Max retries exceeded with url: https://overpass-api.de/api/interpreter",
     "Sin conexión a internet"),
    ("[Errno -2] Name or service not known", "Sin conexión a internet"),
    ("HTTPSConnectionPool: read timed out", "Sin conexión a internet"),
    ("SSL: CERTIFICATE_VERIFY_FAILED", "Sin conexión a internet"),
    # Overpass caído sin código HTTP.
    ("Overpass query failed", "El servidor de Overpass no respondió"),
    # Mensajes REALES de OSMnx 2.x (InsufficientResponseError): lugar sin
    # resultados del geocoder y grafo vacío.
    ("InsufficientResponseError: Nominatim geocoder returned 0 results "
     "for query 'Xyz'", "No se encontró el lugar indicado"),
    ("InsufficientResponseError: No data elements in server response: []",
     "no obtuvo datos para esa área"),
    # Área.
    ("The area too large to query", "El área es demasiado grande"),
    # Polígono.
    ("GEOS error: Self-intersection at point (1, 2)",
     "El polígono no es válido"),
    ("TopologyException: non-simple polygon",
     "El polígono no es válido"),
])
def test_classify_download_error_clases(message, expected):
    assert expected in odl.classify_download_error(message)


def test_classify_download_error_generico_con_cola():
    message = "Error inesperado del servidor XYZ al preparar el grafo"
    result = odl.classify_download_error(message)
    assert result.startswith("La descarga de OSM falló:")
    assert "XYZ" in result


def test_classify_download_error_vacio():
    assert odl.classify_download_error("") == (
        "La descarga de OSM falló sin un mensaje del servidor.")


@pytest.mark.parametrize("text,expected", [
    ("Rosario, Santa Fe", "Rosario_Santa_Fe"),
    ("Bogotá D.C.", "Bogota_D_C"),
    ("São Paulo / SP", "Sao_Paulo_SP"),
    ("  ...  ", "descarga"),
    ("", "descarga"),
    (None, "descarga"),
])
def test_slugify_source(text, expected):
    assert odl.slugify_source(text) == expected


def test_slugify_source_no_deja_separadores_de_ruta():
    slug = odl.slugify_source("../../etc/passwd")
    assert "/" not in slug and "\\" not in slug
    assert not slug.startswith(".") and not slug.startswith("_")
    assert "etc" in slug and "passwd" in slug


def test_slugify_source_recorta_nombres_largos():
    slug = odl.slugify_source("a" * 200)
    assert 0 < len(slug) <= 60


def test_download_prefix():
    assert odl.DOWNLOAD_PREFIX.startswith("osm_descargado")
    assert odl.DOWNLOAD_PREFIX.endswith("_")
