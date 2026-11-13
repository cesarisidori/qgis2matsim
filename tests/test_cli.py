"""CLI: comandos y flags; --crs headless; exit codes 0/1/2/3."""
import json
import sqlite3

import pytest

from matsimkit.cli import main


def test_load_y_validate_headless(tmp_path, fx):
    gpkg = tmp_path / "escenario.gpkg"
    assert main(["load", "--dir", str(fx / "scenario_min"), "--out", str(gpkg),
                 "--crs", "EPSG:2154"]) == 0
    conn = sqlite3.connect(str(gpkg))
    assert conn.execute("SELECT value FROM mk_scenario_meta WHERE key="
                        "'scenario:crs_confirmed'").fetchone()[0] == "True"
    conn.close()
    assert main(["validate", "--gpkg", str(gpkg)]) == 0


def test_validate_formatos_salida(tmp_path, fx, capsys):
    assert main(["validate", "--dir", str(fx / "scenario_min"), "--crs", "EPSG:2154",
                 "--format", "sarif"]) == 0
    sarif = json.loads(capsys.readouterr().out)
    assert sarif["version"] == "2.1.0"
    assert main(["validate", "--dir", str(fx / "scenario_min"), "--crs", "EPSG:2154",
                 "--format", "json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert isinstance(rows, list)


def test_validate_exit_codes(tmp_path, fx, capsys):
    assert main(["validate", "--dir", str(fx / "corrupt")]) == 1  # hay errores
    assert main(["validate", "--dir", str(fx / "corrupt"), "--rules", "NET-005"]) == 2
    assert main(["validate", "--dir", str(fx / "corrupt"), "--rules", "NET-005",
                 "--min-severity", "error"]) == 0  # filtrada por severidad
    assert main(["load", "--dir", str(fx / "corrupt"), "--out", str(tmp_path / "x.gpkg")]) == 3


def test_validate_waived_desde_gpkg(tmp_path, fx, capsys):
    gpkg = tmp_path / "w.gpkg"
    assert main(["load", "--dir", str(fx / "scenario_min"), "--out", str(gpkg),
                 "--crs", "EPSG:2154"]) == 0
    # carga un gpkg corrupto y waive todos sus errores via mk_findings
    gpkg2 = tmp_path / "c.gpkg"
    from matsimkit import Scenario, storage

    sc = Scenario.load(str(fx / "corrupt"), out_gpkg=str(gpkg2))
    ctx = None
    from matsimkit.validation import run_rules, ValidationCtx

    findings = run_rules(ValidationCtx(sc))
    for f in findings:
        if f.severity == "error":
            storage.upsert_finding(sc.conn, f.rule_id, f.severity, f.entity_type,
                                   f.entity_id, f.message, waived=True,
                                   justification="waive test")
    sc.conn.commit()
    sc.close()
    assert main(["validate", "--gpkg", str(gpkg2)]) == 2  # solo warns → 2
    out = capsys.readouterr().out
    assert "[WAIVED]" in out


def test_export_flujo_completo(tmp_path, fx):
    gpkg = tmp_path / "e.gpkg"
    assert main(["load", "--dir", str(fx / "scenario_min"), "--out", str(gpkg),
                 "--crs", "EPSG:2154"]) == 0
    out1 = tmp_path / "out1"
    assert main(["export", "--gpkg", str(gpkg), "--out-dir", str(out1)]) == 0
    assert (out1 / "network.xml").exists() and (out1 / "export.json").exists()
    # dir no vacío sin --overwrite → exit 1
    assert main(["export", "--gpkg", str(gpkg), "--out-dir", str(out1)]) == 1
    # con --overwrite → ok
    assert main(["export", "--gpkg", str(gpkg), "--out-dir", str(out1),
                 "--overwrite"]) == 0
    # filtro de formatos: population → orphan
    out2 = tmp_path / "out2"
    assert main(["export", "--gpkg", str(gpkg), "--out-dir", str(out2),
                 "--formats", "network,config"]) == 0
    assert (out2 / "network.xml").exists()
    assert not (out2 / "population.xml").exists()
    ej = json.loads((out2 / "export.json").read_text())
    by_status = {}
    for e in ej["files"]:
        by_status.setdefault(e["status"], []).append(e["file"])
    assert "population.xml" in by_status.get("orphan", [])


def test_export_sin_crs_bloqueado(tmp_path, fx):
    gpkg = tmp_path / "nc.gpkg"
    assert main(["load", "--dir", str(fx / "scenario_min"), "--out", str(gpkg)]) == 0
    assert main(["export", "--gpkg", str(gpkg), "--out-dir", str(tmp_path / "o")]) == 1


def test_run_stub_y_doctor(tmp_path, fx, capsys):
    assert main(["run"]) == 2
    assert "F4" in capsys.readouterr().err
    assert main(["doctor", "--eqasim-dir", "/home/cisidor0/eqasim-france"]) == 0
    out = capsys.readouterr().out
    assert "[OK] parser XML fiel" in out
