"""Lógica pura de la calibración F4 (sin QGIS ni Qt).

Cubren el descubrimiento del archivo de volúmenes (prioridad
``output_links.csv`` > ``linkstats.txt`` de la iteración más alta >
``output_events.xml``), la red de respaldo, el punto medio de los links del
``network.xml``, las filas planas de las capas (informando de los conteos sin
link) y los mensajes de la barra de mensajes.
"""

import importlib.util
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO / "plugin" / "qgis2matsim"
FIXTURES = REPO / "tests" / "fixtures"

for _path in (REPO / "src", PLUGIN_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

_SPEC = importlib.util.spec_from_file_location(
    "qgis2matsim_counts_logic", PLUGIN_DIR / "counts_logic.py")
counts_logic = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(counts_logic)

from matsimkit.calibration import (CalibrationResult, calibrate,  # noqa: E402
                                   geh)
from matsimkit.counts import (CountStation, CountsData,  # noqa: E402
                              CountsError)


def _touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x", encoding="utf-8")
    return path


# ------------------------------------------------------- map tip de GEH


def test_geh_map_tip_expression_contiene_los_tres_valores():
    expr = counts_logic.geh_map_tip_expression()
    assert 'GEH: ' in expr
    assert 'Simulado: ' in expr
    assert 'Observado: ' in expr
    # mismo fallback diario/horario que el renderer del mapa de calor
    assert counts_logic.GEH_VALUE_EXPRESSION in expr
    # los campos que une join_geh_layer a la red
    for field in ('"geh"', '"geh_max_hora"', '"modelado"', '"observado"'):
        assert field in expr


def test_geh_map_tip_expression_es_determinista():
    assert (counts_logic.geh_map_tip_expression()
            == counts_logic.geh_map_tip_expression())


# --------------------------------------------------------------- búsqueda


def test_find_volume_source_prioriza_output_links(tmp_path):
    _touch(tmp_path / "output_events.xml")
    assert counts_logic.find_volume_source(str(tmp_path)).endswith(
        "output_events.xml")
    _touch(tmp_path / "ITERS" / "it.3" / "3.linkstats.txt")
    assert counts_logic.find_volume_source(str(tmp_path)).endswith("linkstats.txt")
    _touch(tmp_path / "output_links.csv")
    assert counts_logic.find_volume_source(str(tmp_path)).endswith(
        "output_links.csv")


def test_find_volume_source_acepta_comprimidos(tmp_path):
    _touch(tmp_path / "output_links.csv.zst")
    assert counts_logic.find_volume_source(str(tmp_path)).endswith(
        "output_links.csv.zst")


def test_find_volume_source_usa_la_iteracion_mas_alta(tmp_path):
    old = _touch(tmp_path / "ITERS" / "it.2" / "2.linkstats.txt")
    new = _touch(tmp_path / "ITERS" / "it.10" / "10.linkstats.txt")
    assert counts_logic.find_volume_source(str(tmp_path)) == str(new)
    old.unlink()
    assert counts_logic.find_volume_source(str(tmp_path)) == str(new)


def test_find_volume_source_sin_salida(tmp_path):
    assert counts_logic.find_volume_source(str(tmp_path)) is None
    assert counts_logic.find_volume_source("") is None
    assert counts_logic.find_volume_source(str(tmp_path / "nada")) is None


def test_find_volume_source_acepta_prefijo_run_id(tmp_path):
    """Salida real de Hannover: solo ``<runId>.output_links.csv.zst``."""
    expected = _touch(tmp_path / "hannover-1pct.output_links.csv.zst")
    assert counts_logic.find_volume_source(str(tmp_path)) == str(expected)
    assert counts_logic._with_suffixes(
        str(tmp_path), "output_links.csv") == str(expected)


def test_find_volume_source_prefiere_el_nombre_exacto(tmp_path):
    exact = _touch(tmp_path / "output_links.csv")
    _touch(tmp_path / "hannover-1pct.output_links.csv")
    assert counts_logic.find_volume_source(str(tmp_path)) == str(exact)


def test_find_volume_source_con_varios_run_id_es_determinista(tmp_path):
    first = _touch(tmp_path / "aaa.output_links.csv")
    _touch(tmp_path / "bbb.output_links.csv")
    assert counts_logic.find_volume_source(str(tmp_path)) == str(first)


def test_find_volume_source_acepta_eventos_con_prefijo_run_id(tmp_path):
    expected = _touch(tmp_path / "hannover-1pct.output_events.xml.zst")
    assert counts_logic.find_volume_source(str(tmp_path)) == str(expected)


def test_find_volume_source_linkstats_con_prefijo_run_id(tmp_path):
    old = _touch(tmp_path / "ITERS" / "it.2" / "2.linkstats.txt")
    new = _touch(tmp_path / "ITERS" / "it.10" /
                 "10.hannover-1pct.linkstats.txt")
    assert counts_logic.find_volume_source(str(tmp_path)) == str(new)
    old.unlink()
    assert counts_logic.find_volume_source(str(tmp_path)) == str(new)


def test_find_network_source_acepta_prefijo_run_id(tmp_path):
    expected = _touch(tmp_path / "hannover-1pct.output_network.xml.zst")
    assert counts_logic.find_network_source([str(tmp_path)]) == str(expected)


def test_find_network_source_prioriza_output_network(tmp_path):
    _touch(tmp_path / "network.xml")
    _touch(tmp_path / "output_network.xml")
    assert counts_logic.find_network_source([str(tmp_path)]).endswith(
        "output_network.xml")


def test_find_network_source_busca_en_varias_carpetas(tmp_path):
    other = tmp_path / "otra"
    other.mkdir()
    _touch(other / "network.xml")
    assert counts_logic.find_network_source(
        [str(tmp_path), str(other)]).endswith("network.xml")
    assert counts_logic.find_network_source([]) is None


# ------------------------------------------------------------------- red


def test_network_midpoints_del_fixture():
    points = counts_logic.network_midpoints(str(FIXTURES / "network_v1.xml"))
    assert points["l1"] == pytest.approx((200.0, 200.5))
    assert points["l3"] == pytest.approx((600.0, 200.5))
    assert len(points) == 3


def test_network_midpoints_gz():
    points = counts_logic.network_midpoints(str(FIXTURES / "network_v2.xml.gz"))
    assert points


def test_network_midpoints_rechaza_otro_formato():
    with pytest.raises(counts_logic.CalibrationWorkError) as info:
        counts_logic.network_midpoints(str(FIXTURES / "config_v1.xml"))
    assert "no es un network" in str(info.value)


def test_midpoint():
    assert counts_logic.midpoint(0, 0, 10, 20) == (5.0, 10.0)


# ------------------------------------------------------------------ filas


def test_counts_rows_informa_links_ausentes():
    counts = CountsData(stations=(
        CountStation(link_id="l1", total=100.0, volumes={1: 100.0}),
        CountStation(link_id="l2", total=50.0),
        CountStation(link_id="l2", total=70.0, hour=3),
    ))
    rows, missing = counts_logic.counts_rows(counts, {"l1": (1.0, 2.0)})
    assert missing == ["l2"]  # se lista una vez, no se descarta en silencio
    assert rows == [{
        "link_id": "l1", "volumen_observado": 100.0, "hora": 1,
        "modo": "", "x": 1.0, "y": 2.0,
    }]


def test_counts_rows_expande_una_fila_por_hora():
    """Un counts.xml horario recargado no se aplana: una fila por hora."""
    counts = CountsData(stations=(
        CountStation(link_id="l1", total=240.0,
                     volumes={hour: 10.0 for hour in range(1, 25)}),
        CountStation(link_id="l2", total=50.0),
    ))
    midpoints = {"l1": (1.0, 2.0), "l2": (3.0, 4.0)}

    rows, missing = counts_logic.counts_rows(counts, midpoints)

    assert missing == []
    horarias = [row for row in rows if row["link_id"] == "l1"]
    assert [row["hora"] for row in horarias] == list(range(1, 25))
    assert all(row["volumen_observado"] == 10.0 for row in horarias)
    assert all((row["x"], row["y"]) == (1.0, 2.0) for row in horarias)
    assert [row for row in rows if row["link_id"] == "l2"] == [{
        "link_id": "l2", "volumen_observado": 50.0, "hora": 0,
        "modo": "", "x": 3.0, "y": 4.0,
    }]


def test_counts_rows_preserva_la_hora_del_csv_horario():
    counts = CountsData(stations=(
        CountStation(link_id="l1", total=10.0, volumes={4: 10.0}, hour=4),
    ))
    rows, missing = counts_logic.counts_rows(counts, {"l1": (0.0, 0.0)})
    assert missing == []
    assert rows[0]["hora"] == 4
    assert rows[0]["volumen_observado"] == 10.0


def test_geh_rows_redondea_a_flotantes():
    results = [
        CalibrationResult("l1", 100, 120.0, 1.9069),
        CalibrationResult("l2", 50, None, None),
    ]
    rows = counts_logic.geh_rows(results)
    assert rows[0] == {"link_id": "l1", "observado": 100.0,
                       "modelado": 120.0, "geh": 1.9069,
                       "geh_max_hora": None, "modo": ""}
    assert rows[1]["modelado"] is None and rows[1]["geh"] is None


def test_geh_rows_emite_el_link_id_canonico():
    """Un conteo con ``1.0`` debe dejar ``1`` en la tabla GEH (join con la red)."""
    results = [
        CalibrationResult("1.0", 100, 120.0, 1.9069),
        CalibrationResult("2.0", 50, 60.0, 1.29),
        CalibrationResult("3.0", 0, 0.0, 0.0),
    ]
    rows = counts_logic.geh_rows(results)
    assert [row["link_id"] for row in rows] == ["1", "2", "3"]


def test_geh_rows_expone_el_modo_y_las_excluidas_al_final():
    """counts_v2 multimodo: la fila lleva ``modo`` y la sin GEH va al final."""
    results = [
        CalibrationResult("l1", 30.0, None, None, mode="bus",
                          mode_note="sin vol_bus"),
        CalibrationResult("l1", 100, 120.0, 1.9069, mode="car"),
    ]
    rows = counts_logic.geh_rows(results)
    assert [row["modo"] for row in rows] == ["car", "bus"]
    assert rows[0]["geh"] == 1.9069
    assert rows[1]["geh"] is None


def test_counts_rows_lleva_el_modo_de_la_estacion():
    counts = CountsData(stations=(
        CountStation(link_id="l1", total=100.0, volumes={1: 100.0},
                     mode="car"),
        CountStation(link_id="l1", total=10.0, volumes={1: 10.0},
                     mode="bus"),
    ))
    rows, missing = counts_logic.counts_rows(counts, {"l1": (1.0, 2.0)})
    assert missing == []
    assert sorted(row["modo"] for row in rows) == ["bus", "car"]
    by_mode = {row["modo"]: row["volumen_observado"] for row in rows}
    assert by_mode == {"car": 100.0, "bus": 10.0}


def test_export_multimodo_car_y_bus_en_el_mismo_link():
    """car+bus en el mismo link: dos estaciones con su modo, sin error de hora."""
    rows = [
        {"link_id": "l1", "hora": 1, "volumen_observado": 100.0,
         "modo": "car", "x": 1.0, "y": 2.0},
        {"link_id": "l1", "hora": 1, "volumen_observado": 10.0,
         "modo": "bus", "x": 1.0, "y": 2.0},
    ]
    stations, warnings = counts_logic.counts_export_from_rows(rows)
    # Con 1 hora cubierta el aviso de cobertura es inherente; NO hay error de
    # hora repetida: car y bus conviven en el mismo link.
    assert len(warnings) == 1 and "menos de 24" in warnings[0]
    by_mode = {station.mode: station for station in stations}
    assert sorted(by_mode) == ["bus", "car"]
    assert by_mode["car"].volumes == {1: 100.0}
    assert by_mode["bus"].volumes == {1: 10.0}
    assert by_mode["car"].total == 100.0 and by_mode["bus"].total == 10.0


def test_export_multimodo_rechaza_mismo_link_y_modo():
    rows = [
        {"link_id": "l1", "hora": 1, "volumen_observado": 100.0,
         "modo": "car", "x": 1.0, "y": 2.0},
        {"link_id": "l1", "hora": 1, "volumen_observado": 120.0,
         "modo": "car", "x": 1.0, "y": 2.0},
    ]
    with pytest.raises(CountsError) as info:
        counts_logic.counts_export_from_rows(rows)
    # _long_plan agrupa por (link, modo): car+car repite la hora del link.
    assert "repite la hora" in str(info.value)
    assert "modo" in str(info.value)


def test_export_multimodo_normaliza_el_caso_del_modo():
    rows = [
        {"link_id": "l1", "hora": 1, "volumen_observado": 100.0,
         "modo": "Car", "x": 1.0, "y": 2.0},
        {"link_id": "l1", "hora": 1, "volumen_observado": 10.0,
         "modo": "BUS", "x": 1.0, "y": 2.0},
    ]
    stations, _warnings = counts_logic.counts_export_from_rows(rows)
    assert sorted(station.mode for station in stations) == ["bus", "car"]


# --------------------------------------------------------------- mensajes


def test_mensaje_conteos_menciona_los_links_ausentes():
    counts = CountsData(stations=(
        CountStation(link_id="l1", total=1.0),
    ), fmt="counts_v1")
    rows = [{"link_id": f"l{index}"} for index in range(10)]
    text = counts_logic.format_counts_message(
        counts, rows, ["l9", "l10", "l11", "l12"], "network.xml")
    assert "1 estación" in text and "10 link(s) con conteo" in text
    assert "10 fila(s)" in text
    assert "4 link(s)" in text and "'l9'" in text and "1 más" in text


def test_mensaje_conteos_sin_ausentes_es_breve():
    counts = CountsData(stations=(CountStation(link_id="l1", total=1.0),))
    text = counts_logic.format_counts_message(
        counts, [{"link_id": "l1"}], [])
    assert "no están en la red" not in text
    assert "1 link(s) con conteo" in text


def test_mensaje_calibracion_con_geh():
    report = {
        "links": 4, "matched": 3, "unmatched": 1, "ok": 2, "revisar": 1,
        "malo": 0, "pct_ok": 66.666, "mean_geh": 2.5, "max_geh": 7.0,
        "worst_link": "l3", "scale": "diario", "coverage": 24,
        "hourly_links": 0, "max_hourly_geh": None,
        "evaluated": 3, "partial": 0,
    }
    text = counts_logic.format_calibration_message(
        report, os.path.join("salida", "output_links.csv"), "car")
    assert "output_links.csv" in text and "vol_car" in text
    assert "66.7 %" in text and "peor 7.00 (l3)" in text
    assert "1 sin volumen" in text
    assert "GEH diario" in text and "fuente diaria" in text
    assert "cobertura 24/24 h" in text and "GEH diario < 5" in text


def test_mensaje_calibracion_horario_parcial():
    report = {"links": 1, "matched": 1, "unmatched": 0, "ok": 0,
              "revisar": 0, "malo": 0, "pct_ok": 0.0, "mean_geh": None,
              "max_geh": None, "worst_link": "", "scale": "horario",
              "coverage": 13, "hourly_links": 1, "max_hourly_geh": 6.3,
              "evaluated": 0, "partial": 1}
    text = counts_logic.format_calibration_message(
        report, "1.linkstats.txt", hourly_source=True)
    assert "GEH máximo horario" in text and "fuente horaria" in text
    assert "cobertura 13/24 h" in text and "peor hora 6.30" in text
    # No es «sin volumen»: el link está en linkstats y se pinta por su hora.
    assert "1 con volumen simulado" in text
    assert "sin volumen" not in text


def test_mensaje_calibracion_menciona_la_muestra_del_simulado():
    report = {
        "links": 1, "matched": 1, "unmatched": 0, "ok": 1, "revisar": 0,
        "malo": 0, "pct_ok": 100.0, "mean_geh": 1.0, "max_geh": 1.0,
        "worst_link": "l1", "scale": "diario", "scale_factor": 100.0,
        "coverage": 24, "hourly_links": 0, "max_hourly_geh": None,
        "evaluated": 1, "partial": 0,
    }
    text = counts_logic.format_calibration_message(
        report, "hannover-1pct.output_links.csv.zst")
    assert "muestra del 1 % (simulado ×100)" in text


def test_mensaje_calibracion_sin_escala_no_la_menciona():
    report = {
        "links": 1, "matched": 1, "unmatched": 0, "ok": 1, "revisar": 0,
        "malo": 0, "pct_ok": 100.0, "mean_geh": 1.0, "max_geh": 1.0,
        "worst_link": "l1", "scale": "diario", "scale_factor": 1.0,
        "coverage": 24, "hourly_links": 0, "max_hourly_geh": None,
        "evaluated": 1, "partial": 0,
    }
    text = counts_logic.format_calibration_message(report, "output_links.csv")
    assert "muestra del" not in text


def test_mensaje_conteos_menciona_avisos():
    counts = CountsData(stations=(
        CountStation(link_id="l1", total=1.0),
    ), fmt="counts_v2", warnings=("l9 omitida: sin volúmenes",))
    text = counts_logic.format_counts_message(
        counts, [{"link_id": "l1"}], [], "network.xml")
    assert "Aviso: l9 omitida" in text


def test_existing_dir(tmp_path):
    assert counts_logic.existing_dir(str(tmp_path)) == str(tmp_path)
    file_path = tmp_path / "proyecto.qgs"
    file_path.write_text("x", encoding="utf-8")
    assert counts_logic.existing_dir(str(file_path)) == str(tmp_path)
    assert counts_logic.existing_dir("", str(tmp_path / "nada" / "x")) is None


def test_constantes_de_persistencia():
    assert counts_logic.COUNTS_GPKG.endswith(".gpkg")
    assert counts_logic.CALIBRATION_GPKG.endswith(".gpkg")
    assert counts_logic.COUNTS_GPKG != counts_logic.CALIBRATION_GPKG


def test_volumes_are_hourly():
    from matsimkit.calibration import LinkVolumes

    assert counts_logic.volumes_are_hourly(
        LinkVolumes(daily={"l1": 1}, hourly={"l1": {1: 1}}))
    assert not counts_logic.volumes_are_hourly(LinkVolumes(daily={"l1": 1}))


def test_load_volumes_lee_output_links(tmp_path):
    path = tmp_path / "output_links.csv"
    path.write_text("link,vol_car\nl1,1000\n", encoding="utf-8")
    volumes = counts_logic.load_volumes(str(path))
    assert volumes.daily == {"l1": 1000.0}
    assert volumes.mode == "car"


# ------------------------------------------------------------------ escala


def test_read_counts_scale_factor_del_config(tmp_path):
    config = tmp_path / "config.xml"
    config.write_text(
        '<config><module name="counts">'
        '<param name="countsScaleFactor" value="100.0"/>'
        "</module></config>", encoding="utf-8")
    assert counts_logic.read_counts_scale_factor(str(config)) == 100.0


def test_read_counts_scale_factor_sin_parametro(tmp_path):
    config = tmp_path / "config.xml"
    config.write_text(
        '<config><module name="counts">'
        '<param name="outputFormat" value="xml"/>'
        "</module></config>", encoding="utf-8")
    assert counts_logic.read_counts_scale_factor(str(config)) is None
    assert counts_logic.read_counts_scale_factor("") is None
    assert counts_logic.read_counts_scale_factor(
        str(tmp_path / "nada.xml")) is None
    config.write_text("<config", encoding="utf-8")
    assert counts_logic.read_counts_scale_factor(str(config)) is None


class _Settings(dict):
    """`QgsSettings` mínimo para probar load/save sin Qt."""

    def value(self, key, default=None, type=None):
        return self.get(key, default)

    def setValue(self, key, value):
        self[key] = value


def test_load_y_save_counts_scale():
    settings = _Settings()
    assert counts_logic.load_counts_scale(settings) == 1.0
    counts_logic.save_counts_scale(settings, 100)
    assert counts_logic.load_counts_scale(settings) == 100.0
    counts_logic.save_counts_scale(settings, 0)
    assert counts_logic.load_counts_scale(settings) == 1.0


def test_load_y_save_sample_percentage():
    settings = _Settings()
    assert counts_logic.load_sample_percentage(settings) == 100.0
    assert counts_logic.load_sample_factor(settings) == 1.0
    counts_logic.save_sample_percentage(settings, 10)
    assert settings[counts_logic.KEY_SAMPLE_PERCENTAGE] == 10.0
    # La clave antigua se sincroniza con el factor equivalente (×10).
    assert settings[counts_logic.KEY_COUNTS_SCALE] == 10.0
    assert counts_logic.load_sample_percentage(settings) == 10.0
    assert counts_logic.load_sample_factor(settings) == 10.0
    assert counts_logic.load_counts_scale(settings) == 10.0
    counts_logic.save_sample_percentage(settings, 0)
    assert counts_logic.load_sample_percentage(settings) == 100.0
    assert counts_logic.load_sample_factor(settings) == 1.0


def test_sample_percentage_migra_la_escala_antigua():
    """Un factor 10 guardado por la UI antigua se muestra como 10 %."""
    settings = _Settings({counts_logic.KEY_COUNTS_SCALE: 10.0})
    assert counts_logic.load_sample_percentage(settings) == 10.0
    assert counts_logic.load_sample_factor(settings) == 10.0
    # La clave vigente manda sobre la antigua cuando ambas existen.
    settings.setValue(counts_logic.KEY_SAMPLE_PERCENTAGE, 25.0)
    assert counts_logic.load_sample_percentage(settings) == 25.0
    assert counts_logic.load_sample_factor(settings) == 4.0


def test_sample_percentage_se_ajusta_a_las_opciones_del_combo():
    settings = _Settings()
    counts_logic.save_sample_percentage(settings, 33)
    assert counts_logic.load_sample_percentage(settings) == 25.0
    counts_logic.save_sample_percentage(settings, "basura")
    assert counts_logic.load_sample_percentage(settings) == 100.0


@pytest.mark.parametrize(
    "percentage,factor",
    [(1, 100.0), (5, 20.0), (10, 10.0), (25, 4.0), (50, 2.0), (100, 1.0)])
def test_muestra_persistida_escala_el_simulado_antes_del_geh(
        percentage, factor):
    """Ver Calibración: el factor derivado del % multiplica el simulado."""
    settings = _Settings()
    counts_logic.save_sample_percentage(settings, percentage)
    scale = counts_logic.load_sample_factor(settings)
    assert scale == pytest.approx(factor)
    counts = CountsData(stations=(CountStation(
        link_id="l1", total=80.0 * factor),), fmt="counts_v1")
    from matsimkit.calibration import LinkVolumes

    volumes = LinkVolumes(daily={"l1": 80.0})
    result = calibrate(counts, volumes, scale=scale)[0]
    assert result.modelled == pytest.approx(80.0 * factor)
    assert result.geh == pytest.approx(0.0)


def test_flujo_hannover_con_prefijo_run_id_y_escala(tmp_path):
    """Fixture real: solo archivos con runId, sin symlinks ni nombres exactos."""
    zstandard = pytest.importorskip("zstandard")
    path = tmp_path / "hannover-1pct.output_links.csv.zst"
    rows = (
        "link,from_node,to_node,length,freespeed,capacity,lanes,modes,"
        "vol_car,geometry\n"
        '1001,n1,n2,200.0,13.9,3600,1,car,80.0,'
        '"LINESTRING ( 0 0, 1 1 )"\n'
    )
    path.write_bytes(zstandard.ZstdCompressor().compress(rows.encode()))

    source = counts_logic.find_volume_source(str(tmp_path))
    assert source == str(path)
    volumes = counts_logic.load_volumes(source)
    counts = CountsData(stations=(CountStation(
        link_id="1001", total=9500.0,
        volumes={hour: 9500.0 / 24.0 for hour in range(1, 25)}),),
        fmt="counts_v1")
    result = calibrate(counts, volumes, scale=100.0)[0]
    assert result.modelled == 8000.0
    assert result.geh == pytest.approx(geh(8000.0, 9500.0))
