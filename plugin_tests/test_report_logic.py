"""Reporte de calibración HTML autocontenido (F5.1), sin QGIS ni Qt.

Cubren `report_logic`: el HTML se genera solo con stdlib (sin JS ni recursos
externos), no descarta links (sin volumen o de conteo parcial), ordena lo peor
primero, escapa ids de link hostiles y es determinista con la misma marca de
tiempo.
"""

import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO / "plugin" / "qgis2matsim"

for _path in (REPO / "src", PLUGIN_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

_SPEC = importlib.util.spec_from_file_location(
    "qgis2matsim_report_logic", PLUGIN_DIR / "report_logic.py")
report_logic = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(report_logic)

from matsimkit.calibration import CalibrationResult, summary  # noqa: E402

GENERATED = "2026-11-18 12:00"


def _result(link_id, observed, modelled, geh, hourly=(), coverage=24):
    return CalibrationResult(link_id=link_id, observed=observed,
                             modelled=modelled, geh=geh, hourly=hourly,
                             coverage=coverage)


def _results():
    return [
        _result("1", 1000.0, 980.0, 0.6),
        _result("2", 500.0, 750.0, 8.5),
        _result("3", 2000.0, 400.0, 22.6),
        _result("4", 300.0, None, None),                      # sin volumen
        _result("5", 120.0, 110.0, 0.7,                       # parcial horario
                hourly=((8, 12.3), (9, 4.1)), coverage=2),
    ]


def _build(results=None, **kwargs):
    results = _results() if results is None else results
    return report_logic.build_calibration_report(
        results, summary(results), generated=GENERATED, **kwargs)


def _links_table_body(html):
    """``<tbody>`` de la tabla completa (la de peores horas va antes)."""
    return html.split("Todos los links</h2>")[1].split("<tbody>")[1]


# ------------------------------------------------------------ estructura


def test_reporte_tiene_las_secciones_y_es_html_completo():
    html = _build()
    assert html.startswith("<!DOCTYPE html>")
    assert html.rstrip().endswith("</html>")
    for fragment in ("Reporte de calibración", ">Resumen<",
                     "Distribución por clase de GEH",
                     "Histograma de GEH diario",
                     "Observado vs modelado", "Peores horas",
                     "Todos los links"):
        assert fragment in html


def test_reporte_es_autocontenido_sin_js_ni_red():
    html = _build()
    assert "<script" not in html          # sin JS
    assert "http://" not in html and "https://" not in html  # sin recursos
    assert "src=" not in html             # sin imágenes/fuentes
    assert 'charset="utf-8"' in html      # encoding declarado


def test_reporte_es_determinista_con_la_misma_marca():
    assert _build() == _build()


# ------------------------------------------------------------- contenido


def test_tarjetas_del_resumen_usan_el_summary():
    html = _build()
    report = summary(_results())
    assert f"{report['pct_ok']:.0f} %" in html
    assert f"{report['mean_geh']:.1f}" in html
    assert ">3<" in html  # evaluated: links con GEH diario
    assert ">1<" in html  # unmatched: link sin volumen simulado


def test_tabla_completa_ordena_peor_geh_primero():
    html = _build()
    first_row = _links_table_body(html).split("<tr>")[1]
    assert "3" in first_row and "22.6" in first_row


def test_tabla_completa_no_descarta_el_link_sin_volumen():
    body = _links_table_body(_build()).rstrip()
    last_row = body.split("</tr>")[-2]
    assert "4" in last_row and "sin dato" in last_row and "—" in last_row


def test_peores_horas_contiene_el_peor_geh_horario():
    html = _build()
    section = html.split("Peores horas</h2>")[1]
    assert "08:00–09:00" in section and "12.3" in section


def test_cobertura_parcial_se_marca_en_la_tabla():
    assert "2/24 h (parcial)" in _build()


def test_ids_de_link_hostiles_se_escapan():
    html = _build([_result('<script>alert(1)</script>', 10.0, 10.0, 0.0)])
    assert "<script>alert" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_insumos_y_modo_aparecen_en_la_cabecera():
    html = _build(counts_path="C:/conteos/counts.xml",
                  volume_path="C:/salida/output_links.csv", mode="car")
    assert "counts.xml" in html and "output_links.csv" in html
    assert "modo car" in html


def test_escala_del_simulado_se_declara_cuando_no_es_1():
    results = _results()
    html = report_logic.build_calibration_report(
        results, summary(results, scale=100.0), generated=GENERATED)
    assert "×100" in html


def test_escala_1_no_declara_factor():
    assert "escala del simulado 1.0" in _build()


# ------------------------------------------------------------- límites


def test_resultados_vacios_generan_html_valido_con_avisos():
    html = _build(results=[])
    assert "Reporte de calibración" in html
    assert "No hay GEH diarios que histogramar" in html
    assert "El desglose horario está vacío" in html


def test_formatos_de_numeros():
    assert report_logic._fmt_volume(None) == "—"
    assert report_logic._fmt_volume(100.0) == "100"
    assert report_logic._fmt_volume(123.4) == "123.4"
    assert report_logic._fmt_geh(None) == "—"
    assert report_logic._fmt_geh(8.51) == "8.5"
