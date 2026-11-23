"""Post-proceso del config al exportar: activityParams, estrategias, counts y modos.

Cubre los tres abortos de MATSim de la corrida real de Hannover 1 % y las reglas
transversales: idempotencia, no-op sin datos, aviso sin cambiar routing y
compresión/DOCTYPE preservados. El fixture es un GPKG de sesión mínimo creado
con las herramientas del repo (`Scenario.load(out_gpkg=...)`).
"""
import gzip
import json

import pytest

from matsimkit import Scenario, storage
from matsimkit.io.xmlmini import parse_file, walk

CONFIG = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE config SYSTEM "http://www.matsim.org/files/dtd/config_v2.dtd">
<config>
  <module name="global">
    <param name="coordinateSystem" value="EPSG:2154"/>
  </module>
  <module name="plans">
    <param name="inputPlansFile" value="plans-1pct.xml"/>
  </module>
  <module name="counts">
    <param name="inputCountsFile" value="counts.xml"/>
  </module>
  <module name="routing">
    <param name="networkModes" value="car"/>
  </module>
  <module name="replanning">
    <parameterset type="strategysettings">
      <param name="strategyName" value="ChangeExpBeta"/>
      <param name="subpopulation" value="person"/>
      <param name="weight" value="0.85"/>
    </parameterset>
  </module>
  <module name="scoring">
    <parameterset type="scoringParameters">
      <parameterset type="activityParams">
        <param name="activityType" value="work_28800"/>
        <param name="typicalDuration" value="777"/>
      </parameterset>
      <parameterset type="modeParams">
        <param name="mode" value="car"/>
      </parameterset>
    </parameterset>
  </module>
</config>
"""

POPULATION = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE population SYSTEM "http://www.matsim.org/files/dtd/population_v6.dtd">
<population>
  <person id="p1">
    <attributes>
      <attribute name="subpopulation" class="java.lang.String">person</attribute>
    </attributes>
    <plan selected="yes">
      <activity type="home_86400" x="1.0" y="2.0" link="l1"/>
      <leg mode="car" dep_time="08:00:00"/>
      <activity type="work_28800" x="3.0" y="4.0" link="l2"/>
    </plan>
  </person>
  <person id="p2">
    <attributes>
      <attribute name="subpopulation" class="java.lang.String">goodsTraffic</attribute>
    </attributes>
    <plan selected="yes">
      <activity type="freight_start" x="1.0" y="2.0" link="l1"/>
      <leg mode="bike" dep_time="08:00:00"/>
      <activity type="freight_end" x="3.0" y="4.0" link="l2"/>
    </plan>
  </person>
  <person id="p3">
    <plan selected="yes">
      <activity type="home_86400" x="1.0" y="2.0" link="l1"/>
      <leg mode="car" dep_time="08:00:00"/>
      <activity type="work_28800" x="3.0" y="4.0" link="l2"/>
    </plan>
  </person>
</population>
"""

COUNTS = """<?xml version="1.0" encoding="UTF-8"?>
<counts desc="fixture" year="2026">
  <count loc_id="l1" cs_id="c1">
    <volume h="1" val="100"/>
  </count>
</counts>
"""


def _write_scenario(directory, config=CONFIG, plans=POPULATION, plans_name="plans-1pct.xml"):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "config.xml").write_text(config, encoding="utf-8")
    (directory / plans_name).write_text(plans, encoding="utf-8")
    (directory / "counts.xml").write_text(COUNTS, encoding="utf-8")
    return directory


@pytest.fixture()
def escenario(tmp_path):
    return _write_scenario(tmp_path / "src")


def _export(tmp_path, src, out_name="out", gpkg_name="sesion.gpkg", **export_kwargs):
    """load con GPKG de sesión + export (los hechos salen del GPKG)."""
    gpkg = tmp_path / gpkg_name
    sc = Scenario.load(str(src), out_gpkg=str(gpkg), crs="EPSG:2154", overwrite=True)
    try:
        out = tmp_path / out_name
        payload = sc.export(str(out), **export_kwargs)
    finally:
        sc.close()
    return gpkg, out, payload


def _module(config, name):
    return next((m for m in config.find_all("module") if m.get("name") == name), None)


def _params(node):
    return {p.get("name"): p.get("value") for p in node.find_all("param")}


def _activity_params(path):
    config = parse_file(str(path)).root_elem
    scoring = _module(config, "scoring")
    assert scoring is not None, "el config enriquecido debe tener módulo scoring"
    found = {}
    for block in walk(scoring):
        if block.tag == "parameterset" and block.get("type") == "activityParams":
            params = _params(block)
            found[params["activityType"]] = params
    return found


def _strategies(path):
    config = parse_file(str(path)).root_elem
    replanning = _module(config, "replanning")
    assert replanning is not None, "el config enriquecido debe tener replanning"
    return [_params(block) for block in replanning.find_all("parameterset")
            if block.get("type") == "strategysettings"]


def _config_params(path, module):
    config = parse_file(str(path)).root_elem
    node = _module(config, module)
    assert node is not None, f"falta el módulo {module}"
    return _params(node)


def _statuses(payload):
    return {entry["file"]: entry["status"] for entry in payload["files"]}


# ---------------------------------------------------------------- (a) activityParams


def test_activity_params_por_sufijo_y_sin_puntuar(tmp_path, escenario):
    _, out, _ = _export(tmp_path, escenario)
    activities = _activity_params(out / "config.xml")

    assert set(activities) == {"home_86400", "work_28800", "freight_start", "freight_end"}
    # sufijo _NNNN: duración típica en segundos
    assert activities["home_86400"]["typicalDuration"] == "86400"
    assert "scoringThisActivityAtAll" not in activities["home_86400"]
    # sin sufijo numérico: no puntúa
    assert activities["freight_start"]["scoringThisActivityAtAll"] == "false"
    assert "typicalDuration" not in activities["freight_start"]
    assert activities["freight_end"]["scoringThisActivityAtAll"] == "false"

    # lo ya declarado se respeta tal cual (777, no 28800)
    assert activities["work_28800"]["typicalDuration"] == "777"

    tree = parse_file(str(out / "config.xml"))
    assert tree.schema_version() == "config_v2"


def test_crea_scoring_y_replanning_si_faltan(tmp_path):
    config = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE config SYSTEM "http://www.matsim.org/files/dtd/config_v2.dtd">
<config>
  <module name="global">
    <param name="coordinateSystem" value="EPSG:2154"/>
  </module>
</config>
"""
    src = _write_scenario(tmp_path / "src", config=config)
    _, out, payload = _export(tmp_path, src)

    activities = _activity_params(out / "config.xml")
    assert activities["home_86400"]["typicalDuration"] == "86400"
    assert activities["freight_start"]["scoringThisActivityAtAll"] == "false"

    subs = {s["subpopulation"] for s in _strategies(out / "config.xml")}
    assert {"person", "goodsTraffic"} <= subs
    assert "enriched" in payload


# ---------------------------------------------------------------- (b) estrategias


def test_estrategias_solo_para_subpoblaciones_sin_estrategia(tmp_path, escenario):
    _, out, _ = _export(tmp_path, escenario)
    strategies = _strategies(out / "config.xml")
    by_sub = {}
    for entry in strategies:
        by_sub.setdefault(entry["subpopulation"], []).append(entry)

    # person ya tenía la suya: no se duplica ni se toca el peso
    assert len(by_sub["person"]) == 1
    assert by_sub["person"][0] == {"strategyName": "ChangeExpBeta",
                                   "subpopulation": "person", "weight": "0.85"}
    # subpoblación explícita sin estrategia: ChangeExpBeta weight 1.0
    assert by_sub["goodsTraffic"] == [{"strategyName": "ChangeExpBeta",
                                       "subpopulation": "goodsTraffic",
                                       "weight": "1.0"}]
    # la subpoblación implícita (p3) no recibe nada
    assert set(by_sub) == {"person", "goodsTraffic"}


def test_subpoblaciones_desde_el_plan_si_el_gpkg_no_las_tiene(tmp_path, escenario):
    """GPKG previo (mk_persons.attrs_json sin subpopulation): se leen del plan."""
    gpkg = tmp_path / "sesion.gpkg"
    sc = Scenario.load(str(escenario), out_gpkg=str(gpkg), crs="EPSG:2154")
    try:
        sc.conn.execute("UPDATE mk_persons SET attrs_json = '{}'")
        sc.conn.commit()
        assert sc.conn.execute(
            "SELECT COUNT(*) FROM mk_persons WHERE attrs_json LIKE '%subpopulation%'"
        ).fetchone()[0] == 0
        out = tmp_path / "out"
        sc.export(str(out))
    finally:
        sc.close()

    subs = {s["subpopulation"] for s in _strategies(out / "config.xml")}
    assert {"person", "goodsTraffic"} <= subs


# ---------------------------------------------------------------- (c) idempotencia


def test_doble_export_no_duplica(tmp_path, escenario):
    _, out1, _ = _export(tmp_path, escenario, out_name="out1", gpkg_name="sesion1.gpkg")
    _, out2, _ = _export(tmp_path, escenario, out_name="out2",
                         gpkg_name="sesion2.gpkg")

    assert (out1 / "config.xml").read_bytes() == (out2 / "config.xml").read_bytes()
    activities = _activity_params(out2 / "config.xml")
    assert len(activities) == 4  # un bloque por tipo, no dos
    assert len(_strategies(out2 / "config.xml")) == 2  # person + goodsTraffic

    # y un export sobre el propio export enriquecido tampoco añade nada
    sc = Scenario.load(str(out1), crs="EPSG:2154")
    try:
        out3 = tmp_path / "out3"
        payload3 = sc.export(str(out3))
    finally:
        sc.close()
    assert (out3 / "config.xml").read_bytes() == (out1 / "config.xml").read_bytes()
    # nada que añadir: solo queda el aviso de modos (no modifica el XML)
    assert not [note for note in payload3.get("enriched", [])
                if note.startswith(("activityParams", "estrategia", "countsScaleFactor"))]
    assert _statuses(payload3)["config.xml"] == "verbatim"
    assert len(_activity_params(out3 / "config.xml")) == 4


def test_export_cli_replay_gpkg_enriquece_una_vez(tmp_path, escenario):
    """Flujo del CLI/plugin: load(journal=gpkg) + export(conn=gpkg)."""
    gpkg, out1, _ = _export(tmp_path, escenario, out_name="out1")

    conn = storage.open_gpkg(str(gpkg))
    try:
        sc = Scenario.load(str(escenario), crs="EPSG:2154", journal=str(gpkg))
        try:
            out2 = tmp_path / "out2"
            sc.export(str(out2), conn=conn)
        finally:
            sc.close()
    finally:
        conn.close()

    assert (out1 / "config.xml").read_bytes() == (out2 / "config.xml").read_bytes()
    exported = json.loads((out2 / "export.json").read_text())
    assert len([n for n in exported["enriched"] if n.startswith("activityParams")]) == 3
    assert exported["journal"] == {"applied": 0, "ignored": []}


# ---------------------------------------------------------------- (d) no-op


def test_no_op_sin_poblacion_ni_counts(tmp_path):
    config = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE config SYSTEM "http://www.matsim.org/files/dtd/config_v2.dtd">
<config>
  <module name="global">
    <param name="coordinateSystem" value="EPSG:2154"/>
  </module>
  <module name="routing">
    <param name="networkModes" value="car"/>
  </module>
</config>
"""
    src = tmp_path / "src"
    src.mkdir()
    (src / "config.xml").write_text(config, encoding="utf-8")
    _, out, payload = _export(tmp_path, src)

    # Sin población, el config AÚN se enriquece para añadir walk (fallback MATSim)
    assert "enriched" in payload
    assert _statuses(payload)["config.xml"] == "reserialized"
    # Verificar que se añadió walk
    config_out = parse_file(str(out / "config.xml")).root_elem
    scoring = next(m for m in config_out.find_all("module") if m.get("name") == "scoring")
    scoring_params = None
    for block in scoring.find_all("parameterset"):
        if block.get("type") == "scoringParameters":
            scoring_params = block
            break
    assert scoring_params is not None
    walk_mode = False
    for block in scoring_params.find_all("parameterset"):
        if block.get("type") == "modeParams":
            for p in block.find_all("param"):
                if p.get("name") == "mode" and p.get("value") == "walk":
                    walk_mode = True
    assert walk_mode, "walk modeParams no encontrado en config sin población"
    exported = json.loads((out / "export.json").read_text())
    assert "enriched" in exported

def test_export_sin_config_no_toca_nada(tmp_path, escenario):
    src = tmp_path / "sin_config"
    src.mkdir()
    (src / "plans-1pct.xml").write_text(POPULATION, encoding="utf-8")
    _, _, payload = _export(tmp_path, src)
    assert "enriched" not in payload
    assert "config.xml" not in _statuses(payload)


# ---------------------------------------------------------------- (e) export.json


def test_enriched_y_estado_en_export_json(tmp_path, escenario):
    _, out, payload = _export(tmp_path, escenario)

    enriched = payload["enriched"]
    assert "countsScaleFactor=100 escrito (tasa de muestreo 0.01)" in enriched
    assert ("modo bike presente en planes pero no en routing.networkModes"
            " (será teletransportado)") in enriched
    assert "estrategia ChangeExpBeta para la subpoblación 'goodsTraffic'" in enriched
    assert "activityParams: 'home_86400' con typicalDuration=86400" in enriched
    assert ("activityParams: 'freight_start' con scoringThisActivityAtAll=false"
            in enriched)

    entry = next(e for e in payload["files"] if e["file"] == "config.xml")
    assert entry["status"] == "reserialized"
    assert entry["schema_version"] == "config_v2"
    assert "sha256" not in entry and "size" not in entry

    exported = json.loads((out / "export.json").read_text())
    assert exported["enriched"] == enriched
    assert _config_params(out / "config.xml", "counts")["countsScaleFactor"] == "100"


def test_tasa_no_derivable_solo_avisa(tmp_path):
    config = CONFIG.replace("plans-1pct.xml", "plans.xml")
    src = _write_scenario(tmp_path / "src", config=config, plans_name="plans.xml")
    _, out, payload = _export(tmp_path, src)

    assert ("counts presente sin countsScaleFactor y tasa de muestreo no derivable"
            in payload["enriched"])
    assert "countsScaleFactor" not in _config_params(out / "config.xml", "counts")
    entry = next(e for e in payload["files"] if e["file"] == "config.xml")
    # sin countsScaleFactor el XML igual cambia (activityParams): reserialized
    assert entry["status"] == "reserialized"


def test_tasa_desde_mk_scenario_meta(tmp_path, escenario):
    gpkg = tmp_path / "sesion.gpkg"
    sc = Scenario.load(str(escenario), out_gpkg=str(gpkg), crs="EPSG:2154")
    try:
        storage.set_meta(sc.conn, "scenario:sample_rate", "0.02")
        sc.conn.commit()
        out = tmp_path / "out"
        payload = sc.export(str(out))
    finally:
        sc.close()

    assert _config_params(out / "config.xml", "counts")["countsScaleFactor"] == "50"
    assert any("tasa de muestreo 0.02" in note for note in payload["enriched"])


def test_modos_no_ruteados_no_modifican_network_modes(tmp_path, escenario):
    _, out, payload = _export(tmp_path, escenario)
    routing = _config_params(out / "config.xml", "routing")
    assert routing["networkModes"] == "car"
    assert any(note.startswith("modo bike ") for note in payload["enriched"])


def test_config_gz_conserva_compresion_y_doctype(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    with gzip.open(src / "config.xml.gz", "wb") as fh:
        fh.write(CONFIG.encode("utf-8"))
    (src / "plans-1pct.xml").write_text(POPULATION, encoding="utf-8")
    (src / "counts.xml").write_text(COUNTS, encoding="utf-8")

    _, out, payload = _export(tmp_path, src)
    target = out / "config.xml.gz"
    assert target.exists()
    with gzip.open(target, "rb") as fh:
        raw = fh.read()
    assert b"config_v2.dtd" in raw
    data = raw.decode("utf-8")
    assert 'value="home_86400"' in data  # enriquecido dentro del .gz
    assert _statuses(payload)["config.xml.gz"] == "reserialized"


def test_mode_params_para_todos_los_modos_incluyendo_pt(tmp_path):
    """El config enriquecido incluye modeParams para todos los modos presentes en la red (especialmente pt)."""
    # Config básico
    config = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE config SYSTEM "http://www.matsim.org/files/dtd/config_v2.dtd">
<config>
  <module name="global">
    <param name="coordinateSystem" value="EPSG:2154"/>
  </module>
  <module name="network">
    <param name="inputNetworkFile" value="network.xml"/>
  </module>
  <module name="plans">
    <param name="inputPlansFile" value="plans.xml"/>
  </module>
  <module name="qsim">
    <param name="startTime" value="00:00:00"/>
    <param name="endTime" value="30:00:00"/>
  </module>
  <module name="routing">
    <param name="networkModes" value="car,pt"/>
  </module>
</config>"""
    # Population con modo car
    population = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE population SYSTEM "http://www.matsim.org/files/dtd/population_v6.dtd">
<population>
  <person id="p1">
    <plan selected="yes">
      <activity type="home" x="0" y="0" end_time="08:00:00" link="l1"/>
      <leg mode="car" dep_time="08:00:00" trav_time="00:10:00"/>
      <activity type="work" x="1000" y="0" start_time="08:10:00" link="l2"/>
    </plan>
  </person>
</population>"""
    # Network con modos car Y pt
    network = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE network SYSTEM "http://www.matsim.org/files/dtd/network_v2.dtd">
<network>
  <nodes>
    <node id="n1" x="0" y="0"/>
    <node id="n2" x="1000" y="0"/>
  </nodes>
  <links>
    <link id="l1" from="n1" to="n2" length="1000" freespeed="13.89" capacity="1800" modes="car" permlanes="1"/>
    <link id="l2" from="n2" to="n1" length="1000" freespeed="13.89" capacity="1800" modes="car,pt" permlanes="1"/>
  </links>
</network>"""
    
    src = tmp_path / "src"
    src.mkdir()
    (src / "config.xml").write_text(config, encoding="utf-8")
    (src / "plans.xml").write_text(population, encoding="utf-8")
    (src / "network.xml").write_text(network, encoding="utf-8")
    
    from matsimkit import Scenario
    sc = Scenario.load(str(src), crs="EPSG:2154")
    out = tmp_path / "out"
    out.mkdir()
    payload = sc.export(str(out))
    sc.close()
    
    # Leer config exportado
    config_out = parse_file(str(out / "config.xml")).root_elem
    scoring = next(m for m in config_out.find_all("module") if m.get("name") == "scoring")
    
    # Encontrar scoringParameters
    scoring_params = None
    for block in scoring.find_all("parameterset"):
        if block.get("type") == "scoringParameters":
            scoring_params = block
            break
    
    assert scoring_params is not None, "scoringParameters no encontrado"
    
    # Verificar modeParams para car y pt (dentro de scoringParameters)
    mode_params = {}
    for block in scoring_params.find_all("parameterset"):
        if block.get("type") == "modeParams":
            # Find mode param
            mode = None
            for p in block.find_all("param"):
                if p.get("name") == "mode":
                    mode = p
                    break
            if mode is not None:
                mode_params[mode.get("value")] = block
    
    assert "car" in mode_params, "modeParams para 'car' no encontrado"
    assert "pt" in mode_params, "modeParams para 'pt' no encontrado"
    
    # Verificar que tienen valores por defecto sensatos
    for mode_name, block in mode_params.items():
        params = {p.get("name"): p.get("value") for p in block.find_all("param")}
        assert params.get("mode") == mode_name
        assert params.get("constant") == "0.0"
        assert params.get("mode") == mode_name
        assert params.get("constant") == "0.0"
        assert params.get("dailyMonetaryConstant") == "0.0"
        assert params.get("marginalUtilityOfTraveling_util_hr") == "-6.0"


def test_mode_params_con_streaming(tmp_path):
    """El config enriquecido incluye modeParams incluso con population en streaming."""
    # Config básico
    config = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE config SYSTEM "http://www.matsim.org/files/dtd/config_v2.dtd">
<config>
  <module name="global">
    <param name="coordinateSystem" value="EPSG:2154"/>
  </module>
  <module name="network">
    <param name="inputNetworkFile" value="network.xml"/>
  </module>
  <module name="plans">
    <param name="inputPlansFile" value="plans.xml"/>
  </module>
  <module name="qsim">
    <param name="startTime" value="00:00:00"/>
    <param name="endTime" value="30:00:00"/>
  </module>
  <module name="routing">
    <param name="networkModes" value="car,pt"/>
  </module>
</config>"""
    # Population con modo car
    population = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE population SYSTEM "http://www.matsim.org/files/dtd/population_v6.dtd">
<population>
  <person id="p1">
    <plan selected="yes">
      <activity type="home" x="0" y="0" end_time="08:00:00" link="l1"/>
      <leg mode="car" dep_time="08:00:00" trav_time="00:10:00"/>
      <activity type="work" x="1000" y="0" start_time="08:10:00" link="l2"/>
    </plan>
  </person>
</population>"""
    # Network con modos car Y pt
    network = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE network SYSTEM "http://www.matsim.org/files/dtd/network_v2.dtd">
<network>
  <nodes>
    <node id="n1" x="0" y="0"/>
    <node id="n2" x="1000" y="0"/>
  </nodes>
  <links>
    <link id="l1" from="n1" to="n2" length="1000" freespeed="13.89" capacity="1800" modes="car" permlanes="1"/>
    <link id="l2" from="n2" to="n1" length="1000" freespeed="13.89" capacity="1800" modes="car,pt" permlanes="1"/>
  </links>
</network>"""
    
    src = tmp_path / "src"
    src.mkdir()
    (src / "config.xml").write_text(config, encoding="utf-8")
    (src / "plans.xml").write_text(population, encoding="utf-8")
    (src / "network.xml").write_text(network, encoding="utf-8")
    
    from matsimkit import Scenario
    # Forzar streaming de population
    sc = Scenario.load(str(src), crs="EPSG:2154", stream_population=True)
    out = tmp_path / "out"
    out.mkdir()
    payload = sc.export(str(out))
    sc.close()
    
    # Verificar que population se cargó en streaming
    assert sc.streamed_population is True
    
    # Leer config exportado
    config_out = parse_file(str(out / "config.xml")).root_elem
    scoring = next(m for m in config_out.find_all("module") if m.get("name") == "scoring")
    
    # Encontrar scoringParameters
    scoring_params = None
    for block in scoring.find_all("parameterset"):
        if block.get("type") == "scoringParameters":
            scoring_params = block
            break
    
    assert scoring_params is not None, "scoringParameters no encontrado"
    
    # Verificar modeParams para car y pt (dentro de scoringParameters)
    mode_params = {}
    for block in scoring_params.find_all("parameterset"):
        if block.get("type") == "modeParams":
            # Find mode param
            mode = None
            for p in block.find_all("param"):
                if p.get("name") == "mode":
                    mode = p
                    break
            if mode is not None:
                mode_params[mode.get("value")] = block
    
    assert "car" in mode_params, "modeParams para 'car' no encontrado con streaming"
    assert "pt" in mode_params, "modeParams para 'pt' no encontrado con streaming"
    
    # Verificar que tienen valores por defecto sensatos
    for mode_name, block in mode_params.items():
        params = {p.get("name"): p.get("value") for p in block.find_all("param")}
        assert params.get("mode") == mode_name
        assert params.get("constant") == "0.0"
        assert params.get("dailyMonetaryConstant") == "0.0"
        assert params.get("marginalUtilityOfTraveling_util_hr") == "-6.0"
        assert params.get("marginalUtilityOfTraveling_util_hr") == "-6.0"
