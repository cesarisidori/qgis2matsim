"""Tests puros del perfil horario 24 h de Ajuste Rápido (sin PyQGIS).

Cubren la frontera documentada en ``linkstats_logic``: descubrimiento del
``linkstats.txt`` de la iteración más alta (y eventos pequeños como
alternativa), lectura de las 24 horas del link y comparación observado vs
simulado con GEH. El parseo en sí lo aporta ``matsimkit.calibration``.
"""

import gzip
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
for _path in (REPO / "src", REPO / "plugin"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from qgis2matsim import linkstats_logic  # noqa: E402


def _linkstats_text(link_id="l1", base=100.0, columns=24):
    header = ["LINK"] + [f"HRS{hour}-{hour + 1}avg" for hour in range(columns)]
    row = [link_id] + [str(base + hour) for hour in range(columns)]
    return "\t".join(header) + "\n" + "\t".join(row) + "\n"


def _write_linkstats(directory, iteration, link_id="l1", base=100.0):
    folder = Path(directory) / "ITERS" / f"it.{iteration}"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{iteration}.linkstats.txt"
    path.write_text(_linkstats_text(link_id, base), encoding="utf-8")
    return path


def test_find_linkstats_elige_la_iteracion_mas_alta(tmp_path):
    _write_linkstats(tmp_path, 1)
    _write_linkstats(tmp_path, 2)
    latest = _write_linkstats(tmp_path, 10)

    assert linkstats_logic.find_linkstats(str(tmp_path)) == str(latest)
    assert linkstats_logic.find_linkstats(str(tmp_path / "no-existe")) is None


def test_find_linkstats_acepta_sufijo_comprimido(tmp_path):
    path = _write_linkstats(tmp_path, 3)
    compressed = path.with_name(path.name + ".gz")
    with open(path, "rb") as source, gzip.open(compressed, "wb") as target:
        target.write(source.read())
    path.unlink()

    assert linkstats_logic.find_linkstats(str(tmp_path)) == str(compressed)
    assert linkstats_logic.link_hourly(str(compressed), "l1")[1] == 100.0


def test_output_dir_for_source_reconoce_archivo_y_descarta_uris(tmp_path):
    output = tmp_path / "output_links.csv"
    output.write_text("link,vol_car\n", encoding="utf-8")
    gpkg = tmp_path / "sesion.gpkg"

    assert linkstats_logic.output_dir_for_source(str(output)) == str(tmp_path)
    assert linkstats_logic.output_dir_for_source(
        f"{gpkg}|layername=mk_links") == str(tmp_path)
    assert linkstats_logic.output_dir_for_source(
        "memory?crs=EPSG:25830&field=id") is None
    assert linkstats_logic.output_dir_for_source("") is None


def test_hourly_source_prefiere_linkstats_sobre_eventos(tmp_path):
    linkstats = _write_linkstats(tmp_path, 1)
    (tmp_path / "output_events.xml").write_text(
        '<events><event type="left link" link="l1" time="0"/></events>',
        encoding="utf-8")

    source = linkstats_logic.hourly_source([str(tmp_path)])
    assert source.path == str(linkstats)
    assert source.kind == "linkstats"


def test_hourly_source_usa_eventos_pequenos(tmp_path):
    events = tmp_path / "output_events.xml"
    events.write_text(
        '<events><event type="left link" link="l1" time="3600"/></events>',
        encoding="utf-8")

    source = linkstats_logic.hourly_source([str(tmp_path)])
    assert source.path == str(events)
    assert source.kind == "events"
    assert linkstats_logic.link_hourly(source.path, "l1") == {2: 1.0}


def test_hourly_source_no_lee_eventos_grandes(tmp_path):
    events = tmp_path / "output_events.xml"
    events.write_text("<events/>", encoding="utf-8")
    os.truncate(events, linkstats_logic.MAX_EVENTS_BYTES + 1)

    source = linkstats_logic.hourly_source([str(tmp_path)])
    assert source.path == ""
    assert "límite" in source.note
    # El límite es un parámetro explícito: el test no depende de la constante.
    assert linkstats_logic.hourly_source(
        [str(tmp_path)], max_events_bytes=10 ** 9).kind == "events"


def test_link_hourly_aisla_el_link_y_normaliza_ids(tmp_path):
    header = ["LINK"] + [f"HRS{hour}-{hour + 1}avg" for hour in range(24)]
    first = ["1"] + [str(10 + hour) for hour in range(24)]
    second = ["2"] + [str(20 + hour) for hour in range(24)]
    path = tmp_path / "5.linkstats.txt"
    path.write_text("\n".join("\t".join(row) for row in
                              (header, first, second)) + "\n",
                    encoding="utf-8")

    assert linkstats_logic.link_hourly(path, "1.0")[1] == 10.0
    assert linkstats_logic.link_hourly(path, "2")[24] == 43.0
    assert linkstats_logic.link_hourly(path, "3") == {}


def test_hourly_rows_compara_las_24_horas_y_calcula_geh():
    rows = linkstats_logic.hourly_rows(
        {1: 100.0, 12: 1200.0}, {1: 110.0})

    assert len(rows) == 24
    assert rows[0].hour == 1
    assert rows[0].observed == 100.0
    assert rows[0].simulated == 110.0
    assert rows[0].geh == pytest.approx(
        (2.0 * (110.0 - 100.0) ** 2 / 210.0) ** 0.5)
    assert rows[11].observed == 1200.0
    assert rows[11].simulated is None
    assert rows[11].geh is None
    assert rows[2].geh is None

    observed, simulated, worst = linkstats_logic.totals(rows)
    assert observed == pytest.approx(1300.0)
    assert simulated == pytest.approx(110.0)
    assert worst == pytest.approx(rows[0].geh)


def test_totals_sin_datos_devuelve_none():
    rows = linkstats_logic.hourly_rows()
    assert linkstats_logic.totals(rows) == (None, None, None)


def test_hourly_geh_ignora_volumenes_invalidos():
    assert linkstats_logic.hourly_geh(None, 100) is None
    assert linkstats_logic.hourly_geh(100, None) is None
    assert linkstats_logic.hourly_geh(-1, 100) is None
