"""Hito H4: IPU puro (`matsimkit.population_synth`). Fixture chico: 2 zonas,
2 dimensiones (hh_size, age), semilla de 5 hogares."""
from __future__ import annotations

import csv
import math
import os
import random
import time
from collections import Counter

import pytest

from matsimkit.population_synth import (
    MAX_SEED_COMBOS,
    ControlZone,
    DimensionSpec,
    SeedHousehold,
    SeedPerson,
    SyntheticHousehold,
    SyntheticPerson,
    degenerate_seed,
    fit_ipu,
    fit_ipu_report,
    integerize,
    synthesize_population,
    synthesize_zone,
    write_canonical_csvs,
)


# --------------------------------------------------------------------------- fixture

def _age_match(value):
    if value is None:
        return None
    age = int(value)
    if age < 18:
        return "young"
    if age < 60:
        return "adult"
    return "senior"


def _size_match(value):
    return str(value) if value in {"1", "2", "3"} else None


DIMS = [
    DimensionSpec(
        name="hh_size",
        table="households",
        categories=("1", "2", "3"),
        matches=_size_match,
    ),
    DimensionSpec(
        name="age",
        table="persons",
        categories=("young", "adult", "senior"),
        matches=_age_match,
    ),
]

# incidencia semilla (sistema full-rank: filas todas distintas, cada una
# fija un peso nuevo — sin filas duplicadas tipo size2==adult):
#   hh_size 1: h1 | 2: h2,h3 | 3: h4,h5
#   age young: h1,h2,h3,h4 | adult: h2 | senior: h3,h4,h5
def _seed():
    def hh(hid, size, ages, w=1.0):
        members = tuple(
            SeedPerson(attributes={"age": str(a), "sex": "F" if i % 2 else "M"})
            for i, a in enumerate(ages)
        )
        return SeedHousehold(
            hh_id=hid,
            weight=w,
            members=members,
            attributes={"hh_size": str(size)},
        )

    return [
        hh("h1", 1, [15]),
        hh("h2", 2, [40, 10]),
        hh("h3", 2, [15, 65]),
        hh("h4", 3, [12, 15, 70]),
        hh("h5", 3, [75, 80, 85]),
    ]


# puntos factibles (los alcanzan exactamente estos pesos):
#   A: w=(10,20,30,20,20) → size {1:10,2:50,3:40}; age {young:80,adult:20,senior:70}
#   B: w=(40,10,10,20,20) → size {1:40,2:20,3:40}; age {young:80,adult:10,senior:50}
ZONES = [
    ControlZone(
        zone_id="A",
        total_households=100,
        marginals={
            "hh_size": {"1": 10, "2": 50, "3": 40},
            "age": {"young": 80, "adult": 20, "senior": 70},
        },
    ),
    ControlZone(
        zone_id="B",
        total_households=100,
        marginals={
            "hh_size": {"1": 40, "2": 20, "3": 40},
            "age": {"young": 80, "adult": 10, "senior": 50},
        },
    ),
]


# --------------------------------------------------------------------------- IPU

def test_ipu_hits_marginals_within_tol():
    weights = fit_ipu(_seed(), ZONES, DIMS, max_iter=500, tol=1e-9)
    for zone in ZONES:
        w = weights[zone.zone_id]
        assert len(w) == 5
        for dim in DIMS:
            for cat in dim.categories:
                target = zone.marginals[dim.name].get(cat, 0)
                hit = 0.0
                for s, wi in zip(_seed(), w):
                    if dim.name == "hh_size":
                        match = dim.matches(s.attributes.get("hh_size")) == cat
                    else:
                        match = any(
                            dim.matches(m.attributes.get("age")) == cat
                            for m in s.members
                        )
                    if match:
                        hit += wi
                assert hit == pytest.approx(target, rel=1e-5), (
                    zone.zone_id, dim.name, cat, hit, target
                )


def test_integerize_conserves_total_exactly():
    weights = fit_ipu(_seed(), ZONES, DIMS)
    for zone in ZONES:
        counts = integerize(weights[zone.zone_id], zone.total_households)
        assert sum(counts) == zone.total_households
        assert all(c >= 0 for c in counts)
    # target 0 / vacío
    assert integerize([1.0, 2.0], 0) == [0, 0]
    # pesos nulos: reparto uniforme conservando el total
    assert integerize([0.0, 0.0, 0.0], 5) in ([2, 2, 1], [1, 2, 2], [2, 1, 2])


def test_determinism_rng_none():
    a = synthesize_population(ZONES, _seed(), DIMS)
    b = synthesize_population(ZONES, _seed(), DIMS)
    assert [(h.hh_id, h.zone_id, [m.attributes for m in h.members]) for h in a] == [
        (h.hh_id, h.zone_id, [m.attributes for m in h.members]) for h in b
    ]
    weights_a = fit_ipu(_seed(), ZONES, DIMS)
    weights_b = fit_ipu(_seed(), ZONES, DIMS)
    assert weights_a == weights_b


def test_replicate_household():
    out = synthesize_population(ZONES, _seed(), DIMS)
    by_id = {h.hh_id for h in out}
    # cada hogar sintético tiene id único por zona
    assert len(by_id) == len(out)
    # h1 (peso ajustado ~10 en A) aparece ~10 veces con los mismos miembros
    a_members = [h for h in out if h.zone_id == "A" and h.attributes["hh_size"] == "1"]
    assert len(a_members) == 10  # marginal exacto de size 1 en A
    ids = {h.hh_id for h in a_members}
    assert len(ids) == len(a_members)
    assert all(hh.startswith("A_hh") for hh in ids)
    # todos los replicados del mismo hogar semilla comparten la composición
    sizes = {len(h.members) for h in a_members}
    assert sizes == {1}


def test_zone_ids_and_person_ids():
    out = synthesize_zone(ZONES[0], _seed(), DIMS)
    assert all(h.zone_id == "A" for h in out)
    for h in out:
        assert h.hh_id.startswith("A_hh")
        for j, m in enumerate(h.members):
            assert m.person_id == f"{h.hh_id}_p{j}"
            assert m.household_id == h.hh_id


# --------------------------------------------------------------------------- degenerada (D-4)

def _tip_dims():
    return [
        DimensionSpec(
            name="hh_size",
            table="households",
            categories=("1", "2", "3"),
            matches=lambda v: v if v in {"1", "2", "3"} else None,
        ),
        DimensionSpec(
            name="age",
            table="persons",
            categories=("young", "adult"),
            matches=lambda v: v if v in {"young", "adult"} else None,
        ),
    ]


def _tip_zone():
    return ControlZone(
        zone_id="T",
        total_households=10,
        marginals={
            "hh_size": {"1": 5, "2": 5},
            "age": {"young": 10, "adult": 5},
        },
    )


def test_degenerate_seed_without_microdata():
    dims = _tip_dims()
    seed = degenerate_seed([_tip_zone()], dims)
    # solo combinaciones con marginal > 0 (hh_size 3 no tiene datos en la zona)
    assert all(s.attributes["hh_size"] in {"1", "2"} for s in seed)
    assert all(s.weight == 1.0 for s in seed)
    sizes = {s.attributes["hh_size"]: len(s.members) for s in seed}
    assert sizes == {"1": 1, "2": 2}
    # hogar de 1 miembro: un hogar por cada categoría de la dimensión persona
    size1_ages = {s.members[0].attributes["age"] for s in seed
                  if s.attributes["hh_size"] == "1"}
    assert size1_ages == {"young", "adult"}
    # hogares >= 2: perfiles homogéneos (todo young / todo adult) y mixto
    size2_profiles = {
        tuple(m.attributes["age"] for m in s.members)
        for s in seed if s.attributes["hh_size"] == "2"
    }
    assert ("young", "young") in size2_profiles
    assert ("adult", "adult") in size2_profiles
    assert any(set(profile) == {"young", "adult"}
               for profile in size2_profiles)
    # la semilla re-clasifica con los mismos matches (roundtrip del spec)
    inc = [
        any(d.matches(m.attributes.get(d.name)) for m in s.members)
        for s in seed
        for d in dims
        if d.table == "persons"
    ]
    assert all(inc)


def _binary_person_dims():
    def ident(categories):
        allowed = set(categories)

        def matches(value):
            label = str(value) if value is not None else None
            return label if label in allowed else None

        return matches

    return [
        DimensionSpec("hh_size", "households", ("1", "2", "3"),
                      ident(("1", "2", "3"))),
        DimensionSpec("employed", "persons", ("yes", "no"),
                      ident(("yes", "no"))),
        DimensionSpec("is_student", "persons", ("yes", "no"),
                      ident(("yes", "no"))),
    ]


def _binary_person_zone():
    return ControlZone(
        zone_id="T",
        total_households=6,
        marginals={
            "hh_size": {"1": 2, "2": 2, "3": 2},
            "employed": {"yes": 3, "no": 3},
            "is_student": {"yes": 3, "no": 3},
        },
    )


def test_degenerate_seed_breaks_person_dim_correlation_rng_none():
    """Dos dims binarias: perfiles + desfase evitan correlación perfecta."""
    dims = _binary_person_dims()
    zone = _binary_person_zone()
    seed = degenerate_seed([zone], dims)
    pairs = [
        (m.attributes["employed"], m.attributes["is_student"])
        for hh in seed for m in hh.members
    ]
    combos = set(pairs)
    assert combos == {
        ("yes", "yes"), ("yes", "no"),
        ("no", "yes"), ("no", "no"),
    }
    # para cada valor de employed aparecen ambos valores de is_student:
    # las dimensiones no están perfectamente correlacionadas
    for employed in ("yes", "no"):
        assert {student for emp, student in pairs if emp == employed} == {
            "yes", "no"}
    employed_counts = Counter(emp for emp, _ in pairs)
    student_counts = Counter(student for _, student in pairs)
    assert employed_counts != student_counts
    # determinista con rng=None
    seed2 = degenerate_seed([zone], dims)
    assert [
        (hh.hh_id, hh.attributes, [m.attributes for m in hh.members])
        for hh in seed
    ] == [
        (hh.hh_id, hh.attributes, [m.attributes for m in hh.members])
        for hh in seed2
    ]


def test_degenerate_seed_rng_fixed_is_reproducible():
    dims = _binary_person_dims()
    zone = _binary_person_zone()
    a = degenerate_seed([zone], dims, rng=random.Random(5))
    b = degenerate_seed([zone], dims, rng=random.Random(5))
    assert [
        (hh.hh_id, hh.attributes, [m.attributes for m in hh.members])
        for hh in a
    ] == [
        (hh.hh_id, hh.attributes, [m.attributes for m in hh.members])
        for hh in b
    ]


def test_synthesize_from_degenerate_seed_conserves_totals():
    dims = _tip_dims()
    zone = _tip_zone()
    seed = degenerate_seed([zone], dims)
    out = synthesize_zone(zone, seed, dims)
    assert len(out) == zone.total_households == 10
    assert {h.hh_id for h in out} == {f"T_hh{i}" for i in range(10)}
    # marginales alcanzables: la semilla degenerada cubre sus propias categorías
    weights, report = fit_ipu_report(seed, [zone], dims, max_iter=200, tol=1e-6)
    assert not [r for r in report if "celda vacía" in r]
    size_counts = {h.attributes["hh_size"]: 0 for h in out}
    for h in out:
        size_counts[h.attributes["hh_size"]] += 1
    assert size_counts == {"1": 5, "2": 5}


def test_degenerate_seed_filters_categories_without_data():
    dims = _tip_dims()
    zone = ControlZone(
        zone_id="T2",
        total_households=4,
        marginals={"hh_size": {"1": 2, "2": 2}, "age": {"young": 4}},
    )
    seed = degenerate_seed([zone], dims)
    # hh_size 3 sin datos en ninguna zona → no genera hogar tipológico
    assert all(s.attributes["hh_size"] != "3" for s in seed)
    assert {s.attributes["hh_size"] for s in seed} == {"1", "2"}
    # perfiles: size 1 (2 categorías) + size 2 (2 homogéneos + 1 mixto)
    assert len(seed) == 2 + 3


# --------------------------------------------------------------------------- validación

def test_ps_e001_negative_marginal():
    zone = ControlZone(
        zone_id="bad",
        total_households=10,
        marginals={"hh_size": {"1": -2}},
    )
    with pytest.raises(ValueError, match="PS-E001"):
        fit_ipu(_seed(), [zone], DIMS)
    with pytest.raises(ValueError, match="PS-E001"):
        synthesize_zone(zone, _seed(), DIMS)


def test_ps_e001_marginal_exceeds_total():
    zone = ControlZone(
        zone_id="bad",
        total_households=5,
        marginals={"hh_size": {"1": 7}},
    )
    with pytest.raises(ValueError, match="PS-E001"):
        fit_ipu(_seed(), [zone], DIMS)
    with pytest.raises(ValueError, match="PS-E001"):
        synthesize_zone(zone, _seed(), DIMS)


def test_ps_w011_sum_mismatch_warns():
    zone = ControlZone(
        zone_id="w",
        total_households=100,
        marginals={
            "hh_size": {"1": 30, "2": 30, "3": 30},  # Σ=90 ≠ 100 (> 2 %)
            "age": {"young": 50, "adult": 50},
        },
    )
    weights, report = fit_ipu_report(_seed(), [zone], DIMS)
    assert any("PS-W011" in r and "'hh_size'" in r for r in report)
    assert len(weights["w"]) == 5  # best effort igual devuelve pesos


def test_empty_cell_diagnostic_best_effort():
    # categoría del spec que ningún hogar semilla alcanza: celda vacía
    gap_dims = [
        DIMS[0],
        DimensionSpec(
            name="age",
            table="persons",
            categories=("young", "adult", "senior", "infant"),
            matches=lambda v: "infant"
            if v is not None and int(v) < 3
            else _age_match(v),
        ),
    ]
    zone2 = ControlZone(
        zone_id="gap",
        total_households=10,
        marginals={
            "hh_size": {"1": 5, "2": 5},
            "age": {"infant": 10},
        },
    )
    weights, report = fit_ipu_report(_seed(), [zone2], gap_dims)
    assert any("infant" in r and "inalcanzable" in r for r in report)
    assert len(weights["gap"]) == 5  # mejor esfuerzo


def test_negative_seed_weight_rejected():
    seed = _seed()
    seed[0].weight = -1.0
    with pytest.raises(ValueError, match="PS-E001"):
        fit_ipu(seed, ZONES, DIMS)


# --------------------------------------------------------------------------- CSV canónico

def test_write_canonical_csvs_roundtrip(tmp_path):
    out = synthesize_population(ZONES, _seed(), DIMS)
    persons = [m for h in out for m in h.members]
    hh_path, p_path = write_canonical_csvs(out, persons, str(tmp_path))

    sample = open(hh_path, encoding="utf-8").read(2048)
    dialect = csv.Sniffer().sniff(sample, delimiters=";")
    assert dialect.delimiter == ";"

    with open(hh_path, encoding="utf-8", newline="") as f:
        rows = list(csv.reader(f, dialect))
    assert rows[0][0:3] == ["household_id", "zone_id", "size"]
    assert "hh_size" in rows[0]
    assert len(rows) == len(out) + 1
    by_id = {h.hh_id: h for h in out}
    for row in rows[1:]:
        h = by_id[row[0]]
        assert row[1] == h.zone_id
        assert int(row[2]) == len(h.members)

    with open(p_path, encoding="utf-8", newline="") as f:
        prows = list(csv.reader(f, dialect))
    assert prows[0][0:2] == ["person_id", "household_id"]
    assert prows[0][2:4] == ["age", "sex"]
    assert len(prows) == len(persons) + 1
    hh_ids = {row[1] for row in prows[1:]}
    assert hh_ids == {h.hh_id for h in out}


# --------------------------------------------------------------------------- escala

def test_scale_200_zones_40_seed_households():
    dims = _tip_dims()
    seed = []
    for i in range(40):
        size = 1 + i % 5
        members = tuple(
            SeedPerson(
                attributes={
                    "age": ("young", "adult")[(i + j) % 2],
                    "sex": "M" if (i + j) % 2 else "F",
                }
            )
            for j in range(size)
        )
        seed.append(
            SeedHousehold(
                hh_id=f"s{i}",
                weight=1.0,
                members=members,
                attributes={"hh_size": str(size)},
            )
        )
    zones = [
        ControlZone(
            zone_id=f"z{k}",
            total_households=100 + k,
            marginals={
                "hh_size": {"1": 20 + k % 10, "2": 30, "3": 25, "4": 15, "5": 10},
                "age": {"young": 60, "adult": 40 + k % 10},
            },
        )
        for k in range(200)
    ]
    start = time.perf_counter()
    out = synthesize_population(zones, seed, dims)
    elapsed = time.perf_counter() - start
    assert sum(z.total_households for z in zones) == len(out)
    assert elapsed < 5.0


# --------------------------------------------------------------------------- review H4

def test_synthesize_output_hits_marginals():
    """El camino Newton→integerize→réplicas se ejercita de punta a punta: los
    marginales se verifican sobre la SALIDA sintética, no solo sobre pesos."""
    out = synthesize_zone(ZONES[0], _seed(), DIMS)
    assert len(out) == ZONES[0].total_households
    size_counts: dict[str, int] = {}
    age_counts: dict[str, int] = {}
    for h in out:
        size_counts[h.attributes["hh_size"]] = (
            size_counts.get(h.attributes["hh_size"], 0) + 1
        )
        seen: set[str] = set()
        for m in h.members:
            cat = DIMS[1].matches(m.attributes.get("age"))
            if cat is not None and cat not in seen:
                seen.add(cat)
                age_counts[cat] = age_counts.get(cat, 0) + 1
    for cat in ("1", "2", "3"):
        assert size_counts.get(cat, 0) == ZONES[0].marginals["hh_size"][cat]
    for cat in ("young", "adult", "senior"):
        assert age_counts.get(cat, 0) == ZONES[0].marginals["age"][cat]


def test_nonconvergence_reported_as_ps_w012():
    zone = ControlZone(
        zone_id="hard",
        total_households=100,
        marginals={
            "hh_size": {"1": 30, "2": 40, "3": 30},
            "age": {"young": 10, "adult": 80, "senior": 10},
        },
    )
    weights, rep = fit_ipu_report(_seed(), [zone], DIMS, max_iter=1, tol=1e-9)
    assert any("PS-W012" in r and "hard" in r and "residual" in r for r in rep)
    assert len(weights["hard"]) == 5  # best effort igual devuelve pesos


def _real_zone_820843322():
    def ident(categories):
        allowed = set(categories)

        def matches(value):
            label = str(value) if value is not None else None
            return label if label in allowed else None

        return matches

    dims = [
        DimensionSpec("hh_size", "households",
                      ("1", "2", "3", "4", "5", "6"), ident("123456")),
        DimensionSpec("employed", "persons", ("yes", "no"),
                      ident(("yes", "no"))),
        DimensionSpec("is_student", "persons", ("yes", "no"),
                      ident(("yes", "no"))),
    ]
    zone = ControlZone(
        zone_id="820843322",
        total_households=202,
        marginals={
            "hh_size": {"1": 39, "2": 47, "3": 37, "4": 38, "5": 28,
                        "6": 13},
            "employed": {"yes": 88, "no": 114},
            "is_student": {"yes": 133, "no": 69},
        },
    )
    return dims, zone


def _incidence_residual_abs(seed, weights, zone, dims):
    """Residual absoluto máximo (en hogares) de los marginales del IPU."""
    def in_category(hh, dim, cat):
        if dim.table == "households":
            return dim.matches(hh.attributes.get(dim.name)) == cat
        return any(dim.matches(m.attributes.get(dim.name)) == cat
                   for m in hh.members)

    worst = 0.0
    for dim in dims:
        for cat in dim.categories:
            target = zone.marginals.get(dim.name, {}).get(cat, 0)
            achieved = sum(
                weight for hh, weight in zip(seed, weights)
                if in_category(hh, dim, cat)
            )
            worst = max(worst, abs(achieved - target))
    return worst


def test_zona_real_820843322_converge_sin_residual_forzado():
    """Zona real: perfiles homogéneos/mixtos hacen alcanzables los marginales.

    Antes cada hogar size >= 2 aportaba a las 4 celdas binarias (mínimo
    forzado ≈ count(size >= 2) - marginal). Ahora el IPU converge de verdad.
    """
    dims, zone = _real_zone_820843322()
    seed = degenerate_seed([zone], dims)
    # hay perfiles por tamaño (49 hogares tipológicos: 1×4 + 5×9)
    assert len(seed) == 4 + 5 * 9 == 49
    weights, report = fit_ipu_report(
        seed, [zone], dims, max_iter=200, tol=1e-6)
    zone_weights = weights["820843322"]
    assert len(zone_weights) == len(seed)
    assert all(math.isfinite(w) and w >= 0.0 for w in zone_weights)
    assert not any("PS-W012" in r for r in report)
    # residual numérico real: umbral holgado pero muy lejos del mínimo forzado
    residual = _incidence_residual_abs(seed, zone_weights, zone, dims)
    assert residual < 0.5, f"residual de incidencia demasiado alto: {residual}"
    # integerize/synthesize_zone no revienta (sin nan hacia integerize)
    out = synthesize_zone(zone, seed, dims)
    assert len(out) == 202


def test_zona_real_820843322_produccion_sin_ps_w012():
    """Camino de producción: `synthesize_zone` (30, 1e-4) sin PS-W012.

    Mismos defaults que `synthesize_zone`; el residual absoluto medido en
    este fixture ronda 0.009 hogares, así que el umbral 0.05 es realista y
    deja margen sin aceptar el mínimo forzado anterior.
    """
    dims, zone = _real_zone_820843322()
    seed = degenerate_seed([zone], dims)
    weights, report = fit_ipu_report(seed, [zone], dims)
    assert not any("PS-W012" in r for r in report)
    residual = _incidence_residual_abs(
        seed, weights["820843322"], zone, dims)
    assert residual < 0.05, f"residual de producción alto: {residual}"
    synth_report: list[str] = []
    out = synthesize_zone(zone, seed, dims, report=synth_report)
    assert not any("PS-W012" in r for r in synth_report)
    assert len(out) == 202


def test_zona_real_820843322_integerize_conserva_total():
    dims, zone = _real_zone_820843322()
    seed = degenerate_seed([zone], dims)
    weights = fit_ipu(seed, [zone], dims, max_iter=200, tol=1e-6)
    counts = integerize(weights["820843322"], zone.total_households)
    assert len(counts) == len(seed)
    assert sum(counts) == zone.total_households == 202
    out = synthesize_zone(zone, seed, dims)
    assert len(out) == zone.total_households
    assert len({h.hh_id for h in out}) == zone.total_households


def test_degenerate_seed_zona_real_determinista():
    dims, zone = _real_zone_820843322()

    def dump(seed):
        return [
            (hh.hh_id, hh.attributes,
             [m.attributes for m in hh.members])
            for hh in seed
        ]

    assert dump(degenerate_seed([zone], dims)) == dump(
        degenerate_seed([zone], dims))
    assert dump(degenerate_seed([zone], dims, rng=random.Random(5))) == dump(
        degenerate_seed([zone], dims, rng=random.Random(5)))


def test_degenerate_seed_cap_incluye_perfiles_de_personas():
    def ident(value):
        return value

    dims = [
        DimensionSpec(
            "hh_size", "households",
            ("1", "2", "3", "4", "5", "6"),
            lambda v: v if v in {"1", "2", "3", "4", "5", "6"} else None),
        *[
            DimensionSpec(f"p{i}", "persons",
                          ("a", "b", "c", "d", "e"), ident)
            for i in range(5)
        ],
    ]
    zone = ControlZone(
        zone_id="T",
        total_households=6,
        marginals={"hh_size": {str(s): 1 for s in range(1, 7)}},
    )
    with pytest.raises(ValueError, match="MAX_SEED_COMBOS"):
        degenerate_seed([zone], dims)


def test_degenerate_seed_muchas_dims_bajo_cap_no_explota():
    def ident(value):
        return value

    dims = [
        DimensionSpec(
            "hh_size", "households",
            ("1", "2", "3", "4", "5", "6"),
            lambda v: v if v in {"1", "2", "3", "4", "5", "6"} else None),
        *[
            DimensionSpec(f"p{i}", "persons",
                          ("a", "b", "c", "d", "e"), ident)
            for i in range(3)
        ],
    ]
    zone = ControlZone(
        zone_id="T",
        total_households=6,
        marginals={"hh_size": {str(s): 1 for s in range(1, 7)}},
    )
    seed = degenerate_seed([zone], dims)
    # 1 cat de hogar size 1: 5³; 5 tamaños >=2: 6³ cada uno
    assert len(seed) == 5 ** 3 + 5 * 6 ** 3
    assert len(seed) <= MAX_SEED_COMBOS


def test_negative_seed_weight_rejected_by_synthesize():
    seed = _seed()
    seed[2].weight = -0.5
    with pytest.raises(ValueError, match="PS-E001"):
        synthesize_zone(ZONES[0], seed, DIMS)
    with pytest.raises(ValueError, match="PS-E001"):
        synthesize_population(ZONES, seed, DIMS)
    seed[2].weight = float("nan")
    with pytest.raises(ValueError, match="PS-E001"):
        fit_ipu_report(seed, ZONES, DIMS)


def test_integerize_rejects_bad_weights():
    with pytest.raises(ValueError, match="peso inválido"):
        integerize([1.0, -2.0], 10)
    with pytest.raises(ValueError, match="peso inválido"):
        integerize([1.0, float("inf")], 10)
    with pytest.raises(ValueError, match="peso inválido"):
        integerize([float("nan")], 10)
    with pytest.raises(ValueError, match="vacía"):
        integerize([], 10)


def test_degenerate_matches_must_be_idempotent():
    dims = [
        DimensionSpec(
            name="hh_size",
            table="households",
            categories=("1", "2"),
            matches=lambda v: str(int(v) * 2) if isinstance(v, str) and v.isdigit() else v,
        ),
    ]
    with pytest.raises(ValueError, match="idempotente"):
        degenerate_seed([_tip_zone()], dims)
    # matches tipo _age_match (parsea y clasifica) también viola el contrato
    dims2 = [
        DimensionSpec(
            name="age",
            table="persons",
            categories=("young", "adult"),
            matches=_age_match,
        ),
    ]
    with pytest.raises(ValueError, match="idempotente"):
        degenerate_seed([_tip_zone()], dims2)


def test_degenerate_combos_cap():
    dims = [
        DimensionSpec(
            name=f"d{i}",
            table="households",
            categories=tuple(f"c{j}" for j in range(25)),
            matches=lambda v: v,
        )
        for i in range(3)
    ]  # 25³ = 15625 > MAX_SEED_COMBOS
    with pytest.raises(ValueError, match="MAX_SEED_COMBOS"):
        degenerate_seed([_tip_zone()], dims)
    assert MAX_SEED_COMBOS == 10_000


def test_degenerate_size_numeric_only():
    dims = [
        DimensionSpec(
            name="hh_size",
            table="households",
            categories=("2", "x"),
            matches=lambda v: v if v in {"2", "x"} else None,
        ),
    ]
    zone = ControlZone(
        zone_id="T", total_households=10, marginals={"hh_size": {"2": 5, "x": 5}}
    )
    seed = degenerate_seed([zone], dims)
    sizes = {s.attributes["hh_size"]: len(s.members) for s in seed}
    assert sizes == {"2": 2, "x": 1}  # "x" no numérico → 1 miembro


def test_degenerate_skips_empty_categories():
    dims = [
        DimensionSpec(
            name="hh_size",
            table="households",
            categories=("1", "2"),
            matches=lambda v: v if v in {"1", "2"} else None,
        ),
        DimensionSpec(name="vacio", table="households", categories=(), matches=lambda v: None),
        DimensionSpec(name="edad", table="persons", categories=(), matches=lambda v: None),
    ]
    zone = ControlZone(
        zone_id="T", total_households=4, marginals={"hh_size": {"1": 2, "2": 2}}
    )
    seed = degenerate_seed([zone], dims)
    assert len(seed) == 2
    assert all(s.members[0].attributes == {} for s in seed)  # dim personas vacía
    # sin dimensiones de hogar con categorías → error accionable
    with pytest.raises(ValueError, match="combinaciones"):
        degenerate_seed(
            [zone],
            [DimensionSpec(name="vacio", table="households", categories=(), matches=lambda v: None)],
        )


def test_seed_household_without_members(tmp_path):
    seed = _seed()
    seed.append(SeedHousehold(hh_id="h0", weight=1.0, members=(), attributes={"hh_size": "0"}))
    zone = ControlZone(
        zone_id="A",
        total_households=101,
        marginals={
            "hh_size": {"1": 10, "2": 50, "3": 40},
            "age": {"young": 80, "adult": 20, "senior": 70},
        },
    )
    out = synthesize_zone(zone, seed, DIMS)
    assert any(len(h.members) == 0 for h in out)  # h0 es 0-miembros
    persons = [m for h in out for m in h.members]
    hh_path, _ = write_canonical_csvs(out, persons, str(tmp_path))
    rows = list(csv.reader(open(hh_path, encoding="utf-8"), delimiter=";"))
    assert any(row[0].startswith("A_hh") and row[2] == "0" for row in rows[1:])


def test_person_without_incidence_is_fine():
    seed = _seed()
    # hogar cuyo único miembro no clasifica en ninguna categoría de edad
    hh = SeedHousehold(
        hh_id="hx",
        weight=1.0,
        members=(SeedPerson(attributes={"sex": "F"}),),
        attributes={"hh_size": "1"},
    )
    seed[0] = hh  # misma incidence de hh_size 1 que h1
    # h1 ya no aporta a ninguna categoría de edad: young y senior quedan en 70
    zone = ControlZone(
        zone_id="A",
        total_households=100,
        marginals={
            "hh_size": {"1": 10, "2": 50, "3": 40},
            "age": {"young": 70, "adult": 20, "senior": 70},
        },
    )
    report: list[str] = []
    out = synthesize_zone(zone, seed, DIMS, report=report)
    assert len(out) == 100
    assert not any("PS-E001" in r or "PS-W012" in r for r in report)
    # el hogar sin incidence igual se replica según su dimensión de hogar
    assert sum(1 for h in out if h.attributes["hh_size"] == "1") == 10


def test_person_marginal_above_total_is_allowed():
    zone = ControlZone(
        zone_id="A",
        total_households=100,
        marginals={
            "hh_size": {"1": 10, "2": 50, "3": 40},
            "age": {"young": 150, "adult": 20, "senior": 70},
        },
    )
    weights, rep = fit_ipu_report(_seed(), [zone], DIMS)  # no levanta PS-E001
    assert len(weights["A"]) == 5
    assert not any("PS-E001" in r for r in rep)


def test_w011_exact_boundary():
    base = {"hh_size": {"1": 10, "2": 50, "3": 40}, "age": {}}
    # Σ = 98 con total 100: desvío exactamente 2 % → NO advierte
    zone_ok = ControlZone(
        zone_id="ok", total_households=100, marginals={"hh_size": {"1": 8, "2": 50, "3": 40}, "age": {}}
    )
    _, rep_ok = fit_ipu_report(_seed(), [zone_ok], DIMS)
    assert not any("PS-W011" in r for r in rep_ok)
    # Σ = 97: desvío 3 % → advierte
    zone_bad = ControlZone(
        zone_id="bad", total_households=100, marginals={"hh_size": {"1": 7, "2": 50, "3": 40}, "age": {}}
    )
    _, rep_bad = fit_ipu_report(_seed(), [zone_bad], DIMS)
    assert any("PS-W011" in r for r in rep_bad)


def test_csv_semicolon_in_attribute(tmp_path):
    hh = SyntheticHousehold(
        hh_id="z_hh0",
        zone_id="z",
        members=[],
        attributes={"hh_size": "1", "nota": "a;b;c"},
    )
    p = SyntheticPerson(
        person_id="z_hh0_p0", household_id="z_hh0", attributes={"age": "40", "sex": "F"}
    )
    hh_path, p_path = write_canonical_csvs([hh], [p], str(tmp_path))
    rows = list(csv.reader(open(hh_path, encoding="utf-8"), delimiter=";"))
    assert rows[1][-1] == "a;b;c"  # comillas del csv preservan el valor
    prows = list(csv.reader(open(p_path, encoding="utf-8"), delimiter=";"))
    assert prows[1] == ["z_hh0_p0", "z_hh0", "40", "F"]


def test_csv_reserved_collision_rejected(tmp_path):
    hh_bad = SyntheticHousehold(
        hh_id="z_hh0", zone_id="z", members=[], attributes={"size": "3"}
    )
    with pytest.raises(ValueError, match="colisión"):
        write_canonical_csvs([hh_bad], [], str(tmp_path))
    p_bad = SyntheticPerson(
        person_id="p1", household_id="z_hh0", attributes={"household_id": "otro"}
    )
    hh_ok = SyntheticHousehold(
        hh_id="z_hh0", zone_id="z", members=[], attributes={"hh_size": "1"}
    )
    with pytest.raises(ValueError, match="colisión"):
        write_canonical_csvs([hh_ok], [p_bad], str(tmp_path))


def test_csv_age_sex_columns_always_present(tmp_path):
    hh = SyntheticHousehold(
        hh_id="z_hh0", zone_id="z", members=[], attributes={"hh_size": "1"}
    )
    p = SyntheticPerson(
        person_id="z_hh0_p0", household_id="z_hh0", attributes={"ingreso": "100"}
    )
    _, p_path = write_canonical_csvs([hh], [p], str(tmp_path))
    prows = list(csv.reader(open(p_path, encoding="utf-8"), delimiter=";"))
    assert prows[0][:4] == ["person_id", "household_id", "age", "sex"]
    assert prows[1] == ["z_hh0_p0", "z_hh0", "", "", "100"]


def test_determinism_invariant_to_pythonhashseed(tmp_path):
    src = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
    script = """
import sys
sys.path.insert(0, sys.argv[1])
from matsimkit.population_synth import (
    ControlZone, DimensionSpec, degenerate_seed, synthesize_population,
    write_canonical_csvs,
)
dims = [
    DimensionSpec("hh_size", "households", ("1", "2", "3"),
                  lambda v: v if v in {"1", "2", "3"} else None),
    DimensionSpec("edad", "persons", ("joven", "adulto", "mayor"),
                  lambda v: v if v in {"joven", "adulto", "mayor"} else None),
]
zone = ControlZone("T", 30, {"hh_size": {"1": 10, "2": 10, "3": 10},
                             "edad": {"joven": 20, "adulto": 15, "mayor": 10}})
seed = degenerate_seed([zone], dims)
out = synthesize_population([zone], seed, dims)
persons = [m for h in out for m in h.members]
hh_path, p_path = write_canonical_csvs(out, persons, sys.argv[2])
print(open(hh_path, encoding="utf-8").read())
print(open(p_path, encoding="utf-8").read())
"""
    import os as _os
    import subprocess
    import sys as _sys

    outputs = []
    for hashseed in ("0", "42"):
        env = {**_os.environ, "PYTHONHASHSEED": hashseed}
        res = subprocess.run(
            [_sys.executable, "-c", script, src, str(tmp_path)],
            env=env, capture_output=True, text=True, timeout=60,
        )
        assert res.returncode == 0, res.stderr
        outputs.append(res.stdout)
    assert outputs[0] == outputs[1]


def test_rake_fallback_precomputes_affected_incidence_once():
    """La caída al IPF clásico precalcula la incidencia celda→hogares UNA vez
    fuera del bucle (misma salida, menos trabajo por pasada)."""
    from matsimkit.population_synth import _rake

    class _CountingDict(dict):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.lookups = 0

        def __contains__(self, key):
            self.lookups += 1
            return super().__contains__(key)

    # Sistema inconsistente: el dual de Newton no converge y cae al IPF;
    # con max_iter=2 el IPF hace 2 pasadas sobre las 2 celdas y 2 hogares.
    incidence = [_CountingDict({0: 1, 1: 1}), _CountingDict({0: 1})]
    active = [(0, 1), (1, 10)]
    weights = [1.0, 1.0]
    ok = _rake(active, incidence, weights, max_iter=2, tol=1e-4)
    assert ok is False
    assert all(math.isfinite(w) for w in weights)
    # Precomputado: 2 celdas × 2 hogares = 4 chequeos (el bucle viejo hacía
    # el mismo chequeo en cada pasada IPF: 2 pasadas × 2 × 2 = 8).
    assert sum(d.lookups for d in incidence) == 4
