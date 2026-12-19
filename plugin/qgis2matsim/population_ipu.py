"""Dimensiones y zonas de control del IPU (Hito H4).

Parte de la partición de `population_logic.py` (fachada): mapeo
declarativo de las variables INDEC de los radios (`INDEC_DIMS_SPEC`,
resuelto contra lo presente en las zonas por `resolve_indec_dims`) →
`build_dims_from_variables` (``DimensionSpec`` con matches de identidad
sobre etiquetas) → `build_control_zones` (``ControlZone`` con marginales
all-or-nothing por zona/dimensión, acotes avisados y reparto de restos
mayores).
"""

from __future__ import annotations

import math

from matsimkit.population_synth import ControlZone, DimensionSpec




# --------------------------------------------------------------------------- #
# Dimensiones y zonas de control (H4)
# --------------------------------------------------------------------------- #

#: Spec por defecto (pragmático): tamaño de hogar 1-4 con marginales
#: repartidos de forma (cuasi) uniforme cuando el usuario no mapea variables
#: del censo. Sin sexo/ocupación: todas las personas quedan con plan `home`
#: (POP-006 no aplica porque el plan no continúa).
DIMS_DEFAULT = (
    {
        "name": "hh_size",
        "table": "households",
        "categories": ("1", "2", "3", "4"),
        "variables": None,          # {categoria: variable_censo} si hay mapeo
    },
)

#: Spread del reparto (cuasi) uniforme de hogares sin variables: la primera
#: categoría concentra los restos, el resto queda plano.
DEFAULT_HH_SIZE_MEAN = 2.5  # media del spec default (1..4 uniforme); doc

#: Prefijos de los campos de la capa de zonas que se toman como marginales
#: del censo INDEC (allowlist EXPLÍCITA: nada de passthrough silencioso de
#: cualquier columna de la capa).
INDEC_VARIABLE_PREFIXES = ("PERSONA_", "HOGAR_")

#: Spec declarativo de las dimensiones del IPU que salen de variables INDEC.
#: Las categorías SON las etiquetas que escribe `degenerate_seed` y que el
#: puente CSV (`load_households_csv`) parsea: `employed`/`is_student` con
#: {"yes","true","1"} → `PersonDraft.employed`/`is_student`; la dimensión de
#: hogar se llama `hh_size` (contiene "size" → define el nº de miembros) y no
#: `size` porque `size` es columna fija del CSV canónico
#: (`write_canonical_csvs` rechaza atributos en colisión).
#:
#: El bucket INDEC de 6+ personas usa la etiqueta `"6"` (mapeada a la variable
#: `HOGAR_TOTPOBH_6mas`): `degenerate_seed.size_of` hace `int(categoría)`, así
#: los hogares de 6+ se sintetizan con 6 miembros (subcuenta leve y documentada
#: del bucket 6+; el marginal de `"6"` excede los hogares de exactamente 6 y
#: es el mejor esfuerzo sin tocar `population_synth`).
#:
#: Las variables `PERSONA_*` de las dimensiones de personas expresan HOGARES
#: CON PRESENCIA (hogares con ≥1 miembro de la categoría), NO conteos de
#: personas: contrato de `population_synth` (`_validate_zone`). El dato de
#: Rosario se prepara así; pasar conteos de personas es entrada inválida.
INDEC_DIMS_SPEC = (
    {
        "name": "hh_size",
        "table": "households",
        "categories": ("1", "2", "3", "4", "5", "6"),
        "variables": {
            "1": "HOGAR_TOTPOBH_1",
            "2": "HOGAR_TOTPOBH_2",
            "3": "HOGAR_TOTPOBH_3",
            "4": "HOGAR_TOTPOBH_4",
            "5": "HOGAR_TOTPOBH_5",
            "6": "HOGAR_TOTPOBH_6mas",
        },
    },
    {
        "name": "employed",
        "table": "persons",
        "categories": ("yes", "no"),
        "variables": {
            "yes": "PERSONA_CONDACT_Ocupado",
            "no": "PERSONA_CONDACT_NO",
        },
    },
    {
        "name": "is_student",
        "table": "persons",
        "categories": ("yes", "no"),
        "variables": {
            "yes": "PERSONA_ESTUDIA",
            "no": "PERSONA_NO_ESTUDIA",
        },
    },
)


def resolve_indec_dims(variables_by_zone):
    """Resuelve `INDEC_DIMS_SPEC` contra las variables vistas en las zonas.

    Mira la UNIÓN de nombres de variable de todas las zonas
    (``{zone_id: {variable: valor}}``). Incluye cada dimensión SOLO si TODAS
    sus variables existen en esa unión; si falta alguna, la dimensión completa
    queda fuera y se agrega una note accionable:

    - dimensión de hogares que `DIMS_DEFAULT` cubre: ``"dim 'hh_size' omitida
      por falta de variables: se usa el default uniforme (1-4)"``;
    - dimensión de personas: ``"dim '<name>' omitida: falta variable '<var>'
      (los hogares se sintetizan sin esa característica)"``.

    Las variables `PERSONA_*` de las dimensiones de personas expresan HOGARES
    CON PRESENCIA (no conteos de personas; contrato de `population_synth`).

    Sin ninguna variable con prefijo `INDEC_VARIABLE_PREFIXES` devuelve
    ``(None, [])``: el pipeline conserva el comportamiento histórico
    (`DIMS_DEFAULT`, planes home únicos). Si hay variables INDEC pero ninguna
    dimensión queda completa, devuelve ``(None, notes)`` (también cae a
    `DIMS_DEFAULT`). Si solo sobreviven dimensiones de personas (p. ej. falta
    una variable de `hh_size`), devuelve esas dimensiones; `run_pipeline` agrega
    la dimensión de hogar por defecto para que la semilla sea sintetizable.
    """
    seen: set[str] = set()
    for zone_vars in (variables_by_zone or {}).values():
        for name in (zone_vars or {}):
            seen.add(str(name))
    if not any(name.startswith(INDEC_VARIABLE_PREFIXES) for name in seen):
        return None, []
    spec = []
    notes: list[str] = []
    for item in INDEC_DIMS_SPEC:
        missing = [
            variable for variable in item["variables"].values()
            if variable not in seen
        ]
        if missing:
            if str(item.get("table") or "households") == "households":
                notes.append(
                    f"dim '{item['name']}' omitida por falta de variables: "
                    "se usa el default uniforme (1-4)")
            else:
                for variable in missing:
                    notes.append(
                        f"dim '{item['name']}' omitida: falta variable "
                        f"'{variable}' (los hogares se sintetizan sin esa "
                        "característica)")
            continue
        spec.append(item)
    return (tuple(spec) if spec else None), notes


def _label_matches(categories):
    """`matches` de identidad sobre etiquetas (contrato de `degenerate_seed`)."""

    def matches(value):
        label = str(value) if value is not None else None
        return label if label in categories else None

    return matches


def build_dims_from_variables(variables_by_zone, spec=None):
    """Dimensiones de control para el IPU a partir de variables del censo.

    - ``spec`` (opcional): tupla/dict de ``{"name", "table", "categories",
      "variables"}`` donde ``variables`` mapea cada categoría al nombre de la
      variable INDEC del radio (marginales en hogares para
      ``table="households"``; en hogares con presencia para ``"persons"``).
      Sin ``variables`` la dimensión usa reparto uniforme.
    - Sin ``spec``: `DIMS_DEFAULT` (tamaño de hogar 1-4).
    - ``variables_by_zone``: {zone_id: {variable: valor}}; puede faltar
      (``None``) — entonces todo es uniforme.

    Devuelve ``(dims: list[DimensionSpec], spec_resolved: dict)``. Los
    `matches` son de identidad sobre etiquetas (contrato de
    `degenerate_seed`).
    """
    if spec is None:
        spec = DIMS_DEFAULT
    dims: list[DimensionSpec] = []
    resolved: dict[str, dict] = {}
    for item in spec:
        name = str(item["name"])
        table = str(item.get("table") or "households")
        categories = tuple(str(c) for c in item["categories"])
        if not categories:
            continue
        var_map = item.get("variables") or None
        if var_map is not None:
            var_map = {str(c): str(v) for c, v in var_map.items()}
        resolved[name] = {
            "name": name,
            "table": table,
            "categories": categories,
            "variables": var_map,
        }
        dims.append(DimensionSpec(
            name=name, table=table, categories=categories,
            matches=_label_matches(set(categories))))
    return dims, resolved


def _largest_remainder_ints(total: int, weights):
    """Reparte `total` en partes enteras proporcionales a `weights`."""
    weights = [max(0.0, float(w)) for w in weights]
    wsum = sum(weights)
    if total <= 0:
        return [0] * len(weights)
    if wsum <= 0:
        # uniforme: los restos van a las primeras categorías
        base = total // len(weights)
        out = [base] * len(weights)
        for i in range(total - base * len(weights)):
            out[i] += 1
        return out
    raw = [total * w / wsum for w in weights]
    out = [int(math.floor(v)) for v in raw]
    rest = total - sum(out)
    order = sorted(range(len(out)), key=lambda i: (-(raw[i] - out[i]), i))
    for i in order[:rest]:
        out[i] += 1
    return out


def _complete_marginals(spec, variables):
    """Valores de TODAS las categorías de `spec` o ``None`` si falta alguna.

    All-or-nothing por zona y dimensión: un mapeo parcial NO se usa como
    marginal (se reemplaza por reparto uniforme en `build_control_zones`).
    """
    var_map = spec["variables"]
    if var_map is None:
        return None
    vals = [variables.get(var_map[cat]) for cat in spec["categories"]]
    if any(v is None for v in vals):
        return None
    return vals


def build_control_zones(radios, spec_resolved, *, notes=None):
    """`Radio`s de H2 → `ControlZone`s para H4.

    - total_households: ``radio.households`` si el radio lo trae; si no, la
      suma de los marginales COMPLETOS de la primera dimensión de hogar; si
      tampoco, ``max(1, round(population / 2.5))`` (promedio documentado en
      `DEFAULT_HH_SIZE_MEAN`).
    - Marginales de hogares: si el radio trae TODAS las variables mapeadas de
      la dimensión, se usan (valores enteros ≥ 0); si falta aunque sea una, la
      dimensión se reparte (cuasi) uniforme para esa zona (all-or-nothing: no
      se usa un marginal parcial).
    - Marginales de personas (HOGARES CON PRESENCIA, no personas): igual
      all-or-nothing; además si un marginal excede `total_households` se acota
      al total y se agrega un warning a ``notes`` (si se pasó una lista). Un
      marginal NEGATIVO se acota a 0 y también se avisa en ``notes``. La
      lista opcional ``notes`` no cambia la firma de retorno (los callers que
      esperan la lista de zonas siguen igual); `run_pipeline` la pasa para
      volcar los avisos al reporte.
    """
    hh_names = [n for n, s in spec_resolved.items()
                if s["table"] == "households"]
    zones: list[ControlZone] = []
    for r in radios:
        variables = r.variables or {}
        total = r.households
        if total is None:
            for hh_name in hh_names:
                vals = _complete_marginals(
                    spec_resolved[hh_name], variables)
                if vals is not None:
                    total = sum(max(0, round(float(v))) for v in vals)
                    break
        if total is None:
            total = max(1, round(float(r.population) / DEFAULT_HH_SIZE_MEAN)) \
                if r.population > 0 else 0
        total = max(0, int(total))
        marginals: dict[str, dict[str, int]] = {}
        for name, spec in spec_resolved.items():
            cats = list(spec["categories"])
            vals = _complete_marginals(spec, variables)
            if vals is not None:
                counts = {}
                for cat, v in zip(cats, vals):
                    raw = float(v)
                    if raw < 0:
                        if notes is not None:
                            notes.append(
                                f"marginal '{name}/{cat}' ({raw:g}) es "
                                "negativo: se acota a 0")
                        count = 0
                    else:
                        count = round(raw)
                    if spec["table"] != "households" \
                            and count > total:
                        if notes is not None:
                            notes.append(
                                f"marginal '{name}/{cat}' ({count}) excede "
                                f"el total de hogares ({total}): se "
                                "interpreta como hogares con presencia y se "
                                "acota")
                        count = total
                    counts[cat] = count
                marginals[name] = counts
                continue
            counts_list = _largest_remainder_ints(total, [1.0] * len(cats))
            marginals[name] = {
                cat: n for cat, n in zip(cats, counts_list) if n > 0}
        zones.append(ControlZone(
            zone_id=r.zone_id, total_households=total, marginals=marginals))
    return zones
