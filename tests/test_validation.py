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

    # red: car,pt (l2) + car (l1/l3); config routing.networkModes: car
    # (antes "car,ride": `ride` es un modo teleportado por defecto de
    # RoutingConfigGroup y checkConsistency lo rechaza; CFG-005 lo detecta)
    assert _valid_modes(ctx) == {"car", "pt"}


def test_pt002_conectividad(clean_ctx, corrupt_ctx):
    _, ctx_clean = clean_ctx
    assert run_rules(ctx_clean, rule_ids=["PT-002"]) == []
    _, ctx_corrupt = corrupt_ctx
    bad = run_rules(ctx_corrupt, rule_ids=["PT-002"])
    desconectados = [f for f in bad if "sin conectividad" in f.message]
    assert desconectados and "s1 → s2" in desconectados[0].message
    # stop sin linkRefId resoluble: diagnóstico dedicado (una vez por ruta)
    unresolved = [f for f in bad if "sin linkRefId resoluble" in f.message]
    assert len(unresolved) == 1
    assert "s-noexiste" in unresolved[0].message


def test_pt002_bypass_no_oculta_desconexion(tmp_path):
    """from(lA) alcanza to(lB) por bypass, pero to(lA) no alcanza from(lB).

    La comprobación correcta es to(link_prev) → from(link_actual): usar
    from(prev) → to(actual) metería ambos links en el camino y daría un falso
    negativo con topologías con bypass.
    """
    src = tmp_path / "bypass"
    src.mkdir()
    (src / "network.xml").write_text('''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE network SYSTEM "http://www.matsim.org/files/dtd/network_v2.dtd">
<network name="bypass">
  <nodes>
    <node id="a" x="0.0" y="0.0"/>
    <node id="b" x="10.0" y="0.0"/>
    <node id="c" x="20.0" y="10.0"/>
    <node id="d" x="30.0" y="0.0"/>
  </nodes>
  <links>
    <link id="lA" from="a" to="b" length="100.0" freespeed="10.0" capacity="1000" permlanes="1"/>
    <link id="lB" from="c" to="d" length="100.0" freespeed="10.0" capacity="1000" permlanes="1"/>
    <link id="lbypass" from="b" to="d" length="100.0" freespeed="10.0" capacity="1000" permlanes="1"/>
  </links>
</network>
''')
    (src / "transitSchedule.xml").write_text('''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE transitSchedule SYSTEM "http://www.matsim.org/files/dtd/transitSchedule_v2.dtd">
<transitSchedule>
  <transitStops>
    <stopFacility id="s1" x="0.0" y="0.0" linkRefId="lA"/>
    <stopFacility id="s2" x="20.0" y="10.0" linkRefId="lB"/>
  </transitStops>
  <transitLine id="L1">
    <transitRoute id="R1">
      <routeProfile>
        <stop refId="s1"/>
        <stop refId="s2"/>
      </routeProfile>
    </transitRoute>
  </transitLine>
</transitSchedule>
''')
    sc = Scenario.load(str(src), crs="EPSG:2154")
    findings = run_rules(ValidationCtx(sc), rule_ids=["PT-002"])
    assert len(findings) == 1
    assert "s1 → s2" in findings[0].message
    assert "sin conectividad" in findings[0].message


def test_pt002_sin_link_diagnostica_una_vez_y_resume(tmp_path):
    src = tmp_path / "sin_link"
    src.mkdir()
    (src / "network.xml").write_text('''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE network SYSTEM "http://www.matsim.org/files/dtd/network_v2.dtd">
<network name="sin-link">
  <nodes>
    <node id="a" x="0.0" y="0.0"/>
    <node id="b" x="10.0" y="0.0"/>
  </nodes>
  <links>
    <link id="l1" from="a" to="b" length="100.0" freespeed="10.0" capacity="1000" permlanes="1"/>
  </links>
</network>
''')
    (src / "transitSchedule.xml").write_text('''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE transitSchedule SYSTEM "http://www.matsim.org/files/dtd/transitSchedule_v2.dtd">
<transitSchedule>
  <transitStops>
    <stopFacility id="s1" x="0.0" y="0.0"/>
    <stopFacility id="s2" x="10.0" y="0.0"/>
  </transitStops>
  <transitLine id="L1">
    <transitRoute id="R1">
      <routeProfile>
        <stop refId="s1"/>
        <stop refId="s2"/>
      </routeProfile>
    </transitRoute>
  </transitLine>
</transitSchedule>
''')
    sc = Scenario.load(str(src), crs="EPSG:2154")
    findings = run_rules(ValidationCtx(sc), rule_ids=["PT-002"])
    # 1 finding por ruta + resumen del resto
    assert len(findings) == 2
    assert "s1" in findings[0].message and "sin linkRefId resoluble" in findings[0].message
    assert findings[1].message == "ruta 'R1': 1 stop más sin linkRefId resoluble"


def test_gen001_parse_error(corrupt_ctx):
    _, ctx = corrupt_ctx
    f = run_rules(ctx, rule_ids=["GEN-001"])
    assert any("broken.xml" in x.message for x in f)


def test_pt_schedule_real_sin_wrapper(tmp_path):
    """TransitScheduleWriterV2 escribe <transitLine> directo bajo la raíz."""
    from matsimkit.io.readers import transit_rows

    xml = '''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE transitSchedule SYSTEM "http://www.matsim.org/files/dtd/transitSchedule_v2.dtd">
<transitSchedule>
  <transitStops>
    <stopFacility id="s1" x="100.0" y="200.5" linkRefId="l1"/>
    <stopFacility id="s2" x="300.0" y="200.5" linkRefId="l2"/>
  </transitStops>
  <transitLine id="L1" name="linea">
    <transitRoute id="R1">
      <transportMode>bus</transportMode>
      <routeProfile>
        <stop refId="s1" departureOffset="00:00:00"/>
        <stop refId="s-inexistente" departureOffset="00:01:00"/>
        <stop refId="s2" departureOffset="00:02:00"/>
      </routeProfile>
      <departures>
        <departure id="d1" departureTime="06:00:00"/>
      </departures>
    </transitRoute>
  </transitLine>
</transitSchedule>
'''
    src = tmp_path / "transitSchedule.xml"
    src.write_text(xml)
    sc = Scenario.load(str(src), crs="EPSG:2154")
    ts = sc.docs["transitSchedule"]
    assert [line.id for line in ts.lines] == ["L1"]
    assert {e.id for e in ts.entities()} == {"s1", "s2", "L1"}

    rows = list(transit_rows(ts))
    kinds = {kind for kind, _ in rows}
    assert {"transit_line", "transit_route", "departure"} <= kinds
    route_row = next(row for kind, row in rows if kind == "transit_route")
    assert route_row["mode"] == "bus"
    assert next(row for kind, row in rows if kind == "departure")["departure_time"] == "06:00:00"

    findings = run_rules(ValidationCtx(sc),
                         rule_ids=["PT-001", "PT-002", "PT-003", "PT-004",
                                   "PT-005", "PT-006"])
    # el schedule es operativo: solo el refId inexistente dispara PT-001
    assert [f.rule_id for f in findings] == ["PT-001"]


def test_pt003_sin_vehicle_ref_no_dispara(clean_ctx):
    """vehicleRefId es #IMPLIED: un departure sin él no es un finding."""
    sc, ctx = clean_ctx
    ts = sc.docs["transitSchedule"]
    _, route = ts.routes()[0]
    assert any(d.node.get("vehicleRefId") is None for d in ts.departures(route.node))
    assert run_rules(ctx, rule_ids=["PT-003"]) == []


def test_pt003_vehicle_inexistente_dispara_una_vez(corrupt_ctx):
    _, ctx = corrupt_ctx
    findings = run_rules(ctx, rule_ids=["PT-003"])
    assert len(findings) == 1
    assert "inexistente" in findings[0].message


def test_pt003_dedup_dos_problemas_un_finding(tmp_path):
    """departureTime ausente + vehicleRefId inexistente ⇒ un solo finding combinado."""
    src = tmp_path / "dedup"
    src.mkdir()
    (src / "transitSchedule.xml").write_text('''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE transitSchedule SYSTEM "http://www.matsim.org/files/dtd/transitSchedule_v2.dtd">
<transitSchedule>
  <transitStops>
    <stopFacility id="s1" x="0.0" y="0.0" linkRefId="l1"/>
  </transitStops>
  <transitLine id="L1">
    <transitRoute id="R1">
      <routeProfile>
        <stop refId="s1"/>
      </routeProfile>
      <departures>
        <departure id="d-bad" vehicleRefId="v-noexiste"/>
      </departures>
    </transitRoute>
  </transitLine>
</transitSchedule>
''')
    (src / "vehicles.xml").write_text('''<?xml version="1.0" encoding="UTF-8"?>
<vehicleDefinitions>
  <vehicle id="v1" type="bus"/>
</vehicleDefinitions>
''')
    sc = Scenario.load(str(src), crs="EPSG:2154")
    findings = run_rules(ValidationCtx(sc), rule_ids=["PT-003"])
    assert len(findings) == 1
    msg = findings[0].message
    assert "sin departureTime" in msg
    assert "vehicleRefId='v-noexiste' inexistente" in msg


def test_pt002_mismo_link_no_es_desconexion(tmp_path):
    """Dos paradas sobre el mismo link: MATSim las sirve sin recorrer arista."""
    src = tmp_path / "mismo_link"
    src.mkdir()
    (src / "network.xml").write_text('''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE network SYSTEM "http://www.matsim.org/files/dtd/network_v2.dtd">
<network name="mismo-link">
  <nodes>
    <node id="a" x="0.0" y="0.0"/>
    <node id="b" x="100.0" y="0.0"/>
  </nodes>
  <links>
    <link id="L" from="a" to="b" length="100.0" freespeed="10.0" capacity="1000" permlanes="1"/>
  </links>
</network>
''')
    (src / "transitSchedule.xml").write_text('''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE transitSchedule SYSTEM "http://www.matsim.org/files/dtd/transitSchedule_v2.dtd">
<transitSchedule>
  <transitStops>
    <stopFacility id="s1" x="10.0" y="0.0" linkRefId="L"/>
    <stopFacility id="s2" x="90.0" y="0.0" linkRefId="L"/>
  </transitStops>
  <transitLine id="L1">
    <transitRoute id="R1">
      <routeProfile>
        <stop refId="s1"/>
        <stop refId="s2"/>
      </routeProfile>
    </transitRoute>
  </transitLine>
</transitSchedule>
''')
    sc = Scenario.load(str(src), crs="EPSG:2154")
    assert run_rules(ValidationCtx(sc), rule_ids=["PT-002"]) == []


def test_pt002_linkrefid_inexistente_diagnostica_info(tmp_path):
    """linkRefId que no existe en la red: diagnóstico info, nunca error."""
    src = tmp_path / "link_inexistente"
    src.mkdir()
    (src / "network.xml").write_text('''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE network SYSTEM "http://www.matsim.org/files/dtd/network_v2.dtd">
<network name="link-inexistente">
  <nodes>
    <node id="a" x="0.0" y="0.0"/>
    <node id="b" x="100.0" y="0.0"/>
  </nodes>
  <links>
    <link id="l1" from="a" to="b" length="100.0" freespeed="10.0" capacity="1000" permlanes="1"/>
  </links>
</network>
''')
    (src / "transitSchedule.xml").write_text('''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE transitSchedule SYSTEM "http://www.matsim.org/files/dtd/transitSchedule_v2.dtd">
<transitSchedule>
  <transitStops>
    <stopFacility id="s1" x="10.0" y="0.0" linkRefId="l1"/>
    <stopFacility id="s2" x="90.0" y="0.0" linkRefId="l-noexiste"/>
  </transitStops>
  <transitLine id="L1">
    <transitRoute id="R1">
      <routeProfile>
        <stop refId="s1"/>
        <stop refId="s2"/>
      </routeProfile>
    </transitRoute>
  </transitLine>
</transitSchedule>
''')
    sc = Scenario.load(str(src), crs="EPSG:2154")
    findings = run_rules(ValidationCtx(sc), rule_ids=["PT-002"])
    assert len(findings) == 1
    assert findings[0].severity == "info"
    assert "linkRefId='l-noexiste' no existe en la red" in findings[0].message
    assert exit_code(findings) == 0


def test_float_or_none_rechaza_no_finitos():
    from matsimkit.validation.rules import _float_or_none

    assert _float_or_none("nan") is None
    assert _float_or_none("inf") is None
    assert _float_or_none("-inf") is None
    assert _float_or_none("abc") is None
    assert _float_or_none(None) is None
    assert _float_or_none("1.5") == 1.5


def test_net005_006_007_no_finitos(tmp_path):
    """Valores no numéricos/no finitos ⇒ finding; atributo ausente ⇒ solo NET-006."""
    src = tmp_path / "net_nan"
    src.mkdir()
    (src / "network.xml").write_text('''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE network SYSTEM "http://www.matsim.org/files/dtd/network_v2.dtd">
<network name="nan">
  <nodes>
    <node id="a" x="0.0" y="0.0"/>
    <node id="b" x="10.0" y="0.0"/>
  </nodes>
  <links>
    <link id="l-nan" from="a" to="b" length="nan" freespeed="nan" capacity="nan" permlanes="1"/>
    <link id="l-inf" from="a" to="b" length="inf" freespeed="inf" capacity="inf" permlanes="1"/>
    <link id="l-bad" from="a" to="b" length="abc" freespeed="abc" capacity="abc" permlanes="1"/>
    <link id="l-ausente" from="a" to="b" permlanes="1"/>
  </links>
</network>
''')
    sc = Scenario.load(str(src), crs="EPSG:2154")
    findings = run_rules(ValidationCtx(sc),
                         rule_ids=["NET-005", "NET-006", "NET-007"])
    got = {(f.rule_id, f.entity_id) for f in findings}
    assert got == {
        ("NET-005", "l-nan"), ("NET-006", "l-nan"), ("NET-007", "l-nan"),
        ("NET-005", "l-inf"), ("NET-006", "l-inf"), ("NET-007", "l-inf"),
        ("NET-005", "l-bad"), ("NET-006", "l-bad"), ("NET-007", "l-bad"),
        ("NET-006", "l-ausente"),
    }


def test_fac003_ignora_coordenadas_no_finitas(tmp_path):
    """Un nodo con nan/inf no envenena el bbox: solo se reporta la facility fuera."""
    src = tmp_path / "fac_nan"
    src.mkdir()
    (src / "network.xml").write_text('''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE network SYSTEM "http://www.matsim.org/files/dtd/network_v2.dtd">
<network name="fac-nan">
  <nodes>
    <node id="n1" x="0.0" y="0.0"/>
    <node id="n2" x="10.0" y="10.0"/>
    <node id="n-nan" x="nan" y="nan"/>
    <node id="n-inf" x="inf" y="inf"/>
  </nodes>
  <links/>
</network>
''')
    (src / "facilities.xml").write_text('''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE facilities SYSTEM "http://www.matsim.org/files/dtd/facilities_v2.dtd">
<facilities>
  <facility id="f-in" x="5.0" y="5.0"/>
  <facility id="f-out" x="100.0" y="100.0"/>
</facilities>
''')
    sc = Scenario.load(str(src), crs="EPSG:2154")
    findings = run_rules(ValidationCtx(sc), rule_ids=["FAC-003"])
    assert [f.entity_id for f in findings] == ["f-out"]


def test_pop003_coordenadas_no_finitas_cuentan_como_ausentes(tmp_path):
    src = tmp_path / "pop_nan"
    src.mkdir()
    (src / "population.xml").write_text('''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE population SYSTEM "http://www.matsim.org/files/dtd/population_v6.dtd">
<population>
  <person id="p-bad">
    <plan selected="yes">
      <activity type="home" x="nan" y="nan"/>
    </plan>
  </person>
  <person id="p-ok">
    <plan selected="yes">
      <activity type="home" x="1.0" y="2.0"/>
    </plan>
  </person>
</population>
''')
    sc = Scenario.load(str(src), crs="EPSG:2154")
    findings = run_rules(ValidationCtx(sc), rule_ids=["POP-003"])
    assert [f.entity_id for f in findings] == ["p-bad"]


# ------------------------------------------------- CFG-004/005 (MATSim ≥2025)

def _config_scenario(tmp_path, body, name):
    """Escenario mínimo con solo `config.xml` (basta para CFG-00x)."""
    src = tmp_path / name
    src.mkdir()
    (src / "config.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE config SYSTEM "http://www.matsim.org/files/dtd/config_v2.dtd">\n'
        f"<config>\n{body}\n</config>\n", encoding="utf-8")
    return Scenario.load(str(src))


def test_cfg004_controler_deprecado(tmp_path):
    """`controler` es alias deprecado de `controller` (ConfigAliases.java:28)."""
    sc = _config_scenario(tmp_path, (
        '  <module name="controler">\n'
        '    <param name="outputDirectory" value="out"/>\n'
        '  </module>'), "controler")
    findings = run_rules(ValidationCtx(sc), rule_ids=["CFG-004"])
    assert [f.severity for f in findings] == ["warn"]
    assert findings[0].entity_id == "controler"
    assert "deprecado" in findings[0].message and "controller" in findings[0].message

    sc_ok = _config_scenario(tmp_path, (
        '  <module name="controller">\n'
        '    <param name="outputDirectory" value="out"/>\n'
        '  </module>'), "controller")
    assert run_rules(ValidationCtx(sc_ok), rule_ids=["CFG-004"]) == []


def test_cfg005_defaults_teleportados(tmp_path):
    """Sin parametersets, `ride` es teleportado por defecto ⇒ no puede ir en red."""
    sc = _config_scenario(tmp_path, (
        '  <module name="routing">\n'
        '    <param name="networkModes" value="car,ride"/>\n'
        '  </module>'), "dup_default")
    findings = run_rules(ValidationCtx(sc), rule_ids=["CFG-005"])
    assert len(findings) == 1
    assert findings[0].entity_id == "routing"
    assert "modo 'ride'" in findings[0].message
    assert "routing.networkModes" in findings[0].message

    sc_ok = _config_scenario(tmp_path, (
        '  <module name="routing">\n'
        '    <param name="networkModes" value="car"/>\n'
        '  </module>'), "sin_dup")
    assert run_rules(ValidationCtx(sc_ok), rule_ids=["CFG-005"]) == []


def test_cfg005_parametersets_sustituyen_los_defaults(tmp_path):
    """El primer teleportedModeParameters explícito limpia los defaults."""
    sc = _config_scenario(tmp_path, (
        '  <module name="routing">\n'
        '    <param name="networkModes" value="car,ride"/>\n'
        '    <parameterset type="teleportedModeParameters">\n'
        '      <param name="mode" value="walk"/>\n'
        '    </parameterset>\n'
        '    <parameterset type="teleportedModeParameters">\n'
        '      <param name="mode" value="bike"/>\n'
        '    </parameterset>\n'
        '  </module>'), "psets_ok")
    assert run_rules(ValidationCtx(sc), rule_ids=["CFG-005"]) == []

    sc_dup = _config_scenario(tmp_path, (
        '  <module name="routing">\n'
        '    <param name="networkModes" value="car,ride"/>\n'
        '    <parameterset type="teleportedModeParameters">\n'
        '      <param name="mode" value="ride"/>\n'
        '    </parameterset>\n'
        '  </module>'), "psets_dup")
    findings = run_rules(ValidationCtx(sc_dup), rule_ids=["CFG-005"])
    assert [f.entity_id for f in findings] == ["routing"]
    assert "modo 'ride'" in findings[0].message


def test_cfg005_params_legacy_registran_modos(tmp_path):
    """`RoutingConfigGroup.addParam` registra modos teleportados desde params."""
    sc = _config_scenario(tmp_path, (
        '  <module name="routing">\n'
        '    <param name="networkModes" value="car,air"/>\n'
        '    <param name="teleportedModeSpeed_air" value="10"/>\n'
        '  </module>'), "legacy_speed")
    findings = run_rules(ValidationCtx(sc), rule_ids=["CFG-005"])
    assert len(findings) == 1
    assert findings[0].entity_id == "routing"
    assert "modo 'air'" in findings[0].message
    assert "teleportation (defaults o teleportedModeParameters)" in findings[0].message

    sc = _config_scenario(tmp_path, (
        '  <module name="routing">\n'
        '    <param name="networkModes" value="car,walk,bike,pt,undefined"/>\n'
        '    <param name="walkSpeed" value="1.2"/>\n'
        '    <param name="bikeSpeed" value="4"/>\n'
        '    <param name="ptSpeedFactor" value="2"/>\n'
        '    <param name="undefinedModeSpeed" value="13"/>\n'
        '  </module>'), "legacy_names")
    findings = run_rules(ValidationCtx(sc), rule_ids=["CFG-005"])
    assert [f.message.split("'")[1] for f in findings] == [
        "walk", "bike", "pt", "undefined"]

    sc = _config_scenario(tmp_path, (
        '  <module name="routing">\n'
        '    <param name="networkModes" value="car,ride"/>\n'
        '    <param name="teleportedModeFreespeedFactor_ride" value="1.0"/>\n'
        '  </module>'), "legacy_factor")
    findings = run_rules(ValidationCtx(sc), rule_ids=["CFG-005"])
    assert [f.message.split("'")[1] for f in findings] == ["ride"]

    # `value="null"` conserva los defaults (cortocircuito de addParam): `air`
    # no llega a registrarse y los defaults tampoco tocan `car`.
    sc = _config_scenario(tmp_path, (
        '  <module name="routing">\n'
        '    <param name="networkModes" value="car,air"/>\n'
        '    <param name="teleportedModeSpeed_air" value="null"/>\n'
        '  </module>'), "legacy_null")
    assert run_rules(ValidationCtx(sc), rule_ids=["CFG-005"]) == []


def test_cfg005_network_modes_default_car(tmp_path):
    """El default de MATSim es `{car}`: un `car` teleportado sin param viola."""
    sc = _config_scenario(tmp_path, (
        '  <module name="routing">\n'
        '    <param name="teleportedModeSpeed_car" value="10"/>\n'
        '  </module>'), "car_default")
    findings = run_rules(ValidationCtx(sc), rule_ids=["CFG-005"])
    assert len(findings) == 1
    assert findings[0].entity_id == "routing"
    assert "modo 'car'" in findings[0].message
    assert "routing.networkModes (default de MATSim)" in findings[0].message

    # `networkModes` presente y vacío es el conjunto VACÍO, no el default.
    sc_ok = _config_scenario(tmp_path, (
        '  <module name="routing">\n'
        '    <param name="networkModes" value=""/>\n'
        '    <param name="teleportedModeSpeed_car" value="10"/>\n'
        '  </module>'), "car_empty")
    assert run_rules(ValidationCtx(sc_ok), rule_ids=["CFG-005"]) == []


def test_cfg005_ignora_modulo_teleportation(tmp_path):
    """`teleportation.teleportedModes` no existe en MATSim: no crea modos."""
    sc = _config_scenario(tmp_path, (
        '  <module name="routing">\n'
        '    <param name="networkModes" value="car,car_passenger"/>\n'
        '    <param name="clearDefaultTeleportedModeParams" value="true"/>\n'
        '  </module>\n'
        '  <module name="teleportation">\n'
        '    <param name="teleportedModes" value="car_passenger"/>\n'
        '  </module>'), "teleportation_ignorado")
    assert run_rules(ValidationCtx(sc), rule_ids=["CFG-005"]) == []

    # Severidad vía ctx con una violación real (param legacy).
    sc_dup = _config_scenario(tmp_path, (
        '  <module name="routing">\n'
        '    <param name="networkModes" value="car,walk"/>\n'
        '    <param name="walkSpeed" value="1.2"/>\n'
        '  </module>'), "severidad_legacy")
    overrides = {"CFG-005": {"severity": "error"}}
    findings = run_rules(ValidationCtx(sc_dup, overrides), rule_ids=["CFG-005"])
    assert [f.severity for f in findings] == ["error"]


def test_pop005_union_incluye_modo_solo_de_config(tmp_path):
    """Un modo que solo vive en `routing.networkModes` entra en la unión POP-005.

    `ride` no está en la red y NO es teleportado (un parameterset explícito
    limpia los defaults), así que su única fuente es el config: si POP-005
    ignorara `networkModes`, el leg `ride` se reportaría.
    """
    from matsimkit.validation.rules import _valid_modes

    src = tmp_path / "config_only"
    src.mkdir()
    (src / "config.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE config SYSTEM "http://www.matsim.org/files/dtd/config_v2.dtd">\n'
        '<config>\n'
        '  <module name="routing">\n'
        '    <param name="networkModes" value="car,ride"/>\n'
        '    <parameterset type="teleportedModeParameters">\n'
        '      <param name="mode" value="walk"/>\n'
        '      <param name="teleportedModeSpeed" value="1.2"/>\n'
        '    </parameterset>\n'
        '  </module>\n'
        '</config>\n', encoding="utf-8")
    (src / "network.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE network SYSTEM "http://www.matsim.org/files/dtd/network_v2.dtd">\n'
        '<network name="config-only">\n'
        '  <nodes>\n'
        '    <node id="a" x="0.0" y="0.0"/>\n'
        '    <node id="b" x="10.0" y="0.0"/>\n'
        '  </nodes>\n'
        '  <links>\n'
        '    <link id="l1" from="a" to="b" length="100.0" freespeed="10.0"'
        ' capacity="1000" permlanes="1" modes="car"/>\n'
        '  </links>\n'
        '</network>\n', encoding="utf-8")
    (src / "population.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE population SYSTEM "http://www.matsim.org/files/dtd/population_v6.dtd">\n'
        '<population>\n'
        '  <person id="p1">\n'
        '    <plan selected="yes">\n'
        '      <activity type="home" x="0.0" y="0.0" link="l1"/>\n'
        '      <leg mode="ride"/>\n'
        '      <activity type="work" x="10.0" y="0.0" link="l1"/>\n'
        '    </plan>\n'
        '  </person>\n'
        '</population>\n', encoding="utf-8")
    sc = Scenario.load(str(src), crs="EPSG:2154")
    ctx = ValidationCtx(sc)
    assert _valid_modes(ctx) == {"car", "ride"}
    assert run_rules(ctx, rule_ids=["POP-005"]) == []
    # `ride` en networkModes no es un duplicado de teleportación: el
    # parameterset explícito limpió los defaults.
    assert run_rules(ctx, rule_ids=["CFG-005"]) == []
