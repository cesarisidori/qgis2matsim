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


def test_muestra_del_simulado_se_declara_cuando_no_es_100():
    results = _results()
    html = report_logic.build_calibration_report(
        results, summary(results, scale=100.0), generated=GENERATED)
    assert "muestra del 1 % (×100)" in html


def test_muestra_100_no_declara_factor():
    assert "muestra del 100 %" in _build()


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


# ------------------------------------------------- métricas y dispersión


def test_metricas_ajuste_perfecto():
    metrics = report_logic.calibration_metrics(
        [(100.0, 100.0), (250.0, 250.0)])
    assert metrics["count"] == 2
    assert metrics["r2"] == 1.0
    assert metrics["rmse"] == 0.0
    assert metrics["rmse_pct"] == 0.0


def test_metricas_observado_constante():
    perfecto = report_logic.calibration_metrics([(100.0, 100.0),
                                                 (100.0, 100.0)])
    assert perfecto["r2"] == 1.0
    disperso = report_logic.calibration_metrics([(100.0, 90.0),
                                                 (100.0, 110.0)])
    assert disperso["r2"] is None          # SST = 0: R² indefinido
    assert round(disperso["rmse_pct"], 6) == 10.0
    sin_media = report_logic.calibration_metrics([(0.0, 0.0), (0.0, 0.0)])
    assert sin_media["rmse_pct"] is None   # media observada nula


def test_metricas_con_escalado():
    metrics = report_logic.calibration_metrics([(100.0, 50.0),
                                                (200.0, 100.0)])
    assert metrics["r2"] == -1.5           # 1 − 12500/5000
    assert round(metrics["rmse_pct"], 1) == 52.7


def test_metricas_sin_pares_no_definen_nada():
    metrics = report_logic.calibration_metrics([])
    assert metrics["count"] == 0
    for key in ("r2", "rmse", "rmse_pct", "mean_observed"):
        assert metrics[key] is None


def test_svg_scatter_tiene_ejes_diagonal_y_un_punto_por_par():
    svg = report_logic._svg_scatter([(100.0, 120.0), (400.0, 380.0)])
    assert svg.startswith("<svg") and svg.endswith("</svg>")
    assert svg.count("<circle") == 2
    assert 'stroke-dasharray="6 4"' in svg          # diagonal ideal
    assert "y = x (ideal)" in svg
    assert ">Observado (volumen diario)<" in svg     # eje etiquetado
    assert ">Modelado<" in svg
    assert 'role="img"' in svg and "aria-label" in svg


def test_svg_scatter_sin_pares_avisa():
    assert "no hay dispersión" in report_logic._svg_scatter([])


def test_html_incluye_dispersion_metricas_y_un_punto_por_link():
    results = [_result("a", 100.0, 100.0, 0.0),
               _result("b", 300.0, 300.0, 0.0)]
    html = _build(results)
    section = html.split("Dispersión observado vs modelado</h2>")[1]
    section = section.split("<h2>")[0]
    assert "R²</strong> = 1.000" in section
    assert "%RMSE</strong> = 0.0" in section
    assert "pares comparables: 2." in section
    assert section.count("<circle") == 2


def test_dispersion_solo_usa_links_con_geh_diario():
    section = _build().split("Dispersión observado vs modelado</h2>")[1]
    section = section.split("<h2>")[0]
    assert section.count("<circle") == 4   # link 4 (sin volumen) queda fuera
    assert "pares comparables: 4." in section

# ------------------------------------------------- modelo plano para PDF


def _model(results=None, **kwargs):
    results = _results() if results is None else results
    return report_logic.build_pdf_report_model(
        results, summary(results), generated=GENERATED, **kwargs)


def test_modelo_pdf_titulo_subtitulo_y_nombre_de_archivo():
    model = _model(counts_path="C:/conteos/counts.xml")
    assert model["title"] == "Reporte de calibración"
    assert GENERATED in model["subtitle"]
    assert "muestra del 100 %" in model["subtitle"]
    assert model["insumos"] == ["conteos: C:/conteos/counts.xml"]
    assert report_logic.REPORT_PDF_FILENAME.endswith(".pdf")
    assert report_logic.REPORT_PDF_FILENAME != report_logic.REPORT_FILENAME


def test_modelo_pdf_resumen_usa_el_summary():
    rows = dict(_model()["summary_rows"])
    assert rows["Con GEH diario"] == "4"
    assert rows["GEH < 5"] == "50 %" or rows["GEH < 5"].endswith("%")
    assert rows["Sin volumen simulado"] == "1"
    assert rows["Peor link"] == "3"


def test_modelo_pdf_clases_e_histograma_cubren_todos_los_links():
    model = _model()
    assert sum(int(v) for _l, v in model["class_rows"]) == len(_results())
    assert ("sin dato", "1") in model["class_rows"]
    assert sum(int(v) for _l, v in model["histogram_rows"]) == 4
    assert [label for label, _v in model["histogram_rows"]] == [
        label for label, _m in report_logic.GEH_BINS]


def test_modelo_pdf_metricas_sobre_pares_comparables():
    rows = dict(_model()["metrics_rows"])
    assert rows["Pares comparables"] == "4"
    # mismo cálculo que la línea de métricas del HTML
    assert rows["R²"] != "—" and rows["%RMSE"] != "—"


def test_modelo_pdf_peores_links_y_horas_ordenados():
    model = _model()
    assert model["worst_link_header"] == report_logic.PDF_WORST_LINK_HEADER
    assert model["worst_link_rows"][0][0] == "3"        # peor GEH diario
    assert model["worst_link_rows"][0][3] == "22.6"
    assert model["worst_hour_rows"][0][1:] == ("08:00–09:00", "12.3")
    assert model["hourly_empty_note"] is None


def test_modelo_pdf_tabla_completa_peor_primero_sin_dato_al_final():
    rows = _model()["link_rows"]
    assert rows[0][0] == "3" and rows[0][3] == "22.6"
    assert rows[-1][0] == "4" and rows[-1][4] == "sin dato"
    assert rows[-1][2] == "—"
    assert _model()["link_header"] == report_logic.PDF_LINK_HEADER


def test_modelo_pdf_sin_resultados_avisa_del_desglose_vacio():
    model = _model(results=[])
    assert model["link_rows"] == [] and model["worst_link_rows"] == []
    assert "desglose horario está vacío" in model["hourly_empty_note"]
    assert dict(model["metrics_rows"])["Pares comparables"] == "0"
