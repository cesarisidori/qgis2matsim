"""Tests de H3 (actividades): loader OD con dialecto del repo, fallback
gravitario determinista y planes home→work→home / actividad única (§6).

Sin PyQGIS: solo la prueba de integración POP-001..006, que valida la
población emitida con `population_writer` vía `validation.rules`.
"""

from __future__ import annotations

import random
import time

import pytest

from matsimkit import Scenario
from matsimkit.activity_assignment import (SCHOOL_AGE_MIN, DEFAULT_D0,
                                           DEFAULT_TYPICALS,
                                           ActivityAssignmentError,
                                           ActivityAssignmentCancelled,
                                           DEFAULT_CATEGORY_WEIGHTS,
                                           PersonDraft,
                                           aggregate_attractor_weights,
                                           aggregate_attractor_weights_with_report,
                                           assign_destinations,
                                           draw_end_times, iter_assign_destinations,
                                           load_households_csv,
                                           load_od_matrix)
from matsimkit.building_localization import HouseholdPlace
from matsimkit.io.readers import population_rows_stream
from matsimkit.population_writer import Act, Leg, write_population
from matsimkit.validation import ValidationCtx, run_rules

POP_RULES = [f"POP-{i:03d}" for i in range(1, 7)]


# ---------------------------------------------------------------- fixtures

ZONES = {
    "R01": (100.0, 100.0),
    "R02": (1_100.0, 100.0),      # 1000 m de R01
    "R03": (10_100.0, 100.0),     # 10 000 m de R01
}


def _place(hid: str = "h1", zone: str = "R01") -> HouseholdPlace:
    x, y = ZONES[zone]
    return HouseholdPlace(household_id=hid, building_id=f"b-{hid}",
                          zone_id=zone, x=x, y=y)


def _households(hid: str = "h1", n: int = 1, **person) -> dict:
    defaults = {"pid": f"{hid}-p1", "age": 40, "sex": "f", "employed": True}
    defaults.update(person)
    return {hid: [PersonDraft(**defaults)] * n}




def _od_csv(text: str, tmp_path, name="od.csv") -> str:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


# ---------------------------------------------------------------- loader OD

def test_load_od_matrix_semicolon_and_comma_decimal(tmp_path):
    path = _od_csv(
        "zona_origen;zona_destino;proposito;viajes\n"
        "R0101;R0407;trabajo;312,5\n"
        "R0101;R0203;educacion;58\n", tmp_path)
    od = load_od_matrix(path)
    assert od["work"]["R0101"]["R0407"] == 312.5
    assert od["education"]["R0101"]["R0203"] == 58


def test_load_od_matrix_comma_dialect(tmp_path):
    path = _od_csv(
        "zona_origen,zona_destino,proposito,viajes\n"
        "A,B,trabajo,10\n", tmp_path)
    assert load_od_matrix(path)["work"]["A"]["B"] == 10.0


def test_load_od_matrix_tab_dialect(tmp_path):
    path = _od_csv(
        "zona_origen\tzona_destino\tproposito\tviajes\n"
        "A\tB\testudio\t7\n", tmp_path)
    assert load_od_matrix(path)["education"]["A"]["B"] == 7.0


def test_load_od_matrix_header_variants_and_purpose_column(tmp_path):
    path = _od_csv(
        "Zona Orígen;Zona Destino;MOTIVO;Viajes\n"
        "A;B;trabajo;4\n", tmp_path)
    od = load_od_matrix(path, purpose_column="motivo")
    assert od["work"]["A"]["B"] == 4


def test_load_od_matrix_missing_columns(tmp_path):
    path = _od_csv("zona_origen;zona_destino;viajes\nA;B;1\n", tmp_path)
    with pytest.raises(ActivityAssignmentError, match="proposito"):
        load_od_matrix(path)


def test_load_od_matrix_malformed_row_has_line_number(tmp_path):
    path = _od_csv(
        "zona_origen;zona_destino;proposito;viajes\n"
        "A;B;trabajo;3\n"
        "A;C;trabajo\n"          # línea 3: fila incompleta
        "A;D;trabajo;x\n", tmp_path)
    with pytest.raises(ActivityAssignmentError) as exc:
        load_od_matrix(path)
    assert "línea 3" in str(exc.value)


def test_load_od_matrix_bad_purpose(tmp_path):
    path = _od_csv(
        "zona_origen;zona_destino;proposito;viajes\nA;B;salud;1\n", tmp_path)
    with pytest.raises(ActivityAssignmentError, match="salud"):
        load_od_matrix(path)


def test_load_od_matrix_unknown_zones_are_not_a_load_error(tmp_path):
    path = _od_csv(
        "zona_origen;zona_destino;proposito;viajes\nZZ;QQ;trabajo;5\n", tmp_path)
    assert load_od_matrix(path)["work"]["ZZ"]["QQ"] == 5


def test_load_od_matrix_explicit_dialect(tmp_path):
    path = _od_csv(
        "zona_origen;zona_destino;proposito;viajes\nA;B;trabajo;2\n", tmp_path)
    od = load_od_matrix(path, dialect=";")
    assert od["work"]["A"]["B"] == 2


def test_load_od_matrix_bad_dialect(tmp_path):
    with pytest.raises(ActivityAssignmentError, match="dialect"):
        load_od_matrix("od.csv", dialect="|")


# ---------------------------------------------------------------- gravedad

def test_gravity_deterministic_without_rng_prefers_close_attractive_zone():
    plans = _assign()
    acts = [a for a in plans[0].plan if isinstance(a, Act)]
    # pesos: R02 (A=1, d=1000, d0=5000) >> R03 (A=1, d=10000)
    assert acts[1].type == "work"
    assert (acts[1].x, acts[1].y) == ZONES["R02"]


def test_gravity_stronger_attractor_wins_over_distance():
    plans = _assign(attractors={"R01": 1.0, "R02": 1.0, "R03": 50.0})
    acts = [a for a in plans[0].plan if isinstance(a, Act)]
    assert (acts[1].x, acts[1].y) == ZONES["R03"]


def test_gravity_d0_decay_education_shorter_reach():
    plans = _assign(attractors={"R01": 1.0, "R02": 1.0, "R03": 8.0})
    acts = [a for a in plans[0].plan if isinstance(a, Act)]
    # trabajo (d0=5km): R03 gana con A=8 (peso ~1.08 vs 0.82)
    assert (acts[1].x, acts[1].y) == ZONES["R03"]
    # con d0=2 km, el decaimiento devuelve la preferencia a la zona cercana
    plans = _assign(attractors={"R01": 1.0, "R02": 1.0, "R03": 8.0},
                    d0=2_000.0)
    acts = [a for a in plans[0].plan if isinstance(a, Act)]
    assert (acts[1].x, acts[1].y) == ZONES["R02"]


def test_gravity_zero_attractors_uniform_fallback():
    plans = _assign(attractors={"R01": 0.0, "R02": 0.0, "R03": 0.0})
    acts = [a for a in plans[0].plan if isinstance(a, Act)]
    # uniforme sin rng → argmax por peso empatado → id menor: R02
    assert (acts[1].x, acts[1].y) == ZONES["R02"]


def test_zone_without_od_row_uses_gravity(tmp_path):
    path = _od_csv(
        "zona_origen;zona_destino;proposito;viajes\n"
        "R03;R02;trabajo;100\n", tmp_path)
    od = load_od_matrix(path)
    plans = assign_destinations([_place(zone="R01")], _households(), od=od,
                                zone_points=ZONES,
                                attractors={"R01": 1, "R02": 1, "R03": 1})
    acts = [a for a in plans[0].plan if isinstance(a, Act)]
    assert (acts[1].x, acts[1].y) == ZONES["R02"]     # gravedad, no OD


def test_zone_with_od_row_uses_od():
    od = {"work": {"R01": {"R02": 1.0, "R03": 9.0}}}
    plans = assign_destinations([_place()], _households(), od=od,
                                zone_points=ZONES, attractors=None)
    acts = [a for a in plans[0].plan if isinstance(a, Act)]
    assert (acts[1].x, acts[1].y) == ZONES["R03"]


def test_od_unknown_zones_are_actionable_error():
    od = {"work": {"R01": {"ZZ": 9.0}}}   # ZZ no está en zone_points
    with pytest.raises(ActivityAssignmentError, match="ZZ"):
        assign_destinations([_place()], _households(), od=od,
                            zone_points=ZONES, attractors=None)


def test_od_mixed_known_unknown_destinations_lists_unknown():
    od = {"work": {"R01": {"R02": 3.0, "ZZ": 1.0, "QQ": 1.0}}}
    with pytest.raises(ActivityAssignmentError, match="QQ"):
        assign_destinations([_place()], _households(), od=od,
                            zone_points=ZONES, attractors=None)


def test_od_zero_trips_rows_dont_count_as_od():
    od = {"work": {"R01": {"R02": 0.0, "R03": 0.0}}}   # todo 0 → gravedad
    plans = assign_destinations([_place()], _households(), od=od,
                                zone_points=ZONES,
                                attractors={"R01": 1, "R02": 1, "R03": 1})
    acts = [a for a in plans[0].plan if isinstance(a, Act)]
    assert (acts[1].x, acts[1].y) == ZONES["R02"]     # gravedad, id menor


def test_attractor_dict_missing_zone_weights_zero():
    # R03 sin entrada en attractors → peso 0; gana R02
    plans = _assign(attractors={"R01": 1.0, "R02": 1.0})
    acts = [a for a in plans[0].plan if isinstance(a, Act)]
    assert (acts[1].x, acts[1].y) == ZONES["R02"]


def test_placement_zone_not_in_zone_points_error():
    places = [HouseholdPlace(household_id="h1", building_id="b",
                             zone_id="R99", x=1.0, y=1.0)]
    with pytest.raises(ActivityAssignmentError, match="R99"):
        assign_destinations(places, _households(), zone_points=ZONES,
                            attractors=None)


def test_gravity_with_rng_reproducible():
    a = _assign(rng=random.Random(7))
    b = _assign(rng=random.Random(7))
    assert [(p.pid, p.plan) for p in a] == [(p.pid, p.plan) for p in b]


# ---------------------------------------------------------------- planes


def _assign(**kw):
    kw.setdefault("zone_points", ZONES)
    kw.setdefault("attractors", {"R01": 1.0, "R02": 1.0, "R03": 1.0})
    return assign_destinations([_place()], _households(), **kw)

def test_plan_structure_home_work_home():
    plans = _assign(typicals={"work": "08:00:00", "education": "06:00:00"})
    plan = plans[0].plan
    kinds = [type(a).__name__ for a in plan]
    assert kinds == ["Act", "Leg", "Act", "Leg", "Act"]
    acts = [a for a in plan if isinstance(a, Act)]
    assert [a.type for a in acts] == ["home", "work", "home"]
    legs = [a for a in plan if isinstance(a, Leg)]
    # R01→R02 son 1000 m (< 2 km): ambos legs caminan
    assert all(l.mode == "walk" for l in legs)
    # chaining: leg dep_time = end_time previo
    assert legs[0].dep_time == acts[0].end_time
    assert legs[1].dep_time == acts[1].end_time
    # última actividad sin end_time
    assert acts[2].end_time is None
    assert all(l.dep_time for l in legs)


def test_walk_mode_below_2km_and_car_at_or_above():
    from matsimkit.activity_assignment import WALK_MAX_M
    assert WALK_MAX_M == 2000.0
    zones = {"R01": (0.0, 0.0), "R02": (1_000.0, 0.0),
             "R03": (2_000.0, 0.0)}
    place = HouseholdPlace(household_id="h1", building_id="b1",
                           zone_id="R01", x=0.0, y=0.0)
    households = _households()

    def legs_for(attractors, **kw):
        plans = assign_destinations(
            [place], households, zone_points=zones,
            attractors=attractors, **kw)
        return [a.mode for a in plans[0].plan if isinstance(a, Leg)]

    # a 1 km: walk; exactamente 2000 m NO es < umbral: modo param (car)
    assert legs_for({"R01": 0.0, "R02": 1.0, "R03": 0.0}) == ["walk", "walk"]
    assert legs_for({"R01": 0.0, "R02": 0.0, "R03": 1.0}) == ["car", "car"]
    # umbral explícito: 2500 m convierte los 2 km en caminata
    assert legs_for({"R01": 0.0, "R02": 0.0, "R03": 1.0},
                    walk_threshold_m=2500.0) == ["walk", "walk"]


def _indec_like_dim(name, table, categories):
    from matsimkit.population_synth import DimensionSpec
    allowed = set(categories)

    def matches(value):
        label = str(value) if value is not None else None
        return label if label in allowed else None

    return DimensionSpec(name, table, categories, matches)


def test_indec_dims_seed_synthesize_csv_and_assign_work_education_walk_car(
        tmp_path):
    """Semilla con dims employed/is_student → synth → CSV canónico → H3."""
    from matsimkit.population_synth import (ControlZone, degenerate_seed,
                                            synthesize_population,
                                            write_canonical_csvs)
    dims = [
        _indec_like_dim("hh_size", "households", ("1", "2")),
        _indec_like_dim("employed", "persons", ("yes", "no")),
        _indec_like_dim("is_student", "persons", ("yes", "no")),
    ]
    zone = ControlZone("R01", 10, {
        "hh_size": {"1": 5, "2": 5},
        "employed": {"yes": 5, "no": 5},
        "is_student": {"yes": 5, "no": 5},
    })
    seed = degenerate_seed([zone], dims, rng=random.Random(0))
    synthetic = synthesize_population(
        [zone], seed, dims, rng=random.Random(2))
    hh_csv, p_csv = write_canonical_csvs(
        synthetic, [m for sh in synthetic for m in sh.members], str(tmp_path))
    households = load_households_csv(hh_csv, p_csv)
    assert households and all(
        hid.startswith("R01_hh") for hid in households)
    places = [
        HouseholdPlace(household_id=hid, building_id=f"b-{hid}",
                       zone_id="R01", x=0.0, y=0.0)
        for hid in sorted(households)
    ]
    near_zones = {"R01": (0.0, 0.0), "RNEAR": (1_000.0, 0.0)}
    far_zones = {"R01": (0.0, 0.0), "RFAR": (10_000.0, 0.0)}
    near = assign_destinations(
        places, households, zone_points=near_zones,
        attractors={"R01": 0.0, "RNEAR": 1.0}, rng=random.Random(5))
    far = assign_destinations(
        places, households, zone_points=far_zones,
        attractors={"R01": 0.0, "RFAR": 1.0}, rng=random.Random(5))
    by_pid_far = {p.pid: p for p in far}
    seen = set()
    for plan in near:
        if len(plan.plan) == 1:
            continue  # persona sin empleo ni estudios: home único
        kinds = [type(a).__name__ for a in plan.plan]
        assert kinds == ["Act", "Leg", "Act", "Leg", "Act"]
        acts = [a for a in plan.plan if isinstance(a, Act)]
        legs = [a for a in plan.plan if isinstance(a, Leg)]
        assert [a.type for a in acts] == ["home", acts[1].type, "home"]
        assert acts[1].type in ("work", "education")
        assert acts[0].end_time and acts[1].end_time
        assert legs[0].dep_time == acts[0].end_time
        assert legs[1].dep_time == acts[1].end_time
        # a 1 km caminata; a 10 km, modo param (car)
        assert [l.mode for l in legs] == ["walk", "walk"]
        far_legs = [a for a in by_pid_far[plan.pid].plan
                    if isinstance(a, Leg)]
        assert [l.mode for l in far_legs] == ["car", "car"]
        seen.add(acts[1].type)
    assert seen == {"work", "education"}


def test_single_home_plan_for_unemployed_non_student():
    plans = assign_destinations(
        [_place()], _households(employed=False, is_student=False),
        zone_points=ZONES, attractors=None)
    assert len(plans) == 1
    assert [type(a).__name__ for a in plans[0].plan] == ["Act"]
    act = plans[0].plan[0]
    assert act.type == "home" and act.end_time is None


def test_education_person_gets_education_purpose():
    plans = assign_destinations(
        [_place()], _households(employed=False, is_student=True),
        zone_points=ZONES, attractors=None)
    acts = [a for a in plans[0].plan if isinstance(a, Act)]
    assert acts[1].type == "education"


def test_end_times_within_typicals_and_defaults():
    from matsimkit.activity_assignment import _parse_clock
    rng = random.Random(3)
    end, dep = draw_end_times("work", rng=rng)
    assert 5 * 3600 <= _parse_clock(dep) <= 11 * 3600
    # duración típica entre salida y fin (mod día)
    assert (_parse_clock(end) - _parse_clock(dep)) % 86400 == 8 * 3600
    edu_end, edu_dep = draw_end_times("education", rng=rng)
    assert (_parse_clock(edu_end) - _parse_clock(edu_dep)) % 86400 == 6 * 3600
    assert DEFAULT_TYPICALS == {"work": "08:00:00", "education": "06:00:00"}
    assert DEFAULT_D0 == {"work": 5_000.0, "education": 2_000.0}


def test_end_times_deterministic_without_rng():
    assert draw_end_times("work") == ("15:30:00", "07:30:00")
    assert draw_end_times("education") == ("13:15:00", "07:15:00")


def test_end_times_education_earlier_than_work_with_rng():
    rng = random.Random(11)
    edu_dep = draw_end_times("education", rng=rng)[1]
    work_dep = draw_end_times("work", rng=rng)[1]
    assert edu_dep < work_dep


def test_typicals_custom_changes_end_time():
    rng = random.Random(1)
    end, dep = draw_end_times("work",
                              {"work": "05:00:00", "education": "03:00:00"},
                              rng)
    from matsimkit.activity_assignment import _parse_clock
    assert (_parse_clock(end) - _parse_clock(dep)) % 86400 == 5 * 3600


def test_d0_invalid_rejected():
    with pytest.raises(ActivityAssignmentError, match="d0"):
        _assign(d0=0.0)
    with pytest.raises(ActivityAssignmentError, match="d0"):
        _assign(d0=-100.0)
    with pytest.raises(ActivityAssignmentError, match="d0"):
        _assign(d0=float("inf"))


def test_purpose_rule_employed_beats_student():
    # empleado Y estudiante: work gana (regla documentada)
    plans = assign_destinations(
        [_place()], _households(employed=True, is_student=True),
        zone_points=ZONES, attractors=None)
    acts = [a for a in plans[0].plan if isinstance(a, Act)]
    assert acts[1].type == "work"


def test_school_age_child_and_infant_get_home_only():
    # estudiante menor de SCHOOL_AGE_MIN → plan home único
    assert SCHOOL_AGE_MIN == 6
    plans = assign_destinations(
        [_place()], _households(employed=False, is_student=True, age=5),
        zone_points=ZONES, attractors=None)
    assert [type(a).__name__ for a in plans[0].plan] == ["Act"]
    plans = assign_destinations(
        [_place()], _households(employed=False, is_student=True, age=6),
        zone_points=ZONES, attractors=None)
    assert [type(a).__name__ for a in plans[0].plan].count("Act") == 3


def test_age_zero_emitted_and_negative_rejected():
    plans = assign_destinations(
        [_place()], _households(age=0), zone_points=ZONES, attractors=None)
    assert plans[0].attributes["age"] == "0"
    with pytest.raises(ActivityAssignmentError, match="negativo"):
        assign_destinations([_place()], _households(age=-1),
                            zone_points=ZONES, attractors=None)


def test_attributes_alignment_householdId_subpopulation_draft_attrs():
    draft = PersonDraft(pid="h1-p1", age=30, sex="f", employed=True,
                        draft_attributes={"income": "185000",
                                          "license": "yes"})
    plans = assign_destinations([_place()], {"h1": [draft]},
                                zone_points=ZONES, attractors=None)
    attrs = plans[0].attributes
    assert attrs["householdId"] == "h1"        # §3.2, no household_id
    assert attrs["subpopulation"] == "person"
    assert attrs["income"] == "185000" and attrs["license"] == "yes"
    assert "household_id" not in attrs


# ---------------------------------------------------------------- CSV puente

def _write_canonical(tmp_path):
    hh = tmp_path / "synthetic_households.csv"
    hh.write_text(
        "household_id;zone_id;size\n"
        "hh1;R01;2\nhh2;R02;1\n", encoding="utf-8")
    persons = tmp_path / "synthetic_persons.csv"
    persons.write_text(
        "person_id;household_id;age;sex;employed;is_student;income\n"
        "p1;hh1;41;f;yes;no;185000\n"
        "p2;hh1;12;m;no;yes;\n"
        "p3;hh2;;f;no;no;\n", encoding="utf-8")
    return str(hh), str(persons)


def test_load_households_csv_bridge(tmp_path):
    hh, pp = _write_canonical(tmp_path)
    households = load_households_csv(hh, pp)
    assert sorted(households) == ["hh1", "hh2"]
    p1, p2 = households["hh1"]
    assert p1.pid == "p1" and p1.age == 41 and p1.sex == "f"
    assert p1.employed and not p1.is_student
    assert p1.draft_attributes["income"] == "185000"
    assert p2.is_student and not p2.employed
    assert p2.draft_attributes["is_student"] == "yes"
    p3 = households["hh2"][0]
    assert p3.age is None and p3.sex == "f"
    # los planes derivan del CSV cargado
    plans = assign_destinations(
        [_place("hh1", "R01"), _place("hh2", "R02")], households,
        zone_points=ZONES, attractors={"R01": 1, "R02": 1, "R03": 1})
    by_pid = {p.pid: p for p in plans}
    assert [a.type for a in by_pid["p2"].plan if isinstance(a, Act)][1] == "education"
    assert [type(a).__name__ for a in by_pid["p3"].plan] == ["Act"]


def test_load_households_csv_age_not_int(tmp_path):
    hh, _ = _write_canonical(tmp_path)
    pp = str(tmp_path / "bad.csv")
    (tmp_path / "bad.csv").write_text(
        "person_id;household_id;age;sex\n"
        "p1;hh1;41;f\n"
        "p2;hh1;treinta;m\n", encoding="utf-8")
    with pytest.raises(ActivityAssignmentError) as exc:
        load_households_csv(hh, pp)
    assert "línea 3" in str(exc.value)


def test_load_households_csv_age_negative_and_unknown_household(tmp_path):
    hh, _ = _write_canonical(tmp_path)
    pp = str(tmp_path / "neg.csv")
    (tmp_path / "neg.csv").write_text(
        "person_id;household_id;age;sex\np1;hh1;-3;f\n", encoding="utf-8")
    with pytest.raises(ActivityAssignmentError, match="negativo"):
        load_households_csv(hh, pp)
    pp = str(tmp_path / "orphan.csv")
    (tmp_path / "orphan.csv").write_text(
        "person_id;household_id;age;sex\np1;hhX;41;f\n", encoding="utf-8")
    with pytest.raises(ActivityAssignmentError, match="hhX"):
        load_households_csv(hh, pp)


def test_rng_seeded_reproducible_end_to_end():
    kw = dict(zone_points=ZONES, attractors=None)
    places = [_place(f"h{i}", zone=["R01", "R02", "R03"][i % 3])
              for i in range(10)]
    households = {
        f"h{i}": [PersonDraft(pid=f"h{i}-a", age=40, employed=(i % 2 == 0)),
                  PersonDraft(pid=f"h{i}-b", age=12, is_student=True)]
        for i in range(10)}
    a = assign_destinations(places, households, rng=random.Random(5), **kw)
    b = assign_destinations(places, households, rng=random.Random(5), **kw)
    assert [(p.pid, p.plan) for p in a] == [(p.pid, p.plan) for p in b]


def test_should_cancel_false_es_identico_a_none_y_no_consume_rng():
    places = [_place(f"h{i}", zone=["R01", "R02", "R03"][i % 3])
              for i in range(6)]
    households = {
        f"h{i}": [PersonDraft(pid=f"h{i}-a", age=40,
                              employed=(i % 2 == 0)),
                  PersonDraft(pid=f"h{i}-b", age=12, is_student=True)]
        for i in range(6)}
    kw = dict(zone_points=ZONES, attractors=None)
    rng_none = random.Random(17)
    rng_false = random.Random(17)
    a = assign_destinations(places, households, rng=rng_none, **kw)
    b = assign_destinations(
        places, households, rng=rng_false,
        should_cancel=lambda: False, **kw)
    assert [(p.pid, p.attributes, p.plan) for p in a] == [
        (p.pid, p.attributes, p.plan) for p in b]
    assert rng_none.getstate() == rng_false.getstate()


def test_should_cancel_true_a_mitad_aborta_sin_planes_parciales():
    places = [_place(f"h{i}", zone=["R01", "R02", "R03"][i % 3])
              for i in range(6)]
    households = {
        f"h{i}": [PersonDraft(pid=f"h{i}-a", age=40, employed=True)]
        for i in range(6)}
    calls = {"n": 0}

    def should_cancel():
        calls["n"] += 1
        return calls["n"] > 2

    with pytest.raises(ActivityAssignmentCancelled, match="cancelada"):
        assign_destinations(
            places, households, zone_points=ZONES, attractors=None,
            rng=random.Random(5), should_cancel=should_cancel)
    assert calls["n"] == 3


def test_houshold_and_placement_mismatch_errors():
    with pytest.raises(ActivityAssignmentError, match="sin ubicación"):
        assign_destinations([_place("h2")], _households("h1"),
                            zone_points=ZONES)
    with pytest.raises(ActivityAssignmentError, match="sin personas"):
        assign_destinations([_place("h1")], {}, zone_points=ZONES)
    with pytest.raises(ActivityAssignmentError, match="zone_points"):
        assign_destinations([_place()], _households())


def test_duplicate_household_placement_error():
    with pytest.raises(ActivityAssignmentError, match="duplicado"):
        assign_destinations([_place("h1"), _place("h1")], _households(),
                            zone_points=ZONES)


# ------------------------------------------------- integración POP-001..006

def _mini_population(tmp_path):
    """~20 personas: hogares con trabajadores, estudiantes e inactivos."""
    zones = {f"R{i:02d}": (i * 1_000.0, i * 500.0) for i in range(1, 5)}
    places = []
    households = {}
    for h in range(10):
        hid = f"h{h:03d}"
        zone = f"R{h % 4 + 1:02d}"
        x, y = zones[zone]
        places.append(HouseholdPlace(household_id=hid, building_id=f"b{h}",
                                     zone_id=zone, x=x, y=y))
        households[hid] = [
            PersonDraft(pid=f"{hid}-w", age=42, sex="f", employed=True),
            PersonDraft(pid=f"{hid}-s", age=13, is_student=True),
        ]
    plans = assign_destinations(places, households, zone_points=zones,
                                rng=random.Random(2))
    return write_population(str(tmp_path / "population.xml"), plans)


def test_pop_rules_clean_on_generated_population(tmp_path):
    path = _mini_population(tmp_path)
    sc = Scenario.load(path)
    findings = [f for f in run_rules(ValidationCtx(sc), rule_ids=POP_RULES)
                if f.rule_id != "POP-007"]
    assert findings == []


def test_written_population_roundtrip_attributes(tmp_path):
    path = _mini_population(tmp_path)
    rows = list(population_rows_stream(path))
    persons = [r for kind, r in rows if kind == "person"]
    assert len(persons) == 20
    assert persons[0]["id"].startswith("h")
    # attrs por persona: householdId + subpopulation presentes (§3.2)
    with open(path, "rb") as fh:
        xml = fh.read().decode("utf-8")
    assert 'name="householdId"' in xml
    assert 'name="subpopulation"' in xml


# ---------------------------------------------------------------- atractores

def _square_wkt(x0, y0, x1, y1):
    return (f"POLYGON(({x0} {y0}, {x1} {y0}, {x1} {y1}, "
            f"{x0} {y1}, {x0} {y0}))")


def test_aggregate_attractor_weights_polygons_and_category_priority():
    pytest.importorskip("shapely", reason="agregación de atractores requiere shapely")
    import shapely

    zones = {"Z1": shapely.from_wkt(_square_wkt(0, 0, 10_000, 10_000))}
    features = [
        # capacity gana sobre área×categoría
        {"category": "Hospital", "capacity": 50.0, "area_m2": 40_000.0,
         "wkt": _square_wkt(100, 100, 300, 300)},
        # polígono sin capacity: área × factor (hospital = 3)
        {"category": "HOSPITAL", "area_m2": 40_000.0,
         "wkt": _square_wkt(400, 400, 600, 600)},
        # polígono sin area_m2: se usa el área del WKT (100×50=5000) × 2
        {"category": "EDUCACIÓN",
         "wkt": _square_wkt(700, 700, 800, 750)},
        # punto sin capacity: peso directo por categoría (empleo = 1.5)
        {"category": "empleo", "wkt": "POINT (1000 1000)"},
        # categoría desconocida → other (1.0) + nota
        {"category": "mineria", "wkt": "POINT (1100 1100)"},
    ]
    weights, notes = aggregate_attractor_weights(features, zones)
    assert weights == {"Z1": 50.0 + 120_000.0 + 10_000.0 + 1.5 + 1.0}
    assert any("categoría desconocida" in note for note in notes)
    assert DEFAULT_CATEGORY_WEIGHTS["hospital"] == 3.0
    assert DEFAULT_CATEGORY_WEIGHTS["other"] == 1.0


def test_aggregate_attractor_weights_out_of_zones_counted():
    pytest.importorskip("shapely", reason="agregación de atractores requiere shapely")
    import shapely

    zones = {"Z1": shapely.from_wkt(_square_wkt(0, 0, 1_000, 1_000))}
    features = [
        {"category": "hospital", "wkt": "POINT (50 50)"},
        {"category": "hospital", "wkt": "POINT (50000 50000)"},
        {"category": "comercio", "wkt": "POINT (60000 60000)"},
    ]
    weights, notes, stats = aggregate_attractor_weights_with_report(
        features, zones)
    assert weights == {"Z1": 3.0}
    assert "2 atractor(es) fuera de las zonas" in notes
    assert stats == {
        "capacity": 0, "area": 0, "category": 1,
        "fallback_zones": 0, "features_out": 2,
    }


def test_aggregate_attractor_weights_capacity_invalid_and_accented_category():
    pytest.importorskip("shapely", reason="agregación de atractores requiere shapely")
    import shapely

    zones = {"Z1": shapely.from_wkt(_square_wkt(0, 0, 1_000, 1_000))}
    features = [
        {"category": "hospital", "capacity": 0, "wkt": "POINT (10 10)"},
        {"category": "hospital", "capacity": -5, "wkt": "POINT (20 10)"},
        {"category": "hospital", "capacity": float("nan"),
         "wkt": "POINT (30 10)"},
        {"category": "hospital", "capacity": float("inf"),
         "wkt": "POINT (40 10)"},
        {"category": "hospital", "capacity": "abc",
         "wkt": "POINT (50 10)"},
        # acento real: normaliza a "comercio" (1.5)
        {"category": "COMÉRCIO", "wkt": "POINT (60 10)"},
    ]
    weights, notes = aggregate_attractor_weights(features, zones)
    assert weights == {"Z1": 5 * 3.0 + 1.5}
    assert not notes


def test_aggregate_attractor_polygon_major_intersection_and_tangency():
    pytest.importorskip("shapely", reason="agregación de atractores requiere shapely")
    import shapely

    zones = {
        "Z1": shapely.from_wkt(_square_wkt(0, 0, 1_000, 1_000)),
        "Z2": shapely.from_wkt(_square_wkt(1_000, 0, 2_000, 1_000)),
    }
    features = [
        # cruza Z1/Z2, pero la mayor intersección positiva es con Z2
        {"category": "hospital", "capacity": 10.0,
         "wkt": _square_wkt(900, 100, 1_500, 300)},
        # tangencia exacta con el borde x=2000 de Z2: área de solape 0
        {"category": "hospital", "capacity": 20.0,
         "wkt": _square_wkt(2_000, 100, 2_100, 200)},
    ]
    weights, notes, stats = aggregate_attractor_weights_with_report(
        features, zones)
    assert weights == {"Z2": 10.0}
    assert stats["features_out"] == 1
    assert stats["capacity"] == 1
    assert "1 atractor(es) fuera de las zonas" in notes


def test_aggregate_attractor_invalid_wkt_has_separate_note():
    pytest.importorskip("shapely", reason="agregación de atractores requiere shapely")
    import shapely

    zones = {"Z1": shapely.from_wkt(_square_wkt(0, 0, 1_000, 1_000))}
    features = [
        {"category": "hospital", "capacity": 5.0, "wkt": "NOT_A_WKT"},
        {"category": "hospital", "capacity": 7.0, "wkt": "POINT (50 50)"},
        {"category": "hospital", "capacity": 9.0, "wkt": "POINT (9999 9999)"},
    ]
    weights, notes, stats = aggregate_attractor_weights_with_report(
        features, zones)
    assert weights == {"Z1": 7.0}
    assert stats["features_out"] == 1
    assert "1 atractor(es) con geometría inválida" in notes
    assert "1 atractor(es) fuera de las zonas" in notes


def test_aggregate_attractor_capacity_changes_gravity_destination_counts():
    pytest.importorskip("shapely", reason="agregación de atractores requiere shapely")
    import shapely

    zones_geom = {
        "Z0": shapely.from_wkt(_square_wkt(-500, -500, 500, 500)),
        "Z1": shapely.from_wkt(_square_wkt(1_000, -500, 2_000, 500)),
        "Z2": shapely.from_wkt(_square_wkt(-2_000, -500, -1_000, 500)),
    }
    zone_points = {
        "Z0": (0.0, 0.0),
        "Z1": (1_500.0, 0.0),
        "Z2": (-1_500.0, 0.0),
    }
    features = [
        {"category": "empleo", "capacity": 100.0, "wkt": "POINT (1500 0)"},
        {"category": "empleo", "capacity": 300.0, "wkt": "POINT (-1500 0)"},
    ]
    weights, _ = aggregate_attractor_weights(features, zones_geom)
    assert weights == {"Z1": 100.0, "Z2": 300.0}

    n = 1_000
    places = [HouseholdPlace(
        household_id=f"h{i}", building_id=f"b{i}", zone_id="Z0",
        x=0.1, y=0.1) for i in range(n)]
    households = {
        f"h{i}": [PersonDraft(pid=f"p{i}", age=40, employed=True)]
        for i in range(n)}

    def count_destinations(attractors):
        plans = assign_destinations(
            places, households, attractors=attractors,
            zone_points=zone_points, rng=random.Random(7))
        counts = {"Z1": 0, "Z2": 0}
        for plan in plans:
            work = next(act for act in plan.plan
                        if isinstance(act, Act) and act.type == "work")
            counts["Z1" if work.x > 0 else "Z2"] += 1
        return counts

    equal = count_destinations({"Z1": 300.0, "Z2": 300.0})
    weighted = count_destinations(weights)
    # con pesos 100:300 la proporción de destinos sigue ~1:3
    share_z2 = weighted["Z2"] / n
    assert 0.70 <= share_z2 <= 0.80
    assert weighted["Z2"] > equal["Z2"] + 100


# ---------------------------------------------------------------- escala

def _gravity_reference_fixture():
    """~200 zonas, 100 orígenes (2 hogares × 3 personas), atractores variados."""
    n = 200
    zone_points = {
        f"Z{i:03d}": (
            (i % 20) * 1234.5 + (i % 7) * 17.25,
            (i // 20) * 987.6 + (i % 5) * 11.5,
        )
        for i in range(n)
    }
    attractors = {
        f"Z{i:03d}": ((i * 37) % 211) * 0.73 if i % 4 != 0 else 0.0
        for i in range(n)
    }
    places = []
    households = {}
    for o in range(0, n, 2):
        zone = f"Z{o:03d}"
        x, y = zone_points[zone]
        for k in range(2):
            hid = f"H{o:03d}_{k}"
            places.append(HouseholdPlace(
                household_id=hid, building_id=f"b-{hid}", zone_id=zone,
                x=x + (k + 1) * 3.5, y=y - (k + 1) * 2.25))
            households[hid] = [
                PersonDraft(pid=f"{hid}_p0", age=40, employed=True),
                PersonDraft(pid=f"{hid}_p1", age=20, is_student=True),
                PersonDraft(pid=f"{hid}_p2", age=70),
            ]
    return zone_points, attractors, places, households


def _reference_destination(origin, purpose, od, attractors, zone_points,
                           zone_list, rng, d0):
    """Camino VIEJO copiado en el test: _gravity_zones + bucle de _choose."""
    from matsimkit import activity_assignment as aa
    od_row = od.get(purpose, {}).get(origin)
    if od_row:
        od_weighted = [(z, w) for z, w in od_row.items() if w > 0]
        if od_weighted:
            if rng is None:
                return min(od_weighted, key=lambda zc: (-zc[1], zc[0]))[0]
            total = sum(w for _, w in od_weighted)
            if total <= 0.0:
                return min(z for z, _ in od_weighted)
            pick = rng.random() * total
            for zone, weight in od_weighted:
                pick -= weight
                if pick <= 0.0:
                    return zone
            return od_weighted[-1][0]
    d0_m = aa._d0_for(purpose, d0)
    weighted = aa._gravity_zones(
        origin, purpose, zones=zone_list, attractors=attractors,
        zone_points=zone_points, d0_m=d0_m)
    if not weighted:
        return None
    positive = [(z, w) for z, w in weighted if w > 0]
    effective = positive or weighted
    if rng is None:
        return min(effective, key=lambda zc: (-zc[1], zc[0]))[0]
    total = sum(w for _, w in effective)
    if total <= 0.0:
        return min(z for z, _ in effective)
    pick = rng.random() * total
    for zone, weight in effective:
        pick -= weight
        if pick <= 0.0:
            return zone
    return effective[-1][0]


def _assert_plans_match_reference(plans, places, households, *,
                                  zone_points, attractors, od=None, rng=None,
                                  d0=None, typicals=None):
    from matsimkit import activity_assignment as aa
    od = od or {}
    zone_list = sorted(zone_points)
    purpose_list = ["work", "education"]
    by_pid = {p.pid: p for p in plans}
    assert len(by_pid) == len(plans) == sum(
        len(v) for v in households.values())
    places_by_hid = {p.household_id: p for p in places}
    for hid in sorted(places_by_hid):
        place = places_by_hid[hid]
        for person in households[hid]:
            plan = by_pid[person.pid]
            purpose = aa._purpose_of(person, purpose_list)
            acts = [a for a in plan.plan if isinstance(a, Act)]
            if purpose is None:
                assert [a.type for a in acts] == ["home"]
                continue
            dest = _reference_destination(
                place.zone_id, purpose, od, attractors, zone_points,
                zone_list, rng, d0)
            assert dest is not None
            target = acts[1]
            assert target.type == purpose
            assert (target.x, target.y) == zone_points[dest]
            end_activity, dep_home = aa.draw_end_times(
                purpose, typicals, rng)
            legs = [a for a in plan.plan if isinstance(a, Leg)]
            assert acts[0].end_time == dep_home
            assert legs[0].dep_time == dep_home
            assert target.end_time == end_activity
            assert legs[1].dep_time == end_activity


@pytest.mark.parametrize("variant", ["weighted", "zero", "none"])
def test_gravity_cache_matches_reference_without_rng(variant):
    zone_points, base_attractors, places, households = \
        _gravity_reference_fixture()
    attractors = {
        "weighted": base_attractors,
        "zero": {z: 0.0 for z in zone_points},
        "none": None,
    }[variant]
    plans = assign_destinations(
        places, households, zone_points=zone_points, attractors=attractors)
    _assert_plans_match_reference(
        plans, places, households, zone_points=zone_points,
        attractors=attractors, rng=None)


@pytest.mark.parametrize("variant", ["weighted", "zero", "none"])
@pytest.mark.parametrize("seed", [0, 7, 12345])
def test_gravity_cache_matches_reference_with_rng(variant, seed):
    zone_points, base_attractors, places, households = \
        _gravity_reference_fixture()
    attractors = {
        "weighted": base_attractors,
        "zero": {z: 0.0 for z in zone_points},
        "none": None,
    }[variant]
    rng = random.Random(seed)
    plans = assign_destinations(
        places, households, zone_points=zone_points, attractors=attractors,
        rng=rng)
    ref_rng = random.Random(seed)
    _assert_plans_match_reference(
        plans, places, households, zone_points=zone_points,
        attractors=attractors, rng=ref_rng)
    # mismos destinos, horarios y SECUENCIA EXACTA de consumos de rng
    assert rng.getstate() == ref_rng.getstate()


def test_gravity_zones_called_once_per_key_not_per_person(monkeypatch):
    from matsimkit import activity_assignment as aa
    zone_points, attractors, places, households = \
        _gravity_reference_fixture()
    original = aa._gravity_zones
    calls = []

    def counting(origin, purpose, **kwargs):
        calls.append((origin, purpose, kwargs["d0_m"]))
        return original(origin, purpose, **kwargs)

    monkeypatch.setattr(aa, "_gravity_zones", counting)
    plans = assign_destinations(
        places, households, zone_points=zone_points, attractors=attractors,
        rng=random.Random(3))
    expected_keys = {
        (place.zone_id, purpose, aa._d0_for(purpose, None))
        for place in places for purpose in ("work", "education")
    }
    assert len(plans) == 600
    assert len(calls) == len(set(calls)) == len(expected_keys) == 200
    # 400 personas con destino gravitatorio: una llamada por clave, no por
    # persona
    assert len(calls) < 400


def test_scale_10k_households_x2_under_5s():
    zones = {f"R{i:04d}": (i * 50.0, i * 30.0) for i in range(100)}
    places = [HouseholdPlace(household_id=f"h{i}", building_id=f"b{i}",
                             zone_id=f"R{i % 100:04d}", x=i * 1.0, y=i * 1.0)
              for i in range(10_000)]
    households = {
        f"h{i}": [PersonDraft(pid=f"h{i}-a", age=40, employed=True),
                  PersonDraft(pid=f"h{i}-b", age=10, is_student=True)]
        for i in range(10_000)}
    attractors = {z: 10.0 for z in zones}
    t0 = time.perf_counter()
    plans = assign_destinations(places, households, zone_points=zones,
                                attractors=attractors,
                                rng=random.Random(0))
    elapsed = time.perf_counter() - t0
    assert len(plans) == 20_000
    assert elapsed < 5.0, elapsed


# --------------------------------------------------------------------------- #
# Ola 2: validaciones defensivas y compatibilidad CSV/horarios
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_gravity_non_finite_attractor_rejected_without_rng_consumption(bad):
    from matsimkit import activity_assignment as aa

    with pytest.raises(ActivityAssignmentError, match="R02"):
        aa._gravity_zones(
            "R01", "work", zones=["R01", "R02"],
            attractors={"R01": 1.0, "R02": bad}, zone_points=ZONES,
            d0_m=5_000.0)
    rng = random.Random(17)
    before = rng.getstate()
    with pytest.raises(ActivityAssignmentError, match="R02"):
        assign_destinations(
            [_place()], _households(), zone_points=ZONES,
            attractors={"R01": 1.0, "R02": bad, "R03": 1.0}, rng=rng)
    assert rng.getstate() == before


def test_load_households_csv_case_insensitive_boolean_columns(tmp_path):
    hh = tmp_path / "hh.csv"
    hh.write_text(
        "Household_ID;Zone_ID;Size\nhh1;R01;2\n", encoding="utf-8")
    pp = tmp_path / "persons.csv"
    pp.write_text(
        "Person_ID;Household_ID;Age;Sex;Employed;IS_STUDENT\n"
        "p1;hh1;40;f;YES;no\n"
        "p2;hh1;12;m;0;TRUE\n", encoding="utf-8")
    households = load_households_csv(str(hh), str(pp))
    p1, p2 = households["hh1"]
    assert p1.employed and not p1.is_student
    assert not p2.employed and p2.is_student
    assert p1.draft_attributes["Employed"] == "YES"
    assert p2.draft_attributes["IS_STUDENT"] == "TRUE"


def _attractor_equivalence_fixture():
    import shapely

    def sq(x0, y0, x1, y1):
        return shapely.from_wkt(
            f"POLYGON(({x0} {y0}, {x1} {y0}, {x1} {y1}, "
            f"{x0} {y1}, {x0} {y0}))")

    zones = {
        "Z2": sq(1000, 0, 2000, 1000),
        "Z1": sq(0, 0, 1000, 1000),
        "Z3": sq(0, 1000, 1000, 2000),
        "Z4": sq(2000, 0, 3000, 1000),
    }
    features = [
        # punto en el borde compartido Z1/Z2: empate → zone_id menor (Z1)
        {"category": "hospital", "capacity": 10.0, "wkt": "POINT (1000 500)"},
        # punto interior Z2
        {"category": "empleo", "wkt": "POINT (1500 500)"},
        # polígono que cruza Z1/Z2 con mayor área en Z2
        {"category": "comercio", "capacity": 7.0,
         "wkt": _square_wkt(900, 100, 1500, 300)},
        # polígono tangente al borde x=3000 de Z4 → fuera (área 0)
        {"category": "hospital", "capacity": 5.0,
         "wkt": _square_wkt(3000, 100, 3100, 200)},
        # polígono con area_m2 y categoría acentuada en Z3
        {"category": "EDUCACIÓN", "area_m2": 40.0,
         "wkt": _square_wkt(100, 1100, 200, 1200)},
        # fuera de todas las zonas
        {"category": "hospital", "capacity": 99.0,
         "wkt": "POINT (9000 9000)"},
        # WKT inválido
        {"category": "hospital", "capacity": 1.0, "wkt": "NO_ES_WKT"},
    ]
    return zones, features


def test_attractor_strtree_equals_linear_scan_exact(monkeypatch):
    pytest.importorskip("shapely")
    from matsimkit import activity_assignment as aa

    zones, features = _attractor_equivalence_fixture()
    tree_out = aggregate_attractor_weights_with_report(features, zones)
    # Forzar el camino lineal (escaneo O(N×M) original) y comparar exacto.
    monkeypatch.setattr(aa, "_build_attractor_zone_index", lambda z, sp: None)
    linear_out = aggregate_attractor_weights_with_report(features, zones)
    assert tree_out == linear_out
    weights, notes, stats = tree_out
    assert weights == {"Z1": 10.0, "Z2": 8.5, "Z3": 80.0}
    assert stats["features_out"] == 2
    assert any("fuera de las zonas" in n for n in notes)
    assert any("geometría inválida" in n for n in notes)


def test_attractor_strtree_scale_benchmark(monkeypatch):
    pytest.importorskip("shapely")
    import shapely

    from matsimkit import activity_assignment as aa

    # 600 zonas en grilla (20×30 celdas de 10 m) × 2000 atractores repartidos
    zones = {}
    for i in range(20):
        for j in range(30):
            zid = f"Z{j:02d}_{i:02d}"
            zones[zid] = shapely.box(j * 10, i * 10, j * 10 + 10,
                                     i * 10 + 10)
    features = []
    for k in range(2000):
        i, j = k % 20, (k // 20) % 30
        if k % 3 == 0:
            features.append({
                "category": "hospital", "capacity": 2.0,
                "wkt": f"POLYGON(({j * 10 + 2} {i * 10 + 2}, "
                       f"{j * 10 + 8} {i * 10 + 2}, {j * 10 + 8} "
                       f"{i * 10 + 8}, {j * 10 + 2} {i * 10 + 8}, "
                       f"{j * 10 + 2} {i * 10 + 2}))"})
        else:
            features.append({
                "category": "empleo",
                "wkt": f"POINT ({j * 10 + 5} {i * 10 + 5})"})

    t0 = time.perf_counter()
    tree_out = aggregate_attractor_weights_with_report(features, zones)
    t_tree = time.perf_counter() - t0
    monkeypatch.setattr(aa, "_build_attractor_zone_index", lambda z, sp: None)
    t0 = time.perf_counter()
    linear_out = aggregate_attractor_weights_with_report(features, zones)
    t_linear = time.perf_counter() - t0
    print(f"[benchmark 3.1] STRtree={t_tree:.4f}s linear={t_linear:.4f}s "
          f"speedup={t_linear / t_tree:.1f}x")
    assert tree_out == linear_out
    assert len(tree_out[0]) == len(zones)
    assert t_tree <= t_linear * 1.5 + 0.05, (
        f"STRtree ({t_tree:.4f}s) más lento que el lineal "
        f"({t_linear:.4f}s) con datos suficientes")


@pytest.mark.parametrize("variant", ["weighted", "zero", "none"])
def test_iter_assign_destinations_streaming_equivalent_and_progress(
        variant):
    zone_points, base_attractors, places, households = \
        _gravity_reference_fixture()
    attractors = {
        "weighted": base_attractors,
        "zero": {z: 0.0 for z in zone_points},
        "none": None,
    }[variant]
    rng_list = random.Random(7)
    expected = assign_destinations(
        places, households, zone_points=zone_points, attractors=attractors,
        rng=rng_list)
    seen_progress = []
    rng_iter = random.Random(7)
    got = list(iter_assign_destinations(
        places, households, zone_points=zone_points, attractors=attractors,
        rng=rng_iter, progress=seen_progress.append))
    assert got == expected
    assert rng_iter.getstate() == rng_list.getstate()
    assert seen_progress[0] == 0 and seen_progress[-1] == 100
    assert seen_progress == sorted(seen_progress)
    assert all(0 <= p <= 100 for p in seen_progress)
    # un callback roto no frena ni consume RNG
    rng_bad = random.Random(7)

    def boom(_pct):
        raise RuntimeError("callback roto")

    got_bad = list(iter_assign_destinations(
        places, households, zone_points=zone_points, attractors=attractors,
        rng=rng_bad, progress=boom))
    assert got_bad == expected
    assert rng_bad.getstate() == rng_list.getstate()


def test_fmt_clock_keeps_hours_ge_24_when_activity_crosses_midnight():
    from matsimkit.activity_assignment import _fmt_clock

    assert _fmt_clock(24 * 3600) == "24:00:00"
    assert _fmt_clock(25 * 3600 + 30 * 60) == "25:30:00"
    end, dep = draw_end_times(
        "work", {"work": "20:00:00", "education": "06:00:00"},
        dep_time="07:30:00")
    assert (end, dep) == ("27:30:00", "07:30:00")
    end_rng, dep_rng = draw_end_times(
        "work", {"work": "20:00:00", "education": "06:00:00"},
        random.Random(2))
    assert int(end_rng.split(":")[0]) >= 24
    assert dep_rng < end_rng
