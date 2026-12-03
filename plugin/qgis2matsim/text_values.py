"""Conversiones de texto puras, compartidas sin arrastrar Qt.

`_to_float` vivía en `trips_layers` (que importa `qgis.core` a nivel de
módulo): `csv_layers` solo la necesita para inferir tipos, y las pruebas
puras de inferencia no deben exigir PyQGIS para importar el módulo.
"""

from __future__ import annotations


def _to_float(value) -> float | None:
    """Float finito desde texto/número, o ``None``.

    Rechaza ``_``: `float()` de Python lo acepta entre dígitos (PEP 515), y
    los ids compuestos de MATSim (``49729_100731``, de un link partido) son
    TEXTO, no el número 49729100731.
    """
    if value is None or isinstance(value, bool):
        return None
    text = str(value).replace(",", ".")
    if "_" in text:
        return None
    try:
        number = float(text)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number
