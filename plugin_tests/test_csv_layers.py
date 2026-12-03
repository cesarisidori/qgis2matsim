"""Pruebas puras de `qgis2matsim.csv_layers` (sin QGIS): inferencia de tipos.

El caso crítico es el rango int32 del proveedor de memoria de QGIS: un
node-id de MATSim (11 dígitos) excede 2^31-1 y el provider rechaza el
``addFeatures`` completo sin excepción — la capa quedaba vacía.
"""

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
for _path in (REPO / "src", REPO / "plugin" / "qgis2matsim"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from qgis2matsim.csv_layers import (  # noqa: E402
    _infer_field_type, _int32_overflow, _int_like, _sample_values)
from qgis2matsim.text_values import _to_float  # noqa: E402


def test_to_float_rechaza_ids_compuestos_con_guion_bajo():
    """`float()` de Python acepta `_` entre dígitos (PEP 515): los ids
    compuestos de un link partido ('49729_100731') son TEXTO, no números."""
    assert _to_float("49729_100731") is None
    assert _to_float("1_000") is None
    assert _to_float("57.36") == 57.36
    assert _to_float("1,5") == 1.5
    assert _to_float("abc") is None


def test_ids_prefijados_y_compuestos_no_son_integer():
    assert _infer_field_type(["3636", "s40152"]) == "string"
    assert _infer_field_type(["3636", "49729_100731"]) == "string"
    assert _int_like(["3636", "5454"]) is True
    assert _int_like(["3636", "s40152"]) is False
    assert _int_like(["3636", "49729_100731"]) is False


def test_enteros_pequenos_son_integer():
    values = ["3636", "3434", 123]
    assert _infer_field_type(values) == "integer"
    assert not _int32_overflow(values)


def test_node_ids_matsim_desbordan_int32():
    values = ["11796955439", "459404976"]
    assert _infer_field_type(values) == "long"
    assert _int32_overflow(values)
    # Borde exacto del rango: ±(2^31-1) cabe, ±2^31 desborda.
    assert not _int32_overflow([2**31 - 1, -(2**31)])
    assert _int32_overflow([2**31])
    assert _int32_overflow([-(2**31) - 1])


def test_overflow_descubierto_fuera_de_la_muestra():
    """La muestra de 100 filas no ve el node-id grande de la fila 5 000."""
    rows = [{"from_node": str(10_000 + i)} for i in range(5_000)]
    rows[4_999]["from_node"] = "11796955439"
    assert _infer_field_type(_sample_values(rows, "from_node")) == "integer"
    assert _infer_field_type(
        _sample_values(rows, "from_node", limit=None)) == "long"


def test_mezcla_int_y_double_es_double():
    assert _infer_field_type(["57.36", 100, "0.5"]) == "double"


def test_texto_y_bool():
    assert _infer_field_type(["car", "pt"]) == "string"
    assert _infer_field_type(["true", "false"]) == "bool"
    assert _infer_field_type([]) == "string"


def test_muestra_limitada_y_sin_limite():
    rows = [{"v": i} for i in range(250)]
    assert len(_sample_values(rows, "v")) == 100
    assert len(_sample_values(rows, "v", limit=None)) == 250
