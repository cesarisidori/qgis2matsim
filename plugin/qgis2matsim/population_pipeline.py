"""`run_pipeline`: orquestador puro del flujo híbrido de población.

Parte de la partición de `population_logic.py` (fachada): corre en el
worker (`QgsTask`) con datos planos; orden inviolable H2b (alturas
3D-GloBFP: `prepare_globfp_records` → `apply_heights`) → H2
(`classify_buildings` → `allocate_population`) → H4 (IPU) → puente →
H3 (destinos OD/gravitatorio en streaming) → H1 (`write_population`,
``.gz``). Solo toca ``task.setProgress``/``task.isCanceled``; `_crs_gate`
aplica CRS-001/002 y la cancelación se chequea entre TODAS las etapas
(nunca después del ``os.replace`` atómico de la escritura).
"""

from __future__ import annotations

import os
import random
import shutil
import tempfile
from collections import Counter
from dataclasses import fields as dc_fields

from matsimkit.activity_assignment import (
    ActivityAssignmentCancelled,
    aggregate_attractor_weights_with_report,
    iter_assign_destinations,
    load_households_csv,
    load_od_matrix,
)
from matsimkit.building_heights import apply_heights
from matsimkit.building_localization import (
    AllocationResult,
    allocate_households,
    allocate_population,
    classify_buildings,
)
from matsimkit.crs import is_geographic_crs, plausible_wgs84
from matsimkit.population_synth import (
    degenerate_seed,
    synthesize_population,
    write_canonical_csvs,
)
from matsimkit.population_writer import (
    PopulationWriteCancelled,
    write_population,
)

from .population_entities import (
    _buildings_from_dicts,
    _pois_from_dicts,
    _radios_from_dicts,
    drafts_from_households,
    representative_points,
)
from .population_globfp_reproject import (
    POPULATION_CANCELLED_MSG,
    _shapely_or_raise,
    _scenario_bbox_wgs84,
    prepare_globfp_records,
)
from .population_ipu import (
    DIMS_DEFAULT,
    build_control_zones,
    build_dims_from_variables,
    resolve_indec_dims,
)
from .population_settings import PopulationError


def _crs_gate(inputs, radios, buildings):
    """CRS-001/CRS-002 en el pipeline puro (no solo en la UI)."""
    if not inputs.crs_confirmed:
        raise PopulationError(
            "CRS-001: la generación exige la confirmación explícita del CRS "
            "proyectado (casilla del diálogo).")
    crs = str(inputs.crs or "").strip()
    if not crs:
        raise PopulationError(
            "CRS-001: falta el CRS proyectado del escenario (por ejemplo "
            "EPSG:9377 o un UTM EPSG:327xx para Argentina).")
    geographic = is_geographic_crs(crs)
    if geographic:
        raise PopulationError(
            f"El CRS '{crs}' es geográfico (lat/lon); MATSim necesita "
            "coordenadas proyectadas en metros (CRS-001). Reprojectá el "
            "escenario o elegí el CRS del proyecto en el diálogo.")
    sp = _shapely_or_raise()
    coords = []
    # la magnitud se evalúa sobre TODO el escenario (radios + edificios): un
    # edificio suelto cerca del origen de un CRS local no decide solo.
    for geom in ([r.polygon for r in radios]
                 + [b.polygon for b in buildings]):
        xmin, ymin, xmax, ymax = sp.bounds(geom)
        coords.append((xmin, ymin))
        coords.append((xmax, ymax))
    if coords and all(
            plausible_wgs84(float(x), float(y)) for x, y in coords):
        raise PopulationError(
            "CRS-002: las coordenadas de los edificios parecen grados "
            "(|x| ≤ 180 y |y| ≤ 90): la capa no está reproyectada al CRS "
            f"'{crs}' declarado. Reprojectá la capa (o fijá el CRS correcto "
            "en el proyecto) y regenerá los insumos.")


def _cancel_checker(task):
    """Callable ``() -> bool`` para `should_cancel`, o ``None`` sin task."""
    if task is None:
        return None
    is_cancelled = getattr(task, "isCanceled", None)
    if not callable(is_cancelled):
        return None
    return lambda: bool(is_cancelled())


def _check_cancelled(task) -> None:
    """Aborta el pipeline si el `QgsTask` fue cancelado (hito de etapa).

    Nunca escribe salida a medias: los chequeos de etapa salen ANTES de la
    escritura y `write_population` recibe además `should_cancel`, que se
    consulta INMEDIATAMENTE antes del `os.replace` atómico (si cancela se
    borra el temporal y no queda salida). Una cancelación después del
    reemplazo ya no se observa (la escritura es exitosa; ventana residual
    igual que el swap del tile). Headless (``task=None``) es no-op.
    """
    checker = _cancel_checker(task)
    if checker is not None and checker():
        raise PopulationError(POPULATION_CANCELLED_MSG)


def run_pipeline(inputs, *, rng_seed=None, task=None):
    """ORQUESTADOR del flujo híbrido (datos planos SOLO; hilo de worker).

    Orden: H2b (alturas 3D-GloBFP: `prepare_globfp_records` →
    `apply_heights`) → H2 (`classify_buildings` → `allocate_population`) →
    H4 (semilla degenerada + IPU + CSV canónico) → puente
    (`load_households_csv`) → ubicación de hogares → H3 (destinos
    OD/gravitatorio) → H1 (`write_population`, ``.gz``).

    Las variables INDEC de los radios (`PERSONA_*`/`HOGAR_*`) se resuelven
    con `resolve_indec_dims` en dimensiones de ocupación/estudio/tamaño; sus
    omisiones/notes van a ``report["warnings"]``. Sin variables INDEC el
    resultado es el histórico (semilla uniforme 1-4, planes home únicos).

    ``task``: `QgsTask` opcional para reportar progreso (setProgress) y
    cancelación; nunca se consulta Qt desde aquí salvo esos setters seguros.
    Cancelar en cualquier punto anterior al reemplazo atómico de
    `write_population` deja `PopulationError` sin population.xml.gz; una
    cancelación posterior al replace se considera éxito (ventana residual).

    El bbox GloBFP que se pasa al lector cubre el ESCENARIO COMPLETO
    (unión radios ∪ edificios): un edificio fuera del bbox de radios conserva
    su altura del tile.

    Devuelve ``{"population_path", "report": {"allocation", "counts",
    "warnings", "ipu"}}``. Levanta `PopulationError`/``ValueError``/
    ``OSError`` accionables.
    """
    if rng_seed is None:
        rng_seed = inputs.seed
    rng = random.Random(rng_seed) if rng_seed is not None else None
    should_cancel = _cancel_checker(task)

    def progress(pct, text=""):
        if task is not None:
            try:
                task.setProgress(int(pct))
            except Exception:  # noqa: BLE001 - el progreso nunca frena nada
                pass

    radios = _radios_from_dicts(inputs.radios)
    buildings = _buildings_from_dicts(inputs.buildings)
    pois = _pois_from_dicts(inputs.pois) if inputs.pois else None
    _crs_gate(inputs, radios, buildings)
    _check_cancelled(task)

    # H2b: alturas 3D-GloBFP ANTES de la aptitud (leer el tile +
    # reproyectarlo es puro: worker). Un footprint >500 m² cuya ÚNICA altura
    # viene del tile ya entra a la aptitud con pisos reales (regla >500 m²
    # solo si floors >= 3) y las reglas POI ven los pisos correctos:
    # apply_heights sobre TODOS los edificios, luego classify.
    globfp_notes: list[str] = []
    _check_cancelled(task)
    bbox_wgs84 = None
    if str(inputs.globfp_shp or "").strip():
        crs_name = str(inputs.crs or "").strip()
        if not is_geographic_crs(crs_name):
            # bbox del escenario completo (radios ∪ edificios): apply_heights
            # se aplica a TODOS los edificios, no solo a los que caen en radios
            bbox_wgs84 = _scenario_bbox_wgs84(
                radios, crs_name, buildings=buildings)
    records = prepare_globfp_records(
        inputs, globfp_notes, should_cancel=should_cancel,
        bbox_wgs84=bbox_wgs84,
        progress=lambda pct: progress(int(pct * 0.05)))
    _check_cancelled(task)
    if records is not None:
        enriched, heights_report = apply_heights(
            buildings, records=records)
    else:
        enriched, heights_report = buildings, None
    _check_cancelled(task)

    progress(5, "clasificando edificios")
    # caché de métricas compartido entre etapas (dict LOCAL a esta corrida:
    # sin estado global de módulo); una sola llamada a sp.area por edificio
    metrics_cache: dict = {}
    apt = classify_buildings(enriched, pois, metrics_cache=metrics_cache)
    _check_cancelled(task)

    progress(15, "repartiendo población por edificio")
    result: AllocationResult = allocate_population(
        radios, apt, rng=rng, metrics_cache=metrics_cache)
    _check_cancelled(task)
    alloc_report = {
        f.name: getattr(result.report, f.name)
        for f in dc_fields(result.report)
    }
    # conteo por OCURRENCIAS (revisión): un set de fuentes contaría 1 por
    # fuente. Sin variable de bucle ligada en ESTE frame: quedarse con el
    # último Building (el ``for building in buildings`` clásico) retiene
    # también ese pico de RAM hasta el fin de la corrida (R1)
    building_sources: dict[str, int] = dict(
        Counter(building.source for building in buildings))
    n_buildings = len(buildings)
    buildings_apt = len(apt)
    # el caché solo sirve a classify_buildings + allocate_population y
    # retiene las claves Building (con sus polígonos) ya liberadas: vaciarlo
    # para no prolongar la vida de ese pico de RAM
    metrics_cache.clear()
    # referencias muertas tras la asignación: liberar el pico de RAM antes
    # de sintetizar hogares y planes
    del buildings, enriched, records, apt
    _check_cancelled(task)

    # ---- H4: composición -------------------------------------------------
    progress(25, "sintetizando hogares (IPU)")
    variables_by_zone = {r.zone_id: (r.variables or {}) for r in radios}
    indec_spec, indec_notes = resolve_indec_dims(variables_by_zone)
    if indec_spec is not None and not any(
            str(item.get("table") or "households") == "households"
            for item in indec_spec):
        # sin dimensión de hogar la semilla no se puede construir: se agrega
        # el tamaño uniforme por defecto y se conservan las de personas
        indec_spec = tuple(DIMS_DEFAULT) + tuple(indec_spec)
    dims, spec_resolved = build_dims_from_variables(
        variables_by_zone, indec_spec)
    control_notes: list[str] = []
    zones = build_control_zones(radios, spec_resolved, notes=control_notes)
    ipu_report: list[str] = []
    _check_cancelled(task)
    seed = degenerate_seed(zones, dims, rng=rng)
    _check_cancelled(task)
    synthetic = synthesize_population(
        zones, seed, dims, rng=rng, report=ipu_report)
    _check_cancelled(task)
    tmp_dir = tempfile.mkdtemp(prefix="qgis2matsim_pop_")
    try:
        hh_csv, p_csv = write_canonical_csvs(
            synthetic, [m for sh in synthetic for m in sh.members], tmp_dir)
        # ---- puente + ubicación de hogares --------------------------------
        _check_cancelled(task)
        progress(40, "ubicando hogares en edificios")
        households: dict[str, list[PersonDraft]] = drafts_from_households(
            load_households_csv(hh_csv, p_csv))
    finally:
        # el CSV canónico es transitorio: leído (o fallido), se borra
        shutil.rmtree(tmp_dir, ignore_errors=True)
    _check_cancelled(task)
    hh_by_zone: dict[str, list[str]] = {}
    persons_total = 0
    for sh in synthetic:
        hh_by_zone.setdefault(sh.zone_id, []).append(sh.hh_id)
        persons_total += len(sh.members)
    households_total = len(synthetic)
    del synthetic
    _check_cancelled(task)
    places = allocate_households(result, hh_by_zone, rng=rng)
    _check_cancelled(task)

    # ---- H3: actividades ---------------------------------------------------
    progress(60, "asignando destinos")
    _check_cancelled(task)
    od = None
    warnings: list[str] = list(indec_notes) + list(control_notes)
    if str(inputs.od_csv or "").strip():
        od = load_od_matrix(inputs.od_csv)
    elif str(inputs.mode or "auto") == "od":
        raise PopulationError(
            "Modo 'od': falta la ruta del CSV de matriz OD.")
    base_attractors = {
        r.zone_id: float(r.population) for r in radios}
    base_attractors.update(inputs.attractors or {})
    attractor_report = None
    if inputs.attractor_features:
        zones_polygons = {r.zone_id: r.polygon for r in radios}
        _check_cancelled(task)
        weights, attractor_notes, attractor_stats = (
            aggregate_attractor_weights_with_report(
                inputs.attractor_features, zones_polygons))
        _check_cancelled(task)
        # La capa de atractores PISA al campo por zona `attractor_field`
        # donde ambos existen; las zonas sin features conservan el fallback
        # (campo por zona o población del radio).
        attractors = {**base_attractors, **weights}
        attractor_report = dict(attractor_stats)
        warnings.extend(attractor_notes)
    else:
        attractors = base_attractors
    zone_points = representative_points(radios)
    _check_cancelled(task)
    # H3 en streaming hacia H1: `iter_assign_destinations` itera exactamente
    # igual que `assign_destinations` (sorted(places) → personas en orden),
    # así el XML, la secuencia de rng y los estadísticos son idénticos, pero
    # no se materializa la lista de planes (1.45M) en RAM. El wrapper acumula
    # actividades/modos al vuelo para el reporte.
    plan_activities: dict[str, int] = {}
    plan_modes: dict[str, int] = {}
    plan_count = 0
    all_home_only = True

    def _plan_stream():
        nonlocal plan_count, all_home_only
        for plan in iter_assign_destinations(
                places, households, od=od, attractors=attractors,
                zone_points=zone_points, rng=rng, typicals=None,
                should_cancel=should_cancel,
                progress=lambda pct: progress(60 + int(pct * 0.25))):
            plan_count += 1
            if len(plan.plan) != 1:
                all_home_only = False
            for element in plan.plan:
                activity_type = getattr(element, "type", None)
                if activity_type is not None:
                    plan_activities[activity_type] = \
                        plan_activities.get(activity_type, 0) + 1
                    continue
                mode = getattr(element, "mode", None)
                if mode is not None:
                    plan_modes[mode] = plan_modes.get(mode, 0) + 1
            yield plan

    # ---- H1: escritura -----------------------------------------------------
    # El progreso de escritura lo emite el streaming de H3 (60..85 %);
    # no se emite un 85 fijo antes para no retroceder el porcentaje.
    _check_cancelled(task)
    out_dir = str(inputs.out_dir or "").strip()
    if not out_dir:
        raise PopulationError(
            "Falta la carpeta de salida del population.xml.gz.")
    _check_cancelled(task)
    try:
        path = write_population(
            os.path.join(out_dir, "population.xml"), _plan_stream(),
            crs=str(inputs.crs), compression="gz",
            should_cancel=should_cancel)
    except (ActivityAssignmentCancelled, PopulationWriteCancelled) as exc:
        raise PopulationError(POPULATION_CANCELLED_MSG) from exc
    # Sin _check_cancelled posterior: write_population consultó should_cancel
    # justo antes del os.replace atómico; si canceló, no hay salida.
    progress(100, "población escrita")

    counts = {
        "radios": len(radios),
        "buildings": n_buildings,
        "buildings_apt": buildings_apt,
        "households": households_total,
        "persons": persons_total,
        "plans": plan_count,
        "households_ubicados": len(places),
        "od_rows": sum(len(m) for m in (od or {}).values()),
    }
    if not od:
        warnings.append(
            "Sin matriz OD: destinos por modelo gravitario "
            "(d0 = 5 km trabajo / 2 km educación).")
    if plan_count and all_home_only:
        warnings.append(
            "Todos los planes son de actividad única 'home': no hay "
            "empleados ni estudiantes en la semilla (mapeá variables INDEC "
            "de ocupación/estudio para planes con viajes).")
    if ipu_report:
        warnings.extend(ipu_report)
    # notas del reparto (LO-W001/LO-W002) y diagnósticos del IPU (PS-W011/…)
    warnings.extend(alloc_report.get("notes") or ())
    # alturas 3D-GloBFP: notas de lectura (GH-W001..GH-W003) y de la cadena
    warnings.extend(globfp_notes)
    if heights_report is not None:
        warnings.extend(heights_report.notes)
    if alloc_report.get("radios_without_aptos"):
        warnings.append(
            "Radios sin edificios aptos (fallbacks §5.4): "
            f"{', '.join(alloc_report['radios_without_aptos'][:20])}"
            f"{'…' if len(alloc_report['radios_without_aptos']) > 20 else ''}")
    warnings.extend(getattr(inputs, "extraction_warnings", ()) or ())

    report = {
        "allocation": alloc_report,
        "counts": counts,
        "warnings": warnings,
        "ipu": ipu_report,
        "spec_dims": {name: spec["table"] for name, spec
                      in spec_resolved.items()},
        "heights": dict(heights_report.height_sources)
        if heights_report is not None else {},
        "plan_summary": {
            "plans": plan_count,
            "activities": plan_activities,
            "modes": plan_modes,
        },
        "building_sources": building_sources,
    }
    if attractor_report is not None:
        report["attractors"] = attractor_report
    return {
        "population_path": path,
        "report": report,
    }
