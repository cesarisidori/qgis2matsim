"""Pruebas de la lógica del panel de validación (F2.3), sin QGIS.

Cubre los dos caminos del panel: leer los findings persistidos en `mk_findings`
y revalidar con las reglas reales del núcleo. Los fixtures son los de F1
(`tests/fixtures/corrupt`, que produce errores y warnings reales), así que los
resultados se contrastan con `run_rules`/`exit_code`/`findings_to_sarif` de
matsimkit, no con valores inventados.
"""

import importlib.util
import json
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO / "plugin" / "qgis2matsim"
FIXTURES = REPO / "tests" / "fixtures"
CORRUPT = FIXTURES / "corrupt"

if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

_SPEC = importlib.util.spec_from_file_location(
    "qgis2matsim_validate_logic", PLUGIN_DIR / "validate_logic.py")
validate_logic = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(validate_logic)

from matsimkit import Scenario, storage  # noqa: E402 - tras fijar sys.path
from matsimkit.validation import (ValidationCtx, exit_code,  # noqa: E402
                                  findings_to_sarif, load_overrides, run_rules)


def _copy_scenario(tmp_path, name="corrupt"):
    """Copia el fixture para poder escribir `matsimkit.rules.json` sin tocar tests/."""
    destination = tmp_path / name
    shutil.copytree(CORRUPT, destination)
    return destination


def _make_gpkg(tmp_path, crs="EPSG:2154", name="sesion.gpkg"):
    """GPKG real por el mismo camino que la importación del plugin."""
    scenario = _copy_scenario(tmp_path)
    gpkg = tmp_path / name
    sc = Scenario.load(str(scenario), out_gpkg=str(gpkg), crs=crs)
    sc.close()
    return gpkg, scenario


def _core_findings(scenario, gpkg, overrides=None):
    """Findings del núcleo con el journal del GPKG (autoridad del contraste)."""
    sc = Scenario.load(str(scenario), crs="EPSG:2154", journal=str(gpkg))
    try:
        return run_rules(ValidationCtx(sc, overrides or {}))
    finally:
        sc.close()


def _finding_key(finding):
    return (finding.rule_id, finding.severity, finding.entity_type,
            finding.entity_id, finding.message, finding.waived)


def _dict_key(finding):
    return (finding["rule_id"], finding["severity"], finding["entity_type"],
            finding["entity_id"], finding["message"], finding["waived"])


def test_load_findings_tras_revalidar_coincide_con_el_core(tmp_path):
    """(a) La foto persistida refleja `run_rules` del núcleo."""
    gpkg, scenario = _make_gpkg(tmp_path)
    expected = _core_findings(scenario, gpkg)

    ok, message, summary = validate_logic.revalidate(str(gpkg))
    assert ok is True, message

    ok, message, rows = validate_logic.load_findings(str(gpkg))
    assert ok is True, message
    assert rows, "la revalidación debe persistir findings"
    assert {_dict_key(row) for row in rows} == {_finding_key(f) for f in expected}
    assert len(rows) == summary["total"]
    # orden: primero los errores (mismo criterio que run_rules)
    assert rows[0]["severity"] == "error"
    assert all("fingerprint" in row and row["fingerprint"] for row in rows)


def test_gpkg_recien_importado_auto_revalida(tmp_path):
    """GPKG recién importado: sin findings persistidos ⇒ el panel auto-revalida.

    Verificado en F1: `Scenario.load`/`validate` de matsimkit no escriben
    `mk_findings`; por eso el panel decide con `should_auto_revalidate` y lanza
    `revalidate` en background. Aquí se cubre esa vía en la lógica pura.
    """
    gpkg, _scenario = _make_gpkg(tmp_path)
    ok, message, rows = validate_logic.load_findings(str(gpkg))
    assert ok is True
    assert rows == []
    assert "Revalidar" in message

    conn = sqlite3.connect(str(gpkg))
    try:
        count = conn.execute("SELECT COUNT(*) FROM mk_findings").fetchone()[0]
    finally:
        conn.close()
    assert count == 0

    # decisión del panel: auto activo + sin findings + escenario registrado
    assert validate_logic.should_auto_revalidate(str(gpkg), rows, True) is True
    assert validate_logic.should_auto_revalidate(str(gpkg), rows, False) is False
    assert validate_logic.should_auto_revalidate(
        str(gpkg), [{"rule_id": "X"}], True) is False

    # lo que ejecuta el QgsTask: tras revalidar la tabla queda poblada
    ok, message, summary = validate_logic.revalidate(str(gpkg))
    assert ok is True, message
    ok, message, rows = validate_logic.load_findings(str(gpkg))
    assert ok is True and rows
    assert len(rows) == summary["total"]
    # ya con findings, el panel no vuelve a auto-revalidar
    assert validate_logic.should_auto_revalidate(str(gpkg), rows, True) is False


def test_revalidate_corrupt_exit_code_y_resumen(tmp_path):
    """(b) Corrupt ⇒ exit_code=1 y conteos coherentes con el núcleo."""
    gpkg, scenario = _make_gpkg(tmp_path)
    steps = []
    ok, message, summary = validate_logic.revalidate(
        str(gpkg), progress=steps.append)

    assert ok is True, message
    expected = _core_findings(scenario, gpkg)
    assert summary["exit_code"] == exit_code(expected) == 1
    assert summary["total"] == len(expected)
    counts = summary["counts"]
    assert counts["error"] == sum(
        1 for f in expected if f.severity == "error" and not f.waived)
    assert counts["error"] + counts["warn"] + counts["info"] + summary["waived"] == (
        summary["total"])
    assert counts["warn"] > 0 and counts["info"] > 0
    assert steps == [10, 30, 70, 90, 100]
    assert "exit_code=1" in message
    assert summary["scenario"] == str(scenario)
    assert summary["gpkg"] == str(gpkg)
    # sin JSON de overrides no se reporta rules_file
    assert summary["rules_file"] is None


def test_waiver_net005_persiste_y_se_refleja_al_revalidar(tmp_path):
    """(c) Waiver real en matsimkit.rules.json + espejo en mk_findings."""
    gpkg, scenario = _make_gpkg(tmp_path)
    ok, message, path = validate_logic.set_waiver(
        str(gpkg), "NET-005", "Puente en obras hasta 2027")
    assert ok is True, message
    assert path == str(scenario / "matsimkit.rules.json")
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    assert data["NET-005"]["waived"] is True
    overrides = load_overrides(path)
    assert overrides["NET-005"]["justification"] == "Puente en obras hasta 2027"

    ok, message, summary = validate_logic.revalidate(str(gpkg))
    assert ok is True, message
    net005 = [f for f in summary["findings"] if f["rule_id"] == "NET-005"]
    assert net005
    assert all(f["waived"] for f in net005)
    assert all(f["justification"] == "Puente en obras hasta 2027" for f in net005)
    # fuera de los conteos activos (pero sigue en el total)
    active = [f for f in summary["findings"] if not f["waived"]]
    assert summary["counts"]["warn"] == sum(
        1 for f in active if f["severity"] == "warn")
    assert summary["waived"] >= len(net005)
    assert summary["rules_file"] == path

    # el espejo persistido conserva waived/justification (lo lee `validate --gpkg`)
    ok, message, rows = validate_logic.load_findings(str(gpkg))
    persisted = [row for row in rows if row["rule_id"] == "NET-005"]
    assert persisted and all(row["waived"] for row in persisted)
    assert all(row["justification"] == "Puente en obras hasta 2027"
               for row in persisted)

    # quitar el waiver y revalidar: el JSON manda y no resucita desde mk_findings
    ok, message, path = validate_logic.set_waiver(
        str(gpkg), "NET-005", waive=False)
    assert ok is True, message
    assert json.loads(Path(path).read_text(encoding="utf-8")) == {}
    ok, message, summary = validate_logic.revalidate(str(gpkg))
    net005 = [f for f in summary["findings"] if f["rule_id"] == "NET-005"]
    assert net005 and not any(f["waived"] for f in net005)
    assert summary["waived"] == 0


def test_waiver_desde_mk_findings_sin_json(tmp_path):
    """Sin JSON se respetan los waivers por fingerprint (criterio de la CLI)."""
    gpkg, scenario = _make_gpkg(tmp_path)
    sc = Scenario.load(str(scenario), crs="EPSG:2154", journal=str(gpkg))
    try:
        findings = run_rules(ValidationCtx(sc))
    finally:
        sc.close()
    net005 = [f for f in findings if f.rule_id == "NET-005"]
    conn = storage.open_gpkg(str(gpkg))
    try:
        for finding in net005:
            storage.upsert_finding(
                conn, finding.rule_id, finding.severity, finding.entity_type,
                finding.entity_id, finding.message, waived=True,
                justification="waiver aplicado por la CLI")
        conn.commit()
    finally:
        conn.close()

    ok, message, summary = validate_logic.revalidate(str(gpkg))
    assert ok is True, message
    net005 = [f for f in summary["findings"] if f["rule_id"] == "NET-005"]
    assert net005 and all(f["waived"] for f in net005)
    assert all(f["justification"] == "waiver aplicado por la CLI"
               for f in net005)


def test_write_sarif_identico_al_formateador_del_cli(tmp_path):
    """(d) SARIF 2.1.0 válido, generado por la misma función que la CLI."""
    gpkg, scenario = _make_gpkg(tmp_path)
    ok, message, summary = validate_logic.revalidate(str(gpkg))
    assert ok is True, message

    out = tmp_path / "result.sarif"
    ok, message = validate_logic.write_sarif(summary["findings"], str(out))
    assert ok is True, message
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["version"] == "2.1.0"
    assert payload["$schema"].startswith("https://json.schemastore.org/sarif")
    run = payload["runs"][0]
    assert run["tool"]["driver"]["name"] == "matsimkit"
    assert len(run["results"]) == summary["total"]
    levels = {"error": "error", "warn": "warning", "info": "note"}
    for result, finding in zip(run["results"], summary["findings"]):
        assert result["ruleId"] == finding["rule_id"]
        assert result["level"] == levels[finding["severity"]]
        assert result["message"]["text"] == finding["message"]
        assert result["fingerprints"]["matsimkit/v1"] == finding["fingerprint"]
    rule_ids = {rule["id"] for rule in run["tool"]["driver"]["rules"]}
    assert rule_ids == {finding["rule_id"] for finding in summary["findings"]}

    # el payload es exactamente el de `findings_to_sarif` del núcleo
    expected = findings_to_sarif(_core_findings(scenario, gpkg))
    assert payload == expected

    # sin findings no se escribe un SARIF vacío
    ok, message = validate_logic.write_sarif([], str(tmp_path / "vacio.sarif"))
    assert ok is False and "No hay findings" in message


def test_errores_gpkg_ausente_ajeno_y_corrupto(tmp_path):
    """(e) Errores distinguidos: ausente, GPKG ajeno, corrupto y extensión."""
    missing = tmp_path / "no_existe.gpkg"
    ok, message, rows = validate_logic.load_findings(str(missing))
    assert ok is False and rows == [] and "no existe" in message
    ok, message, summary = validate_logic.revalidate(str(missing))
    assert ok is False and summary is None and "no existe" in message

    foreign = tmp_path / "ajeno.gpkg"
    conn = sqlite3.connect(str(foreign))
    try:
        conn.execute("CREATE TABLE otra (x INTEGER)")
        conn.commit()
    finally:
        conn.close()
    ok, message, _rows = validate_logic.load_findings(str(foreign))
    assert ok is False and "impórtalo primero" in message
    ok, message, summary = validate_logic.revalidate(str(foreign))
    assert ok is False and summary is None and "impórtalo primero" in message
    assert validate_logic.should_auto_revalidate(str(foreign), [], True) is False

    corrupt = tmp_path / "corrupto.gpkg"
    corrupt.write_text("no es un gpkg", encoding="utf-8")
    ok, message, _rows = validate_logic.load_findings(str(corrupt))
    assert ok is False and "corrupto" in message.lower()

    ok, message, _rows = validate_logic.load_findings(str(tmp_path / "x.sqlite"))
    assert ok is False and "extensión" in message


def test_waiver_valida_justificacion_y_escenario(tmp_path):
    gpkg, _scenario = _make_gpkg(tmp_path)
    ok, message, path = validate_logic.set_waiver(str(gpkg), "NET-005", "   ")
    assert ok is False and path is None and "justificación" in message

    ok, message, _path = validate_logic.set_waiver(str(gpkg), "", "motivo")
    assert ok is False and "regla" in message

    foreign = tmp_path / "ajeno.gpkg"
    conn = sqlite3.connect(str(foreign))
    try:
        conn.execute("CREATE TABLE otra (x INTEGER)")
        conn.commit()
    finally:
        conn.close()
    ok, message, _path = validate_logic.set_waiver(
        str(foreign), "NET-005", "motivo")
    assert ok is False and "escenario" in message

    broken = tmp_path / "matsimkit.rules.json"
    broken.write_text("{no es json", encoding="utf-8")
    ok, message, _path = validate_logic.set_waiver(
        str(gpkg), "NET-005", "motivo", rules_path=str(broken))
    assert ok is False and "no se puede leer" in message


def test_overrides_corrupto_falla_sin_inventar_findings(tmp_path):
    gpkg, _scenario = _make_gpkg(tmp_path)
    broken = tmp_path / "reglas.json"
    broken.write_text("{no es json", encoding="utf-8")
    ok, message, summary = validate_logic.revalidate(
        str(gpkg), rules_path=str(broken))
    assert ok is False and summary is None and "no es válido" in message


def test_filtro_y_resumen(tmp_path):
    gpkg, _scenario = _make_gpkg(tmp_path)
    ok, _message, summary = validate_logic.revalidate(str(gpkg))
    assert ok is True
    findings = summary["findings"]

    assert validate_logic.filter_findings(findings, None) == findings
    for severity in ("error", "warn", "info"):
        filtered = validate_logic.filter_findings(findings, severity)
        assert all(f["severity"] == severity for f in filtered)
        assert len(filtered) == sum(
            1 for f in findings if f["severity"] == severity)
    # waived fuera de los conteos activos
    assert validate_logic.summarize(findings)["counts"] == summary["counts"]
    assert validate_logic.summarize([]) == {
        "total": 0, "counts": {"error": 0, "warn": 0, "info": 0},
        "waived": 0, "exit_code": 0}


# --------------------------------------------------- cierre review F2.3 (M1-M5)


def test_revalidate_reporta_persisted_y_avisa_si_falla(tmp_path, monkeypatch):
    """M1: una persistencia fallida no se reporta como éxito silencioso."""
    gpkg, _scenario = _make_gpkg(tmp_path)
    ok, message, summary = validate_logic.revalidate(str(gpkg))
    assert ok is True, message
    assert summary["persisted"] is True
    assert "Aviso" not in message

    def _locked(_conn):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(storage, "transactional", _locked)
    ok, message, summary = validate_logic.revalidate(str(gpkg))
    # la corrida es válida y los findings siguen en memoria (decisión M1)...
    assert ok is True, message
    assert summary["persisted"] is False
    assert summary["findings"]
    assert "Aviso" in message and "bloqueado" in message


def test_escenario_limpio_no_auto_revalida(tmp_path):
    """M2: 0 findings con `validate:last_run` no relanza la validación."""
    gpkg, _scenario = _make_gpkg(tmp_path)

    # una corrida limpia deja la foto vacía pero marca la última ejecución
    ok, message = validate_logic._persist_findings(str(gpkg), [])
    assert ok is True, message
    conn = sqlite3.connect(str(gpkg))
    try:
        stamp = storage.get_meta(conn, "validate:last_run")
        rows = conn.execute("SELECT COUNT(*) FROM mk_findings").fetchone()[0]
    finally:
        conn.close()
    assert rows == 0
    assert stamp and "T" in stamp
    from datetime import datetime

    assert datetime.fromisoformat(stamp) is not None

    ok, message, findings = validate_logic.load_findings(str(gpkg))
    assert ok is True and findings == []
    assert validate_logic.should_auto_revalidate(str(gpkg), findings, True) is False


def test_scenario_ausente_no_auto_revalida(tmp_path):
    """B8: si `scenario:src` ya no existe no se lanza una tarea condenada."""
    gpkg, scenario = _make_gpkg(tmp_path)
    shutil.move(str(scenario), str(tmp_path / "movido"))
    assert validate_logic.should_auto_revalidate(str(gpkg), [], True) is False


def test_write_sarif_respeta_la_vista_filtrada(tmp_path):
    """M4: el SARIF exporta solo los findings mostrados (filtro de severidad)."""
    gpkg, _scenario = _make_gpkg(tmp_path)
    ok, message, summary = validate_logic.revalidate(str(gpkg))
    assert ok is True, message
    filtered = validate_logic.filter_findings(summary["findings"], "error")
    assert filtered and len(filtered) < summary["total"]

    out = tmp_path / "errores.sarif"
    ok, message = validate_logic.write_sarif(filtered, str(out))
    assert ok is True, message
    payload = json.loads(out.read_text(encoding="utf-8"))
    results = payload["runs"][0]["results"]
    assert len(results) == len(filtered)
    assert all(result["level"] == "error" for result in results)
    assert {result["ruleId"] for result in results} == {
        finding["rule_id"] for finding in filtered}
    # B6: escritura atómica, sin temporales huérfanos
    assert list(tmp_path.glob(".matsimkit-*.tmp")) == []


def test_persistencia_recrea_mk_findings_ausente(tmp_path):
    """B3: sin `mk_findings` la lectura devuelve [] y la persistencia la crea."""
    gpkg, _scenario = _make_gpkg(tmp_path)
    conn = sqlite3.connect(str(gpkg))
    try:
        conn.execute("DROP TABLE mk_findings")
        conn.commit()
    finally:
        conn.close()

    ok, message, rows = validate_logic.load_findings(str(gpkg))
    assert ok is True, message
    assert rows == []

    ok, message, summary = validate_logic.revalidate(str(gpkg))
    assert ok is True, message
    assert summary["persisted"] is True
    ok, message, rows = validate_logic.load_findings(str(gpkg))
    assert ok is True and len(rows) == summary["total"]


def test_set_waiver_valida_regla_y_no_crea_json_vacio(tmp_path):
    """B5: rule_id del REGISTRY, no-op sin JSON previo y escritura atómica."""
    gpkg, scenario = _make_gpkg(tmp_path)
    ok, message, path = validate_logic.set_waiver(str(gpkg), "XXX-999", "motivo")
    assert ok is False and path is None and "no existe" in message

    rules = scenario / "matsimkit.rules.json"
    assert not rules.exists()
    ok, message, path = validate_logic.set_waiver(
        str(gpkg), "NET-005", waive=False)
    assert ok is True and path == str(rules)
    assert "nada que retirar" in message
    assert not rules.exists(), "retirar sin JSON previo no debe crear '{}'"

    ok, message, path = validate_logic.set_waiver(
        str(gpkg), "NET-005", "Puente en obras hasta 2027")
    assert ok is True, message
    assert json.loads(rules.read_text(encoding="utf-8"))["NET-005"]["waived"] is True
    assert list(rules.parent.glob(".matsimkit-*.tmp")) == []
