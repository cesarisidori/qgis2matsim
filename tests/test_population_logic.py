"""Hito H5: lógica pura del flujo de población (sin Qt ni QGIS).

Pipeline end-to-end con dicts sintéticos → `population.xml.gz` que pasa las
reglas POP de `matsimkit.validation`; validadores; dimensiones desde
variables; tile 3D-GloBFP conocido (D-2).
"""
from __future__ import annotations

import gzip
import os
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from matsimkit import Scenario
from matsimkit.validation import ValidationCtx, run_rules
from qgis2matsim import population_logic as pl
from qgis2matsim import population_globfp_reproject as plrep
from qgis2matsim import population_globfp_source as plsrc
from qgis2matsim import population_pipeline as plpipe

try:
    from fixtures_shp import _box_rings, _tile as _write_tile
except ImportError:  # pytest importlib-mode: el dir de tests no está en sys.path
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from fixtures_shp import _box_rings, _tile as _write_tile

pytest.importorskip("shapely")

POP_RULES = [f"POP-{i:03d}" for i in range(1, 7)]

CRS = "EPSG:32719"  # UTM 19S (proyectado, metros)


# --------------------------------------------------------------------------- fixture

def _radio(zone, x0, y0, pop, **extra):
    """Radio cuadrado de 500 m en coordenadas proyectadas."""
    wkt = f"POLYGON(({x0} {y0}, {x0 + 500} {y0}, {x0 + 500} {y0 + 500}, " \
          f"{x0} {y0 + 500}, {x0} {y0}))"
    return {"zone_id": zone, "population": pop, "wkt": wkt, **extra}


def _building(bid, x0, y0, **extra):
    wkt = f"POLYGON(({x0} {y0}, {x0 + 12} {y0}, {x0 + 12} {y0 + 12}, " \
          f"{x0} {y0 + 12}, {x0} {y0}))"
    return {"bid": bid, "wkt": wkt, **extra}


def _inputs(tmp_path, *, radios=None, buildings=None, **kw):
    radios = radios or [
        _radio("R1", 0.0, 0.0, 100),
        _radio("R2", 1000.0, 0.0, 50),
    ]
    buildings = buildings or [
        _building(f"b{i}", 10.0 + i * 40, 10.0, height_m=9.0)
        for i in range(12)
    ]
    data = {"crs": CRS, "out_dir": str(tmp_path), "crs_confirmed": True}
    data.update(kw)
    return pl.PopulationInputs(
        radios=tuple(radios), buildings=tuple(buildings), **data)


# --------------------------------------------------------------------------- validadores

def test_validate_reports_missing_inputs(tmp_path):
    errors = pl.validate_population_inputs(
        pl.PopulationInputs(crs=CRS, out_dir=str(tmp_path)))
    assert any("radios" in e for e in errors)
    assert any("edificios" in e for e in errors)


def test_validate_flags_geographic_crs(tmp_path):
    inputs = _inputs(tmp_path, radios=[_radio("R1", 0, 0, 1)])
    bad = pl.PopulationInputs(
        radios=inputs.radios, buildings=inputs.buildings,
        crs="EPSG:4326", out_dir=str(tmp_path), crs_confirmed=True)
    errors = pl.validate_population_inputs(bad)
    assert any("geográfico" in e for e in errors)


def test_validate_flags_missing_od(tmp_path):
    inputs = _inputs(tmp_path, mode="od")
    errors = pl.validate_population_inputs(inputs)
    assert any("OD" in e for e in errors)
    inputs2 = _inputs(tmp_path, od_csv="/no/existe.csv")
    errors2 = pl.validate_population_inputs(inputs2)
    assert any("no existe" in e for e in errors2)


def test_stored_and_save_population_settings():
    class Fake:
        def __init__(self):
            self.values = {}

        def value(self, key, default=None, type=None):
            return self.values.get(key, default)

        def setValue(self, key, value):
            self.values[key] = value

    fake = Fake()
    pl.save_population_settings(fake, {
        "radios_layer": "radios", "buildings_source": "edif",
        "pois_layer": "", "od_csv": "", "attractor_field": "",
        "seed": 42, "mode": "od", "output_dir": "/tmp/out"})
    stored = pl.stored_population_settings(fake)
    assert stored["radios_layer"] == "radios"
    assert stored["seed"] == 42
    assert stored["mode"] == "od"
    # claves del dominio que save_population_settings persiste
    for key in pl.POPULATION_SETTINGS_KEYS[:8]:
        assert key in fake.values
    # modo inválido normaliza a auto
    pl.save_population_settings(fake, {"mode": "loco"})
    assert pl.stored_population_settings(fake)["mode"] == "auto"


def test_population_settings_new_attractor_and_density_keys_round_trip():
    class Fake:
        def __init__(self):
            self.values = {}

        def value(self, key, default=None, type=None):
            return self.values.get(key, default)

        def setValue(self, key, value):
            self.values[key] = value

    fake = Fake()
    pl.save_population_settings(fake, {
        "attractors_layer": "atractores_capa",
        "attractor_category_field": "cat",
        "attractor_capacity_field": "cap",
        "population_mode": "density_km2",
    })
    stored = pl.stored_population_settings(fake)
    assert stored["attractors_layer"] == "atractores_capa"
    assert stored["attractor_category_field"] == "cat"
    assert stored["attractor_capacity_field"] == "cap"
    assert stored["population_mode"] == "density_km2"
    assert fake.values[pl.KEY_ATTRACTORS_LAYER] == "atractores_capa"
    assert fake.values[pl.KEY_ATTRACTOR_CATEGORY_FIELD] == "cat"
    assert fake.values[pl.KEY_ATTRACTOR_CAPACITY_FIELD] == "cap"
    assert fake.values[pl.KEY_POPULATION_MODE] == "density_km2"
    # modo de población inválido normaliza al conteo
    pl.save_population_settings(fake, {"population_mode": "loco"})
    assert pl.stored_population_settings(fake)["population_mode"] == \
        pl.POPULATION_MODE_POPULATION


def test_suggest_zone_fields_generic_layers_and_alias_priority():
    assert pl.suggest_zone_fields(["codzon", "tot_persona", "vivi"]) == {
        "zone": "codzon", "population": "tot_persona", "households": None,
        "attractor": None, "density": None,
    }
    assert pl.suggest_zone_fields(
        ["cod_zona", "total_pob", "hog_total"]) == {
        "zone": "cod_zona", "population": "total_pob",
        "households": "hog_total", "attractor": None, "density": None,
    }
    assert pl.suggest_zone_fields(["dens_pob_km2"]) == {
        "zone": None, "population": None, "households": None,
        "attractor": None, "density": "dens_pob_km2",
    }
    assert pl.suggest_zone_fields(["shape_area", "ZONA", "dens_pob"]) == {
        "zone": "ZONA", "population": None, "households": None,
        "attractor": None, "density": "dens_pob",
    }
    assert pl.suggest_zone_fields(["ID", "densidad", "habitantes"]) == {
        "zone": "ID", "population": "habitantes", "households": None,
        "attractor": None, "density": "densidad",
    }
    # tier 2: campo ambiguo (dos roles) y múltiples candidatos quedan None
    ambiguous = pl.suggest_zone_fields(["zona_pob", "hog_total"])
    assert ambiguous["zone"] is None and ambiguous["population"] is None
    assert ambiguous["households"] == "hog_total"
    multi = pl.suggest_zone_fields(["codzon", "otra_zona", "tot_persona"])
    assert multi["zone"] is None and multi["population"] == "tot_persona"
    # tokens cortos/ambiguos no participan del tier 2
    assert pl.suggest_zone_fields(["codigo_id", "hh_total", "atr_x"]) == {
        "zone": None, "population": None, "households": None,
        "attractor": None, "density": None,
    }
    accented = pl.suggest_zone_fields([
        "COD_INDEC", "Pob_Total", "HOGARES", "DENSIDAD_POB", "EMPLEO"])
    assert accented == {
        "zone": "COD_INDEC", "population": "Pob_Total",
        "households": "HOGARES", "attractor": "EMPLEO",
        "density": "DENSIDAD_POB",
    }
    # prioridad por orden de alias (pob antes que personas), no por campo
    assert pl.suggest_zone_fields(["Personas", "POB"])["population"] == "POB"
    # empate del mismo alias normalizado: primer campo de field_names
    assert pl.suggest_zone_fields(["POB", "pob"])["population"] == "POB"


def test_run_pipeline_without_attractor_layer_omits_report_key(
        tmp_path, monkeypatch):
    captured = {}
    original = pl.iter_assign_destinations

    def spy(*args, **kwargs):
        captured["attractors"] = dict(kwargs.get("attractors") or {})
        return original(*args, **kwargs)

    monkeypatch.setattr(plpipe, "iter_assign_destinations", spy)
    result = pl.run_pipeline(_inputs(tmp_path), rng_seed=7)
    assert "attractors" not in result["report"]
    # fallback de población por radio intacto
    assert captured["attractors"] == {"R1": 100.0, "R2": 50.0}
    _check_population_xml(result["population_path"], CRS)


def test_run_pipeline_partial_attractor_field_uses_population_fallback(
        tmp_path, monkeypatch):
    captured = {}
    original = pl.iter_assign_destinations

    def spy(*args, **kwargs):
        captured["attractors"] = dict(kwargs.get("attractors") or {})
        return original(*args, **kwargs)

    monkeypatch.setattr(plpipe, "iter_assign_destinations", spy)
    result = pl.run_pipeline(_inputs(
        tmp_path, attractors={"R1": 10.0}), rng_seed=7)
    assert captured["attractors"] == {"R1": 10.0, "R2": 50.0}
    assert "attractors" not in result["report"]


def test_run_pipeline_attractors_override_field_and_report_counts(
        tmp_path, monkeypatch):
    captured = {}
    original = pl.iter_assign_destinations

    def spy(*args, **kwargs):
        captured["attractors"] = dict(kwargs.get("attractors") or {})
        return original(*args, **kwargs)

    monkeypatch.setattr(plpipe, "iter_assign_destinations", spy)
    radios = [_radio("R1", 0.0, 0.0, 100), _radio("R2", 1000.0, 0.0, 50)]
    features = (
        {"category": "hospital", "capacity": 500.0,
         "wkt": "POINT (250 250)"},
        {"category": "comercio", "capacity": 10.0,
         "wkt": "POINT (50000 50000)"},
    )
    result = pl.run_pipeline(_inputs(
        tmp_path, radios=radios,
        attractors={"R1": 10.0, "R2": 20.0},
        attractor_features=features), rng_seed=7)
    report = result["report"]
    assert report["attractors"] == {
        "capacity": 1, "area": 0, "category": 0,
        "fallback_zones": 1, "features_out": 1,
    }
    # la capa PISA al campo por zona en R1; R2 conserva el fallback
    assert captured["attractors"] == {"R1": 500.0, "R2": 20.0}
    assert any("1 atractor(es) fuera de las zonas" in w
               for w in report["warnings"])


# --------------------------------------------------------------------------- dims/zonas

def test_build_dims_default_size_1_4():
    dims, spec = pl.build_dims_from_variables(None)
    assert [d.name for d in dims] == ["hh_size"]
    assert dims[0].categories == ("1", "2", "3", "4")
    radios = [
        type("R", (), {"zone_id": "R1", "population": 100,
                       "households": None, "variables": {}})(),
    ]
    zones = pl.build_control_zones(radios, spec)
    zone = zones[0]
    assert zone.total_households == 40  # round(100 / 2.5)
    marg = zone.marginals["hh_size"]
    assert sum(marg.values()) == 40
    assert set(marg) <= {"1", "2", "3", "4"}


def test_build_dims_from_census_variables():
    spec = [{
        "name": "hh_size",
        "table": "households",
        "categories": ("1", "2", "3", "4"),
        "variables": {"1": "N_HOG_1", "2": "N_HOG_2", "3": "N_HOG_3",
                      "4": "N_HOG_4"},
    }]
    dims, resolved = pl.build_dims_from_variables({}, spec)
    radios = [
        type("R", (), {"zone_id": "R1", "population": 0, "households": None,
                       "variables": {"N_HOG_1": 10, "N_HOG_2": 20,
                                     "N_HOG_3": 30, "N_HOG_4": 40}})(),
    ]
    zones = pl.build_control_zones(radios, resolved)
    # el total sale de los marginales mapeados (100 hogares), no de pop/2.8
    assert zones[0].total_households == 100
    assert zones[0].marginals["hh_size"] == {"1": 10, "2": 20, "3": 30,
                                             "4": 40}


# --------------------------------------------------------------------------- pipeline E2E

def _check_population_xml(path, crs):
    assert path.endswith(".gz")
    with gzip.open(path, "rb") as fh:
        text = fh.read().decode("utf-8")
    assert f"{crs}" in text
    assert "<population>" in text
    assert "<person " in text
    # POP-001..006 sobre el archivo emitido (POP-007: no aplica a este flujo)
    sc = Scenario.load(path)
    findings = run_rules(ValidationCtx(sc), rule_ids=POP_RULES)
    assert findings == [], [f"{f.rule_id}: {f.message}" for f in findings]


def test_run_pipeline_end_to_end(tmp_path):
    result = pl.run_pipeline(_inputs(tmp_path), rng_seed=7)
    path = result["population_path"]
    assert os.path.isfile(path)
    counts = result["report"]["counts"]
    assert counts["radios"] == 2
    assert counts["persons"] == counts["plans"] == 150
    # conservación exacta de población por radio y total
    assert counts["persons"] == 100 + 50
    assert result["report"]["allocation"]["persons_assigned"] == 150
    _check_population_xml(path, CRS)


def _indec_radio_vars(**overrides):
    variables = {
        "HOGAR_TOTPOBH_1": 1,
        "HOGAR_TOTPOBH_2": 1,
        "HOGAR_TOTPOBH_3": 1,
        "HOGAR_TOTPOBH_4": 1,
        "HOGAR_TOTPOBH_5": 1,
        "HOGAR_TOTPOBH_6mas": 1,
        "PERSONA_CONDACT_Ocupado": 3,
        "PERSONA_CONDACT_NO": 3,
        "PERSONA_ESTUDIA": 2,
        "PERSONA_NO_ESTUDIA": 4,
    }
    variables.update(overrides)
    return variables


def test_resolve_indec_dims_complete_partial_and_absent():
    assert pl.INDEC_VARIABLE_PREFIXES == ("PERSONA_", "HOGAR_")
    assert pl.resolve_indec_dims({}) == (None, [])
    assert pl.resolve_indec_dims({"R1": {"OTRA": 1}}) == (None, [])
    spec, notes = pl.resolve_indec_dims(
        {"R1": _indec_radio_vars(), "R2": {}})
    assert [d["name"] for d in spec] == [
        "hh_size", "employed", "is_student"]
    assert notes == []
    partial = _indec_radio_vars()
    del partial["PERSONA_CONDACT_NO"]
    spec2, notes2 = pl.resolve_indec_dims({"R1": partial})
    assert [d["name"] for d in spec2] == ["hh_size", "is_student"]
    assert notes2 == [
        "dim 'employed' omitida: falta variable 'PERSONA_CONDACT_NO' "
        "(los hogares se sintetizan sin esa característica)"]
    hh_partial = _indec_radio_vars()
    del hh_partial["HOGAR_TOTPOBH_6mas"]
    spec3, notes3 = pl.resolve_indec_dims({"R1": hh_partial})
    assert [d["name"] for d in spec3] == ["employed", "is_student"]
    assert notes3 == [
        "dim 'hh_size' omitida por falta de variables: se usa el default "
        "uniforme (1-4)"]


def test_indec_hh_size_bucket_6_synthesizes_six_members(tmp_path):
    from matsimkit.population_synth import (degenerate_seed,
                                            synthesize_population,
                                            write_canonical_csvs)
    spec, _ = pl.resolve_indec_dims({"R1": _indec_radio_vars()})
    hh_spec = next(d for d in spec if d["name"] == "hh_size")
    assert hh_spec["categories"] == ("1", "2", "3", "4", "5", "6")
    assert hh_spec["variables"]["6"] == "HOGAR_TOTPOBH_6mas"
    dims, resolved = pl.build_dims_from_variables({}, [hh_spec])
    radio_vars = {name: 0 for name in hh_spec["variables"].values()}
    radio_vars["HOGAR_TOTPOBH_6mas"] = 2
    radio = type("R", (), {
        "zone_id": "R6", "population": 12, "households": None,
        "variables": radio_vars})()
    zones = pl.build_control_zones([radio], resolved)
    seed = degenerate_seed(zones, dims)
    synthetic = synthesize_population(zones, seed, dims)
    hh_csv, _ = write_canonical_csvs(
        synthetic, [m for sh in synthetic for m in sh.members],
        str(tmp_path))
    lines = Path(hh_csv).read_text(encoding="utf-8").splitlines()
    assert lines[0].split(";")[:3] == ["household_id", "zone_id", "size"]
    sizes = [int(line.split(";")[2]) for line in lines[1:]]
    assert sizes == [6, 6]


def test_build_control_zones_clamps_person_marginals_and_warns():
    spec = [{
        "name": "employed",
        "table": "persons",
        "categories": ("yes", "no"),
        "variables": {"yes": "OCUP", "no": "NO_OCUP"},
    }]
    _, resolved = pl.build_dims_from_variables({}, spec)

    def radio(variables):
        return type("R", (), {
            "zone_id": "R1", "population": 100, "households": 10,
            "variables": variables})()

    notes = []
    zones = pl.build_control_zones(
        [radio({"OCUP": 14, "NO_OCUP": 3})], resolved, notes=notes)
    assert zones[0].total_households == 10
    assert zones[0].marginals["employed"] == {"yes": 10, "no": 3}
    assert notes == [
        "marginal 'employed/yes' (14) excede el total de hogares (10): se "
        "interpreta como hogares con presencia y se acota"]
    # un marginal correcto (≤ total) se respeta tal cual y no avisa
    notes_ok = []
    zones_ok = pl.build_control_zones(
        [radio({"OCUP": 6, "NO_OCUP": 4})], resolved, notes=notes_ok)
    assert zones_ok[0].marginals["employed"] == {"yes": 6, "no": 4}
    assert notes_ok == []


def test_build_control_zones_partial_zone_dim_uses_uniform():
    spec, _ = pl.resolve_indec_dims({"R1": _indec_radio_vars()})
    hh_spec = next(d for d in spec if d["name"] == "hh_size")
    _, resolved = pl.build_dims_from_variables({}, [hh_spec])
    # 5 de 6 variables: NO se usa el marginal parcial
    partial = {name: 1 for name in hh_spec["variables"].values()
               if name != "HOGAR_TOTPOBH_6mas"}
    radio = type("R", (), {
        "zone_id": "R1", "population": 100, "households": None,
        "variables": partial})()
    zones = pl.build_control_zones([radio], resolved)
    zone = zones[0]
    assert zone.total_households == 40  # fallback población/2.5, no suma 5
    marg = zone.marginals["hh_size"]
    assert set(marg) == set(hh_spec["categories"])
    assert sum(marg.values()) == 40
    assert sorted(marg.values()) == [6, 6, 7, 7, 7, 7]


def _scaled_indec_radio_vars(scale=10):
    """Variables INDEC con hogares suficientes para redondeo no trivial.

    Con 1 hogar por categoría de tamaño, `integerize` reparte 6 hogares por
    restos mayores y puede concentrar las réplicas en las primeras categorías;
    la semilla tipológica (4 combinaciones binarias por tamaño) necesita una
    zona con varios hogares por tamaño para verificar el contrato de planes.
    """
    return {key: value * scale
            for key, value in _indec_radio_vars().items()}


def test_run_pipeline_indec_variables_produce_work_education_plans(tmp_path):
    radios = [
        _radio("R1", 0.0, 0.0, 400, variables=_scaled_indec_radio_vars()),
        _radio("R2", 10_000.0, 0.0, 200, variables=_scaled_indec_radio_vars()),
    ]
    result = pl.run_pipeline(_inputs(tmp_path, radios=radios), rng_seed=7)
    report = result["report"]
    assert report["spec_dims"] == {
        "hh_size": "households", "employed": "persons",
        "is_student": "persons"}
    assert not any("omitida" in w for w in report["warnings"])
    counts = report["counts"]
    assert counts["plans"] == counts["persons"] > 0
    path = result["population_path"]
    assert os.path.isfile(path)
    five_elements = 0
    leg_modes = set()
    act_types = set()
    with gzip.open(path, "rb") as fh:
        for _event, elem in ET.iterparse(fh, events=("end",)):
            if elem.tag != "person":
                continue
            plan = elem.find("plan")
            if plan is not None:
                children = list(plan)
                tags = [child.tag for child in children]
                if len(tags) == 5:
                    five_elements += 1
                for child in children:
                    if child.tag == "leg":
                        leg_modes.add(child.get("mode"))
                    elif child.tag == "activity":
                        act_types.add(child.get("type"))
            elem.clear()
    assert five_elements >= 1
    assert leg_modes <= {"walk", "car"} and leg_modes
    assert {"work", "education"} <= act_types
    _check_population_xml(path, CRS)


def test_run_pipeline_indec_missing_variable_omits_dim_with_warning(tmp_path):
    broken = _indec_radio_vars()
    del broken["PERSONA_CONDACT_NO"]
    radios = [
        _radio("R1", 0.0, 0.0, 40, variables=broken),
        _radio("R2", 10_000.0, 0.0, 20, variables=broken),
    ]
    result = pl.run_pipeline(_inputs(tmp_path, radios=radios), rng_seed=7)
    report = result["report"]
    assert "employed" not in report["spec_dims"]
    assert "hh_size" in report["spec_dims"]
    assert any(
        "dim 'employed' omitida: falta variable 'PERSONA_CONDACT_NO'" in w
        for w in report["warnings"])
    _check_population_xml(result["population_path"], CRS)


def test_run_pipeline_indec_missing_hh_var_uses_uniform_default_note(
        tmp_path):
    broken = _indec_radio_vars()
    del broken["HOGAR_TOTPOBH_6mas"]
    radios = [
        _radio("R1", 0.0, 0.0, 20, variables=broken),
        _radio("R2", 10_000.0, 0.0, 20, variables=broken),
    ]
    result = pl.run_pipeline(_inputs(tmp_path, radios=radios), rng_seed=7)
    report = result["report"]
    assert report["spec_dims"]["hh_size"] == "households"
    assert any(
        w == "dim 'hh_size' omitida por falta de variables: se usa el "
        "default uniforme (1-4)" for w in report["warnings"])
    _check_population_xml(result["population_path"], CRS)


def test_run_pipeline_person_marginal_clamped_warns(tmp_path):
    radios = [
        _radio("R1", 0.0, 0.0, 40, variables=_indec_radio_vars(
            PERSONA_CONDACT_Ocupado=9)),
        _radio("R2", 10_000.0, 0.0, 20, variables=_indec_radio_vars(
            PERSONA_CONDACT_Ocupado=9)),
    ]
    result = pl.run_pipeline(_inputs(tmp_path, radios=radios), rng_seed=7)
    warnings = result["report"]["warnings"]
    assert any(
        "marginal 'employed/yes' (9) excede el total de hogares (6)" in w
        for w in warnings)
    _check_population_xml(result["population_path"], CRS)


def test_run_pipeline_respects_person_presence_proportion(tmp_path):
    # Hogares tamaño 1 (6) y 2 (4) = 10 hogares, 14 personas; presencia
    # Ocupado = 10 hogares, NO = 4 hogares (hogares con ≥1 miembro).
    base = _indec_radio_vars()
    base.update({
        "HOGAR_TOTPOBH_1": 6, "HOGAR_TOTPOBH_2": 4,
        "HOGAR_TOTPOBH_3": 0, "HOGAR_TOTPOBH_4": 0,
        "HOGAR_TOTPOBH_5": 0, "HOGAR_TOTPOBH_6mas": 0,
        "PERSONA_CONDACT_Ocupado": 10, "PERSONA_CONDACT_NO": 4,
    })
    for key in ("PERSONA_ESTUDIA", "PERSONA_NO_ESTUDIA"):
        base.pop(key)
    radios = [
        _radio("R1", 0.0, 0.0, 14, variables=base),
        _radio("R2", 10_000.0, 0.0, 14, variables=base),
    ]
    result = pl.run_pipeline(_inputs(tmp_path, radios=radios), rng_seed=11)
    expected = 10.0 / 14.0
    total = employed = 0
    with gzip.open(result["population_path"], "rb") as fh:
        for _event, elem in ET.iterparse(fh, events=("end",)):
            if elem.tag != "person":
                continue
            total += 1
            for attr in elem.iter("attribute"):
                if attr.get("name") == "employed" \
                        and (attr.text or "").strip() == "yes":
                    employed += 1
            elem.clear()
    assert total > 0
    assert employed / total == pytest.approx(expected, abs=0.03)


def test_run_pipeline_indec_seed_none_reaches_education(tmp_path):
    """rng=None (diálogo determinista): education debe ser alcanzable."""
    radios = [
        _radio("R1", 0.0, 0.0, 400, variables=_scaled_indec_radio_vars()),
        _radio("R2", 10_000.0, 0.0, 200, variables=_scaled_indec_radio_vars()),
    ]
    result = pl.run_pipeline(_inputs(tmp_path, radios=radios))
    act_types: list[str] = []
    with gzip.open(result["population_path"], "rb") as fh:
        for _event, elem in ET.iterparse(fh, events=("end",)):
            if elem.tag == "person":
                for child in elem.iter("activity"):
                    act_types.append(child.get("type"))
                elem.clear()
    assert act_types.count("education") > 0
    assert act_types.count("work") > 0
    _check_population_xml(result["population_path"], CRS)


def test_run_pipeline_without_indec_variables_keeps_home_only_plans(
        tmp_path, monkeypatch):
    captured = {}
    original = pl.iter_assign_destinations

    def spy(*args, **kwargs):
        plans = list(original(*args, **kwargs))
        captured["plans"] = plans
        return iter(plans)

    monkeypatch.setattr(plpipe, "iter_assign_destinations", spy)
    result = pl.run_pipeline(_inputs(tmp_path), rng_seed=7)
    report = result["report"]
    assert report["spec_dims"] == {"hh_size": "households"}
    assert not any("omitida" in w for w in report["warnings"])
    assert captured["plans"]
    assert all(len(p.plan) == 1 and p.plan[0].type == "home"
               for p in captured["plans"])


def test_run_pipeline_with_od(tmp_path):
    od_csv = tmp_path / "od.csv"
    od_csv.write_text(
        "zona_origen;zona_destino;proposito;viajes\n"
        "R1;R2;trabajo;50\nR2;R1;trabajo;20\n",
        encoding="utf-8")
    result = pl.run_pipeline(_inputs(tmp_path, od_csv=str(od_csv)),
                             rng_seed=3)
    assert result["report"]["counts"]["od_rows"] == 2
    _check_population_xml(result["population_path"], CRS)


def test_run_pipeline_deterministic(tmp_path):
    a = pl.run_pipeline(_inputs(tmp_path / "a"), rng_seed=11)
    b = pl.run_pipeline(_inputs(tmp_path / "b"), rng_seed=11)
    # gzip guarda mtime: la comparación byte a byte es del XML descomprimido
    with gzip.open(a["population_path"], "rb") as fa:
        with gzip.open(b["population_path"], "rb") as fb:
            assert fa.read() == fb.read()


def test_run_pipeline_rejects_missing_zone_id(tmp_path):
    inputs = _inputs(tmp_path)
    broken = [dict(inputs.radios[0], zone_id=""), inputs.radios[1]]
    inputs = pl.PopulationInputs(
        radios=tuple(broken), buildings=inputs.buildings, crs=CRS,
        out_dir=str(tmp_path))
    with pytest.raises(ValueError, match="zone_id"):
        pl.run_pipeline(inputs)


# --------------------------------------------------------------------------- GloBFP (D-2)

def _tile(name, url="https://ndownloader.figshare.com/files/1"):
    return {"name": name, "download_url": url, "size": 1}


def test_globfp_known_tile_373():
    """Tile conocido: 373 = (-61.25,-33.75)-(-60.0,-32.5) (Buenos Aires, AR).

    Verificado contra la API de figshare (artículo 28879733, file id
    59226989): el nombre `373_-61.25_-33.75_-60.0_-32.5_AR.zip` es la única
    fuente del id (la grilla es irregular: no hay fórmula de bbox→id).
    """
    index = pl.parse_globfp_index([
        _tile("373_-61.25_-33.75_-60.0_-32.5_AR.zip",
              "https://ndownloader.figshare.com/files/59226989"),
        _tile("0_-150.0_60.0_-140.0_70.0_CA.zip"),
        _tile("372_-65.0_-35.0_-62.5_-32.5_AR.zip"),
    ])
    grid_id, url = pl.globfp_tile_for_bbox(
        (-60.5, -33.7, -60.1, -33.0), index)
    assert grid_id == 373
    assert url == "https://ndownloader.figshare.com/files/59226989"


def test_globfp_prefers_largest_overlap_and_rejects_disjoint():
    index = pl.parse_globfp_index([
        _tile("373_-61.25_-33.75_-60.0_-32.5_AR.zip",
              "https://ndownloader.figshare.com/files/373"),
        _tile("372_-65.0_-35.0_-62.5_-32.5_AR.zip",
              "https://ndownloader.figshare.com/files/372"),
    ])
    # el bbox cae íntegro en 373: ese gana aunque 372 sea de id menor
    assert pl.globfp_tile_for_bbox((-61.0, -33.7, -60.5, -33.0), index)[0] \
        == 373
    assert pl.globfp_tiles_for_bbox((-61.0, -33.7, -60.5, -33.0), index) \
        [0][0].startswith("373")
    with pytest.raises(pl.PopulationError, match="tile"):
        pl.globfp_tile_for_bbox((0.0, 0.0, 1.0, 1.0), index)


def test_parse_globfp_index_skips_non_tiles():
    index = pl.parse_globfp_index([
        {"name": "readme.txt", "download_url": "x", "size": 1},
        {"name": "malo.zip", "download_url": "x", "size": 1},
        _tile("373_-61.25_-33.75_-60.0_-32.5_AR.zip",
              "https://ndownloader.figshare.com/files/373"),
    ])
    assert list(index) == ["373_-61.25_-33.75_-60.0_-32.5_AR.zip"]


# --------------------------------------------------------------------------- P2: gates y determinismo

def test_crs_gate_rejects_unconfirmed():
    """CRS-001 en el pipeline puro: sin confirmación no corre (no solo UI)."""
    inputs = _inputs(None, crs_confirmed=False)
    with pytest.raises(pl.PopulationError, match="CRS-001"):
        pl.run_pipeline(inputs)


def test_crs_gate_rejects_geographic_crs(tmp_path):
    inputs = _inputs(tmp_path, crs="EPSG:4326")
    with pytest.raises(pl.PopulationError, match="geográfico"):
        pl.run_pipeline(inputs)


def test_crs_gate_rejects_degree_coordinates(tmp_path):
    """CRS-002: TODO el escenario en grados con CRS proyectado → error.

    (La magnitud se evalúa sobre radios + edificios: un solo edificio cerca
    del origen de un CRS local no decide solo.)
    """
    def deg_radio(zone, x0, y0, pop):
        """Radio de 0.5° (los fixtures `_radio` suman 500: metros)."""
        wkt = f"POLYGON(({x0} {y0}, {x0 + 0.5} {y0}, {x0 + 0.5} {y0 + 0.5}, " \
              f"{x0} {y0 + 0.5}, {x0} {y0}))"
        return {"zone_id": zone, "population": pop, "wkt": wkt}

    inputs = _inputs(
        tmp_path,
        radios=[deg_radio("R1", -61.25, -33.75, 10),
                deg_radio("R2", -60.60, -33.75, 5)],
        buildings=[_building("b1", -61.25, -33.75, height_m=9.0)],
    )
    with pytest.raises(pl.PopulationError, match="CRS-002"):
        pl.run_pipeline(inputs)


def test_run_pipeline_rng_none_is_deterministic(tmp_path):
    """rng_seed=None (semilla vacía del diálogo) = corrida determinista."""
    a = pl.run_pipeline(_inputs(tmp_path / "a"))
    b = pl.run_pipeline(_inputs(tmp_path / "b"))
    with gzip.open(a["population_path"], "rb") as fa:
        with gzip.open(b["population_path"], "rb") as fb:
            assert fa.read() == fb.read()


def test_run_pipeline_seed_zero_is_a_seed(tmp_path):
    """seed 0 es una semilla VÁLIDA (nunca truthiness) y reproducible."""
    a = pl.run_pipeline(_inputs(tmp_path / "a"), rng_seed=0)
    b = pl.run_pipeline(_inputs(tmp_path / "b"), rng_seed=0)
    c = pl.run_pipeline(_inputs(tmp_path / "c"), rng_seed=1)
    with gzip.open(a["population_path"], "rb") as fa:
        with gzip.open(b["population_path"], "rb") as fb:
            assert fa.read() == fb.read()
    with gzip.open(a["population_path"], "rb") as fa:
        with gzip.open(c["population_path"], "rb") as fc:
            assert fa.read() != fc.read()


def test_run_pipeline_with_pois(tmp_path):
    """POIs con regla institutional: excluyen edificios cercanos (H2)."""
    pois = [
        {"category": "education", "wkt": "POINT(50.0 20.0)"},
        {"category": "health", "wkt": "POINT(1000.0 20.0)"},
    ]
    result = pl.run_pipeline(_inputs(tmp_path, pois=tuple(pois)), rng_seed=5)
    counts = result["report"]["counts"]
    assert counts["buildings"] == 12
    assert counts["buildings_apt"] < 12  # al menos uno excluido por POI
    _check_population_xml(result["population_path"], CRS)


def test_validate_bbox_rules():
    assert pl.validate_bbox((-61.25, -33.75, -60.0, -32.5)) == \
        (-61.25, -33.75, -60.0, -32.5)
    with pytest.raises(pl.PopulationError, match="Bbox"):
        pl.validate_bbox((-60.0, -33.75, -61.25, -32.5))  # xmin > xmax
    with pytest.raises(pl.PopulationError, match="Bbox"):
        pl.validate_bbox((-61.0, 0.0, -60.0, 120.0))      # ymax fuera
    with pytest.raises(pl.PopulationError, match="Bbox"):
        pl.validate_bbox(("a", 0, 1, 2))


def test_globfp_parse_skips_malformed_and_tie_breaks_by_grid_id():
    index = pl.parse_globfp_index([
        _tile("373_-61.25_-33.75_-60.0_-32.5_AR.zip",
              "https://ndownloader.figshare.com/files/373"),
        _tile("99_-61.25_-33.75_-60.0_-32.5_AR.zip",
              "https://ndownloader.figshare.com/files/99"),
        {"name": "world_grid.zip", "download_url": "x", "size": 1},
        {"name": "readme.txt", "download_url": "x", "size": 1},
        {"name": "malo_de_verdad.zip", "download_url": "x", "size": 1},
        {"name": "123_notanumber_x_y_z.zip", "download_url": "x", "size": 1},
        None,
    ])
    assert set(index) == {
        "373_-61.25_-33.75_-60.0_-32.5_AR.zip",
        "99_-61.25_-33.75_-60.0_-32.5_AR.zip",
    }
    # solapamiento idéntico (bbox idéntico): gana el grid_id numérico MENOR
    gid, url = pl.globfp_tile_for_bbox((-61.0, -33.5, -60.5, -33.0), index)
    assert gid == 99
    assert url == "https://ndownloader.figshare.com/files/99"


def test_cached_globfp_index_roundtrip(tmp_path, monkeypatch):
    """Caché en disco: la primera corrida pide red, la segunda NO."""
    calls = []

    def fake_fetch(article_ids, timeout=60.0):
        calls.append(list(article_ids))
        return [_tile("373_-61.25_-33.75_-60.0_-32.5_AR.zip",
                      "https://ndownloader.figshare.com/files/373")]

    monkeypatch.setattr(plsrc, "fetch_globfp_index", fake_fetch)
    cache_dir = str(tmp_path / "cache")
    index = pl.cached_globfp_index(cache_dir)
    # artículo por artículo (10 pedidos), así `should_cancel` puede cortar
    assert len(calls) == 10
    assert ("373_-61.25_-33.75_-60.0_-32.5_AR.zip" in index)
    index2 = pl.cached_globfp_index(cache_dir)
    assert len(calls) == 10  # la segunda corrida: servida del caché
    assert index2 == index
    # refresh invalida el caché: otros 10 pedidos
    pl.cached_globfp_index(cache_dir, refresh=True)
    assert len(calls) == 20


def test_cached_globfp_index_cancel_between_articles(tmp_path, monkeypatch):
    """should_cancel corta ENTRE artículos: None, sin escribir caché."""

    def fake_fetch(article_ids, timeout=60.0):
        return [_tile(f"{len(_tile('0_0_0_0_0.zip'))}_1.0_2.0_3.0_4.0.zip")]

    monkeypatch.setattr(plsrc, "fetch_globfp_index", fake_fetch)
    state = {"n": 0}

    def cancel():
        state["n"] += 1
        return state["n"] > 1

    cache_dir = str(tmp_path / "cache")
    assert pl.cached_globfp_index(cache_dir, should_cancel=cancel) is None
    assert not os.path.isfile(pl.globfp_cache_path(cache_dir))


# --------------------------------------------------------------------------- #
# 3D-GloBFP: wiring del tile en `run_pipeline` (H2b)
# --------------------------------------------------------------------------- #

#: Esquina suroeste de la escena: coordenadas PROYECTADAS dentro del dominio
#: válido de EPSG:32719 (UTM 19S: false easting 500000, zona -66..-60W).
#: Las fixtures abstractas del resto del suite (x≈0) quedan fuera del área
#: válida del CRS; para el tile reproyectado la escena vive cerca del origen
#: real del zone.
GLOBFP_X0 = 500000.0
GLOBFP_Y0 = 5800000.0


def _lonlat_of_utm(x0, y0, x1, y1):
    """Esquinas UTM 19S → WGS84 (pyproj directo: la fixture del tile se
    escribe en grados y el pipeline la reproyecta de vuelta). Skip si no
    hay pyproj: los tests del tile son los únicos que lo necesitan."""
    pytest.importorskip(
        "pyproj", reason="reproyección del tile 3D-GloBFP")
    from pyproj import Transformer

    tr = Transformer.from_crs("EPSG:32719", "EPSG:4326", always_xy=True)
    (lon0, lat0) = tr.transform(x0, y0)
    (lon1, lat1) = tr.transform(x1, y1)
    return min(lon0, lon1), min(lat0, lat1), max(lon0, lon1), max(lat0, lat1)


def _globfp_inputs(tmp_path, *, shp, no_heights=False, **kw):
    """Escena IN-DOMAIN (UTM 19S real): radios y edificios cerca del origen
    del zone. Edificios con altura explícita SALVO b0, que queda bajo el
    tile (con `no_heights`, ninguno tiene altura)."""
    buildings = []
    for i in range(12):
        b = _building(f"b{i}", GLOBFP_X0 + 10.0 + i * 40, GLOBFP_Y0 + 10.0)
        if i and not no_heights:
            b["height_m"] = 9.0
        buildings.append(b)
    radios = [
        _radio("R1", GLOBFP_X0, GLOBFP_Y0, 100),
        _radio("R2", GLOBFP_X0 + 1000.0, GLOBFP_Y0, 50),
    ]
    return pl.PopulationInputs(
        radios=tuple(radios), buildings=tuple(buildings),
        crs=CRS, out_dir=str(tmp_path), crs_confirmed=True,
        globfp_shp=shp, **kw)


def test_run_pipeline_with_globfp_tile(tmp_path):
    lon0, lat0, lon1, lat1 = _lonlat_of_utm(
        GLOBFP_X0 + 10.0, GLOBFP_Y0 + 10.0,
        GLOBFP_X0 + 22.0, GLOBFP_Y0 + 22.0)
    shp = _write_tile(tmp_path, [_box_rings(lon0, lat0, lon1, lat1)],
                [{"height": "9.5"}])
    result = pl.run_pipeline(_globfp_inputs(tmp_path, shp=shp), rng_seed=7)
    counts = result["report"]["counts"]
    assert counts["persons"] == counts["plans"] == 150
    heights = result["report"]["heights"]
    assert heights.get("globfp") == 1
    assert heights.get("explicit_floors", 0) + heights.get("overture", 0) == 11
    _check_population_xml(result["population_path"], CRS)


def test_run_pipeline_globfp_changes_split(tmp_path):
    lon0, lat0, lon1, lat1 = _lonlat_of_utm(
        GLOBFP_X0 + 10.0, GLOBFP_Y0 + 10.0,
        GLOBFP_X0 + 22.0, GLOBFP_Y0 + 22.0)
    # sin tile: el edificio cae al default (floors_of ⇒ 1 piso);
    # out_dirs SEPARADOS: population_path es fijo por carpeta de salida
    a = pl.run_pipeline(
        _globfp_inputs(tmp_path / "a", shp=None), rng_seed=7)
    # sin tile no hay cadena de alturas: el reporte queda vacío y b0 usa
    # el default de floors_of (1 piso) dentro del reparto
    assert a["report"]["heights"] == {}
    # con tile de 27 m (≈9 pisos): el peso área×pisos de b0 cambia y con
    # ello la ubicación de hogares en edificios
    (tmp_path / "tile27").mkdir()
    shp27 = _write_tile(tmp_path / "tile27",
                        [_box_rings(lon0, lat0, lon1, lat1)],
                        [{"height": "27.0"}])
    b = pl.run_pipeline(
        _globfp_inputs(tmp_path / "b", shp=shp27), rng_seed=7)
    assert b["report"]["heights"].get("globfp") == 1
    with gzip.open(a["population_path"], "rb") as fa:
        ta = fa.read()
    with gzip.open(b["population_path"], "rb") as fb:
        tb = fb.read()
    assert ta != tb


def test_run_pipeline_aborts_when_task_cancelled(tmp_path):
    """`isCanceled()` en los hitos de etapa ⇒ error de cancelación y SIN
    population.xml.gz (la escritura es la última etapa)."""

    class _CancelledTask:
        def setProgress(self, v):
            pass

        def isCanceled(self):
            return True

    inputs = _globfp_inputs(tmp_path, shp=None)
    with pytest.raises(pl.PopulationError, match="cancelada"):
        pl.run_pipeline(inputs, task=_CancelledTask())
    assert not (tmp_path / "population.xml.gz").exists()


def _fake_cancel_task():
    class _Task:
        def __init__(self):
            self.cancelled = False
            self.progress = []

        def setProgress(self, value):
            self.progress.append(value)

        def isCanceled(self):
            return self.cancelled

    return _Task()


def test_run_pipeline_cancela_durante_assign_destinations_sin_escritura(
        tmp_path, monkeypatch):
    task = _fake_cancel_task()
    original = pl.iter_assign_destinations
    seen = {"returned": False}

    def wrapped(*args, **kwargs):
        assert kwargs.get("should_cancel") is not None
        task.cancelled = True
        for plan in original(*args, **kwargs):
            seen["returned"] = True
            yield plan

    monkeypatch.setattr(plpipe, "iter_assign_destinations", wrapped)
    with pytest.raises(pl.PopulationError,
                       match=pl.POPULATION_CANCELLED_MSG):
        pl.run_pipeline(_inputs(tmp_path), rng_seed=7, task=task)
    assert seen["returned"] is False
    assert not (tmp_path / "population.xml.gz").exists()


def test_run_pipeline_cancela_justo_antes_de_write_population(
        tmp_path, monkeypatch):
    task = _fake_cancel_task()
    base = _inputs(tmp_path)

    class _InputsProxy:
        def __init__(self, wrapped, the_task):
            self._wrapped = wrapped
            self._task = the_task

        @property
        def out_dir(self):
            self._task.cancelled = True
            return self._wrapped.out_dir

        def __getattr__(self, name):
            return getattr(self._wrapped, name)

    called = {"write": False}

    def fake_write(*args, **kwargs):
        called["write"] = True
        raise AssertionError("write_population no debe llamarse si se cancela")

    monkeypatch.setattr(plpipe, "write_population", fake_write)
    with pytest.raises(pl.PopulationError,
                       match=pl.POPULATION_CANCELLED_MSG):
        pl.run_pipeline(_InputsProxy(base, task), rng_seed=7, task=task)
    assert called["write"] is False
    assert not (tmp_path / "population.xml.gz").exists()


def test_reproject_globfp_records_should_cancel_periodico(monkeypatch):
    pytest.importorskip("shapely")
    records = [pl.GlobfpRecord("r", None, 9.0)] * 1001
    calls = {"n": 0}

    def should_cancel():
        calls["n"] += 1
        return calls["n"] >= 2

    monkeypatch.setattr(plrep, "require_backend", lambda: object())
    with pytest.raises(pl.PopulationError,
                       match=pl.POPULATION_CANCELLED_MSG):
        pl.reproject_globfp_records(
            records, "EPSG:4326", CRS, should_cancel=should_cancel)
    assert calls["n"] == 2  # inicio (False) y registro 1000 (True)


def test_prepare_globfp_records_propaga_should_cancel(monkeypatch):
    monkeypatch.setattr(plrep, "is_geographic_crs", lambda crs: False)
    monkeypatch.setattr(plrep, "resolve_globfp_shp", lambda value: value)
    monkeypatch.setattr(
        plrep, "read_globfp_shapefile",
        lambda path, height_field="height", notes=None, bbox_wgs84=None: [
            pl.GlobfpRecord("r", None, 9.0)])
    seen = {}

    def fake_reproject(records, src, dst, *, should_cancel=None,
                       progress=None):
        seen["should_cancel"] = should_cancel
        return list(records)

    monkeypatch.setattr(plrep, "reproject_globfp_records", fake_reproject)
    marker = lambda: False  # noqa: E731
    out = pl.prepare_globfp_records(
        pl.PopulationInputs(crs=CRS, globfp_shp="tile.shp"),
        [], should_cancel=marker)
    assert seen["should_cancel"] is marker
    assert len(out) == 1


def test_run_pipeline_globfp_all_invalid_heights_falls_back(tmp_path):
    """Tile con TODAS las alturas inválidas: notas GH-W001 y default."""
    lon0, lat0, lon1, lat1 = _lonlat_of_utm(
        GLOBFP_X0 + 10.0, GLOBFP_Y0 + 10.0,
        GLOBFP_X0 + 22.0, GLOBFP_Y0 + 22.0)
    shp = _write_tile(tmp_path, [_box_rings(lon0, lat0, lon1, lat1)],
                [{"height": "-3.0"}])
    result = pl.run_pipeline(
        _globfp_inputs(tmp_path, shp=shp, no_heights=True), rng_seed=7)
    heights = result["report"]["heights"]
    assert heights == {"default": 12}
    warnings_text = "\n".join(result["report"]["warnings"])
    assert "GH-W001" in warnings_text


def test_run_pipeline_globfp_folder_resolution(tmp_path):
    lon0, lat0, lon1, lat1 = _lonlat_of_utm(
        GLOBFP_X0 + 10.0, GLOBFP_Y0 + 10.0,
        GLOBFP_X0 + 22.0, GLOBFP_Y0 + 22.0)
    folder = tmp_path / "descargas"
    (folder / "tile_373").mkdir(parents=True)
    shp = _write_tile(folder / "tile_373",
                [_box_rings(lon0, lat0, lon1, lat1)], [{"height": "9.5"}])
    result = pl.run_pipeline(
        _globfp_inputs(tmp_path, shp=str(folder)), rng_seed=7)
    assert result["report"]["heights"].get("globfp") == 1


def test_run_pipeline_globfp_whitespace_is_absent(tmp_path):
    """`globfp_shp` de solo espacios = sin tile: no TypeError, heights {}."""
    result = pl.run_pipeline(
        _globfp_inputs(tmp_path, shp="   "), rng_seed=7)
    assert result["report"]["heights"] == {}
    assert result["report"]["counts"]["persons"] == 150
    assert os.path.isfile(result["population_path"])


def test_run_pipeline_globfp_bad_folder_is_actionable(tmp_path):
    folder = tmp_path / "vacio"
    folder.mkdir()
    inputs = _globfp_inputs(tmp_path, shp=str(folder))
    with pytest.raises(pl.PopulationError, match="no contiene un .shp"):
        pl.run_pipeline(inputs)
    (folder / "a.shp").touch()
    (folder / "b.shp").touch()
    with pytest.raises(pl.PopulationError, match="3 .shp|2 .shp"):
        pl.run_pipeline(inputs)


def test_resolve_globfp_shp_prefers_tile_subfolder(tmp_path):
    folder = tmp_path / "destino"
    (folder / "tile_373").mkdir(parents=True)
    (folder / "otro.shp").touch()
    shp = _write_tile(folder / "tile_373", [_box_rings(0, 0, 1, 1)],
                [{"height": "9.0"}])
    assert pl.resolve_globfp_shp(str(folder)) == shp
    # carpeta con un único .shp suelto también resuelve
    only = tmp_path / "solo"
    only.mkdir()
    one = _write_tile(only, [_box_rings(0, 0, 1, 1)], [{"height": "9.0"}])
    assert pl.resolve_globfp_shp(str(only)) == one
    assert pl.resolve_globfp_shp(str(one)) == one
    with pytest.raises(pl.PopulationError, match="no existe"):
        pl.resolve_globfp_shp(str(tmp_path / "falta"))


def test_resolve_globfp_shp_rejects_non_shp_file(tmp_path):
    other = tmp_path / "data.csv"
    other.touch()
    with pytest.raises(pl.PopulationError, match="no es un .shp"):
        pl.resolve_globfp_shp(str(other))


def test_prepare_globfp_records_skips_geographic(tmp_path):
    shp = _write_tile(tmp_path, [_box_rings(-58.4, -34.6, -58.39, -34.59)],
                [{"height": "9.5"}])
    notes = []
    inputs = pl.PopulationInputs(
        crs="EPSG:4326", globfp_shp=shp)
    assert pl.prepare_globfp_records(inputs, notes) is None
    assert notes and "OMITIDAS" in notes[0]


def test_reproject_globfp_records_projects_vertices(tmp_path):
    lon0, lat0, lon1, lat1 = _lonlat_of_utm(
        GLOBFP_X0 + 10.0, GLOBFP_Y0 + 10.0,
        GLOBFP_X0 + 22.0, GLOBFP_Y0 + 22.0)
    shp = _write_tile(tmp_path, [_box_rings(lon0, lat0, lon1, lat1)],
                [{"height": "9.5"}])
    notes = []
    records = pl.read_globfp_shapefile(
        shp, height_field="height", notes=notes)
    reproj = pl.reproject_globfp_records(records, "EPSG:4326", CRS)
    assert len(reproj) == 1
    xs, ys = [], []
    for x, y in reproj[0].polygon.exterior.coords:
        xs.append(x)
        ys.append(y)
    # vuelve a coordenadas proyectadas reales del zone UTM 19S
    assert GLOBFP_X0 < min(xs) and max(xs) < GLOBFP_X0 + 1000
    assert GLOBFP_Y0 < min(ys) and max(ys) < GLOBFP_Y0 + 1000
    # idempotente: misma fuente y destino devuelve los registros intactos
    same = pl.reproject_globfp_records(records, "EPSG:4326", "EPSG:4326")
    assert [r.bid for r in same] == [r.bid for r in records]


def test_reproject_globfp_records_multipolygon_with_holes():
    pytest.importorskip(
        "pyproj", reason="reproyección del tile 3D-GloBFP")
    import shapely

    # IN-DOMAIN: lon/lat del meridiano central de UTM 19S (lon -69°)
    LON, LAT = -69.0, -37.63
    inner = shapely.Polygon(
        [(LON - 0.005, LAT - 0.005), (LON - 0.005, LAT - 0.0045),
         (LON - 0.0045, LAT - 0.0045), (LON - 0.0045, LAT - 0.005),
         (LON - 0.005, LAT - 0.005)])
    part_a = shapely.Polygon(
        [(LON - 0.01, LAT - 0.01), (LON - 0.01, LAT), (LON, LAT),
         (LON, LAT - 0.01), (LON - 0.01, LAT - 0.01)],
        holes=[list(inner.exterior.coords)])
    part_b = shapely.Polygon(
        [(LON + 0.01, LAT - 0.01), (LON + 0.01, LAT), (LON + 0.02, LAT),
         (LON + 0.02, LAT - 0.01), (LON + 0.01, LAT - 0.01)])
    record = pl.GlobfpRecord(
        "mp", shapely.MultiPolygon([part_a, part_b]), 12.0)
    out = pl.reproject_globfp_records([record], "EPSG:4326", CRS)
    assert len(out) == 1 and out[0].bid == "mp"
    new = out[0].polygon
    assert new.geom_type == "MultiPolygon"
    parts = list(new.geoms)
    assert len(parts) == 2
    assert len(parts[0].interiors) == 1      # el agujero sobrevive
    assert len(parts[1].interiors) == 0
    # los vértices reproyectados caen en el zone UTM 19S real
    x0, y0, x1, y1 = parts[0].bounds
    assert GLOBFP_X0 - 100000 < x0 < GLOBFP_X0 + 100000
    assert GLOBFP_Y0 - 100000 < y0 < GLOBFP_Y0 + 100000


def _reproject_fixture():
    """Registros sintéticos: Polygon, huecos, multiparte, GeometryCollection,
    vacío y None."""
    import shapely
    square = [(0.0, 0.0), (0.0, 1.0), (1.0, 1.0), (1.0, 0.0)]
    hole = [(0.2, 0.2), (0.2, 0.8), (0.8, 0.8), (0.8, 0.2)]
    second = [(2.0, 0.0), (2.0, 1.0), (3.0, 1.0), (3.0, 0.0)]
    poly_hole = shapely.Polygon(square, [hole])
    multi = shapely.MultiPolygon([poly_hole, shapely.Polygon(second)])
    coll = shapely.GeometryCollection([
        shapely.Polygon(square),
        shapely.LineString([(0.0, 0.0), (1.0, 1.0)])])
    return [
        pl.GlobfpRecord("poly", shapely.Polygon(square), 9.5),
        pl.GlobfpRecord("hole", poly_hole, 12.0),
        pl.GlobfpRecord("multi", multi, 15.0),
        pl.GlobfpRecord("coll", coll, 7.0),
        pl.GlobfpRecord("empty", shapely.Polygon(), 3.0),
        pl.GlobfpRecord("none", None, 4.0),
    ]


def _reference_reproject_legacy(records, backend, src, dst):
    """Camino VIEJO copiado: `_xform_ring` por vértice, sin bulk."""
    import shapely
    out = []
    for rec in records:
        poly = rec.polygon
        if poly is None or poly.is_empty:
            out.append(rec)
            continue
        gt = poly.geom_type
        if gt == "Polygon":
            new = shapely.Polygon(
                pl._xform_ring(poly.exterior, backend, src, dst),
                [pl._xform_ring(r, backend, src, dst)
                 for r in poly.interiors])
        elif gt in ("MultiPolygon", "GeometryCollection"):
            parts = []
            for sub in poly.geoms:
                if sub.geom_type == "Polygon":
                    parts.append(shapely.Polygon(
                        pl._xform_ring(sub.exterior, backend, src, dst),
                        [pl._xform_ring(r, backend, src, dst)
                         for r in sub.interiors]))
            new = parts[0] if len(parts) == 1 else shapely.MultiPolygon(parts)
        else:
            raise pl.PopulationError(
                f"3D-GloBFP: registro {rec.bid!r} con geometría '{gt}' no "
                "reproyectable")
        out.append(pl.GlobfpRecord(rec.bid, new, rec.height_m))
    return out


class _BulkStubBackend:
    """Backend con transform_points (bulk); transform queda para contar."""

    def __init__(self, inner, *, nan_index=None):
        self._inner = inner
        self.name = "bulk-stub"
        self.nan_index = nan_index
        self.bulk_calls = []
        self.point_calls = 0

    def transform(self, x, y, src, dst):
        self.point_calls += 1
        return self._inner.transform(x, y, src, dst)

    def transform_points(self, src, dst, points):
        self.bulk_calls.append(len(points))
        out = []
        for i, (x, y) in enumerate(points):
            if i == self.nan_index:
                out.append((float("nan"), float("nan")))
            else:
                out.append(self._inner.transform(x, y, src, dst))
        return out

    def epsg_of(self, crs):
        return self._inner.epsg_of(crs)

    def to_wkt(self, crs):
        return self._inner.to_wkt(crs)


def test_reproject_bulk_matches_legacy_wkt_bitwise():
    pytest.importorskip("pyproj", reason="reproyección del tile 3D-GloBFP")
    from matsimkit import crs as mk_crs
    inner = mk_crs.require_backend()
    records = _reproject_fixture()
    expected = _reference_reproject_legacy(
        records, inner, "EPSG:4326", CRS)
    bulk = _BulkStubBackend(inner)
    mk_crs.set_backend(bulk)
    try:
        got = pl.reproject_globfp_records(records, "EPSG:4326", CRS)
    finally:
        mk_crs.set_backend(None)
    assert [r.bid for r in got] == [r.bid for r in expected]
    for g, e in zip(got, expected):
        assert g.height_m == e.height_m
        if e.polygon is None:
            assert g.polygon is None
            continue
        assert g.polygon.geom_type == e.polygon.geom_type
        assert g.polygon.wkt == e.polygon.wkt
        assert g.polygon.wkb == e.polygon.wkb
    # todos los registros (poly/hole/multi/coll) se acumulan en UN chunk
    # (<50k vértices) en vez de una llamada bulk por registro
    assert bulk.bulk_calls == [35]
    assert bulk.point_calls == 0


def test_reproject_without_bulk_falls_back_to_vertex_path():
    pytest.importorskip("pyproj", reason="reproyección del tile 3D-GloBFP")
    from matsimkit import crs as mk_crs
    inner = mk_crs.require_backend()
    records = _reproject_fixture()
    expected = _reference_reproject_legacy(
        records, inner, "EPSG:4326", CRS)
    calls = []

    class _NoBulkBackend:
        name = "no-bulk-stub"

        def transform(self, x, y, src, dst):
            calls.append((x, y))
            return inner.transform(x, y, src, dst)

        def epsg_of(self, crs):
            return inner.epsg_of(crs)

        def to_wkt(self, crs):
            return inner.to_wkt(crs)

    mk_crs.set_backend(_NoBulkBackend())
    try:
        got = pl.reproject_globfp_records(records, "EPSG:4326", CRS)
    finally:
        mk_crs.set_backend(None)
    assert calls                       # pasó por el camino por vértice
    assert [r.polygon.wkb if r.polygon is not None else None for r in got] \
        == [r.polygon.wkb if r.polygon is not None else None
            for r in expected]
    assert [r.bid for r in got] == [r.bid for r in expected]


def test_reproject_bulk_non_finite_vertex_raises_actionable():
    pytest.importorskip("pyproj", reason="reproyección del tile 3D-GloBFP")
    import shapely
    from matsimkit import crs as mk_crs
    inner = mk_crs.require_backend()
    poly = shapely.Polygon(
        [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0), (0.0, 0.0)])
    record = pl.GlobfpRecord("bad", poly, 9.0)
    bulk = _BulkStubBackend(inner, nan_index=2)
    mk_crs.set_backend(bulk)
    try:
        with pytest.raises(pl.PopulationError, match="no finita"):
            pl.reproject_globfp_records([record], "EPSG:4326", CRS)
    finally:
        mk_crs.set_backend(None)
    assert len(bulk.bulk_calls) == 1


def test_reproject_globfp_records_nan_coordinates_raise():
    """Guard de vértices no finitos: backend que devuelve NaN → error
    accionable (el backend es inyectable: se stubbea, sin pyproj)."""
    import shapely
    from matsimkit import crs as mk_crs

    class _NaNBackend:
        name = "nan-stub"

        def transform(self, x, y, src, dst):
            return (float("nan"), float("nan"))

        def epsg_of(self, crs):
            return None

        def to_wkt(self, crs):
            return ""

    mk_crs.set_backend(_NaNBackend())
    try:
        poly = shapely.Polygon(
            [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0), (0.0, 0.0)])
        record = pl.GlobfpRecord("nan", poly, 9.0)
        with pytest.raises(pl.PopulationError, match="no finita"):
            pl.reproject_globfp_records([record], "EPSG:4326", CRS)
    finally:
        mk_crs.set_backend(None)   # restaura el default (pyproj) del suite


# --------------------------------------------------------------------------- #
# Ola 2: validaciones defensivas y hardening GloBFP
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_radios_from_dicts_rejects_non_finite_variables(bad):
    rows = [_radio("R1", 0.0, 0.0, 10, variables={"PERSONA_X": bad})]
    with pytest.raises(pl.PopulationError) as exc:
        pl._radios_from_dicts(rows)
    msg = str(exc.value)
    assert "R1" in msg and "PERSONA_X" in msg and "finito" in msg


def test_build_control_zones_negative_marginals_warn():
    spec = [{
        "name": "employed",
        "table": "persons",
        "categories": ("yes", "no"),
        "variables": {"yes": "OCUP", "no": "NO_OCUP"},
    }]
    _, resolved = pl.build_dims_from_variables({}, spec)

    def radio(variables):
        return type("R", (), {
            "zone_id": "R1", "population": 100, "households": 10,
            "variables": variables})()

    notes = []
    zones = pl.build_control_zones(
        [radio({"OCUP": -3, "NO_OCUP": 4})], resolved, notes=notes)
    assert zones[0].marginals["employed"] == {"yes": 0, "no": 4}
    assert notes == [
        "marginal 'employed/yes' (-3) es negativo: se acota a 0"]


def test_run_pipeline_od_mode_without_csv_message(tmp_path):
    inputs = _inputs(tmp_path, mode="od", od_csv="")
    with pytest.raises(pl.PopulationError) as exc:
        pl.run_pipeline(inputs)
    assert str(exc.value) == (
        "Modo 'od': falta la ruta del CSV de matriz OD.")


@pytest.mark.parametrize("failure", ["dump", "replace"])
def test_cached_globfp_index_cleans_tmp_on_write_failure(
        tmp_path, monkeypatch, failure):
    def fake_fetch(article_ids, timeout=60.0):
        return [_tile("373_-61.25_-33.75_-60.0_-32.5_AR.zip",
                      "https://ndownloader.figshare.com/files/373")]

    monkeypatch.setattr(plsrc, "fetch_globfp_index", fake_fetch)
    if failure == "dump":
        def boom(*_args, **_kwargs):
            raise OSError("disco lleno")
        monkeypatch.setattr(pl.json, "dump", boom)
    else:
        def boom(*_args, **_kwargs):
            raise OSError("replace falló")
        monkeypatch.setattr(pl.os, "replace", boom)
    cache_dir = tmp_path / "cache"
    index = pl.cached_globfp_index(str(cache_dir))
    assert "373_-61.25_-33.75_-60.0_-32.5_AR.zip" in index
    assert not os.path.exists(pl.globfp_cache_path(str(cache_dir)))
    leftovers = [p.name for p in cache_dir.iterdir()] \
        if cache_dir.is_dir() else []
    assert leftovers == []


def test_reproject_rejects_short_bulk_result():
    import shapely
    from matsimkit import crs as mk_crs

    class _ShortBulkBackend:
        name = "short-bulk-stub"

        def transform(self, x, y, src, dst):
            return (x, y)

        def transform_points(self, src, dst, points):
            return list(points)[:-1]

        def epsg_of(self, crs):
            return None

        def to_wkt(self, crs):
            return ""

    poly = shapely.Polygon(
        [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0), (0.0, 0.0)])
    record = pl.GlobfpRecord("short", poly, 9.0)
    mk_crs.set_backend(_ShortBulkBackend())
    try:
        with pytest.raises(pl.PopulationError) as exc:
            pl.reproject_globfp_records([record], "EPSG:4326", CRS)
    finally:
        mk_crs.set_backend(None)
    msg = str(exc.value)
    assert "4 coordenadas" in msg and "5 vértices" in msg


def test_reproject_rejects_geometry_collection_without_polygons():
    import shapely
    from matsimkit import crs as mk_crs

    class _IdentityBackend:
        name = "identity-stub"

        def transform(self, x, y, src, dst):
            return (x, y)

        def epsg_of(self, crs):
            return None

        def to_wkt(self, crs):
            return ""

    collection = shapely.GeometryCollection([
        shapely.LineString([(0.0, 0.0), (1.0, 1.0)])])
    record = pl.GlobfpRecord("solo-lineas", collection, 5.0)
    mk_crs.set_backend(_IdentityBackend())
    try:
        with pytest.raises(pl.PopulationError) as exc:
            pl.reproject_globfp_records([record], "EPSG:4326", CRS)
    finally:
        mk_crs.set_backend(None)
    msg = str(exc.value)
    assert "solo-lineas" in msg and "GeometryCollection" in msg


def test_parse_globfp_index_validates_download_url():
    assert "ndownloader.figshare.com" in pl.GLOBFP_ALLOWED_HOSTS
    tile = "373_-61.25_-33.75_-60.0_-32.5_AR.zip"
    for bad_url in (
            "http://ndownloader.figshare.com/files/1",
            "https://evil.example/files/1",
            "ftp://figshare.com/files/1"):
        with pytest.raises(pl.PopulationError, match="URL de descarga"):
            pl.parse_globfp_index([_tile(tile, bad_url)])
    good = pl.parse_globfp_index([
        _tile(tile, "https://figshare.com/ndownloader/files/1")])
    assert good[tile]["url"] == "https://figshare.com/ndownloader/files/1"


def test_validate_globfp_download_url_malformed_raises_population_error():
    with pytest.raises(pl.PopulationError) as exc:
        pl.validate_globfp_download_url("https://[::1")
    assert "https://[::1" in str(exc.value)
    assert type(exc.value) is pl.PopulationError


def test_cached_globfp_index_does_not_cache_invalid_remote_index(
        tmp_path, monkeypatch):
    tile = "373_-61.25_-33.75_-60.0_-32.5_AR.zip"

    def fake_fetch(article_ids, timeout=60.0):
        return [_tile(tile, "https://evil.example/files/1")]

    monkeypatch.setattr(plsrc, "fetch_globfp_index", fake_fetch)
    cache_dir = tmp_path / "cache"
    with pytest.raises(pl.PopulationError, match="URL de descarga"):
        pl.cached_globfp_index(str(cache_dir))
    assert not os.path.exists(pl.globfp_cache_path(str(cache_dir)))
    assert not cache_dir.exists() or list(cache_dir.iterdir()) == []


def test_run_pipeline_streaming_matches_list_assign_path(
        tmp_path, monkeypatch):
    from matsimkit import activity_assignment as aa

    a = pl.run_pipeline(_inputs(tmp_path / "a"), rng_seed=11)

    def list_path(*args, **kwargs):
        kwargs.pop("progress", None)
        return iter(aa.assign_destinations(*args, **kwargs))

    monkeypatch.setattr(plpipe, "iter_assign_destinations", list_path)
    b = pl.run_pipeline(_inputs(tmp_path / "b"), rng_seed=11)
    with gzip.open(a["population_path"], "rb") as fa:
        ta = fa.read()
    with gzip.open(b["population_path"], "rb") as fb:
        tb = fb.read()
    assert ta == tb
    assert a["report"] == b["report"]


def test_run_pipeline_passes_scenario_bbox_wgs84_to_globfp_reader(
        tmp_path, monkeypatch):
    lon0, lat0, lon1, lat1 = _lonlat_of_utm(
        GLOBFP_X0 + 10.0, GLOBFP_Y0 + 10.0,
        GLOBFP_X0 + 22.0, GLOBFP_Y0 + 22.0)
    shp = _write_tile(tmp_path, [_box_rings(lon0, lat0, lon1, lat1)],
                      [{"height": "9.5"}])
    seen = {}
    original_read = pl.read_globfp_shapefile

    def spy_read(*args, **kwargs):
        seen["bbox"] = kwargs.get("bbox_wgs84")
        return original_read(*args, **kwargs)

    monkeypatch.setattr(plrep, "read_globfp_shapefile", spy_read)
    result = pl.run_pipeline(
        _globfp_inputs(tmp_path, shp=shp), rng_seed=7)
    bbox = seen["bbox"]
    assert bbox is not None
    assert bbox[0] <= lon0 <= bbox[2] and bbox[1] <= lat0 <= bbox[3]
    assert bbox[2] < lon0 + 1.0 and bbox[3] < lat0 + 1.0
    assert result["report"]["heights"].get("globfp") == 1


def test_prepare_read_reproject_apply_with_and_without_bbox_equivalence(
        tmp_path):
    pytest.importorskip("pyproj", reason="reproyección GloBFP")
    import shapely

    from matsimkit.building_heights import apply_heights
    from matsimkit.building_localization import Building

    lon0, lat0, lon1, lat1 = _lonlat_of_utm(
        GLOBFP_X0 + 10.0, GLOBFP_Y0 + 10.0,
        GLOBFP_X0 + 22.0, GLOBFP_Y0 + 22.0)
    shp = _write_tile(tmp_path, [_box_rings(lon0, lat0, lon1, lat1)],
                      [{"height": "9.5"}])
    inputs = pl.PopulationInputs(crs=CRS, globfp_shp=shp)
    no_bbox = pl.prepare_globfp_records(inputs, [])
    full_bbox = pl.prepare_globfp_records(
        inputs, [],
        bbox_wgs84=(lon0 - 1.0, lat0 - 1.0, lon1 + 1.0, lat1 + 1.0))
    assert [r.bid for r in no_bbox] == [r.bid for r in full_bbox]
    assert [r.polygon.wkb for r in no_bbox] == [
        r.polygon.wkb for r in full_bbox]
    building = Building(
        "b", shapely.box(GLOBFP_X0 + 10.0, GLOBFP_Y0 + 10.0,
                         GLOBFP_X0 + 22.0, GLOBFP_Y0 + 22.0),
        None, None, "overture")
    out_a, rep_a = apply_heights([building], records=no_bbox)
    out_b, rep_b = apply_heights([building], records=full_bbox)
    assert out_a == out_b and rep_a == rep_b
    assert rep_a.globfp == 1


def test_reproject_chunks_50000_vertices_bitwise():
    import math

    import shapely
    from matsimkit import crs as mk_crs

    class _ShiftBackend:
        name = "shift-stub"

        def __init__(self):
            self.bulk_calls = []

        def transform(self, x, y, src, dst):
            return (x + 1.0, y + 2.0)

        def transform_points(self, src, dst, points):
            self.bulk_calls.append(len(points))
            return [(x + 1.0, y + 2.0) for x, y in points]

        def epsg_of(self, crs):
            return None

        def to_wkt(self, crs):
            return ""

    records = []
    for r in range(45):
        cx = -69.0 + r * 0.001
        cy = -37.6
        ring = [
            (cx + 0.0001 * math.cos(2 * math.pi * k / 1200),
             cy + 0.0001 * math.sin(2 * math.pi * k / 1200))
            for k in range(1200)]
        records.append(pl.GlobfpRecord(f"r{r}", shapely.Polygon(ring), 9.0))
    backend = _ShiftBackend()
    expected = _reference_reproject_legacy(
        records, backend, "EPSG:4326", CRS)
    mk_crs.set_backend(backend)
    seen_progress = []
    try:
        got = pl.reproject_globfp_records(
            records, "EPSG:4326", CRS,
            progress=seen_progress.append)
    finally:
        mk_crs.set_backend(None)
    assert [r.bid for r in got] == [r.bid for r in expected]
    for g, e in zip(got, expected):
        assert g.polygon is not None
        assert g.polygon.wkb == e.polygon.wkb
        assert g.height_m == e.height_m
    total_vertices = sum(
        len(r.polygon.exterior.coords)
        + sum(len(inner.coords) for inner in r.polygon.interiors)
        for r in records)
    assert sum(backend.bulk_calls) == total_vertices
    assert len(backend.bulk_calls) >= 2
    assert all(n <= pl._REPROJECT_CHUNK_VERTICES
               for n in backend.bulk_calls)
    assert seen_progress and seen_progress[0] == 0
    assert seen_progress[-1] == 100
    assert seen_progress == sorted(seen_progress)


def test_reproject_and_prepare_progress_without_output_change(tmp_path):
    pytest.importorskip("pyproj", reason="reproyección GloBFP")
    from matsimkit import crs as mk_crs

    inner = mk_crs.require_backend()
    records = _reproject_fixture()
    bulk = _BulkStubBackend(inner)
    mk_crs.set_backend(bulk)
    try:
        base = pl.reproject_globfp_records(records, "EPSG:4326", CRS)
        seen = []

        def boom(_pct):
            raise RuntimeError("callback roto")

        got = pl.reproject_globfp_records(
            records, "EPSG:4326", CRS, progress=seen.append)
    finally:
        mk_crs.set_backend(None)
    assert [r.polygon.wkb if r.polygon is not None else None for r in got] \
        == [r.polygon.wkb if r.polygon is not None else None for r in base]
    assert seen and seen[0] == 0 and seen[-1] == 100
    assert seen == sorted(seen)

    # prepare: progreso 0..100 y misma salida con/sin callback
    lon0, lat0, lon1, lat1 = _lonlat_of_utm(
        GLOBFP_X0 + 10.0, GLOBFP_Y0 + 10.0,
        GLOBFP_X0 + 22.0, GLOBFP_Y0 + 22.0)
    shp = _write_tile(tmp_path, [_box_rings(lon0, lat0, lon1, lat1)],
                      [{"height": "9.5"}])
    inputs = pl.PopulationInputs(crs=CRS, globfp_shp=shp)
    seen_prepare = []
    out_a = pl.prepare_globfp_records(inputs, [])
    out_b = pl.prepare_globfp_records(
        inputs, [], progress=seen_prepare.append)
    assert [r.polygon.wkb for r in out_a] == [
        r.polygon.wkb for r in out_b]
    assert seen_prepare[0] == 0 and seen_prepare[-1] == 100
    assert seen_prepare == sorted(seen_prepare)
    # un callback roto no frena prepare
    out_c = pl.prepare_globfp_records(inputs, [], progress=boom)
    assert [r.polygon.wkb for r in out_c] == [
        r.polygon.wkb for r in out_a]


def test_run_pipeline_task_receives_streaming_progress(tmp_path):
    task = _fake_cancel_task()
    result = pl.run_pipeline(_inputs(tmp_path), rng_seed=7, task=task)
    assert result["report"]["counts"]["plans"] > 0
    assert task.progress == sorted(task.progress)
    assert all(0 <= p <= 100 for p in task.progress)
    assert any(60 < p < 85 for p in task.progress)


def test_run_pipeline_bbox_includes_building_outside_radio_bbox(tmp_path):
    far_x = GLOBFP_X0 + 5000.0
    far_y = GLOBFP_Y0 + 5000.0
    lon0, lat0, lon1, lat1 = _lonlat_of_utm(
        far_x, far_y, far_x + 12.0, far_y + 12.0)
    shp = _write_tile(tmp_path,
                      [_box_rings(lon0, lat0, lon1, lat1)],
                      [{"height": "27.0"}])
    inputs = pl.PopulationInputs(
        radios=(_radio("R1", GLOBFP_X0, GLOBFP_Y0, 100),),
        buildings=(_building("b_far", far_x, far_y),),
        crs=CRS, out_dir=str(tmp_path / "out"), crs_confirmed=True,
        globfp_shp=shp)
    result = pl.run_pipeline(inputs, rng_seed=7)
    assert result["report"]["heights"].get("globfp") == 1


def test_run_pipeline_crossing_border_equivalent_to_bbox_none(
        tmp_path, monkeypatch):
    cross_x = GLOBFP_X0 + 494.0
    cross_y = GLOBFP_Y0 + 10.0
    lon0, lat0, lon1, lat1 = _lonlat_of_utm(
        cross_x, cross_y, cross_x + 12.0, cross_y + 12.0)
    shp = _write_tile(tmp_path,
                      [_box_rings(lon0, lat0, lon1, lat1)],
                      [{"height": "27.0"}])
    radios = (_radio("R1", GLOBFP_X0, GLOBFP_Y0, 100),)
    buildings = (
        _building("b_in", GLOBFP_X0 + 10.0, GLOBFP_Y0 + 10.0,
                  height_m=9.0),
        _building("b_cross", cross_x, cross_y),
    )

    def make_inputs(out_dir):
        return pl.PopulationInputs(
            radios=radios, buildings=buildings, crs=CRS,
            out_dir=str(out_dir), crs_confirmed=True, globfp_shp=shp)

    a = pl.run_pipeline(make_inputs(tmp_path / "a"), rng_seed=7)
    monkeypatch.setattr(plpipe, "_scenario_bbox_wgs84",
                        lambda *args, **kwargs: None)
    b = pl.run_pipeline(make_inputs(tmp_path / "b"), rng_seed=7)
    with gzip.open(a["population_path"], "rb") as fa:
        ta = fa.read()
    with gzip.open(b["population_path"], "rb") as fb:
        tb = fb.read()
    assert ta == tb
    assert a["report"]["heights"] == b["report"]["heights"]
    assert a["report"]["heights"].get("globfp") == 1


def test_run_pipeline_cancela_entre_ultimo_yield_y_replace(
        tmp_path, monkeypatch):
    task = _fake_cancel_task()
    original = pl.iter_assign_destinations

    def wrapped(*args, **kwargs):
        plans = list(original(*args, **kwargs))
        for plan in plans:
            yield plan
        task.cancelled = True

    monkeypatch.setattr(plpipe, "iter_assign_destinations", wrapped)
    with pytest.raises(pl.PopulationError,
                       match=pl.POPULATION_CANCELLED_MSG):
        pl.run_pipeline(_inputs(tmp_path), rng_seed=7, task=task)
    assert not (tmp_path / "population.xml.gz").exists()
    assert not [f for f in os.listdir(tmp_path)
                if f.startswith(".mk_popw_")]


@pytest.mark.parametrize("case", ["empty", "same_crs"])
def test_reproject_progress_early_returns_emit_0_and_100(case):
    seen: list[int] = []
    if case == "empty":
        out = pl.reproject_globfp_records(
            [], "EPSG:4326", CRS, progress=seen.append)
        assert out == []
    else:
        rec = pl.GlobfpRecord("r", None, 9.0)
        out = pl.reproject_globfp_records(
            [rec], "EPSG:4326", "EPSG:4326", progress=seen.append)
        assert out == [rec]
    assert seen and seen[0] == 0 and seen[-1] == 100
    assert seen == sorted(seen)


def test_prepare_progress_completes_100_on_early_returns_and_empty_tile(
        tmp_path):
    seen: list[int] = []
    assert pl.prepare_globfp_records(
        pl.PopulationInputs(crs=CRS, globfp_shp=""),
        [], progress=seen.append) is None
    assert seen and seen[0] == 0 and seen[-1] == 100

    seen_geo: list[int] = []
    assert pl.prepare_globfp_records(
        pl.PopulationInputs(crs="EPSG:4326", globfp_shp="x.shp"),
        [], progress=seen_geo.append) is None
    assert seen_geo and seen_geo[0] == 0 and seen_geo[-1] == 100

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    shp = _write_tile(empty_dir, [], [])
    seen_empty: list[int] = []
    out = pl.prepare_globfp_records(
        pl.PopulationInputs(crs=CRS, globfp_shp=shp),
        [], progress=seen_empty.append)
    assert out == []
    assert seen_empty and seen_empty[0] == 0 and seen_empty[-1] == 100
    assert seen_empty == sorted(seen_empty)



def test_cached_globfp_index_rejects_invalid_cached_url(
        tmp_path, monkeypatch):
    import json

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    tile = "373_-61.25_-33.75_-60.0_-32.5_AR.zip"
    pl.globfp_cache_path(str(cache_dir))
    (cache_dir / "globfp_index.json").write_text(
        json.dumps([_tile(tile, "http://evil.example/files/1")]),
        encoding="utf-8")

    def must_not_fetch(*_args, **_kwargs):
        raise AssertionError("no debió consultar la red con caché inválida")

    monkeypatch.setattr(plsrc, "fetch_globfp_index", must_not_fetch)
    with pytest.raises(pl.PopulationError, match="URL de descarga"):
        pl.cached_globfp_index(str(cache_dir))


def test_scenario_bbox_wgs84_projected_union_and_perimeter_sampling():
    """`_scenario_bbox_wgs84` NO transforma los vértices (1.74M en Rosario):
    calcula la unión de bbox en el CRS proyectado y transforma SOLO ~20
    puntos muestreados del perímetro. El resultado contiene el bbox
    «histórico» (todos los vértices transformados) con un margen pequeño,
    para un fixture con un edificio FUERA del bbox de los radios."""
    pytest.importorskip("pyproj", reason="reproyección GloBFP")
    import math

    import shapely

    from matsimkit import crs as mk_crs
    from matsimkit.building_localization import Building, Radio

    inner = mk_crs.require_backend()
    stub = _BulkStubBackend(inner)
    # radios con muchos vértices (equivale al escenario real de 1.74M
    # vértices a escala): la vieja implementación los transformaba TODOS
    def _dense_box(x0, y0, x1, y1, n=2000):
        pts = [(x0 + (x1 - x0) * k / n, y0) for k in range(n)]
        pts += [(x1, y0 + (y1 - y0) * k / n) for k in range(n)]
        pts += [(x1 - (x1 - x0) * k / n, y1) for k in range(n)]
        pts += [(x0, y1 - (y1 - y0) * k / n) for k in range(n)]
        pts.append((x0, y0))
        return shapely.Polygon(pts)

    radios = [
        Radio("R1", _dense_box(500_000.0, 5_800_000.0,
                               500_500.0, 5_800_500.0), 10),
        Radio("R2", _dense_box(502_000.0, 5_801_000.0,
                               502_500.0, 5_801_500.0), 5),
    ]
    # edificio fuera del bbox de los radios (extiende el escenario)
    building = Building(
        "b", shapely.box(520_000.0, 5_805_000.0, 520_012.0, 5_805_012.0),
        None, None, "overture")
    mk_crs.set_backend(stub)
    try:
        bbox = pl._scenario_bbox_wgs84(
            radios, CRS, buildings=[building])
    finally:
        mk_crs.set_backend(None)
    assert bbox is not None
    # bbox histórico: TODOS los vértices transformados uno por uno
    ref_lon = ref_lat = math.inf
    ref_lon_max = ref_lat_max = -math.inf

    def _consume(x, y):
        nonlocal ref_lon, ref_lat, ref_lon_max, ref_lat_max
        lon, lat = inner.transform(float(x), float(y), CRS, "EPSG:4326")
        ref_lon = min(ref_lon, lon)
        ref_lat = min(ref_lat, lat)
        ref_lon_max = max(ref_lon_max, lon)
        ref_lat_max = max(ref_lat_max, lat)

    for r in radios:
        for x, y in r.polygon.exterior.coords:
            _consume(x, y)
    for x, y in building.polygon.exterior.coords:
        _consume(x, y)
    # el bbox muestreado CONTIENE al histórico (margen de curvatura)
    assert bbox[0] <= ref_lon and bbox[1] <= ref_lat
    assert bbox[2] >= ref_lon_max and bbox[3] >= ref_lat_max
    # ... y es CLOSE (margen 1 % del lado ~ decenas de metros, no grados)
    assert bbox[0] - ref_lon < 0.01
    assert bbox[2] - ref_lon_max < 0.01
    # solo UNA llamada bulk con ~20 puntos; cero transformaciones por vértice
    assert stub.bulk_calls == [20]
    assert sum(stub.bulk_calls) <= 50
    assert stub.point_calls == 0


def test_buildings_from_dicts_default_source_user():
    """Sin campo ``source`` el edificio es "user": sin fuente conocida NO
    se atribuye Overture (antes el default era "overture" y atribuía de
    más en la API directa). `extract_buildings` marca "overture" solo
    cuando la capa trae ese valor en su campo ``source``."""
    rows = [
        {"bid": "b1", "wkt": "POLYGON((0 0, 10 0, 10 10, 0 10, 0 0))",
         "height_m": None, "floors": None, "source": "overture"},
        {"bid": "b2", "wkt": "POLYGON((20 0, 30 0, 30 10, 20 10, 20 0))",
         "height_m": 12.0, "floors": 3},
    ]
    buildings = pl._buildings_from_dicts(rows)
    assert [b.source for b in buildings] == ["overture", "user"]


def test_scenario_bbox_wgs84_empty_returns_none():
    pytest.importorskip("shapely")
    import shapely

    from matsimkit.building_localization import Radio

    radios = [Radio("R1", shapely.Polygon(), 5)]
    assert pl._scenario_bbox_wgs84(radios, CRS, buildings=None) is None
