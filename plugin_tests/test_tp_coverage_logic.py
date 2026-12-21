"""Cobertura de TP (idea PTV Lines) — lógica pura sin QGIS.

Fixture equivalente al caso real (AGEBs con población, POBTOT con 0,
reparto proporcional al área, superposición de líneas, buffer exacto).
La lógica vive en `plugin/qgis2matsim/tp_coverage_logic.py` (shapely, sin
QGIS/Qt); los tests de UI van aparte con PyQGIS.
"""

import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO / "plugin" / "qgis2matsim"

_SPEC = importlib.util.spec_from_file_location(
    "tp_coverage_logic", PLUGIN_DIR / "tp_coverage_logic.py")
tp = importlib.util.module_from_spec(_SPEC)
sys.modules.setdefault("tp_coverage_logic", tp)
_SPEC.loader.exec_module(tp)


def _square_wkt(x0: float, y0: float, side: float) -> str:
    x1, y1 = x0 + side, y0 + side
    return f"POLYGON(({x0} {y0}, {x1} {y0}, {x1} {y1}, {x0} {y1}, {x0} {y0}))"


def _line_wkt(y: float) -> str:
    return f"LINESTRING(0 {y}, 1000 {y})"


def _rect_wkt(x0: float, y0: float, x1: float, y1: float) -> str:
    return f"POLYGON(({x0} {y0}, {x1} {y0}, {x1} {y1}, {x0} {y1}, {x0} {y0}))"


# ------------------------------------------------------------ casos base


def test_buffer_exacto_cubre_la_zona_recortada_por_el_buffer():
    """Línea horizontal y=0 (x 0..1000); zona x∈[300,900] (lejos de los caps
    redondeados del buffer), y 0..600.

    El buffer de 400 m cubre y ∈ [-400, 400] → dentro de la zona queda
    y ∈ [0, 400] → fracción 400/600 = 2/3.
    """
    result = tp.compute_tp_coverage(
        [{"line_id": "L1", "wkt": _line_wkt(0.0)}],
        [{"population": 600.0, "wkt": _square_wkt(300.0, 0.0, 600.0)}],
        buffer_m=400.0)
    assert result["lines"][0]["served"] == 600.0 * (400.0 / 600.0)
    assert result["lines"][0]["zones"] == 1
    assert result["total"] == result["lines"][0]["served"]


def test_zona_fuera_del_buffer_no_aporta():
    result = tp.compute_tp_coverage(
        [{"line_id": "L1", "wkt": _line_wkt(0.0)}],
        [{"population": 500.0, "wkt": _square_wkt(-200.0, 1000.0, 400.0)}],
        buffer_m=400.0)
    assert result["lines"][0]["served"] == 0.0
    assert result["lines"][0]["zones"] == 0
    assert result["total"] == 0.0


# ------------------------------------------------------- reparto y bordes


def test_reparto_proporcional_50_50_con_pop_0():
    """Zona dividida a la mitad por el borde del buffer (reparto 50/50) y
    otra zona con población 0 que intersecta pero no aporta."""
    # buffer 400 alrededor de la línea y=0: cubre y ∈ [-400, 400].
    # Zonas lejos de los caps del buffer (x dentro de 200..800).
    # Zona A: y ∈ [-400, 400]: 100 % cubierta, pop 1000.
    # Zona B: y ∈ [0, 800], x ∈ [300, 700]: mitad cubierta (50 %), pop 200.
    # Zona C: y ∈ [200, 600]: pop 0, intersecta, aporta 0.
    result = tp.compute_tp_coverage(
        [{"line_id": "L1", "wkt": _line_wkt(0.0)}],
        [
            {"population": 1000.0, "wkt": _rect_wkt(300.0, -400.0, 700.0,
                                                    400.0)},
            {"population": 200.0, "wkt": _rect_wkt(300.0, 0.0, 700.0, 800.0)},
            {"population": 0, "wkt": _rect_wkt(300.0, 200.0, 700.0, 600.0)},
        ],
        buffer_m=400.0)
    assert result["lines"][0]["served"] == 1000.0 + 200.0 * 0.5
    assert result["total"] == result["lines"][0]["served"]
    assert result["lines"][0]["zones"] == 2  # la zona con pop 0 no cuenta


def test_superposicion_de_lineas_sin_doble_conteo():
    """Dos líneas paralelas que cubren la MISMA zona: por línea se suma el
    total dos veces, pero el agregado (unión de buffers) cuenta una vez."""
    zone = {"population": 900.0, "wkt": _square_wkt(0.0, 0.0, 300.0)}
    result = tp.compute_tp_coverage(
        [
            {"line_id": "L1", "wkt": _line_wkt(0.0)},
            {"line_id": "L2", "wkt": _line_wkt(100.0)},
        ],
        [zone],
        buffer_m=400.0)
    served_lines = [row["served"] for row in result["lines"]]
    assert served_lines == [900.0, 900.0]  # cada línea sirve toda la zona
    assert result["total"] == 900.0  # el agregado NO duplica


def test_poblacion_null_cuenta_como_cero_con_aviso():
    result = tp.compute_tp_coverage(
        [{"line_id": "L1", "wkt": _line_wkt(0.0)}],
        [
            {"population": None, "wkt": _square_wkt(0.0, 0.0, 200.0)},
            {"population": 100.0, "wkt": _square_wkt(500.0, 0.0, 200.0)},
        ],
        buffer_m=400.0)
    assert result["lines"][0]["served"] == 100.0
    assert any("sin población" in w for w in result["warnings"])


# --------------------------------------------------------- geometrías


def test_geometria_vacia_y_linea_sin_geom_se_saltan_con_aviso():
    result = tp.compute_tp_coverage(
        [
            {"line_id": "OK", "wkt": _line_wkt(0.0)},
            {"line_id": "SIN", "wkt": ""},
        ],
        [
            {"population": 100.0, "wkt": _square_wkt(0.0, 0.0, 200.0)},
            {"population": 999.0, "wkt": ""},
        ],
        buffer_m=400.0)
    assert [row["line_id"] for row in result["lines"]] == ["OK"]
    assert result["lines"][0]["served"] == 100.0
    assert any("sin geometría válida" in w for w in result["warnings"])


def test_sin_lineas_validas_es_error():
    try:
        tp.compute_tp_coverage(
            [{"line_id": "X", "wkt": ""}],
            [{"population": 1, "wkt": _square_wkt(0, 0, 1)}],
            buffer_m=400.0)
    except tp.TpCoverageError as exc:
        assert "Ninguna línea" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("esperaba TpCoverageError")


def test_buffer_invalido_es_error():
    for bad in (0.0, -1.0, None):
        try:
            tp.compute_tp_coverage(
                [{"line_id": "L", "wkt": _line_wkt(0.0)}], [], bad)
        except tp.TpCoverageError as exc:
            assert "Buffer" in str(exc)
        else:  # pragma: no cover
            raise AssertionError(f"esperaba TpCoverageError para {bad!r}")


def test_coords_admitidas_ademas_de_wkt():
    result = tp.compute_tp_coverage(
        [{"line_id": "L1", "coords": [(0.0, 0.0), (1000.0, 0.0)]}],
        [{"population": 100.0, "wkt": _square_wkt(0.0, 0.0, 200.0)}],
        buffer_m=400.0)
    assert result["lines"][0]["served"] == 100.0


# ------------------------------------------------------------- resumen


def test_formato_del_resumen():
    result = tp.compute_tp_coverage(
        [
            {"line_id": "L1", "name": "Bus1", "wkt": _line_wkt(0.0)},
            {"line_id": "L2", "name": "Metro1", "wkt": _line_wkt(800.0)},
        ],
        [{"population": 1000.0, "wkt": _square_wkt(0.0, 0.0, 300.0)}],
        buffer_m=500.0)
    text = tp.format_tp_summary(result)
    assert text.startswith("Cobertura TP (500 m):")
    assert "Bus1 1.000" in text  # separador de miles al estilo es-AR
    assert "TOTAL 1.000 personas servidas" in text
