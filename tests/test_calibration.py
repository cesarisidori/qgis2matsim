"""Calibración F4: GEH, volúmenes simulados y comparación con conteos.

Fuentes de volumen verificadas contra matsim-libs master:
``output_links.csv`` (DefaultFiles.linkscsv + LinkStatsControlerListener,
diario por modo), ``linkstats.txt`` (CalcLinkStats, horario y multimodo) y
eventos (VolumesAnalyzer solo incrementa con ``left link``; ``vehicle enters
traffic`` únicamente registra el modo).
"""

import gzip
import sys

import pytest

from matsimkit.calibration import (CalibrationError, LinkVolumes, calibrate,
                                   canonical_link_id, geh, geh_class,
                                   read_link_volumes, summary,
                                   volumes_from_events)
from matsimkit.compress import CompressUnavailable
from matsimkit.counts import CountsData, CountStation, read_counts

OUTPUT_LINKS = (
    "link,from_node,to_node,length,freespeed,capacity,lanes,modes,"
    "vol_car,vol_truck,geometry\n"
    'l1,n1,n2,200.0,13.9,3600,1,car,1000,7,"LINESTRING ( 0 0, 1 1 )"\n'
    'l2,n2,n3,150.0,13.9,3600,1,car,250,0,"LINESTRING ( 1 1, 2 2 )"\n'
)

LINKSTATS = (
    "LINK\tORIG_ID\tFROM\tTO\tLENGTH\tFREESPEED\tCAPACITY\t"
    "HRS0-1min\tHRS0-1avg\tHRS0-1max\tHRS1-2min\tHRS1-2avg\tHRS1-2max\t"
    "HRS0-24min\tHRS0-24avg\tHRS0-24max\t"
    "TRAVELTIME0-1min\tTRAVELTIME0-1avg\tTRAVELTIME0-1max\n"
    "l1\t\tn1\tn2\t200\t13.9\t3600\t"
    "100\t100\t100\t200\t200\t200\t300\t300\t300\t10\t10\t10\n"
)

EVENTS = """<?xml version="1.0" encoding="UTF-8"?>
<events version="1.0">
  <event time="0.0" type="vehicle enters traffic" link="l1" vehicle="v1"/>
  <event time="10.0" type="left link" link="l1" vehicle="v1"/>
  <event time="20.0" type="left link" link="l2" vehicle="v1"/>
  <event time="3700.0" type="left link" link="l1" vehicle="v2"/>
  <event time="3700.0" type="left link" link="l1" vehicle="v2"/>
</events>
"""


# --------------------------------------------------------------------- GEH


def test_geh_formula_estandar():
    assert geh(100, 120) == pytest.approx(1.906925, rel=1e-6)
    assert geh(120, 100) == pytest.approx(1.906925, rel=1e-6)  # simétrico
    assert geh(100, 100) == 0.0
    assert geh(0, 0) == 0.0
    assert geh(0, 5) == pytest.approx(3.162277, rel=1e-6)
    assert geh("100", "120") == pytest.approx(1.906925, rel=1e-6)


@pytest.mark.parametrize("model, count", [
    (-1, 10),
    (10, -1),
    (float("nan"), 10),
    (10, float("nan")),
    (float("inf"), 10),
    (None, 10),
    ("x", 10),
    (True, 10),
])
def test_geh_rechaza_entradas_invalidas(model, count):
    with pytest.raises(ValueError):
        geh(model, count)


@pytest.mark.parametrize("value, expected", [
    (None, "sin_dato"),
    (float("nan"), "sin_dato"),
    ("x", "sin_dato"),
    (0.0, "ok"),
    (4.999, "ok"),
    (5.0, "revisar"),
    (9.999, "revisar"),
    (10.0, "malo"),
    (42.0, "malo"),
])
def test_geh_class_umbrales(value, expected):
    assert geh_class(value) == expected


# ------------------------------------------------ volúmenes de la corrida


def test_output_links_csv_elige_vol_car(tmp_path):
    path = tmp_path / "output_links.csv"
    path.write_text(OUTPUT_LINKS, encoding="utf-8")
    volumes = read_link_volumes(str(path))
    assert volumes.fmt == "output_links"
    assert volumes.mode == "car"
    assert volumes.daily == {"l1": 1000.0, "l2": 250.0}
    assert volumes.hourly == {}
    assert volumes.volume("l2") == 250.0
    assert volumes.volume("nope") is None


def test_output_links_csv_modo_pedido_y_error(tmp_path):
    path = tmp_path / "output_links.csv"
    path.write_text(OUTPUT_LINKS, encoding="utf-8")
    truck = read_link_volumes(str(path), mode="truck")
    assert truck.mode == "truck"
    assert truck.daily == {"l1": 7.0, "l2": 0.0}
    with pytest.raises(CalibrationError) as info:
        read_link_volumes(str(path), mode="bike")
    assert "vol_bike" in str(info.value)


def test_output_links_csv_sin_vol_car_usa_primero(tmp_path):
    path = tmp_path / "output_links.csv"
    path.write_text(
        "link,vol_truck,vol_bike\nl1,3,8\n", encoding="utf-8")
    volumes = read_link_volumes(str(path))
    assert volumes.mode == "bike"
    assert volumes.daily == {"l1": 8.0}


def test_output_links_csv_gz_y_punto_y_coma(tmp_path):
    path = tmp_path / "output_links.csv.gz"
    with gzip.open(path, "wb") as fh:
        fh.write(OUTPUT_LINKS.replace(",", ";").encode("utf-8"))
    volumes = read_link_volumes(str(path))
    assert volumes.daily["l1"] == 1000.0


def test_output_links_csv_zst(tmp_path):
    zstandard = pytest.importorskip("zstandard")
    path = tmp_path / "output_links.csv.zst"
    path.write_bytes(zstandard.ZstdCompressor().compress(
        OUTPUT_LINKS.encode("utf-8")))
    assert read_link_volumes(str(path)).daily["l2"] == 250.0


def test_output_links_csv_duplicado(tmp_path):
    path = tmp_path / "output_links.csv"
    path.write_text("link,vol_car\nl1,1\nl1,2\n", encoding="utf-8")
    with pytest.raises(CalibrationError) as info:
        read_link_volumes(str(path))
    assert "más de una vez" in str(info.value)


def test_csv_generico_diario(tmp_path):
    path = tmp_path / "volumenes.csv"
    path.write_text("link_id,volume\nl1,12\n", encoding="utf-8")
    volumes = read_link_volumes(str(path))
    assert volumes.fmt == "csv"
    assert volumes.daily == {"l1": 12.0}


def test_csv_generico_horario(tmp_path):
    path = tmp_path / "volumenes.csv"
    path.write_text("link_id,hora,volumen_observado\nl1,1,100\nl1,2,150\n",
                    encoding="utf-8")
    volumes = read_link_volumes(str(path))
    assert volumes.fmt == "csv_hourly"
    assert volumes.daily == {"l1": 250.0}
    assert volumes.hourly_for("l1") == {1: 100.0, 2: 150.0}


def test_volumenes_csv_horarios_0_23_se_normalizan(tmp_path):
    """Etiquetas 0..23 (inicio de hora): hora 0 = 00:00–01:00 = hora 1."""
    rows = "\n".join(f"l1,{hour},{10 + hour}" for hour in range(24))
    path = tmp_path / "volumenes.csv"
    path.write_text(f"link_id,hora,volumen_observado\n{rows}\n",
                    encoding="utf-8")
    volumes = read_link_volumes(str(path))
    assert volumes.hourly_for("l1") == {
        hour: 10.0 + hour - 1 for hour in range(1, 25)}
    assert volumes.daily == {"l1": float(10 * 24 + sum(range(24)))}


def test_linkstats_tsv_horario(tmp_path):
    path = tmp_path / "1.linkstats.txt"
    path.write_text(LINKSTATS, encoding="utf-8")
    volumes = read_link_volumes(str(path))
    assert volumes.fmt == "linkstats"
    assert volumes.mode == ""
    assert volumes.hourly_for("l1") == {1: 100.0, 2: 200.0}
    assert volumes.daily == {"l1": 300.0}


def test_linkstats_gz(tmp_path):
    path = tmp_path / "1.linkstats.txt.gz"
    with gzip.open(path, "wb") as fh:
        fh.write(LINKSTATS.encode("utf-8"))
    assert read_link_volumes(str(path)).daily == {"l1": 300.0}


def test_eventos_cuentan_cada_evento_sin_deduplicar(tmp_path):
    path = tmp_path / "output_events.xml"
    path.write_text(EVENTS, encoding="utf-8")
    volumes = read_link_volumes(str(path))
    assert volumes.fmt == "events"
    # Un incremento por evento `left link` (VolumesAnalyzer no deduplica) y
    # `vehicle enters traffic` NO suma volumen.
    assert volumes.hourly_for("l1") == {1: 1.0, 2: 2.0}
    assert volumes.hourly_for("l2") == {1: 1.0}
    assert volumes.daily == {"l1": 3.0, "l2": 1.0}


def test_eventos_sin_vehicle_siguen_contando(tmp_path):
    path = tmp_path / "output_events.xml"
    path.write_text(
        '<events><event time="10" type="left link" link="l1"/>'
        '<event time="20" type="left link" link="l1"/></events>',
        encoding="utf-8")
    assert read_link_volumes(str(path)).daily == {"l1": 2.0}


def test_eventos_gz_streaming(tmp_path):
    path = tmp_path / "output_events.xml.gz"
    with gzip.open(path, "wb") as fh:
        fh.write(EVENTS.encode("utf-8"))
    volumes = read_link_volumes(str(path))
    assert volumes.daily == {"l1": 3.0, "l2": 1.0}


def test_eventos_zst_streaming(tmp_path):
    zstandard = pytest.importorskip("zstandard")
    path = tmp_path / "output_events.xml.zst"
    path.write_bytes(zstandard.ZstdCompressor().compress(EVENTS.encode("utf-8")))
    assert read_link_volumes(str(path)).daily["l1"] == 3.0


def test_eventos_entered_link_no_cuenta_volumen(tmp_path):
    path = tmp_path / "output_events.xml"
    path.write_text(
        '<events><event time="10" type="entered link" link="l1" vehicle="v"/>'
        "</events>", encoding="utf-8")
    with pytest.raises(CalibrationError) as info:
        volumes_from_events(str(path))
    assert "no hay eventos 'left link'" in str(info.value)


def test_eventos_tiempo_negativo_falla(tmp_path):
    path = tmp_path / "output_events.xml"
    path.write_text(
        '<events><event time="-5" type="left link" link="l1"/></events>',
        encoding="utf-8")
    with pytest.raises(CalibrationError) as info:
        volumes_from_events(str(path))
    assert "negativo" in str(info.value)


def test_eventos_overflow_en_hora_25(tmp_path):
    path = tmp_path / "output_events.xml"
    path.write_text(
        '<events>'
        '<event time="10" type="left link" link="l1"/>'
        '<event time="90000" type="left link" link="l1"/>'
        "</events>", encoding="utf-8")
    volumes = volumes_from_events(str(path))
    assert volumes.hourly_for("l1") == {1: 1.0, 25: 1.0}
    assert volumes.daily == {"l1": 2.0}


def test_eventos_renombrados_se_detectan_por_contenido(tmp_path):
    path = tmp_path / "sim.xml"
    path.write_text(EVENTS.replace("output_events", "sim"), encoding="utf-8")
    versions = read_link_volumes(str(path))
    assert versions.fmt == "events" and versions.daily["l1"] == 3.0


def test_eventos_sin_eventos_de_link_fallan(tmp_path):
    path = tmp_path / "output_events.xml"
    path.write_text('<events><event time="1" type="actstart" link="l1" '
                    'person="p1"/></events>', encoding="utf-8")
    with pytest.raises(CalibrationError) as info:
        volumes_from_events(str(path))
    assert "no hay eventos" in str(info.value)


def test_read_link_volumes_archivo_inexistente(tmp_path):
    with pytest.raises(CalibrationError):
        read_link_volumes(str(tmp_path / "nada.csv"))


# --------------------------------------------------------------- calibrate


def _counts(*stations):
    return CountsData(stations=tuple(stations), fmt="counts_v1")


def _full_day(total: float = 240.0) -> dict[int, float]:
    """24 horas repartidas por igual (cobertura completa)."""
    value = total / 24.0
    return {hour: value for hour in range(1, 25)}


def test_calibrate_conserva_links_sin_volumen():
    counts = _counts(
        CountStation(link_id="l1", total=240.0, volumes=_full_day(240.0)),
        CountStation(link_id="l2", total=240.0, volumes=_full_day(240.0)),
    )
    volumes = LinkVolumes(daily={"l1": 240.0}, mode="car")
    results = calibrate(counts, volumes)
    assert [item.link_id for item in results] == ["l1", "l2"]
    assert results[0].modelled == 240.0
    assert results[0].geh == 0.0
    assert results[0].coverage == 24
    assert results[1].modelled is None
    assert results[1].geh is None
    assert results[1].matched is False
    report = summary(results)
    assert report["links"] == 2
    assert report["matched"] == 1
    assert report["unmatched"] == 1
    assert report["ok"] == 1
    assert report["pct_ok"] == 100.0
    assert report["worst_link"] == "l1"
    assert report["scale"] == "diario"
    assert report["scale_factor"] == 1.0


def test_calibrate_escala_multiplica_el_simulado_antes_del_geh():
    """Corrida al 1 %: scale=100 debe comparar el simulado con la demanda real."""
    counts = _counts(CountStation(link_id="l1", total=9500.0,
                                  volumes=_full_day(9500.0)))
    volumes = LinkVolumes(daily={"l1": 80.0})
    base = calibrate(counts, volumes)[0]
    scaled = calibrate(counts, volumes, scale=100.0)[0]
    assert base.modelled == 80.0 and base.geh == pytest.approx(geh(80.0, 9500.0))
    assert scaled.modelled == 8000.0
    assert scaled.geh == pytest.approx(geh(8000.0, 9500.0))
    assert scaled.geh < base.geh
    report = summary([scaled], scale=100.0)
    assert report["scale_factor"] == 100.0
    assert report["scale"] == "diario"


def test_calibrate_escala_tambien_en_el_desglose_horario():
    counts = _counts(CountStation(
        link_id="l1", total=1200.0, volumes={1: 400.0, 2: 800.0}))
    volumes = LinkVolumes(daily={"l1": 15.0},
                          hourly={"l1": {1: 5.0, 2: 10.0}})
    result = calibrate(counts, volumes, scale=100.0)[0]
    hourly = dict(result.hourly)
    assert hourly[1] == pytest.approx(geh(500.0, 400.0))
    assert hourly[2] == pytest.approx(geh(1000.0, 800.0))


@pytest.mark.parametrize("scale", [0, -1, -0.5, "x", float("nan"),
                                   float("inf"), True])
def test_calibrate_rechaza_escala_invalida(scale):
    counts = _counts(CountStation(link_id="l1", total=10.0))
    with pytest.raises(CalibrationError) as info:
        calibrate(counts, LinkVolumes(daily={"l1": 1.0}), scale=scale)
    message = str(info.value)
    assert "factor de escala del simulado" in message
    assert "1.0" in message


def test_calibrate_rechaza_parcial_contra_volumen_diario():
    """CRÍTICO de la auditoría: nunca sumar un día parcial contra un total."""
    counts = _counts(CountStation(link_id="l1", total=150.0,
                                  volumes={1: 100.0, 2: 50.0}))
    volumes = LinkVolumes(daily={"l1": 160.0})
    with pytest.raises(CalibrationError) as info:
        calibrate(counts, volumes)
    message = str(info.value)
    assert "cubre 2 de 24 h" in message and "linkstats.txt" in message


def test_calibrate_parcial_no_falla_si_el_link_no_esta_en_la_simulacion():
    counts = _counts(CountStation(link_id="l9", total=10.0,
                                  volumes={1: 10.0}))
    volumes = LinkVolumes(daily={"l1": 160.0})
    result = calibrate(counts, volumes)[0]
    assert result.geh is None and result.coverage == 1
    assert summary([result])["scale"] == "sin_dato"


def test_calibrate_0_0_no_es_verde():
    counts = _counts(CountStation(link_id="l1", total=0.0,
                                  volumes=_full_day(0.0)))
    result = calibrate(counts, LinkVolumes(daily={"l1": 0.0}))[0]
    assert result.geh is None
    report = summary([result])
    # Sí hay volumen modelado (y link en el archivo): NO es «sin volumen».
    assert report["matched"] == 1 and report["unmatched"] == 0
    assert report["evaluated"] == 0 and report["ok"] == 0
    assert report["scale"] == "sin_dato"


def test_calibrate_parcial_con_fuente_horaria_da_solo_geh_horario():
    counts = _counts(CountStation(
        link_id="l1", total=300.0, volumes={1: 100.0, 2: 200.0}))
    volumes = LinkVolumes(
        daily={"l1": 400.0},
        hourly={"l1": {1: 100.0, 2: 300.0}},
    )
    result = calibrate(counts, volumes)[0]
    assert result.geh is None  # nunca se compara el día parcial con el diario
    assert result.coverage == 2 and result.is_partial is True
    assert result.hourly == ((1, 0.0), (2, pytest.approx(6.324555, rel=1e-5)))
    assert result.max_hourly_geh == pytest.approx(6.324555, rel=1e-5)
    report = summary([result])
    assert report["scale"] == "horario" and report["coverage"] == 2
    assert report["max_hourly_geh"] == pytest.approx(6.324555, rel=1e-5)


def test_calibrate_dia_completo_con_fuente_horaria_da_ambos():
    counts = _counts(CountStation(
        link_id="l1", total=300.0,
        volumes={**{hour: 10.0 for hour in range(1, 25)}, 2: 60.0}))
    volumes = LinkVolumes(
        daily={"l1": 400.0},
        hourly={"l1": {1: 10.0, 2: 50.0}},
    )
    result = calibrate(counts, volumes)[0]
    assert result.geh == pytest.approx(5.3452248, rel=1e-5)
    assert result.coverage == 24
    assert result.hourly == ((1, 0.0), (2, pytest.approx(1.3484, rel=1e-4)))
    report = summary([result])
    assert report["scale"] == "diario" and report["hourly_links"] == 1


def test_conteo_csv_0_23_es_dia_completo_con_linkstats(tmp_path):
    """Conteo con horas 0..23 + linkstats: día completo, sin aviso parcial.

    La hora 0 del conteo (00:00–01:00) se compara contra HRS0-1avg del
    linkstats (hora 1 de MATSim): el desplazamiento mantiene alineadas las
    horas del GEH horario.
    """
    rows = "\n".join(f"l1,{hour},10" for hour in range(24))
    counts_path = tmp_path / "conteos.csv"
    counts_path.write_text(f"link_id,hora,volumen_observado\n{rows}\n",
                           encoding="utf-8")
    linkstats_path = tmp_path / "1.linkstats.txt"
    linkstats_path.write_text(LINKSTATS, encoding="utf-8")
    result = calibrate(read_counts(str(counts_path)),
                       read_link_volumes(str(linkstats_path)))[0]
    assert result.coverage == 24 and result.is_partial is False
    assert result.geh is not None  # hay GEH diario (día completo)
    assert [hour for hour, _geh in result.hourly] == [1, 2]
    report = summary([result])
    assert report["scale"] == "diario" and report["partial"] == 0


def test_conteo_csv_0_22_sigue_avisando_parcial(tmp_path):
    """23 valores únicos en el rango 0..22 = conteo parcial (sí avisa)."""
    rows = "\n".join(f"l1,{hour},10" for hour in range(23))
    counts_path = tmp_path / "conteos.csv"
    counts_path.write_text(f"link_id,hora,volumen_observado\n{rows}\n",
                           encoding="utf-8")
    counts = read_counts(str(counts_path))
    result = calibrate(counts, LinkVolumes(
        daily={"l1": 240.0}, hourly={"l1": {1: 10.0}}))[0]
    assert result.coverage == 23 and result.is_partial is True
    assert result.geh is None  # nunca se compara el día parcial con el diario
    assert result.hourly == ((1, geh(10.0, 10.0)),)


def test_conteo_1_23_tambien_es_parcial(tmp_path):
    """23 valores únicos en el rango 1..23 = conteo parcial (sí avisa)."""
    volumes_xml = "".join(
        f'<volume h="{hour}" val="10"/>' for hour in range(1, 24))
    counts_path = tmp_path / "counts.xml"
    counts_path.write_text(
        f'<counts year="2026"><count loc_id="l1">{volumes_xml}</count>'
        "</counts>", encoding="utf-8")
    counts = read_counts(str(counts_path))
    result = calibrate(counts, LinkVolumes(
        daily={"l1": 240.0}, hourly={"l1": {1: 10.0}}))[0]
    assert result.coverage == 23 and result.is_partial is True
    assert result.geh is None


def test_fixture_de_1_hora_es_parcial_y_no_compara_diario(fx):
    counts = read_counts(str(fx / "counts_v1.xml"))
    volumes = LinkVolumes(daily={"l1": 100.0})
    with pytest.raises(CalibrationError) as info:
        calibrate(counts, volumes)
    assert "cubre 1 de 24 h" in str(info.value)


def test_calibrate_con_counts_xml_completo(tmp_path):
    volumes_xml = "".join(
        f'<volume h="{hour}" val="10"/>' for hour in range(1, 25))
    path = tmp_path / "counts.xml"
    path.write_text(
        f'<counts year="2026"><count loc_id="l1">{volumes_xml}</count>'
        "</counts>", encoding="utf-8")
    result = calibrate(read_counts(str(path)),
                       LinkVolumes(daily={"l1": 240.0}))[0]
    assert result.coverage == 24 and result.geh == 0.0


@pytest.mark.parametrize("value, expected", [
    ("1.0", "1"), (" 1.0 ", "1"), ("1", "1"), (1, "1"), (1.0, "1"),
    ("1.10", "1.1"), ("link-1", "link-1"), (" link-1 ", "link-1"),
    ("9007199254740993", "9007199254740993"), ("", ""), (None, ""),
])
def test_canonical_link_id(value, expected):
    assert canonical_link_id(value) == expected


def test_calibrate_casa_id_double_del_conteo_con_volumen_entero(tmp_path):
    """El CSV de conteos trae ``1.0`` (doble de QGIS) y el volumen ``1``."""
    counts_file = tmp_path / "conteos.csv"
    counts_file.write_text(
        "link_id,volumen_observado\n1.0,100\n2.0,200\n3.0,300\n",
        encoding="utf-8")
    volumes_file = tmp_path / "output_links.csv"
    volumes_file.write_text(
        "link,vol_car\n1,100\n2,200\n3,300\n", encoding="utf-8")
    results = calibrate(read_counts(str(counts_file)),
                        read_link_volumes(str(volumes_file)))
    assert [item.link_id for item in results] == ["1.0", "2.0", "3.0"]
    assert [item.modelled for item in results] == [100.0, 200.0, 300.0]
    assert [item.geh for item in results] == [0.0, 0.0, 0.0]
    report = summary(results)
    assert report["matched"] == 3
    assert report["evaluated"] == 3
    assert report["scale"] == "diario"


def test_calibrate_casa_id_entero_del_conteo_con_volumen_double(tmp_path):
    """El caso inverso: el conteo trae ``1`` y el volumen ``1.0``."""
    counts_file = tmp_path / "conteos.csv"
    counts_file.write_text(
        "link_id,volumen_observado\n1,100\n2,200\n3,300\n",
        encoding="utf-8")
    volumes_file = tmp_path / "output_links.csv"
    volumes_file.write_text(
        "link,vol_car\n1.0,100\n2.0,200\n3.0,300\n", encoding="utf-8")
    volumes = read_link_volumes(str(volumes_file))
    assert set(volumes.daily) == {"1.0", "2.0", "3.0"}
    report = summary(calibrate(read_counts(str(counts_file)), volumes))
    assert report["matched"] == 3
    assert report["evaluated"] == 3
    assert report["max_geh"] == 0.0


def test_calibrate_no_toca_ids_alfanumericos(tmp_path):
    counts_file = tmp_path / "conteos.csv"
    counts_file.write_text(
        "link_id,volumen_observado\nlink-1,100\n", encoding="utf-8")
    volumes = LinkVolumes(daily={"link-1": 120.0}, mode="car")
    result = calibrate(read_counts(str(counts_file)), volumes)[0]
    assert result.link_id == "link-1"
    assert result.modelled == 120.0
    assert result.geh == pytest.approx(geh(120, 100))


def test_calibrate_canoniza_tambien_las_claves_horarias():
    counts = _counts(CountStation(
        link_id="7.0", total=30.0, volumes={1: 10.0, 2: 20.0}))
    volumes = LinkVolumes(
        daily={"7": 30.0},
        hourly={"7.0": {1: 10.0, 2: 20.0}},
    )
    result = calibrate(counts, volumes)[0]
    assert result.modelled == 30.0
    assert result.hourly == ((1, 0.0), (2, 0.0))
    report = summary([result])
    assert report["scale"] == "horario" and report["hourly_links"] == 1


def test_summary_clasifica_umbrales():
    counts = _counts(
        CountStation(link_id="l1", total=100.0, volumes=_full_day(100.0)),
        CountStation(link_id="l2", total=100.0, volumes=_full_day(100.0)),
        CountStation(link_id="l3", total=100.0, volumes=_full_day(100.0)),
    )
    volumes = LinkVolumes(daily={"l1": 100.0, "l2": 180.0, "l3": 400.0})
    report = summary(calibrate(counts, volumes))
    assert report["ok"] == 1
    assert report["revisar"] == 1
    assert report["malo"] == 1
    assert report["max_geh"] == pytest.approx(geh(400, 100))
    assert report["worst_link"] == "l3"


def test_summary_vacio():
    report = summary([])
    assert report["links"] == 0 and report["matched"] == 0
    assert report["unmatched"] == 0 and report["evaluated"] == 0
    assert report["partial"] == 0
    assert report["mean_geh"] is None and report["max_geh"] is None
    assert report["worst_link"] == ""


def test_geh_class_bool_es_sin_dato():
    assert geh_class(True) == "sin_dato"
    assert geh_class(False) == "sin_dato"


def test_miles_rechazado_en_csv_de_conteos(tmp_path):
    path = tmp_path / "conteos.csv"
    path.write_text("link_id;volumen_observado\nl1;1.234\n", encoding="utf-8")
    from matsimkit.counts import CountsError, read_counts_csv

    with pytest.raises(CountsError) as info:
        read_counts_csv(str(path))
    assert "separador de miles" in str(info.value)
    assert "sin separadores" in str(info.value)


def test_miles_rechazado_en_volumenes(tmp_path):
    path = tmp_path / "output_links.csv"
    path.write_text("link;from_node;to_node;modes;vol_car\n"
                    "l1;n1;n2;car;1.234\n", encoding="utf-8")
    with pytest.raises(CalibrationError) as info:
        read_link_volumes(str(path))
    assert "separador de miles" in str(info.value)


def test_output_links_sin_vol_mode_da_error_especifico(tmp_path):
    path = tmp_path / "output_links.csv"
    path.write_text("link,from_node,to_node,modes,geometry\n"
                    "l1,n1,n2,car,\"LINESTRING ( 0 0, 1 1 )\"\n",
                    encoding="utf-8")
    with pytest.raises(CalibrationError) as info:
        read_link_volumes(str(path))
    assert "no registró volúmenes" in str(info.value)


def test_atributo_vol_no_se_confunde_con_modo(tmp_path):
    """En output_links, un atributo `vol_x` tras los modos no es un modo."""
    path = tmp_path / "output_links.csv"
    path.write_text(
        "link,from_node,to_node,modes,vol_car,vol_atributo,geometry\n"
        'l1,n1,n2,car,100,999,"LINESTRING ( 0 0, 1 1 )"\n',
        encoding="utf-8")
    volumes = read_link_volumes(str(path))
    assert volumes.mode == "car" and volumes.daily == {"l1": 100.0}


def test_csv_volumenes_multiframe_zst(tmp_path):
    zstandard = pytest.importorskip("zstandard")
    data = b"link,vol_car\nl1,100\nl2,200\n"
    path = tmp_path / "output_links.csv.zst"
    compressor = zstandard.ZstdCompressor()
    path.write_bytes(compressor.compress(data[:9]) + compressor.compress(data[9:]))
    assert read_link_volumes(str(path)).daily == {"l1": 100.0, "l2": 200.0}


def test_zst_corrupto_da_error_claro(tmp_path):
    zstandard = pytest.importorskip("zstandard")
    path = tmp_path / "output_links.csv.zst"
    path.write_bytes(b"\x28\xb5\x2f\xfdno-es-zstd")
    with pytest.raises(CalibrationError) as info:
        read_link_volumes(str(path))
    assert "No se pudo descomprimir" in str(info.value)


def test_zst_sin_backend_da_mensaje_claro(tmp_path, monkeypatch):
    """Sin `zstandard`, read_link_volumes falla con la instrucción de instalación."""
    path = tmp_path / "output_links.csv.zst"
    path.write_bytes(b"no importa el contenido")
    monkeypatch.setitem(sys.modules, "zstandard", None)
    with pytest.raises(CompressUnavailable) as info:
        read_link_volumes(str(path))
    assert "zstandard" in str(info.value)


def test_csv_volumenes_utf16_da_error_claro(tmp_path):
    path = tmp_path / "volumenes.csv"
    path.write_bytes("link,vol_car\nl1,1\n".encode("utf-16"))
    with pytest.raises(CalibrationError) as info:
        read_link_volumes(str(path))
    assert "UTF-16" in str(info.value)


def test_cobertura_por_link_conserva_diario_de_los_completos():
    """Regresión de la re-auditoría: un link parcial no anula a los completos."""
    counts = _counts(
        CountStation(link_id="completo", total=240.0,
                     volumes=_full_day(240.0)),
        CountStation(link_id="parcial", total=150.0,
                     volumes={1: 100.0, 2: 50.0}),
    )
    volumes = LinkVolumes(daily={"completo": 240.0, "parcial": 160.0})
    results = {item.link_id: item for item in calibrate(counts, volumes)}
    assert results["completo"].geh == 0.0
    assert results["completo"].coverage == 24
    assert results["parcial"].geh is None
    assert results["parcial"].coverage == 2
    report = summary(list(results.values()))
    assert report["matched"] == 2 and report["unmatched"] == 0
    assert report["evaluated"] == 1 and report["partial"] == 1
    assert report["scale"] == "diario"


def test_hora_25_de_eventos_sesga_el_geh_diario_pero_no_el_horario(tmp_path):
    """Sesgo conocido y documentado: el diario incluye el overflow (hora 25)."""
    times = [(hour - 1) * 3600 + 10 for hour in range(1, 25)] + [90000]
    events = "".join(
        f'<event time="{time}" type="left link" link="l1"/>'
        for time in times)
    path = tmp_path / "output_events.xml"
    path.write_text(f"<events>{events}</events>", encoding="utf-8")
    volumes = volumes_from_events(str(path))
    counts = _counts(CountStation(link_id="l1", total=240.0,
                                  volumes=_full_day(240.0)))
    assert volumes.hourly_for("l1")[25] == 1.0
    assert volumes.daily["l1"] == 25.0
    result = calibrate(counts, volumes)[0]
    assert result.coverage == 24
    assert result.geh == pytest.approx(geh(25.0, 240.0))
    assert len(result.hourly) == 24  # la hora 25 no se compara por hora


def test_volumenes_csv_horarios_rechazan_duplicado(tmp_path):
    path = tmp_path / "volumenes.csv"
    path.write_text("link_id,hora,volumen_observado\nl1,1,10\nl1,1,20\n",
                    encoding="utf-8")
    with pytest.raises(CalibrationError) as info:
        read_link_volumes(str(path))
    assert "repetido en la hora 1" in str(info.value)


def test_gz_truncado_da_error_claro(tmp_path):
    import gzip

    complete = tmp_path / "completo.csv.gz"
    data = b"link,vol_car\nl1,100\nl2,200\n"
    with gzip.open(complete, "wb") as fh:
        fh.write(data)
    truncated = tmp_path / "truncado.csv.gz"
    truncated.write_bytes(complete.read_bytes()[:-8])
    with pytest.raises(CalibrationError) as info:
        read_link_volumes(str(truncated))
    assert "truncado" in str(info.value)


def test_eventos_gz_truncado_da_error_claro(tmp_path):
    import gzip

    complete = tmp_path / "completo.xml.gz"
    with gzip.open(complete, "wb") as fh:
        fh.write(b'<events><event time="1" type="left link" link="l1"/>'
                 b"</events>")
    truncated = tmp_path / "truncado.xml.gz"
    truncated.write_bytes(complete.read_bytes()[:-8])
    with pytest.raises(CalibrationError) as info:
        read_link_volumes(str(truncated))
    assert "truncado" in str(info.value)
