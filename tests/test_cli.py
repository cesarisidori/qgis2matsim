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
    # sin ediciones el export es passthrough R0 byte a byte (EOL del input incluido)
    assert ((out1 / "network.xml").read_bytes()
            == (fx / "scenario_min" / "network.xml").read_bytes())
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
    # eqasim falso en tmp_path: doctor solo exige <dir>/matsim/writers.py
    eqasim = tmp_path / "eqasim"
    (eqasim / "matsim").mkdir(parents=True)
    (eqasim / "matsim" / "writers.py").write_text("", encoding="utf-8")
    assert main(["doctor", "--eqasim-dir", str(eqasim)]) == 0
    out = capsys.readouterr().out
    assert "[OK] parser XML fiel" in out
    # un dir sin writers.py no pasa el chequeo (exit 3)
    assert main(["doctor", "--eqasim-dir", str(tmp_path / "no-eqasim")]) == 3


def test_export_cli_replay_journal(tmp_path, fx):
    """load + ediciones (journal en GPKG) + export --gpkg aplica las ediciones."""
    from matsimkit import Scenario, storage

    gpkg = tmp_path / "flow.gpkg"
    assert main(["load", "--dir", str(fx / "scenario_min"), "--out", str(gpkg),
                 "--crs", "EPSG:2154"]) == 0
    sc = Scenario.load(str(fx / "scenario_min"), crs="EPSG:2154")
    sc.conn = storage.open_gpkg(str(gpkg))
    assert sc.edit_attr("network", "l1", "length", "321.0")
    assert sc.edit_attr("config", "qsim", "param:endTime", "31:45:00")
    sc.conn.commit()
    sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", str(gpkg), "--out-dir", str(out)]) == 0
    exported = Scenario.load(str(out), crs="EPSG:2154")
    assert exported.docs["network"].links["l1"].node.attrs["length"] == "321.0"
    assert exported.docs["config"].param("qsim", "endTime") == "31:45:00"

    ej = json.loads((out / "export.json").read_text())
    assert ej["journal"]["applied"] == 2
    assert ej["journal"]["ignored"] == []
    statuses = {e["file"]: e["status"] for e in ej["files"]}
    assert statuses["network.xml"] == "reserialized"
    assert statuses["config.xml"] == "reserialized"
    assert statuses["population.xml"] == "verbatim"  # R0: sin normalización implícita

    # releer el journal en un segundo export reproduce el mismo resultado
    out2 = tmp_path / "out2"
    assert main(["export", "--gpkg", str(gpkg), "--out-dir", str(out2)]) == 0
    assert (out2 / "network.xml").read_bytes() == (out / "network.xml").read_bytes()
    assert (out2 / "config.xml").read_bytes() == (out / "config.xml").read_bytes()


def test_export_no_reserializa_si_el_contenido_no_cambia(tmp_path, fx):
    from matsimkit import Scenario, storage

    gpkg = tmp_path / "noop.gpkg"
    assert main(["load", "--dir", str(fx / "scenario_min"), "--out", str(gpkg),
                 "--crs", "EPSG:2154"]) == 0
    sc = Scenario.load(str(fx / "scenario_min"), crs="EPSG:2154")
    sc.conn = storage.open_gpkg(str(gpkg))
    assert sc.edit_attr("network", "l1", "length", "200.0")  # mismo valor original
    # entrada obsoleta en el journal: la entidad ya no existe → se ignora
    storage.journal_append(sc.conn, "edit", "link", "l-inexistente",
                           {"length": "1"}, {"length": "2"})
    sc.conn.commit()
    sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", str(gpkg), "--out-dir", str(out)]) == 0
    ej = json.loads((out / "export.json").read_text())
    statuses = {e["file"]: e["status"] for e in ej["files"]}
    assert statuses["network.xml"] == "verbatim"
    assert (out / "network.xml").read_bytes() == (
        fx / "scenario_min" / "network.xml").read_bytes()
    assert ej["journal"]["applied"] == 1
    assert [i["entity_id"] for i in ej["journal"]["ignored"]] == ["l-inexistente"]


def test_load_gpkg_existente_exige_overwrite(tmp_path, fx, capsys):
    gpkg = tmp_path / "protegido.gpkg"
    args = ["load", "--dir", str(fx / "scenario_min"), "--out", str(gpkg),
            "--crs", "EPSG:2154"]
    assert main(args) == 0
    assert main(args) == 3
    err = capsys.readouterr().err
    assert "ya existe" in err and "overwrite" in err
    assert main(args + ["--overwrite"]) == 0
