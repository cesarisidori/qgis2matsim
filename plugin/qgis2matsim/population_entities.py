"""Dicts planos → entidades del flujo de población.

Parte de la partición de `population_logic.py` (fachada): normaliza los
dicts extraídos en el hilo GUI (`population_actions.py`) a `Radio`/
`Building`/`Poi` de matsimkit (`_radios_from_dicts`,
`_buildings_from_dicts`, `_pois_from_dicts`), calcula los puntos
representativos para H3 (`representative_points`) y traduce la dimensión
``ocupacion`` del CSV canónico a ``employed``/``is_student``
(`drafts_from_households`). El parseo de WKT comparte
`_shapely_or_raise`/`_from_wkt` con `population_globfp_reproject`.
"""

from __future__ import annotations

import math

from matsimkit.activity_assignment import PersonDraft
from matsimkit.building_localization import Building, Poi, Radio

from .population_globfp_reproject import _from_wkt, _shapely_or_raise
from .population_settings import PopulationError


def _radios_from_dicts(rows):
    sp = _shapely_or_raise()
    radios: list[Radio] = []
    for row in rows:
        zone_id = str(row.get("zone_id") or "").strip()
        if not zone_id:
            raise PopulationError(
                "Un radio no tiene zone_id: mapeá el campo de identificación "
                "del radio en el diálogo.")
        if row.get("population") is None:
            raise PopulationError(
                f"El radio {zone_id!r} no tiene population: mapeá el campo "
                "de población (el censo es obligatorio).")
        wkt = row.get("wkt")
        if not wkt:
            raise PopulationError(
                f"El radio {zone_id!r} no tiene geometría materializada.")
        polygon = _from_wkt(sp, wkt, f"El radio {zone_id!r}")
        variables = {}
        for key, value in (row.get("variables") or {}).items():
            if not isinstance(value, (int, float)) \
                    or isinstance(value, bool):
                continue
            number = float(value)
            if not math.isfinite(number):
                raise PopulationError(
                    f"El radio {zone_id!r} tiene un valor no finito "
                    f"({value!r}) en la variable '{key}': revisá el campo "
                    "mapeado en la capa de radios (debe ser numérico y "
                    "finito).")
            variables[str(key)] = number
        hh = row.get("households")
        radios.append(Radio(
            zone_id, polygon, int(row["population"]),
            None if hh is None else int(hh), variables))
    return radios


def _buildings_from_dicts(rows):
    """Dicts → `Building`. Sin campo ``source`` → ``"user"``: sin fuente
    conocida NO se atribuye Overture (la capa Overture traerá
    ``source="overture"`` vía `extract_buildings`)."""
    sp = _shapely_or_raise()
    buildings: list[Building] = []
    for i, row in enumerate(rows):
        wkt = row.get("wkt")
        if not wkt:
            raise PopulationError(
                f"El edificio {i + 1} no tiene geometría materializada; "
                "revisá la extracción de la capa de edificios.")
        bid = str(row.get("bid") or f"b{i + 1}")
        height = row.get("height_m")
        floors = row.get("floors")
        buildings.append(Building(
            bid, _from_wkt(sp, wkt, f"El edificio {bid!r}"),
            None if height in (None, "") else float(height),
            None if floors in (None, "") else int(floors),
            str(row.get("source") or "user")))
    return buildings


def _pois_from_dicts(rows):
    sp = _shapely_or_raise()
    pois: list[Poi] = []
    for i, row in enumerate(rows or ()):
        wkt = row.get("wkt")
        if not wkt:
            continue
        pois.append(Poi(str(row.get("category") or "other"),
                        _from_wkt(sp, wkt, f"El POI {i + 1}")))
    return pois


def representative_points(radios):
    """Punto representativo de cada radio: {zone_id: (x, y)} para H3."""
    sp = _shapely_or_raise()
    out = {}
    for r in radios:
        pt = r.polygon.representative_point()
        out[r.zone_id] = (float(pt.x), float(pt.y))
    return out


_TRUTHY = {"yes", "true", "1", "ocupado"}


def drafts_from_households(households):
    """Normaliza los borradores del CSV canónico (puente H4→H3).

    `load_households_csv` deriva ``employed`` de la columna ``employed``;
    el CSV canónico de la semilla degenerada escribe la dimensión
    ``ocupacion`` con etiquetas ("ocupado"/"desocupado"). Aquí se traduce:
    ``employed``/``is_student`` se respetan si vienen, y ``ocupacion`` los
    respalda. Devuelve el mismo dict, mutando los `PersonDraft`.
    """
    for hh_id, drafts in (households or {}).items():
        rebuilt: list[PersonDraft] = []
        for draft in drafts:
            attrs = draft.draft_attributes or {}
            employed = draft.employed or str(
                attrs.get("employed", "")).strip().lower() in _TRUTHY or \
                str(attrs.get("ocupacion", "")).strip().lower() in _TRUTHY
            student = draft.is_student or str(
                attrs.get("is_student", "")).strip().lower() in _TRUTHY
            if employed != draft.employed or student != draft.is_student:
                # PersonDraft es frozen: se reemplaza por una copia ajustada
                draft = PersonDraft(
                    pid=draft.pid, age=draft.age, sex=draft.sex,
                    employed=employed, is_student=student,
                    draft_attributes=dict(draft.draft_attributes or {}))
            rebuilt.append(draft)
        households[hh_id] = rebuilt
    return households
