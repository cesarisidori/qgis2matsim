"""Reglas F1: positivo/negativo por regla, exit codes 0/1/2/3, waived, SARIF."""
import json

import pytest

from matsimkit import Scenario
from matsimkit.validation import (ValidationCtx, exit_code, findings_to_sarif,
                                  run_rules)

# reglas que el fixture corrupto dispara, con severidad esperada
EXPECTED_CORRUPT = {
    "NET-001": "error", "NET-002": "error", "NET-003": "error", "NET-004": "warn",
    "NET-005": "warn", "NET-006": "warn", "NET-007": "warn",
    "FAC-001": "error", "FAC-002": "error", "FAC-003": "warn", "FAC-004": "warn",
    "FAC-005": "error",
    "CFG-002": "warn", "CFG-003": "warn", "CRS-001": "error",
    "POP-001": "error", "POP-002": "error", "POP-003": "warn", "POP-004": "error",
    "POP-005": "warn",
    "PT-001": "error", "PT-003": "error", "PT-004": "warn", "PT-005": "error",
    "PT-006": "warn",
    "GEN-001": "error", "NET-008": "info",
}


@pytest.fixture(scope="module")
def corrupt_ctx(fx):
    sc = Scenario.load(str(fx / "corrupt"))
    return sc, ValidationCtx(sc)


@pytest.fixture(scope="module")
def clean_ctx(fx):
    sc = Scenario.load(str(fx / "scenario_min"), crs="EPSG:2154")
    return sc, ValidationCtx(sc)


def test_casos_positivos_corrupto(corrupt_ctx):
    sc, ctx = corrupt_ctx
    findings = run_rules(ctx)
    by_rule = {}
    for f in findings:
        by_rule.setdefault(f.rule_id, f.severity)
    for rid, sev in EXPECTED_CORRUPT.items():
        assert rid in by_rule, f"regla {rid} no disparó"
        assert by_rule[rid] == sev, f"{rid}: esperado {sev}, salió {by_rule.get(rid)}"


def test_casos_negativos_limpio(clean_ctx):
    sc, ctx = clean_ctx
    findings = run_rules(ctx)
    errs = [f.rule_id for f in findings if f.severity == "error" and not f.waived]
    assert errs == [], f"escenario limpio no debe dar errores: {errs}"


def test_exit_codes(clean_ctx, corrupt_ctx, fx):
    _, ctx_clean = clean_ctx
    assert exit_code(run_rules(ctx_clean)) == 0
    _, ctx_corrupt = corrupt_ctx
    assert exit_code(run_rules(ctx_corrupt)) == 1
    # solo warn → 2: corrida reducida a NET-005 (warn en corrupto)
    _, ctx2 = corrupt_ctx
    f2 = run_rules(ctx2, rule_ids=["NET-005"])
    assert f2 and all(f.severity == "warn" for f in f2)
    assert exit_code(f2) == 2


def test_waived_no_cuenta_para_exit_code(corrupt_ctx):
    _, ctx = corrupt_ctx
    findings = run_rules(ctx, rule_ids=["NET-005", "NET-002"])
    ctx2 = ValidationCtx(ctx.scenario, {"NET-005": {"waived": True,
                                                    "justification": "ok temporal"}})
    f2 = run_rules(ctx2, rule_ids=["NET-005"])
    assert f2[0].waived is True
    assert f2[0].justification == "ok temporal"
    # solo el error NET-002 no waived queda → exit 1; con NET-002 fuera → solo warns=0
    solo_warn = run_rules(ctx2, rule_ids=["NET-005"])
    assert exit_code(solo_warn) == 0


def test_overrides_severidad(tmp_path, corrupt_ctx):
    _, ctx = corrupt_ctx
    rules_file = tmp_path / "matsimkit.rules.json"
    rules_file.write_text(json.dumps({"NET-002": {"severity": "warn"}}))
    from matsimkit.validation import load_overrides

    ctx2 = ValidationCtx(ctx.scenario, load_overrides(str(rules_file)))
    f2 = run_rules(ctx2, rule_ids=["NET-002"])
    assert f2[0].severity == "warn"


def test_sarif_2_1_0(corrupt_ctx):
    _, ctx = corrupt_ctx
    findings = run_rules(ctx, rule_ids=["NET-001", "NET-005"])
    sarif = findings_to_sarif(findings)
    assert sarif["version"] == "2.1.0"
    run = sarif["runs"][0]
    assert run["tool"]["driver"]["name"] == "matsimkit"
    res = run["results"]
    assert res and all("fingerprints" in r for r in res)
    assert all("matsimkit" in r["properties"] for r in res)
    by_rule = {r["ruleId"]: r for r in res}
    assert by_rule["NET-001"]["level"] == "error"
    assert by_rule["NET-005"]["level"] == "warning"


def test_pop005_union_modos_red_y_config(clean_ctx):
    sc, ctx = clean_ctx
    from matsimkit.validation.rules import _valid_modes

    # red: car,pt (l2) + car (l1/l3); config routing.networkModes: car,ride
    assert _valid_modes(ctx) == {"car", "pt", "ride"}


def test_pt002_conectividad(clean_ctx, corrupt_ctx):
    _, ctx_clean = clean_ctx
    ok = run_rules(ctx_clean, rule_ids=["PT-002"])
    assert ok == []
    _, ctx_corrupt = corrupt_ctx
    bad = run_rules(ctx_corrupt, rule_ids=["PT-002"])
    assert any("s1" in f.message or "conectividad" in f.message for f in bad)


def test_gen001_parse_error(corrupt_ctx):
    _, ctx = corrupt_ctx
    f = run_rules(ctx, rule_ids=["GEN-001"])
    assert any("broken.xml" in x.message for x in f)
