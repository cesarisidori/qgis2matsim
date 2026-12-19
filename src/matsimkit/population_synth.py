"""Síntesis de población por IPU puro — Hito H4, camino B del diseño híbrido
(`docs/hybrid-population-design.md` §2.2 y §4).

100 % stdlib, sin `qgis`/PyQt (invariante de `src/matsimkit/`); sin dependencias
nuevas (el IPU corre sobre listas/dicts: los controles por radio son pequeños;
`scipy` no hace falta — mismo criterio que `graph.py`).

Modelo de datos
---------------
- `ControlZone`: controles de un radio censal. Los marginales se expresan en
  **unidades de hogar** (incidencia a nivel hogar, criterio GROUP_BY_INCIDENCE
  de PopulationSim): el marginal de una categoría de personas es la cantidad de
  hogares que contienen al menos una persona de esa categoría, y el de una
  dimensión de hogares la cantidad de hogares de esa categoría.
- `DimensionSpec`: una dimensión de control (`table` = `"households"` aplica
  `matches` sobre `SeedHousehold.attributes`; `"persons"` la aplica sobre cada
  miembro y la incidencia del hogar es binaria: 1 si algún miembro cae en la
  categoría).
- `SeedPerson` / `SeedHousehold`: microdatos semilla (EPH/censo o semilla
  degenerada de `degenerate_seed`).
- `SyntheticPerson` / `SyntheticHousehold`: salida sintética.

Diagnósticos
------------
- `PS-E001` (dureza, `ValueError`): `total_households` negativo, marginal
  negativo o marginal que excede `total_households` (imposible con incidencia
  binaria: no puede haber más hogares en una categoría que hogares en la zona).
- `PS-W011` (aviso en el reporte): Σ categorías de una dimensión ≠
  `total_households` más allá del 2 % — el IPU lo relaja con pérdida de ajuste.
- `PS-W012` (aviso en el reporte): el IPU no convergió en `max_iter`
  iteraciones; se devuelve el mejor esfuerzo y el reporte incluye el residual
  final.
- Celda vacía (categoría con marginal > 0 y sin ninguna incidencia en la
  semilla): el marginal es inalcanzable; el IPU devuelve su mejor esfuerzo y el
  reporte lo lista (`fit_ipu_report` / `synthesize_zone(..., report=...)`).

Contrato con H3/H5 (decisión del integrador, 2026-12-18)
--------------------------------------------------------
- `PersonDraft` vive en `activity_assignment.py` (H3). H4 NO lo importa. El
  puente es el CSV canónico, y H3 agrega `load_households_csv(hh_csv,
  persons_csv) -> dict[str, list[PersonDraft]]` leyendo
  `synthetic_households.csv`/`synthetic_persons.csv` (salida de H4),
  derivando los campos de `PersonDraft` con convenciones DOCUMENTADAS:
  `age` parseado a int (error si no es un string entero), `employed` =
  atributo "employed" en {"yes", "true", "1"}, `is_student` igual,
  `sex` pasa tal cual, y los atributos extra quedan en un dict
  `draft_attributes` (campo nuevo de `PersonDraft`) para que H5 los emita
  al `population.xml`.
- H4 garantiza que su CSV soporta ese puente: `SyntheticPerson.attributes`
  lleva `employed`/`is_student` cuando la semilla o las dimensiones los
  proveen; `degenerate_seed` escribe solo ETIQUETAS de categoría por
  dimensión (los consumidores que necesitan enteros deben mapear). Pipeline
  por defecto que H5 conecta: `degenerate_seed` → `synthesize_population`
  → `write_canonical_csvs` → `load_households_csv` → `assign_destinations`.
- Este módulo no importa `activity_assignment` (sin acoplamiento): el CSV
  es el puente.
"""
from __future__ import annotations

import csv
import itertools
import math
import os
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

# --------------------------------------------------------------------------- datos

@dataclass(frozen=True)
class ControlZone:
    """Controles de una zona (radio censal). Ver docstring del módulo para las
    unidades de los marginales (hogares, no personas)."""

    zone_id: str
    total_households: int
    marginals: dict[str, dict[str, int]]


@dataclass(frozen=True)
class DimensionSpec:
    """Dimensión de control. `matches` mapea el valor semilla (atributo de
    hogar si `table == "households"`, atributo de persona si `"persons"`) a una
    categoría de `categories`, o `None` si no clasifica."""

    name: str
    table: str  # "households" | "persons"
    categories: tuple[str, ...]
    matches: Callable[[Any], str | None]


@dataclass(frozen=True)
class SeedPerson:
    attributes: dict[str, str]


@dataclass
class SeedHousehold:
    hh_id: str
    weight: float
    members: tuple[SeedPerson, ...]
    attributes: dict[str, str]


@dataclass(frozen=True)
class SyntheticPerson:
    person_id: str
    household_id: str
    attributes: dict[str, str]


@dataclass(frozen=True)
class SyntheticHousehold:
    hh_id: str
    zone_id: str
    members: list[SyntheticPerson]
    attributes: dict[str, str]


# --------------------------------------------------------------------------- validación

_W011_TOLERANCE = 0.02  # PS-W011: 2 % de desvío entre Σ categorías y el total


def _validate_zone(
    zone: ControlZone, dims: Sequence[DimensionSpec] = ()
) -> list[str]:
    """Chequeos PS-E001/PS-W011 de una zona. PS-E001 levanta `ValueError`;
    PS-W011 devuelve la lista de avisos.

    Los chequeos de techo (marginal ≤ total_households) y de suma (Σ categorías
    == total) aplican a las dimensiones de HOGAR; los marginales de dimensiones
    de PERSONAS (incidencia: hogares con ≥ 1 miembro de la categoría) pueden
    legítimamente sumar más que el total (un hogar cuenta en varias categorías)
    y solo se chequea que no sean negativos."""
    household_dims = {d.name for d in dims if d.table == "households"}
    warnings_out: list[str] = []
    if zone.total_households < 0:
        raise ValueError(
            f"PS-E001: zona '{zone.zone_id}': total_households negativo "
            f"({zone.total_households})."
        )
    for dim_name, cats in zone.marginals.items():
        for cat, count in cats.items():
            if count < 0:
                raise ValueError(
                    f"PS-E001: zona '{zone.zone_id}': marginal negativo en "
                    f"{dim_name}/{cat} ({count})."
                )
            if (
                count > zone.total_households
                and (not dims or dim_name in household_dims)
            ):
                raise ValueError(
                    f"PS-E001: zona '{zone.zone_id}': marginal de {dim_name}/{cat} "
                    f"({count}) excede total_households ({zone.total_households}); "
                    "los marginales se expresan en hogares (incidencia a nivel "
                    "hogar), no en personas."
                )
        if dims and dim_name not in household_dims:
            continue  # dimensión de personas: sin invariante de suma
        total_cats = sum(cats.get(c, 0) for c in cats)
        if (
            zone.total_households > 0
            and abs(total_cats - zone.total_households)
            > _W011_TOLERANCE * zone.total_households
        ):
            warnings_out.append(
                f"PS-W011: zona '{zone.zone_id}': Σ marginales de '{dim_name}' "
                f"({total_cats}) ≠ total_households ({zone.total_households}); "
                "el IPU relaja con pérdida de ajuste."
            )
    return warnings_out


# --------------------------------------------------------------------------- IPU

def _household_incidence(
    seed: Sequence[SeedHousehold], dims: Sequence[DimensionSpec]
) -> list[dict[int, int]]:
    """Incidencia binaria hogar→celda: `cells[(dim_idx, cat_idx)]`.

    Devuelve, por hogar, el dict {índice_de_celda: 1} de las categorías a las
    que aporta (1 para dimensión de hogar cuyo `matches` cae en la categoría;
    1 para dimensión de personas si ALGÚN miembro cae en ella).
    """
    offsets: list[int] = []
    total = 0
    for dim in dims:
        offsets.append(total)
        total += len(dim.categories)

    incidence: list[dict[int, int]] = []
    for hh in seed:
        cells: dict[int, int] = {}
        for di, dim in enumerate(dims):
            if dim.table == "households":
                cat = dim.matches(hh.attributes.get(dim.name))
                if cat is not None:
                    try:
                        ci = dim.categories.index(cat)
                    except ValueError:
                        continue  # categoría fuera del spec: no aporta
                    cells[offsets[di] + ci] = 1
            else:
                values = [m.attributes.get(dim.name) for m in hh.members]
                cats = {dim.matches(v) for v in values}
                cats.discard(None)
                for cat in sorted(cats):  # type: ignore[arg-type]
                    # orden determinista (independiente de PYTHONHASHSEED)
                    try:
                        ci = dim.categories.index(cat)
                    except ValueError:
                        continue
                    cells[offsets[di] + ci] = 1
        incidence.append(cells)
    return incidence


def _validate_seed(seed: Sequence[SeedHousehold]) -> None:
    """Validación compartida de la semilla (PS-E001). La llaman
    `fit_ipu_report`, `synthesize_zone` y `synthesize_population`."""
    for hh in seed:
        if hh.weight < 0 or not math.isfinite(hh.weight):
            raise ValueError(
                f"PS-E001: hogar semilla '{hh.hh_id}' con peso inválido "
                f"({hh.weight}); debe ser ≥ 0 y finito."
            )


def _fit_zone(
    zone: ControlZone,
    seed: Sequence[SeedHousehold],
    incidence: Sequence[dict[int, int]],
    dims: Sequence[DimensionSpec],
    *,
    max_iter: int,
    tol: float,
) -> tuple[list[float], list[str]]:
    """IPU de una zona: pesos ajustados + reporte (PS-W011, celdas vacías)."""
    report = _validate_zone(zone, dims)
    weights = [max(hh.weight, 0.0) for hh in seed]
    initial_weights = list(weights)

    # offsets acumulados de celda, mismos que _household_incidence
    offsets: list[int] = []
    acc = 0
    for dim in dims:
        offsets.append(acc)
        acc += len(dim.categories)
    targets: list[tuple[int, int, str, int]] = []  # (celda, di, cat, target)
    for di, dim in enumerate(dims):
        marg = zone.marginals.get(dim.name, {})
        for ci, cat in enumerate(dim.categories):
            t = marg.get(cat, 0)
            if t > 0:
                targets.append((offsets[di] + ci, di, cat, t))

    if not targets or not any(weights):
        return weights, report

    # Celdas vacías (sin ninguna incidencia en la semilla): marginales
    # inalcanzables, se reportan una vez y se excluyen del ajuste.
    active: list[tuple[int, int]] = []  # (celda, target)
    uncovered: list[tuple[str, str, int]] = []
    for cell, di, cat, t in targets:
        if any(cell in cells for cells in incidence):
            active.append((cell, t))
        else:
            uncovered.append((dims[di].name, cat, t))
    if uncovered:
        for dim_name, cat, t in uncovered:
            report.append(
                f"celda vacía: la categoría '{dim_name}/{cat}' (marginal {t}) "
                f"no tiene incidencia en la semilla de la zona "
                f"'{zone.zone_id}': marginal inalcanzable, mejor esfuerzo."
            )

    if not _rake(active, incidence, weights, max_iter=max_iter, tol=tol):
        # PS-W012: sin convergencia, reportar el residual final del ajuste
        residual = 0.0
        for cell, t in active:
            denom = 0.0
            for i, own in enumerate(incidence):
                if cell in own:
                    denom += weights[i]
            rel = abs(denom - t) / max(t, 1)
            if rel > residual:
                residual = rel
        report.append(
            f"PS-W012: zona '{zone.zone_id}': el IPU no convergió en "
            f"{max_iter} iteraciones (residual máximo {residual:.1%} sobre "
            "los marginales); se usa el mejor esfuerzo."
        )
    # Red de seguridad: nunca devolver pesos no finitos hacia `integerize`.
    if not all(math.isfinite(x) for x in weights):
        weights = list(initial_weights)
        report.append(
            f"PS-W012: zona '{zone.zone_id}': el IPU produjo pesos no "
            "finitos; se usan los pesos iniciales de la semilla (mejor "
            "esfuerzo)."
        )
    return weights, report


def _gauss_solve(matrix: list[list[float]], rhs: list[float]) -> list[float] | None:
    """Eliminación gaussiana con pivoteo parcial; None si es singular."""
    n = len(rhs)
    a = [row[:] + [rhs[i]] for i, row in enumerate(matrix)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(a[r][col]))
        if abs(a[piv][col]) < 1e-300:
            return None
        a[col], a[piv] = a[piv], a[col]
        inv = 1.0 / a[col][col]
        for r in range(col + 1, n):
            f = a[r][col] * inv
            if f:
                for c in range(col, n + 1):
                    a[r][c] -= f * a[col][c]
    x = [0.0] * n
    for r in range(n - 1, -1, -1):
        s = a[r][n] - sum(a[r][c] * x[c] for c in range(r + 1, n))
        x[r] = s / a[r][r]
    return x


def _rake(
    active: list[tuple[int, int]],
    incidence: Sequence[dict[int, int]],
    weights: list[float],
    *,
    max_iter: int,
    tol: float,
) -> bool:
    """Raking de máxima entropía por dual de Newton (Pureto, stdlib).

    Minimiza Σ w_i·(ln(w_i/w0_i) − 1) + w0_i sujeto a Σ w·b = t (los pases
    secuenciales clásicos de IPF pueden estancarse en un punto espurio con
    márgenes solapados; el dual de Newton converge siempre que el sistema sea
    consistente y da el mejor esfuerzo si no). Devuelve True si convergió.
    """
    cells = [cell for cell, _ in active]
    targets = [float(t) for _, t in active]
    m = len(cells)
    cell_index = {c: k for k, c in enumerate(cells)}
    scale = max(targets) if targets else 1.0
    # incidencia por hogar restringida a las celdas activas de esta zona
    own_by_hh: list[list[int]] = [
        [cell_index[c] for c in own if c in cell_index] for own in incidence
    ]
    # entradas no finitas/negativas no deben propagarse (contrato: _rake
    # jamás deja pesos no finitos)
    for i, wi in enumerate(weights):
        if not math.isfinite(wi) or wi < 0.0:
            weights[i] = 0.0
    lam = [0.0] * m
    exps = [0.0] * len(weights)  # E_i = Σ_k λ_k·b_ik
    w = weights[:]  # w_i = w0_i·e^{E_i}
    n_hh = len(weights)
    prev_gmax = None
    stalled = 0

    for _ in range(max_iter):
        grad = [targets[k] for k in range(m)]
        for i in range(n_hh):
            wi = w[i]
            for k in own_by_hh[i]:
                grad[k] -= wi
        gmax = max((abs(g) for g in grad), default=0.0)
        if gmax / scale < tol:
            if all(math.isfinite(x) for x in w):
                weights[:] = w  # nunca devolver pesos desactualizados
                return True
            return False
        # Sistema inconsistente: el dual puede bajar en una dirección con
        # pendiente lineal constante mientras los pesos colapsan a 0. F
        # decrece estrictamente, pero el gradiente se estanca; cortar antes
        # de que los exponentes subdesborden evita λ sin cota y deja el
        # mejor esfuerzo al IPF.
        if prev_gmax is not None:
            if gmax >= prev_gmax * (1.0 - 1e-3):
                stalled += 1
                if stalled >= 3:
                    break
            else:
                stalled = 0
        prev_gmax = gmax
        hess = [[0.0] * m for _ in range(m)]
        for i in range(n_hh):
            wi = w[i]
            for k in own_by_hh[i]:
                hk = hess[k]
                for l in own_by_hh[i]:
                    hk[l] += wi
        # El hessiano puede ser singular (más celdas que hogares): damping LM
        # creciente hasta obtener un paso finito aceptado por la búsqueda.
        trace = sum(hess[k][k] for k in range(m)) / m
        delta = max(trace, 1.0) * 1e-8
        step = None
        for _ in range(12):
            damped = [row[:] for row in hess]
            for k in range(m):
                damped[k][k] += delta
            # dirección de descenso de F: d = −H⁻¹∇F, con ∇F = −grad
            step = _gauss_solve(damped, [g for g in grad])
            if step is not None and max(abs(s) for s in step) <= 1e3:
                break
            delta *= 10.0
        candidates = [step] if step is not None else []
        if gmax > 0.0:
            # descenso por gradiente como red de seguridad del paso Newton
            candidates.append([g / gmax for g in grad])
        # búsqueda lineal sobre F(λ) = −λ·t + Σ w0_i·(e^{E_i} − 1) con
        # exponentes incrementales:
        #   F(λ+αd) = F(λ) − α·(d·t) + Σ_i w0_i·(e^{E_i+α·dE_i} − e^{E_i})
        base = -sum(lam[k] * targets[k] for k in range(m)) + sum(
            weights[i] * (math.exp(e) - 1.0) if e < 700.0 else math.inf
            for i, e in enumerate(exps)
        )
        improved = False
        for cand in candidates:
            lin = sum(cand[k] * targets[k] for k in range(m))
            dexp = [sum(cand[k] for k in ks) for ks in own_by_hh]
            alpha = 1.0
            while alpha > 1e-8:
                f_new = base - alpha * lin
                ok = math.isfinite(f_new)
                if ok:
                    for i in range(n_hh):
                        e = exps[i] + alpha * dexp[i]
                        if e >= 700.0:
                            ok = False
                            break
                        f_new += weights[i] * (math.exp(e) - math.exp(exps[i]))
                # Fix A: SOLO descenso estricto. Aceptar igualdad permite
                # que un sistema de rango deficiente "avance" con dirección
                # nula (λ crece sin acotar y F no baja).
                threshold = base - max(1e-12, abs(base) * 1e-15)
                if ok and f_new <= threshold:
                    lam = [lam[k] + alpha * cand[k] for k in range(m)]
                    for i in range(n_hh):
                        exps[i] += alpha * dexp[i]
                        w[i] = weights[i] * math.exp(exps[i])
                    improved = True
                    break
                alpha *= 0.5
            if improved:
                break
        if not improved:
            break
    if all(math.isfinite(x) for x in w):
        weights[:] = w
    else:
        return False  # λ divergió (sistema inconsistente): sin mezclar estados
    # respaldo de mejor esfuerzo: pases secuenciales clásicos de IPF.
    # Cada paso valida denominador/ratio y revierte la celda si alguna
    # multiplicación deja un peso no finito (p. ej. inf * 0 = nan).
    # La incidencia hogar→celdas no cambia entre pases: se precalcula UNA
    # vez fuera del bucle (misma lista de afectados, salida idéntica).
    affected_by_cell = [
        [i for i, own in enumerate(incidence) if cell in own]
        for cell, _t in active
    ]
    for _ in range(max_iter):
        max_rel_err = 0.0
        for (cell, t), affected in zip(active, affected_by_cell):
            denom = sum(weights[i] for i in affected)
            if not math.isfinite(denom) or denom <= 0.0:
                max_rel_err = float("inf")
                continue
            rel = abs(denom - t) / max(t, 1)
            if rel > max_rel_err:
                max_rel_err = rel
            ratio = t / denom
            if not math.isfinite(ratio) or ratio < 0.0:
                continue
            new_values = [weights[i] * ratio for i in affected]
            if not all(math.isfinite(v) for v in new_values):
                continue  # revertir la multiplicación de esta celda
            for i, value in zip(affected, new_values):
                weights[i] = value
        if max_rel_err < tol:
            return True
    return False


def fit_ipu(
    seed: Sequence[SeedHousehold],
    zones: Sequence[ControlZone],
    dims: Sequence[DimensionSpec],
    *,
    max_iter: int = 30,
    tol: float = 1e-4,
) -> dict[str, list[float]]:
    """IPU por zona: `{zone_id: [peso ajustado por hogar semilla]}`.

    Los pesos se devuelven en el orden de `seed`. Zonas con controles triviales
    devuelven los pesos de semilla sin ajustar. Ver docstring del módulo para
    unidades, códigos PS-E/PS-W y celdas vacías.
    """
    weights, _ = fit_ipu_report(
        seed, zones, dims, max_iter=max_iter, tol=tol
    )
    return weights


def fit_ipu_report(
    seed: Sequence[SeedHousehold],
    zones: Sequence[ControlZone],
    dims: Sequence[DimensionSpec],
    *,
    max_iter: int = 30,
    tol: float = 1e-4,
) -> tuple[dict[str, list[float]], list[str]]:
    """Igual que `fit_ipu` pero devolviendo también el reporte de diagnósticos
    (PS-W011 + celdas vacías) agregado de todas las zonas."""
    _validate_seed(seed)
    incidence = _household_incidence(seed, dims)
    weights_by_zone: dict[str, list[float]] = {}
    report: list[str] = []
    for zone in zones:
        w, rep = _fit_zone(
            zone, seed, incidence, dims, max_iter=max_iter, tol=tol
        )
        weights_by_zone[zone.zone_id] = w
        report.extend(rep)
    return weights_by_zone, report


# --------------------------------------------------------------------------- integerización

def integerize(
    weights: Sequence[float], target: int, *, rng=None
) -> list[int]:
    """Peso → nº de réplicas por hogar semilla (método de restos mayores).

    Conserva EXACTAMENTE `target` réplicas en total (Σ réplicas == target).
    Con `rng=None` es determinista: los empates de resto se resuelven por orden
    de índice; con `rng`, los empates se resuelven en orden aleatorio.
    """
    n = len(weights)
    if n == 0:
        raise ValueError(
            "integerize: lista de pesos vacía; no hay hogares que réplicar."
        )
    for i, wi in enumerate(weights):
        if wi < 0 or not math.isfinite(wi):
            raise ValueError(
                f"integerize: peso inválido en posición {i} ({wi}); "
                "debe ser ≥ 0 y finito."
            )
    if target <= 0:
        return [0] * n
    total = sum(weights)
    if total <= 0:
        raw = [target / n] * n
    else:
        scale = target / total
        raw = [w * scale for w in weights]
    counts = [int(x) for x in raw]  # piso; los pesos son ≥ 0
    deficit = target - sum(counts)
    if deficit > 0:
        # reparto mayoritario primero, luego restos mayores por orden (o al
        # azar con rng); soporta deficit > n (targets chicos, pesos chicos)
        base, extra = divmod(deficit, n)
        if base:
            for i in range(n):
                counts[i] += base
        order = list(range(n))
        if rng is not None:
            rng.shuffle(order)
        remainders = sorted(order, key=lambda i: (-(raw[i] - counts[i]),))
        for i in remainders[:extra]:
            counts[i] += 1
    return counts


# --------------------------------------------------------------------------- síntesis

def synthesize_zone(
    zone: ControlZone,
    seed: Sequence[SeedHousehold],
    dims: Sequence[DimensionSpec],
    *,
    rng=None,
    report: list[str] | None = None,
) -> list[SyntheticHousehold]:
    """Sintetiza los hogares de una zona: IPU + integerización + réplicas.

    Los ids sintéticos son deterministas: `{zone_id}_hh{i}` con personas
    `{hh_id}_p{j}`. Si se pasa `report` (lista), se le agregan los diagnósticos
    del ajuste (PS-W011, PS-W012, celdas vacías).
    """
    _validate_seed(seed)
    incidence = _household_incidence(seed, dims)
    weights, rep = _fit_zone(
        zone, seed, incidence, dims, max_iter=30, tol=1e-4
    )
    if report is not None:
        report.extend(rep)
    counts = integerize(weights, zone.total_households, rng=rng)

    out: list[SyntheticHousehold] = []
    i = 0
    for hh, count in zip(seed, counts):
        for _ in range(count):
            hh_id = f"{zone.zone_id}_hh{i}"
            members = [
                SyntheticPerson(
                    person_id=f"{hh_id}_p{j}",
                    household_id=hh_id,
                    attributes=dict(m.attributes),
                )
                for j, m in enumerate(hh.members)
            ]
            out.append(
                SyntheticHousehold(
                    hh_id=hh_id,
                    zone_id=zone.zone_id,
                    members=members,
                    attributes=dict(hh.attributes),
                )
            )
            i += 1
    return out


def synthesize_population(
    zones: Sequence[ControlZone],
    seed: Sequence[SeedHousehold],
    dims: Sequence[DimensionSpec],
    *,
    rng=None,
    report: list[str] | None = None,
) -> list[SyntheticHousehold]:
    """Sintetiza todas las zonas: concatena `synthesize_zone` por zona."""
    out: list[SyntheticHousehold] = []
    for zone in zones:
        out.extend(
            synthesize_zone(zone, seed, dims, rng=rng, report=report)
        )
    return out


# --------------------------------------------------------------------------- semilla degenerada (D-4)

MAX_SEED_COMBOS = 10_000  # techo del producto cartesiano tipológico


def degenerate_seed(
    zones: Sequence[ControlZone],
    dims: Sequence[DimensionSpec],
    *,
    rng=None,
) -> list[SeedHousehold]:
    """Semilla degenerada tipológica (decisión D-4): hogares sintéticos a partir
    de los propios marginales, para correr el IPU cuando NO hay microdatos
    (EPH/REDATAM). Documentado como reemplazo tipológico: el usuario debe
    sustituirla por microdatos reales en cuanto pueda.

    Para cada combinación de categorías de las dimensiones de hogar (producto
    cartesiano, solo categorías con marginal > 0 en alguna zona; si ninguna
    zona declara la categoría, se usa el spec completo), y para cada
    combinación de PERFILES de las dimensiones de personas, se crea UN hogar
    con:

    - atributos de hogar = la categoría de cada dimensión de hogar (guardada
      como string, de modo que un `matches` de identidad la re-detecta);
    - `size` miembros, tomado de la primera dimensión de hogar con categoría
      numérica cuyo nombre menciona tamaño ("size"/"tam"), si existe; si no, 1;
    - perfiles de personas: para `size == 1` cada dimensión aporta un perfil
      por categoría (el miembro solo); para `size >= 2` cada dimensión aporta
      un perfil homogéneo por categoría (todos los miembros en la misma
      categoría, p. ej. todo "yes" o todo "no") y un perfil mixto que cicla
      las categorías con desfasaje. El producto cartesiano de perfiles entre
      dimensiones cubre las combinatorias de incidencia (incluidas las 4
      combinaciones `employed`×`is_student`), evitando el residual forzado
      cuando `marginal < count(hogares con size >= 2)`. El desfasaje del
      perfil mixto de la dimensión `di` es determinista y por índice de hogar
      cuando `rng=None` (`hh_index*(di+1)`), y con `rng` cada dimensión recibe
      además un desfase aleatorio por hogar (`rng.randrange(n)`), de modo que
      dos dims de personas no quedan perfectamente correlacionadas.

    Todos los pesos valen 1.0; el IPU los ajusta por zona.

    Contrato: los atributos guardan la ETIQUETA de la categoría, así que
    `matches` de cada `DimensionSpec` debe ser idempotente sobre las etiquetas
    (`matches(categoria) == categoria`); se valida antes de usar y un
    incumplimiento es un `ValueError` accionable.

    Límite: el total de hogares semilla (categorías de hogar × perfiles de
    personas) no puede superar `MAX_SEED_COMBOS`; si lo excede se levanta un
    `ValueError` accionable antes de construir la semilla.
    """
    hh_dims: list[DimensionSpec] = []
    person_dims: list[DimensionSpec] = []
    for d in dims:
        if not d.categories:
            continue  # dimensión sin categorías: no aporta al producto
        # idempotencia de matches sobre las etiquetas (requisito del contrato);
        # un matches que explota sobre etiquetas también viola el contrato
        for c in d.categories:
            try:
                mapped = d.matches(c)
            except Exception as exc:
                raise ValueError(
                    f"degenerate_seed: DimensionSpec '{d.name}': matches debe "
                    f"ser idempotente (matches(categoria) == categoria); "
                    f"matches({c!r}) levantó {type(exc).__name__}: {exc}. "
                    "Ajuste `matches` para re-detectar las etiquetas que "
                    "esta función escribe en los atributos."
                ) from exc
            if mapped != c:
                raise ValueError(
                    f"degenerate_seed: DimensionSpec '{d.name}': matches debe "
                    f"ser idempotente (matches(categoria) == categoria); "
                    f"matches({c!r}) devolvió {mapped!r}. Ajuste `matches` "
                    "para re-detectar las etiquetas que esta función escribe "
                    "en los atributos."
                )
        if d.table == "households":
            hh_dims.append(d)
        else:
            person_dims.append(d)

    def categories_with_data(dim: DimensionSpec) -> tuple[str, ...]:
        cats = tuple(
            c
            for c in dim.categories
            if any(z.marginals.get(dim.name, {}).get(c, 0) > 0 for z in zones)
        )
        return cats or dim.categories

    cat_lists = [categories_with_data(d) for d in hh_dims]
    if not cat_lists or not all(cat_lists):
        raise ValueError(
            "degenerate_seed: no hay combinaciones posibles; falta una "
            "dimensión de hogar con categorías (o todas están vacías)."
        )
    n_combos = 1
    for cats in cat_lists:
        n_combos *= len(cats)
    if n_combos > MAX_SEED_COMBOS:
        raise ValueError(
            f"degenerate_seed: el producto cartesiano tipológico ({n_combos} "
            f"combinaciones) excede el techo MAX_SEED_COMBOS={MAX_SEED_COMBOS}; "
            "reduzca categorías por dimensión o provea microdatos reales."
        )
    size_dim_idx = next(
        (
            i
            for i, d in enumerate(hh_dims)
            if "size" in d.name.lower() or "tam" in d.name.lower()
        ),
        None,
    )

    def size_of(combo: tuple[str, ...]) -> int:
        # solo la dimensión de tamaño declara el nº de miembros, y solo si su
        # categoría es numérica; si no, hogar de 1 miembro
        if size_dim_idx is not None:
            try:
                return max(1, int(combo[size_dim_idx]))
            except ValueError:
                pass
        return 1

    def profile_count(dim: DimensionSpec, size: int) -> int:
        """Cantidad de perfiles de una dim de personas para un tamaño."""
        n = len(dim.categories)
        if n <= 1:
            return 1
        if size <= 1:
            return n
        return n + 1  # homogéneo por categoría + un mixto cíclico

    def profiles_for(dim: DimensionSpec, size: int, offset: int):
        """Perfiles (tupla de `size` etiquetas) de una dim de personas."""
        cats = dim.categories
        n = len(cats)
        if n == 0:
            return [()]
        if n == 1:
            return [(cats[0],) * size]
        if size <= 1:
            return [(c,) for c in cats]
        profiles = [(c,) * size for c in cats]
        profiles.append(tuple(cats[(j + offset) % n] for j in range(size)))
        return profiles

    hh_combos = list(itertools.product(*cat_lists))
    total_seed = 0
    for combo in hh_combos:
        size = size_of(combo)
        per_hh = 1
        for d in person_dims:
            per_hh *= profile_count(d, size)
        total_seed += per_hh
    if total_seed > MAX_SEED_COMBOS:
        raise ValueError(
            f"degenerate_seed: el producto cartesiano tipológico ({total_seed} "
            f"combinaciones) excede el techo MAX_SEED_COMBOS={MAX_SEED_COMBOS}; "
            "reduzca categorías por dimensión o provea microdatos reales."
        )

    seed: list[SeedHousehold] = []
    for hh_index, combo in enumerate(hh_combos):
        attributes = {d.name: c for d, c in zip(hh_dims, combo)}
        size = size_of(combo)
        # Desfase por dimensión (además de j) para que dos dims de personas
        # con igual nº de categorías no queden perfectamente correlacionadas.
        # rng=None: desfase determinista por índice de hogar; con rng: desfase
        # aleatorio por hogar y dimensión.
        offsets = []
        for di, d in enumerate(person_dims):
            n = len(d.categories)
            if rng is not None:
                shift = rng.randrange(n)
                offset = (di + shift) % n
            else:
                offset = (di + hh_index * (di + 1)) % n
            offsets.append(offset)
        per_dim_profiles = [
            profiles_for(d, size, offsets[di])
            for di, d in enumerate(person_dims)
        ]
        profile_combos = (
            itertools.product(*per_dim_profiles) if per_dim_profiles else [()])
        for profile_combo in profile_combos:
            members = []
            for j in range(size):
                attrs: dict[str, str] = {}
                for di, d in enumerate(person_dims):
                    attrs[d.name] = profile_combo[di][j]
                members.append(SeedPerson(attributes=attrs))
            seed.append(
                SeedHousehold(
                    hh_id=f"seed_tip_{len(seed)}",
                    weight=1.0,
                    members=tuple(members),
                    attributes=attributes,
                )
            )
    return seed


# --------------------------------------------------------------------------- CSV canónico

def write_canonical_csvs(
    households: Sequence[SyntheticHousehold],
    persons: Sequence[SyntheticPerson],
    out_dir: str,
) -> tuple[str, str]:
    """Escribe el contrato canónico del flujo híbrido (§1 del diseño):

    - `synthetic_households.csv`: `household_id;zone_id;size;<atributos...>`
    - `synthetic_persons.csv`: `person_id;household_id;age;sex;<atributos...>`

    Delimitador `;`, UTF-8 (política CSV del repo); escritura atómica
    (temporal + `os.replace`, patrón de `population_writer.py`). Las columnas
    de atributos son la unión ordenada de las claves vistas; en personas,
    `age` y `sex` SIEMPRE están (valor vacío si la persona no los trae).
    Devuelve `(ruta_hogares, ruta_personas)`.

    Puente con H3: H3 define su propio `PersonDraft`; este módulo no importa
    `activity_assignment` (sin acoplamiento). H3 lo consume con
    `load_households_csv(hh_csv, persons_csv) -> dict[str, list[PersonDraft]]`,
    que parsea `age` a int, mapea `employed`/`is_student` desde los valores
    {"yes", "true", "1"} y guarda los atributos extra en
    `PersonDraft.draft_attributes` — por eso estas columnas deben existir
    cuando la semilla/dimensiones los proveen.

    Columnas reservadas: un atributo de hogar llamado `household_id`,
    `zone_id` o `size`, o un atributo de persona llamado `person_id` o
    `household_id`, choca con una columna fija y se rechaza con `ValueError`
    accionable (`age`/`sex` de persona NO son colisión: son la columna).
    """
    hh_reserved = {"household_id", "zone_id", "size"}
    p_reserved = {"person_id", "household_id"}

    def ordered_keys(
        rows: Sequence[dict[str, str]],
        fixed: Sequence[str],
        reserved: set[str],
        what: str,
    ) -> list[str]:
        seen: list[str] = []
        for row in rows:
            for k in row:
                if k not in seen:
                    seen.append(k)
        collisions = sorted(set(seen) & reserved)
        if collisions:
            raise ValueError(
                f"write_canonical_csvs: atributo(s) de {what} en colisión con "
                f"columnas fijas del contrato: {', '.join(collisions)}; "
                "renombre el atributo (las columnas fijas van primero)."
            )
        return list(fixed) + [k for k in seen if k not in fixed]

    hh_keys = ordered_keys(
        [h.attributes for h in households], (), hh_reserved, "hogar"
    )
    p_keys = ordered_keys(
        [p.attributes for p in persons], ("age", "sex"), p_reserved, "persona"
    )

    os.makedirs(out_dir, exist_ok=True)
    hh_path = os.path.join(out_dir, "synthetic_households.csv")
    p_path = os.path.join(out_dir, "synthetic_persons.csv")

    def _atomic_write(path: str, rows: list[list[str | int]]) -> None:
        fd, tmp = tempfile.mkstemp(dir=out_dir, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                writer = csv.writer(f, delimiter=";", lineterminator="\n")
                writer.writerows(rows)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    hh_rows: list[list[str | int]] = [
        ["household_id", "zone_id", "size", *hh_keys]
    ]
    for h in households:
        hh_rows.append(
            [h.hh_id, h.zone_id, len(h.members)]
            + [h.attributes.get(k, "") for k in hh_keys]
        )
    _atomic_write(hh_path, hh_rows)

    p_rows: list[list[str | int]] = [
        ["person_id", "household_id", *p_keys]
    ]
    for p in persons:
        p_rows.append(
            [p.person_id, p.household_id]
            + [p.attributes.get(k, "") for k in p_keys]
        )
    _atomic_write(p_path, p_rows)
    return hh_path, p_path
