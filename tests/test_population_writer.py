"""population_writer.py: escritura streaming de population.xml (population_v6).

Casos: roundtrip con `population_rows_stream`, reglas POP-001..006 del
validador sobre el archivo emitido, compresión .gz, determinismo byte a byte,
rechazos con mensaje accionable, atributos de raíz/orden de atributos, y un
caso sintético de 2 000 personas con runtime acotado.
"""
import gzip
import hashlib
import os
import time

import pytest

from matsimkit import Scenario
from matsimkit.io.readers import population_rows_stream
from matsimkit.population_writer import (Act, InvalidPlanError, Leg,
                                         PersonPlan, PopulationWriteCancelled,
                                         write_population)
from matsimkit.validation import ValidationCtx, run_rules

POP_RULES = [f"POP-{i:03d}" for i in range(1, 7)]


def _person(pid="p1", *, first_end="07:41:00", last_end=None, plan=None):
    if plan is not None:
        return PersonPlan(pid=pid, attributes={
            "sex": "F", "age": "34", "householdId": "hh-1",
            "subpopulation": "person"}, plan=plan)
    return PersonPlan(
        pid=pid,
        attributes={"sex": "F", "age": "34", "householdId": "hh-1",
                    "subpopulation": "person"},
        plan=[
            Act(type="home", x=431234.5678, y=5980123.4567, end_time=first_end),
            Leg(mode="car", dep_time="07:41:00"),
            Act(type="work", x=433902.1099, y=5977544.8800,
                start_time="07:52:00", end_time="17:30:00"),
            Leg(mode="car", dep_time="17:30:00"),
            Act(type="home", x=431234.5678, y=5980123.4567, end_time=last_end),
        ])


def _write(tmp_path, name="population.xml", persons=None, **kwargs):
    persons = [ _person() ] if persons is None else persons
    return write_population(str(tmp_path / name), persons, **kwargs)


def _rows(path):
    return list(population_rows_stream(path))


# ---------------------------------------------------------------- roundtrip

def test_roundtrip_ids_coords_modes(tmp_path):
    path = _write(tmp_path)
    rows = _rows(path)
    person_rows = [r for k, r in rows if k == "person"]
    assert [r["id"] for r in person_rows] == ["p1"]
    acts = [r for k, r in rows if k == "activity"]
    assert [a["type"] for a in acts] == ["home", "work", "home"]
    assert acts[0]["x"] == pytest.approx(431234.5678, abs=1e-3)
    assert acts[2]["y"] == pytest.approx(5980123.4567, abs=1e-3)
    assert acts[0]["end_time"] == "07:41:00"
    assert acts[1]["end_time"] == "17:30:00"
    assert acts[1]["start_time"] == "07:52:00"
    assert acts[2]["end_time"] == ""
    legs = [r for k, r in rows if k == "leg"]
    assert [l["mode"] for l in legs] == ["car", "car"]
    assert [l["dep_time"] for l in legs] == ["07:41:00", "17:30:00"]


# ---------------------------------------------------------------- reglas POP

def test_pop_rules_clean(tmp_path):
    path = _write(tmp_path, persons=[_person("a"), _person("b")])
    sc = Scenario.load(path)
    findings = [f for f in run_rules(ValidationCtx(sc), rule_ids=POP_RULES)
                if f.rule_id != "POP-007"]
    assert findings == []


# ---------------------------------------------------------------- compresión

def test_gz_roundtrip(tmp_path):
    path = _write(tmp_path, name="population.xml", compression="gz")
    assert path.endswith(".population.xml.gz") or path.endswith(".gz")
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        assert "<population>" in fh.read()


def test_gz_explicit_suffix_not_duplicated(tmp_path):
    out = str(tmp_path / "population.xml.gz")
    path = write_population(out, [_person()], compression="gz")
    assert path == out


def test_gz_legible_sin_tocar_os_umask(tmp_path, monkeypatch):
    """write_population no altera el umask global (multi-hilo) y el .gz lee."""
    def prohibido(*args, **kwargs):
        raise AssertionError("write_population no debe llamar os.umask")

    monkeypatch.setattr(os, "umask", prohibido)
    path = _write(tmp_path, name="population.xml", persons=[_person()],
                  compression="gz")
    assert os.path.isfile(path)
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        data = fh.read()
    assert "<population>" in data and "</population>" in data
    assert "id=\"p1\"" in data


# ---------------------------------------------------------------- determinismo

def test_deterministic_bytes(tmp_path):
    a = _write(tmp_path, name="a.xml")
    b = _write(tmp_path, name="b.xml")
    ha = hashlib.sha256(open(a, "rb").read()).hexdigest()
    hb = hashlib.sha256(open(b, "rb").read()).hexdigest()
    assert ha == hb
    data = open(a, encoding="utf-8").read()
    assert 'x="431234.5678"' in data
    assert "e+" not in data and "E+" not in data


# ---------------------------------------------------------------- rechazos

@pytest.mark.parametrize("person,msg", [
    (PersonPlan(pid="x", attributes={}, plan=[]), "POP-001"),
    (PersonPlan(pid="x", attributes={}, plan=[Leg(mode="car")]), "secuencia"),
    (PersonPlan(pid="x", attributes={}, plan=[
        Act(type="home", x=None, y=None), Leg(mode="walk"),
        Act(type="home", x=None, y=None)]), "POP-003"),
    (PersonPlan(pid="x", attributes={}, plan=[
        Act(type="home", x=1.0, y=2.0, end_time="08:00:00"), Leg(mode=""),
        Act(type="home", x=1.0, y=2.0)]), "POP-004"),
    (PersonPlan(pid="x", attributes={}, plan=[
        Act(type="home", x=1.0, y=2.0), Leg(mode="walk"),
        Act(type="home", x=1.0, y=2.0)]), "POP-006"),
    (PersonPlan(pid="x", attributes={}, plan=[
        Act(type="home", x=1.0, y=2.0, end_time="08:00:00"), Leg(mode="walk"),
        Act(type="home", x=1.0, y=2.0, end_time="20:00:00")]), "cerrado"),
])
def test_rejections(tmp_path, person, msg):
    with pytest.raises(InvalidPlanError) as exc:
        write_population(str(tmp_path / "pop.xml"), [person])
    assert msg in str(exc.value)


def test_unknown_version_rejected(tmp_path):
    with pytest.raises(ValueError) as exc:
        _write(tmp_path, version="plans_v4")
    assert "population_v6" in str(exc.value)


def test_unknown_compression_rejected(tmp_path):
    with pytest.raises(ValueError) as exc:
        _write(tmp_path, compression="zip")


def test_bad_compression_value_documented(tmp_path):
    """Los valores válidos se nombran en el mensaje."""
    with pytest.raises(ValueError) as exc:
        _write(tmp_path, compression="lzma")
    assert "'gz'" in str(exc.value)


def test_empty_population_rejected(tmp_path):
    with pytest.raises(InvalidPlanError) as exc:
        write_population(str(tmp_path / "pop.xml"), [])
    assert "POP-002" in str(exc.value)
    assert not (tmp_path / "pop.xml").exists()


# ---------------------------------------------------------------- cabecera

def test_crs_root_attribute(tmp_path):
    path = _write(tmp_path, name="pop.xml", crs="EPSG:9377")
    data = open(path, encoding="utf-8").read()
    assert '<!DOCTYPE population SYSTEM "http://www.matsim.org/files/dtd/population_v6.dtd">' in data
    assert ('<attribute name="coordinateReferenceSystem" class="java.lang.String">'
            'EPSG:9377</attribute>') in data


def test_person_attributes_sorted_and_escaped(tmp_path):
    p = PersonPlan(pid="a<b", attributes={"zz": "1", "aa": "2",
                                          "note": 'x "q" & <t>'},
                   plan=[Act(type="home", x=1.0, y=2.0, end_time="08:00:00"),
                         Leg(mode="walk"),
                         Act(type="home", x=1.0, y=2.0)])
    data = open(_write(tmp_path, persons=[p]), encoding="utf-8").read()
    assert data.index('name="aa"') < data.index('name="note"') < data.index('name="zz"')
    assert '&amp; &lt;t&gt;' in data
    assert 'person id="a&lt;b"' in data


def test_link_activity_needs_no_coords(tmp_path):
    p = PersonPlan(pid="p", attributes={},
                   plan=[Act(type="home", x=None, y=None, link="l1",
                             end_time="08:00:00"),
                         Leg(mode="walk"),
                         Act(type="home", x=None, y=None, facility="f1")])
    data = open(_write(tmp_path, persons=[p]), encoding="utf-8").read()
    assert '<activity type="home" link="l1" end_time="08:00:00"/>' in data
    assert '<activity type="home" facility="f1"/>' in data


# ---------------------------------------------------------------- atomicidad

def test_empty_generator_no_file(tmp_path):
    dest = str(tmp_path / "pop.xml")
    with pytest.raises(InvalidPlanError):
        write_population(dest, (p for p in []))
    assert not os.path.exists(dest)


def test_valid_generator_streams(tmp_path):
    path = _write(tmp_path, persons=(_person(f"g{i}") for i in range(5)))
    ids = [r["id"] for k, r in _rows(path) if k == "person"]
    assert ids == [f"g{i}" for i in range(5)]


def test_mid_stream_failure_dest_untouched(tmp_path):
    bad = PersonPlan(pid="bad", attributes={}, plan=[])
    dest = str(tmp_path / "pop.xml")
    with pytest.raises(InvalidPlanError):
        write_population(dest, iter([_person("ok1"), bad]))
    assert not os.path.exists(dest)
    leftovers = [f for f in os.listdir(tmp_path)]
    assert all(not f.startswith(".mk_popw_") for f in leftovers)


def test_should_cancel_antes_del_replace_no_deja_salida_ni_temporal(
        tmp_path):
    dest = tmp_path / "pop.xml"
    seen = {"calls": 0}

    def should_cancel():
        seen["calls"] += 1
        return True

    with pytest.raises(PopulationWriteCancelled, match="cancelada"):
        write_population(str(dest), [_person()],
                         should_cancel=should_cancel)
    assert seen["calls"] == 1
    assert not dest.exists()
    leftovers = [f for f in os.listdir(tmp_path) if f.startswith(".mk_popw_")]
    assert leftovers == []


def test_cancelacion_a_mitad_del_streaming_no_escribe_salida(tmp_path):
    dest = tmp_path / "pop.xml"
    flag = {"cancel": False, "yielded": 0}

    def persons():
        yield _person("p1")
        flag["yielded"] += 1
        flag["cancel"] = True
        yield _person("p2")
        flag["yielded"] += 1

    with pytest.raises(PopulationWriteCancelled, match="cancelada"):
        write_population(str(dest), persons(),
                         should_cancel=lambda: flag["cancel"])
    assert flag["yielded"] == 2       # el stream terminó antes del replace
    assert not dest.exists()
    leftovers = [f for f in os.listdir(tmp_path) if f.startswith(".mk_popw_")]
    assert leftovers == []


def test_should_cancel_false_salida_identica_sin_callback(tmp_path):
    persons = [_person("a"), _person("b")]
    a = write_population(str(tmp_path / "a.xml"), persons)
    b = write_population(str(tmp_path / "b.xml"), persons,
                         should_cancel=lambda: False)
    with open(a, "rb") as fa, open(b, "rb") as fb:
        assert fa.read() == fb.read()


def test_existing_dest_untouched_on_failure(tmp_path):
    dest = tmp_path / "pop.xml"
    dest.write_text("previo", encoding="utf-8")
    with pytest.raises(InvalidPlanError):
        write_population(str(dest), [_person("ok"), _person("bad", plan=[])])
    # (plan=[] rechaza en la segunda persona)
    assert dest.read_text(encoding="utf-8") == "previo"


# ---------------------------------------------------------------- compresión extra

def test_bz2_roundtrip(tmp_path):
    path = _write(tmp_path, name="pop.xml", compression="bz2")
    assert path.endswith(".xml.bz2")
    rows = _rows(path)
    assert [r["id"] for k, r in rows if k == "person"] == ["p1"]


def test_zstd_suffix_alias_roundtrip(tmp_path):
    pytest.importorskip("zstandard")
    out = str(tmp_path / "population.xml.zstd")
    path = write_population(out, [_person()])
    assert path == out
    rows = _rows(path)
    assert [r["id"] for k, r in rows if k == "person"] == ["p1"]


def test_zst_compression_roundtrip(tmp_path):
    pytest.importorskip("zstandard")
    path = _write(tmp_path, name="pop.xml", compression="zst")
    rows = _rows(path)
    assert [r["id"] for k, r in rows if k == "person"] == ["p1"]


# ---------------------------------------------------------------- coords y attrs

def test_link_with_nan_coords_rejected(tmp_path):
    p = PersonPlan(pid="x", attributes={}, plan=[
        Act(type="home", x=float("nan"), y=1.0, link="l1", end_time="08:00:00"),
        Leg(mode="walk"),
        Act(type="home", x=None, y=None, link="l1")])
    with pytest.raises(InvalidPlanError) as exc:
        _write(tmp_path, persons=[p])
    assert "POP-003" in str(exc.value)


def test_link_with_valid_coords_emits_them(tmp_path):
    p = PersonPlan(pid="x", attributes={}, plan=[
        Act(type="home", x=-123.5, y=9.75, link="l1", end_time="08:00:00"),
        Leg(mode="walk"),
        Act(type="home", x=None, y=None, facility="f1")])
    data = open(_write(tmp_path, persons=[p]), encoding="utf-8").read()
    assert 'x="-123.5000" y="9.7500"' in data


def test_x_without_y_rejected(tmp_path):
    p = PersonPlan(pid="x", attributes={}, plan=[
        Act(type="home", x=1.0, y=None, end_time="08:00:00"),
        Leg(mode="walk"),
        Act(type="home", x=1.0, y=2.0)])
    with pytest.raises(InvalidPlanError):
        _write(tmp_path, persons=[p])


def test_single_activity_plan_with_and_without_end_time(tmp_path):
    with_end = PersonPlan(pid="a", attributes={}, plan=[
        Act(type="home", x=1.0, y=2.0, end_time="08:00:00")])
    without = PersonPlan(pid="b", attributes={}, plan=[
        Act(type="home", x=1.0, y=2.0)])
    path = _write(tmp_path, persons=[with_end, without])
    data = open(path, encoding="utf-8").read()
    assert '<activity type="home" x="1.0000" y="2.0000" end_time="08:00:00"/>' in data
    assert '<activity type="home" x="1.0000" y="2.0000"/>' in data


@pytest.mark.parametrize("act_type", ["", "   "])
def test_blank_activity_type_rejected(tmp_path, act_type):
    p = PersonPlan(pid="x", attributes={}, plan=[
        Act(type=act_type, x=1.0, y=2.0, end_time="08:00:00"),
        Leg(mode="walk"),
        Act(type="home", x=1.0, y=2.0)])
    with pytest.raises(InvalidPlanError):
        _write(tmp_path, persons=[p])


def test_whitespace_mode_rejected(tmp_path):
    p = PersonPlan(pid="x", attributes={}, plan=[
        Act(type="home", x=1.0, y=2.0, end_time="08:00:00"),
        Leg(mode="  "),
        Act(type="home", x=1.0, y=2.0)])
    with pytest.raises(InvalidPlanError):
        _write(tmp_path, persons=[p])


def test_empty_link_or_facility_rejected(tmp_path):
    p = PersonPlan(pid="x", attributes={}, plan=[
        Act(type="home", x=None, y=None, link="", end_time="08:00:00"),
        Leg(mode="walk"),
        Act(type="home", x=None, y=None)])
    with pytest.raises(InvalidPlanError) as exc:
        _write(tmp_path, persons=[p])
    assert "POP-003" in str(exc.value)


@pytest.mark.parametrize("name", ["a<b", "a b", "", "9x"])
def test_bad_attribute_names_rejected(tmp_path, name):
    p = PersonPlan(pid="x", attributes={name: "v"},
                   plan=[Act(type="home", x=1.0, y=2.0, end_time="08:00:00"),
                         Leg(mode="walk"),
                         Act(type="home", x=1.0, y=2.0)])
    with pytest.raises(InvalidPlanError) as exc:
        _write(tmp_path, persons=[p])
    assert "atributo" in str(exc.value)


def test_control_char_value_rejected(tmp_path):
    p = PersonPlan(pid="x", attributes={"note": "a\x01b"},
                   plan=[Act(type="home", x=1.0, y=2.0, end_time="08:00:00"),
                         Leg(mode="walk"),
                         Act(type="home", x=1.0, y=2.0)])
    with pytest.raises(InvalidPlanError):
        _write(tmp_path, persons=[p])


def test_non_str_value_rejected(tmp_path):
    p = PersonPlan(pid="x", attributes={"age": 34},
                   plan=[Act(type="home", x=1.0, y=2.0, end_time="08:00:00"),
                         Leg(mode="walk"),
                         Act(type="home", x=1.0, y=2.0)])
    with pytest.raises(InvalidPlanError):
        _write(tmp_path, persons=[p])


def test_escaped_value_roundtrips(tmp_path):
    p = PersonPlan(pid="x", attributes={"note": 'a "b" & <c> > d'},
                   plan=[Act(type="home", x=1.0, y=2.0, end_time="08:00:00"),
                         Leg(mode="walk"),
                         Act(type="home", x=1.0, y=2.0)])
    data = open(_write(tmp_path, persons=[p]), encoding="utf-8").read()
    assert 'a "b" &amp; &lt;c&gt; &gt; d' in data


# ---------------------------------------------------------------- raíz y attrs_json

def test_no_crs_no_root_attributes(tmp_path):
    data = open(_write(tmp_path, name="pop.xml"), encoding="utf-8").read()
    assert "<attributes>" not in data.split("<person")[0]


def test_subpopulation_reaches_attrs_json(tmp_path):
    p = _person("sub")
    p.attributes["subpopulation"] = "worker"
    p2 = PersonPlan(pid="nosp", plan=_person().plan)
    rows = _rows(_write(tmp_path, persons=[p, p2]))
    persons = {r["id"]: r for k, r in rows if k == "person"}
    assert "subpopulation" in persons["sub"]["attrs_json"]
    assert '"subpopulation": "worker"' in persons["sub"]["attrs_json"]
    assert persons["nosp"]["attrs_json"] == "{}"


# ---------------------------------------------------------------- escala

def test_two_thousand_persons_fast(tmp_path):
    persons = []
    for i in range(2000):
        persons.append(PersonPlan(
            pid=f"p{i}",
            attributes={"age": str(18 + i % 60), "subpopulation": "person"},
            plan=[Act(type="home", x=1000.0 + i % 100, y=2000.0 + i % 100,
                      end_time="07:41:00"),
                  Leg(mode="car"),
                  Act(type="work", x=3000.0 + i % 100, y=4000.0 + i % 100,
                      start_time="08:00:00", end_time="17:30:00"),
                  Leg(mode="car", dep_time="17:30:00"),
                  Act(type="home", x=1000.0 + i % 100, y=2000.0 + i % 100)]))
    start = time.monotonic()
    path = _write(tmp_path, name="big.xml.gz", persons=persons, crs="EPSG:9377",
                  compression="gz")
    elapsed = time.monotonic() - start
    assert elapsed < 2.0
    rows = _rows(path)
    ids = [r["id"] for k, r in rows if k == "person"]
    assert ids[0] == "p0" and ids[-1] == "p1999" and len(ids) == 2000
    sc = Scenario.load(path)
    findings = [f for f in run_rules(ValidationCtx(sc), rule_ids=POP_RULES)
                if f.rule_id != "POP-007"]
    assert findings == []


# ------------------------------------------------- ronda 2 (revisión delta)

def _plan1(**kwargs):
    """Plan de una sola actividad con coordenadas, params de Act."""
    return [Act(type="home", x=1.0, y=2.0, **kwargs)]


def test_attr_name_trailing_newline_rejected(tmp_path):
    """'sex\\n' pasa match() por el $; fullmatch debe rechazarlo."""
    attrs = {"sex\n": "F"}
    with pytest.raises(InvalidPlanError, match="nombre de atributo"):
        write_population(str(tmp_path / "p.xml"),
                         [PersonPlan(pid="p1", attributes=attrs,
                                     plan=_plan1(end_time="08:00:00"))])


def test_attr_name_non_str_rejected(tmp_path):
    with pytest.raises(InvalidPlanError, match="nombre de atributo"):
        write_population(str(tmp_path / "p.xml"),
                         [PersonPlan(pid="p1", attributes={1: "F"},
                                     plan=_plan1(end_time="08:00:00"))])


def test_link_whitespace_only_is_not_place(tmp_path):
    """`link='   '` es truthy pero no es ubicación (POP-003)."""
    with pytest.raises(InvalidPlanError, match="POP-003"):
        write_population(str(tmp_path / "p.xml"),
                         [_person(plan=[Act(type="home", x=None, y=None,
                                            link="   ")])])


def test_link_control_char_rejected(tmp_path):
    with pytest.raises(InvalidPlanError, match="control"):
        write_population(str(tmp_path / "p.xml"),
                         [_person(plan=[Act(type="home", x=None, y=None,
                                            link="l\x01x",
                                            end_time="08:00:00")])])


def test_non_str_pid_rejected(tmp_path):
    with pytest.raises(InvalidPlanError, match="pid"):
        write_population(str(tmp_path / "p.xml"),
                         [_person(7, plan=_plan1(end_time="08:00:00"))])


def test_non_str_type_rejected(tmp_path):
    with pytest.raises(InvalidPlanError, match="`type`"):
        write_population(str(tmp_path / "p.xml"),
                         [_person(plan=[Act(type=1, x=0.0, y=0.0)])])


def test_non_str_crs_rejected(tmp_path):
    with pytest.raises(InvalidPlanError, match="crs"):
        write_population(str(tmp_path / "p.xml"), [_person()], crs=32721)


def test_destination_permissions_follow_temp_mode(tmp_path):
    """write_population no altera la umask del proceso: el destino hereda el
    modo del temporal de mkstemp (0600 en POSIX; en Windows el modo es
    0666-estilo y la aserción solo se hace en POSIX)."""
    # la umask del proceso queda intacta (sin estado global mutado): se
    # captura ANTES de la llamada y se compara DESPUÉS (así el test SÍ
    # detecta una mutación). En contenedores CI la umask puede ser 0: NO
    # se asume umask != 0.
    umask_previa = os.umask(0)
    os.umask(umask_previa)
    try:
        path = _write(tmp_path)
        mode = os.stat(path).st_mode & 0o777
        if os.name == "posix":
            assert mode == 0o600
        else:
            assert os.access(path, os.R_OK)
        assert os.umask(0) == umask_previa
    finally:
        os.umask(umask_previa)
