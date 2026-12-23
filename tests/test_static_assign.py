"""Asignación estática (F4.4): tabla de links, validación de entrada y motor."""
from __future__ import annotations

import csv
import shutil
import sys
from pathlib import Path

import pytest

from matsimkit.static_assign import (StaticAssignError, links_rows_from_gpkg,
                                     links_rows_from_scenario, run_static_assign)

NUMERIC_NETWORK = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE network SYSTEM "http://www.matsim.org/files/dtd/network_v2.dtd">
<network name="numeric">
  <nodes>
    <node id="1" x="0.0" y="0.0"/>
    <node id="2" x="100.0" y="0.0"/>
    <node id="3" x="200.0" y="0.0"/>
  </nodes>
  <links capperiod="01:00:00">
    <link id="a" from="1" to="2" length="100.0" freespeed="10.0" capacity="600" modes="car"/>
    <link id="b" from="2" to="3" length="100.0" freespeed="10.0" capacity="600" modes="car"/>
    <link id="ar" from="2" to="1" length="100.0" freespeed="10.0" capacity="600" modes="car"/>
    <link id="br" from="3" to="2" length="100.0" freespeed="10.0" capacity="600" modes="car"/>
  </links>
</network>
"""


def _numeric_scenario(tmp_path: Path):
    from matsimkit.session import Scenario

    return Scenario.load(_numeric_src(tmp_path), crs="EPSG:2154")


def _numeric_src(tmp_path: Path) -> str:
    src = tmp_path / "red_numeric"
    src.mkdir(exist_ok=True)
    (src / "network.xml").write_text(NUMERIC_NETWORK, encoding="utf-8")
    return str(src)


def _network_xml(links_xml: str) -> str:
    return NUMERIC_NETWORK.replace(
        '<link id="a" from="1" to="2" length="100.0" freespeed="10.0" '
        'capacity="600" modes="car"/>', links_xml)


def _scenario_from_links_xml(tmp_path: Path, links_xml: str, name: str):
    from matsimkit.session import Scenario

    src = tmp_path / name
    src.mkdir()
    (src / "network.xml").write_text(_network_xml(links_xml), encoding="utf-8")
    return Scenario.load(str(src), crs="EPSG:2154")


def _scenario_min(tmp_path: Path, fx: Path):
    from matsimkit.session import Scenario

    src = tmp_path / "min"
    src.mkdir()
    shutil.copy(Path(fx) / "scenario_min" / "network.xml", src / "network.xml")
    return Scenario.load(str(src), crs="EPSG:2154")


def _link_rows():
    # como links_rows_from_*: link_id interno entero + matsim_id preservado
    return [_row(1, 1, 2, "11"), _row(2, 2, 3, "12"),
            _row(3, 2, 1, "21"), _row(4, 3, 2, "22")]


def _row(link_id, a, b, matsim_id=None, length="100.0", freespeed="10.0", capacity="600.0"):
    length_num = float(length)
    return {"link_id": int(link_id), "matsim_id": str(matsim_id or link_id),
            "a_node": int(a), "b_node": int(b), "direction": 1,
            "length": length_num, "free_flow_time": length_num / float(freespeed),
            "capacity": float(capacity) if capacity is not None else None}


def _write_od(path: Path, rows: list[tuple[str, str, str]]) -> None:
    with open(path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, delimiter=";")
        writer.writerow(["zona_origen", "zona_destino", "proposito", "viajes"])
        writer.writerows(rows)


# ------------------------------------------------------------------ tabla links

def test_links_rows_from_scenario_numeric_ids(tmp_path):
    sc = _numeric_scenario(tmp_path)
    try:
        rows = links_rows_from_scenario(sc)
    finally:
        sc.close()
    by_id = {r["matsim_id"]: r for r in rows}
    assert by_id["a"]["a_node"] == 1 and by_id["a"]["b_node"] == 2
    assert by_id["a"]["direction"] == 1
    assert by_id["a"]["free_flow_time"] == pytest.approx(10.0)
    assert by_id["ar"]["capacity"] == 600.0
    # ids internos secuenciales únicos para aequilibrae
    assert sorted(r["link_id"] for r in rows) == [1, 2, 3, 4]


def test_links_rows_rejectan_ids_no_numericos(tmp_path, fx):
    # scenario_min usa nodos n1..n4: entrada inválida con mensaje accionable
    sc = _scenario_min(tmp_path, fx)
    try:
        with pytest.raises(StaticAssignError, match="no es un entero"):
            links_rows_from_scenario(sc)
    finally:
        sc.close()


def test_links_rows_rejectan_self_loop_y_length_invalida(tmp_path):
    from matsimkit.session import Scenario

    src = tmp_path / "selfloop"
    src.mkdir()
    (src / "network.xml").write_text(_network_xml(
        '<link id="a" from="1" to="1" length="100.0" freespeed="10.0" '
        'capacity="600" modes="car"/>'), encoding="utf-8")
    sc = Scenario.load(str(src), crs="EPSG:2154")
    try:
        with pytest.raises(StaticAssignError, match="self-loop"):
            links_rows_from_scenario(sc)
    finally:
        sc.close()
    src2 = tmp_path / "len0"
    src2.mkdir()
    (src2 / "network.xml").write_text(_network_xml(
        '<link id="a" from="1" to="2" length="0.0" freespeed="10.0" '
        'capacity="600" modes="car"/>'), encoding="utf-8")
    sc2 = Scenario.load(str(src2), crs="EPSG:2154")
    try:
        with pytest.raises(StaticAssignError, match="length del link"):
            links_rows_from_scenario(sc2)
    finally:
        sc2.close()


def test_links_rows_from_gpkg(tmp_path, fx):
    from matsimkit.session import Scenario
    from matsimkit.static_assign import run_from_source

    gpkg = tmp_path / "sesion.gpkg"
    Scenario.load(str(fx / "scenario_min"), out_gpkg=str(gpkg),
                  crs="EPSG:2154")
    with pytest.raises(StaticAssignError, match="no es un entero"):
        links_rows_from_gpkg(str(gpkg))
    # la validación de ids falla ANTES de intentar importar aequilibrae
    with pytest.raises(StaticAssignError, match="no es un entero"):
        run_from_source(str(gpkg), gpkg=True, od_csv=str(tmp_path / "od.csv"),
                        out_csv=str(tmp_path / "out.csv"))
    with pytest.raises(StaticAssignError, match="no existe el GPKG"):
        links_rows_from_gpkg(str(tmp_path / "falta.gpkg"))


# ------------------------------------------------------------------ demanda OD

def test_od_rechaza_zonas_desconocidas_con_muestra(tmp_path):
    od = tmp_path / "od.csv"
    _write_od(od, [("1", "3", "trabajo", "50"), ("1", "99", "trabajo", "10")])
    with pytest.raises(StaticAssignError,
                       match="zona\\(s\\) del CSV de OD no son nodos"):
        run_static_assign(_link_rows(), str(od), str(tmp_path / "out.csv"))


def test_od_rechaza_proposito_ausente(tmp_path):
    od = tmp_path / "od.csv"
    _write_od(od, [("1", "3", "educacion", "50")])
    with pytest.raises(StaticAssignError,
                       match="no tiene filas con propósito 'work'"):
        run_static_assign(_link_rows(), str(od), str(tmp_path / "out.csv"))


def test_out_no_puede_pisar_el_od(tmp_path):
    od = tmp_path / "od.csv"
    _write_od(od, [("1", "3", "trabajo", "50")])
    with pytest.raises(StaticAssignError, match="no puede pisar el CSV de OD"):
        run_static_assign(_link_rows(), str(od), str(od))


def test_algoritmo_desconocido(tmp_path):
    od = tmp_path / "od.csv"
    _write_od(od, [("1", "3", "trabajo", "50")])
    with pytest.raises(StaticAssignError, match="no soportado"):
        run_static_assign(_link_rows(), str(od), str(tmp_path / "out.csv"),
                          algorithm="duart")


def test_motor_ausente_error_instalar(tmp_path, monkeypatch):
    # con entrada válida el fallo llega al import perezoso del motor y explica
    # cómo instalar el extra
    od = tmp_path / "od.csv"
    _write_od(od, [("1", "3", "trabajo", "50")])
    monkeypatch.setitem(sys.modules, "aequilibrae", None)
    with pytest.raises(StaticAssignError, match="matsimkit\\[assign\\]"):
        run_static_assign(_link_rows(), str(od), str(tmp_path / "out.csv"))


def test_cli_od_invalido_devuelve_2(tmp_path, fx, monkeypatch):
    """Contrato de la CLI: demanda inválida (cabecera/dialecto) es exit 2,
    no 3 — la UI clasifica con mensajes accionables por exit code."""
    import matsimkit.cli as cli
    from matsimkit.session import Scenario

    gpkg = tmp_path / "sesion.gpkg"
    Scenario.load(str(fx / "scenario_min"), out_gpkg=str(gpkg),
                  crs="EPSG:2154")
    od = tmp_path / "od_mala.csv"
    od.write_text("foo;bar;baz;qux\n1;2;trabajo;10\n", encoding="utf-8")
    argv = cli.build_parser().parse_args(
        ["assign", "--gpkg", str(gpkg), "--od", str(od),
         "--out", str(tmp_path / "out.csv")])
    assert cli.cmd_assign(argv) == 2


def test_modulo_no_importa_aequilibrae_al_importarse():
    import matsimkit.static_assign  # noqa: F401

    assert "aequilibrae" not in sys.modules
    assert "pandas" not in sys.modules


# ------------------------------------------------------- motor (skip si falta)

def test_aon_cadena_exacta_y_csv_salida(tmp_path):
    pytest.importorskip("aequilibrae")
    od = tmp_path / "od.csv"
    _write_od(od, [("1", "3", "trabajo", "50")])
    summary = run_static_assign(_link_rows(), str(od), str(tmp_path / "cargas.csv"))
    assert summary["demand"] == pytest.approx(50.0)
    assert summary["pairs"] == 1
    rows = {}
    with open(tmp_path / "cargas.csv", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        assert reader.fieldnames == ["link", "vol_car"]
        for row in reader:
            rows[row["link"]] = float(row["vol_car"])
    # cadena 1→2→3: los 50 viajes por 11 y 12; sentidos inversos en 0
    assert rows["11"] == pytest.approx(50.0)
    assert rows["12"] == pytest.approx(50.0)
    assert rows["21"] == pytest.approx(0.0)
    assert rows["22"] == pytest.approx(0.0)


def test_msa_con_congestion_usa_capacity(tmp_path):
    pytest.importorskip("aequilibrae")
    od = tmp_path / "od.csv"
    _write_od(od, [("1", "3", "trabajo", "500")])
    summary = run_static_assign(_link_rows(), str(od),
                                str(tmp_path / "cargas.csv"),
                                algorithm="msa", iterations=5)
    assert summary["demand"] == pytest.approx(500.0)
    with open(tmp_path / "cargas.csv", encoding="utf-8") as fh:
        rows = {r["link"]: float(r["vol_car"]) for r in csv.DictReader(fh)}
    # sin rutas alternativas la totalidad llega igual, aunque esté saturado
    assert rows["11"] == pytest.approx(500.0)
    assert rows["12"] == pytest.approx(500.0)


# --------------------------------------------------------------------- CLI

def test_cli_assign_salida_y_errores(tmp_path, capsys):
    from matsimkit.cli import main

    od = tmp_path / "od.csv"
    # entrada inválida (zona inexistente) → exit 2 accionable, sin motor
    _write_od(od, [("1", "99", "trabajo", "50")])
    assert main(["assign", "--file", _numeric_src(tmp_path),
                 "--od", str(od), "--out", str(tmp_path / "c.csv")]) == 2
    assert "ASIGNACIÓN RECHAZADA" in capsys.readouterr().err
    # falta --out → argparse error (SystemExit)
    with pytest.raises(SystemExit):
        main(["assign", "--file", _numeric_src(tmp_path), "--od", str(od)])
