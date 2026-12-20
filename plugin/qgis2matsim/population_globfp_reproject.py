"""3D-GloBFP: reproyección del tile y preparación de registros (puro, worker).

Parte de la partición de `population_logic.py` (fachada):
`reproject_globfp_records` (WGS84 → CRS del escenario; bulk por chunks de
~50k vértices con `transform_points` del backend de `matsimkit.crs`),
`prepare_globfp_records` (lectura SHP/DBF + reproyección, con bbox y
progreso) y `_scenario_bbox_wgs84` (bbox del escenario COMPLETO:
radios ∪ edificios). También provee `_shapely_or_raise`/`_from_wkt` que
usa `population_entities` y `POPULATION_CANCELLED_MSG`, el marcador de
cancelación compartido con `population_pipeline`.
"""

from __future__ import annotations

import math

from matsimkit.building_heights import GlobfpRecord, read_globfp_shapefile
from matsimkit.crs import (
    CrsError,
    NoCrsBackendError,
    is_geographic_crs,
    require_backend,
)

from .population_globfp_source import resolve_globfp_shp
from .population_settings import PopulationError

#: Mensaje del marcador de cancelación (el diálogo lo muestra tal cual).
POPULATION_CANCELLED_MSG = "Generación de población cancelada."


# --------------------------------------------------------------------------- #
# Pipeline completo (H2 → H4 → puente → H3 → H1)
# --------------------------------------------------------------------------- #


def _shapely_or_raise():
    try:
        import shapely
    except ImportError as exc:  # pragma: no cover - entorno sin extra geo
        raise PopulationError(
            "El flujo de población necesita 'shapely' (extra 'geo' de "
            "matsimkit): instalá con `pip install matsimkit[geo]`.") from exc
    return shapely


def _from_wkt(sp, wkt, label):
    """WKT → geometría; fallo de parseo = `PopulationError` accionable."""
    try:
        return sp.from_wkt(wkt)
    except Exception as exc:  # noqa: BLE001 - WKT roto es error de insumo
        raise PopulationError(
            f"{label}: geometría WKT inválida ({exc}); revisá la capa o la "
            "reproyección de la extracción (reproyectala en el proyecto y "
            "regenerá los insumos).") from exc


def _xform_ring(ring, backend, src, dst):
    """Anillo reproyectado VÉRTICE a vértice con el backend dado.

    APROXIMACIÓN documentada: la transformación es por vértice (el borde de
    la huella se considera recto en ambos CRS). Para alturas LoD1 el solape
    es robusto a esa distorsión: los edificios y los registros ocupan la
    misma zona a escala de manzana.
    """
    coords = []
    for x, y in ring.coords:
        tx, ty = backend.transform(float(x), float(y), src, dst)
        if not (math.isfinite(tx) and math.isfinite(ty)):
            raise PopulationError(
                f"3D-GloBFP: la reproyección de {src} a {dst} produjo una "
                f"coordenada no finita en ({x!r}, {y!r}): el vértice queda "
                "fuera del área válida del CRS destino. Revisá el CRS del "
                "escenario o la extensión del tile.")
        coords.append((tx, ty))
    # el anillo cerrado se mantiene cerrado
    if coords and coords[0] != coords[-1]:
        coords.append(coords[0])
    return coords


def _xform_rings(rings, backend, src, dst):
    """Anillos reproyectados por vértice con `_xform_ring`.

    `rings` = anillos (``exterior``/``interiors``) en el orden de construcción
    del registro. Solo la usa el camino SIN backend bulk: el reproyección
    masiva va por `_xform_flat_chunks` (chunks de ~50k vértices con
    ``transform_points``); la rama bulk por-registro de esta función quedó
    muerta tras la Ola 3 y se eliminó.
    """
    return [_xform_ring(ring, backend, src, dst) for ring in rings]


#: Vértices por llamada `backend.transform_points` (reproyección en chunks).
_REPROJECT_CHUNK_VERTICES = 50_000


def _xform_flat_chunks(flat, backend, src, dst, bulk):
    """Reproyecta `flat` en chunks de ~50k vértices con `bulk`.

    Preserva el orden y los valores float exactos del camino bulk por
    registro; valida la longitud devuelta y coordenadas finitas con los
    mismos mensajes accionables.
    """
    out: list[tuple[float, float]] = []
    for start in range(0, len(flat), _REPROJECT_CHUNK_VERTICES):
        chunk = flat[start:start + _REPROJECT_CHUNK_VERTICES]
        transformed = bulk(src, dst, chunk)
        if transformed is None:          # backend que muta ``chunk`` in-place
            transformed = chunk
        transformed = list(transformed)
        if len(transformed) != len(chunk):
            raise PopulationError(
                f"3D-GloBFP: el backend de CRS devolvió "
                f"{len(transformed)} coordenadas transformadas para "
                f"{len(chunk)} vértices (de {src} a {dst}): se esperaban "
                f"{len(chunk)}; revisá la transformación.")
        for (x, y), point in zip(chunk, transformed):
            tx, ty = float(point[0]), float(point[1])
            if not (math.isfinite(tx) and math.isfinite(ty)):
                raise PopulationError(
                    f"3D-GloBFP: la reproyección de {src} a {dst} produjo una "
                    f"coordenada no finita en ({x!r}, {y!r}): el vértice "
                    "queda fuera del área válida del CRS destino. Revisá el "
                    "CRS del escenario o la extensión del tile.")
            out.append((tx, ty))
    return out


def _assemble_reprojected_record(bid, height_m, single, sub_interior_counts,
                                 xformed, sp) -> GlobfpRecord:
    """Arma un `GlobfpRecord` desde anillos ya reproyectados (en orden)."""
    parts = []
    pos = 0
    for n_interiors in sub_interior_counts:
        exterior = xformed[pos]
        pos += 1
        interiors = xformed[pos:pos + n_interiors]
        pos += n_interiors
        parts.append(sp.Polygon(exterior, interiors))
    if not parts:
        raise PopulationError(
            f"3D-GloBFP: registro {bid!r} sin polígonos tras la "
            "reproyección: no se puede construir la geometría.")
    if single:
        new = parts[0]
    else:
        new = parts[0] if len(parts) == 1 else sp.MultiPolygon(parts)
    return GlobfpRecord(bid, new, height_m)


def reproject_globfp_records(records, src_crs, dst_crs,
                             should_cancel=None, progress=None
                             ) -> list[GlobfpRecord]:
    """`GlobfpRecord`s NUEVOS con `polygon` llevada de src_crs a dst_crs.

    Puro (worker): cada vértice pasa por el backend de `matsimkit.crs`
    (inyectado por QGIS: osr; CLI/tests: pyproj), resuelto UNA vez antes del
    loop. El tile 3D-GloBFP viene en WGS84 (EPSG:4326) y los edificios están
    en un CRS proyectado en metros: sin esta reproyección el solape no
    encuentra candidatos y TODO cae al default (nota GH-W004 de
    `apply_heights`).

    La transformación de POLÍGONOS es por vértice (los bordes se asumen
    rectos en ambos CRS; ver `_xform_ring`): aceptable para alturas LoD1.

    Bulk: si el backend activo expone ``transform_points(src, dst, points)``
    (``OsrCrsBackend`` lo hace con ``CoordinateTransformation.TransformPoints``),
    los vértices de varios registros se acumulan y transforman en CHUNKS de
    hasta ~50 000 vértices (`_REPROJECT_CHUNK_VERTICES`) por llamada, en el
    mismo orden (registros y anillos); si el backend no lo expone se cae al
    camino por vértice de `_xform_ring`. En ambos casos las geometrías de
    salida tienen el mismo orden y los mismos valores float.

    ``should_cancel``: callable opcional (``() -> bool``) consultado al
    inicio y cada 1000 registros; si devuelve True se levanta
    `PopulationError(POPULATION_CANCELLED_MSG)` sin devolver resultados
    parciales. Con ``None`` el comportamiento es idéntico al histórico y no
    se consulta nada.

    ``progress``: callable opcional ``(pct: int) -> None`` (0..100,
    compatible con ``QgsTask.setProgress``); no consume RNG ni altera la
    salida.
    """
    src = str(src_crs or "").strip()
    dst = str(dst_crs or "").strip()
    if should_cancel is not None and should_cancel():
        raise PopulationError(POPULATION_CANCELLED_MSG)
    if not records or src == dst:
        _emit_progress(progress, 0)
        same = list(records)
        _emit_progress(progress, 100)
        return same
    sp = _shapely_or_raise()
    out: list[GlobfpRecord] = []
    total_records = len(records) if hasattr(records, "__len__") else None
    try:
        backend = require_backend()
        bulk = getattr(backend, "transform_points", None)
        if not callable(bulk):
            bulk = None
        pending_frames = []
        pending_flat: list[tuple[float, float]] = []

        def _flush_pending():
            if not pending_frames:
                return
            transformed = _xform_flat_chunks(
                pending_flat, backend, src, dst, bulk)
            for (bid, height_m, single, ring_spans,
                 sub_interior_counts) in pending_frames:
                xformed = []
                for start, end in ring_spans:
                    coords = list(transformed[start:end])
                    if coords and coords[0] != coords[-1]:
                        coords.append(coords[0])
                    xformed.append(coords)
                out.append(_assemble_reprojected_record(
                    bid, height_m, single, sub_interior_counts,
                    xformed, sp))
            pending_frames.clear()
            pending_flat.clear()

        _emit_progress(progress, 0)
        for index, rec in enumerate(records):
            if (index and index % 1000 == 0 and should_cancel is not None
                    and should_cancel()):
                raise PopulationError(POPULATION_CANCELLED_MSG)
            if (progress is not None and total_records
                    and index and index % 1000 == 0):
                _emit_progress(
                    progress, int(index * 100 / total_records))
            poly = rec.polygon
            if poly is None or poly.is_empty:
                if bulk is not None:
                    _flush_pending()
                out.append(rec)
                continue
            gt = poly.geom_type
            if gt == "Polygon":
                subs = [poly]
                single = True
            elif gt in ("MultiPolygon", "GeometryCollection"):
                subs = [sub for sub in poly.geoms
                        if sub.geom_type == "Polygon"]
                single = False
            else:
                raise PopulationError(
                    f"3D-GloBFP: registro {rec.bid!r} con geometría "
                    f"'{gt}' no reproyectable: el lector solo produce "
                    "polígonos de tile.")
            if gt == "GeometryCollection" and not subs:
                raise PopulationError(
                    f"3D-GloBFP: registro {rec.bid!r} con GeometryCollection "
                    "sin polígonos: no se puede reproyectar.")
            rings = []
            for sub in subs:
                rings.append(sub.exterior)
                rings.extend(sub.interiors)
            sub_interior_counts = [len(sub.interiors) for sub in subs]
            if bulk is None:
                xformed = _xform_rings(rings, backend, src, dst)
                out.append(_assemble_reprojected_record(
                    rec.bid, rec.height_m, single, sub_interior_counts,
                    xformed, sp))
                continue
            ring_spans = []
            for ring in rings:
                start = len(pending_flat)
                pending_flat.extend(
                    (float(x), float(y)) for x, y in ring.coords)
                ring_spans.append((start, len(pending_flat)))
            pending_frames.append(
                (rec.bid, rec.height_m, single, ring_spans,
                 sub_interior_counts))
            if len(pending_flat) >= _REPROJECT_CHUNK_VERTICES:
                _flush_pending()
        if bulk is not None:
            _flush_pending()
        _emit_progress(progress, 100)
    except PopulationError:
        raise
    except NoCrsBackendError as exc:   # SUBCLASE de CrsError: primero
        raise PopulationError(
            f"3D-GloBFP: no hay backend de CRS para reproyectar el tile a "
            f"{dst} ({exc}); dentro de QGIS el backend se registra solo; "
            "en la CLI instala pyproj.") from exc
    except CrsError as exc:
        raise PopulationError(
            f"3D-GloBFP: no se pudo reproyectar el tile de {src} a {dst} "
            f"({exc}); revisá que ambos CRS sean válidos.") from exc
    except Exception as exc:
        # Último recurso: ValueError de osr ("CRS no válido"), ProjError de
        # pyproj y errores de geometría del ensamblado. PopulationError
        # (ValueError) y CrsError ya se relevaron arriba con mensajes
        # específicos; esto evita que un CRS/fuente rota llegue como
        # traceback crudo al usuario.
        raise PopulationError(
            f"3D-GloBFP: no se pudo reproyectar el tile de {src} a {dst} "
            f"({type(exc).__name__}: {exc}); revisá que ambos CRS sean "
            "válidos.") from exc
    return out


def prepare_globfp_records(inputs, notes, should_cancel=None,
                           bbox_wgs84=None, progress=None):
    """Lee + reproyecta el tile de `inputs.globfp_shp` al CRS de los
    edificios. Devuelve los `GlobfpRecord` listos para `apply_heights`
    o ``None`` si no aplica.

    El CRS geográfico NO aplica alturas: se avisa (nota en `notes`) y se
    omite en lugar de forzar joins en un CRS equivocado. (En la práctica el
    gate CRS-001 de `run_pipeline` ya rechaza el CRS geográfico; el chequeo
    queda para el helper puro y para `validate_population_inputs`.)

    ``should_cancel`` se consulta antes de leer el shapefile y se pasa a
    `reproject_globfp_records` (chequeo periódico durante la reproyección);
    con ``None`` no cambia nada. La lectura del shapefile en sí
    (`read_globfp_shapefile`) es monolítica y no interrumpible: no hay
    chequeos dentro de ella.

    ``bbox_wgs84``: bbox opcional del escenario en WGS84 que se pasa a
    `read_globfp_shapefile` para descartar polígonos fuera del escenario
    antes de construir geometrías; ``None`` mantiene la salida histórica.
    ``progress``: callback opcional ``(pct: int) -> None`` (0..100). En
    TODOS los caminos que retornan (incluidos ``None`` sin tile, CRS
    geográfico y tile vacío) se emite 0 y 100; la lectura ocupa 0..10 y la
    reproyección 10..100 (un early-return la completa a 100).
    """
    notes = notes if notes is not None else []
    if not str(inputs.globfp_shp or "").strip():
        _emit_progress(progress, 0)
        _emit_progress(progress, 100)
        return None
    crs = str(inputs.crs or "").strip()
    if is_geographic_crs(crs):
        notes.append(
            "3D-GloBFP: alturas OMITIDAS: el CRS declarado "
            f"'{crs}' es geográfico (lat/lon) y el join de alturas exige "
            "metros. Reprojectá el escenario a un CRS proyectado y "
            "regenerá los insumos con el tile.")
        _emit_progress(progress, 0)
        _emit_progress(progress, 100)
        return None
    if should_cancel is not None and should_cancel():
        raise PopulationError(POPULATION_CANCELLED_MSG)
    shp_path = resolve_globfp_shp(inputs.globfp_shp)
    read_notes: list[str] = []
    _emit_progress(progress, 0)
    # lectura monolítica (no interrumpible); el chequeo previo evita
    # empezar la lectura si la tarea ya fue cancelada.
    records = read_globfp_shapefile(
        shp_path, height_field="height", notes=read_notes,
        bbox_wgs84=bbox_wgs84)
    notes.extend(read_notes)
    _emit_progress(progress, 10)

    def _mapped(pct):
        if progress is not None:
            _emit_progress(progress, 10 + int(pct * 0.9))

    return reproject_globfp_records(
        records, "EPSG:4326", crs, should_cancel=should_cancel,
        progress=_mapped if progress is not None else None)


def _emit_progress(progress, pct: int) -> None:
    """Emite progreso porcentual si hay callback; un callback roto no frena."""
    if progress is None:
        return
    try:
        progress(int(pct))
    except Exception:  # noqa: BLE001 - el progreso nunca frena nada
        pass


def _bbox_no_backend_error(source: str, exc: NoCrsBackendError) \
        -> PopulationError:
    """PopulationError con el mensaje del backend ausente (bbox del escenario).

    Comparte el texto con el handler ``except NoCrsBackendError`` del bloque
    principal de `_scenario_bbox_wgs84`: la llamada a `require_backend` está
    ANTES de ese bloque, así que necesita el mismo envoltorio.
    """
    return PopulationError(
        f"3D-GloBFP: no hay backend de CRS para calcular el bbox del "
        f"escenario en WGS84 desde {source!r} ({exc}); dentro de QGIS el "
        "backend se registra solo; en la CLI instala pyproj.")


def _scenario_bbox_wgs84(radios, crs, buildings=None):
    """Bbox ``(xmin, ymin, xmax, ymax)`` en WGS84 del escenario completo.

    El escenario es la UNIÓN radios ∪ edificios. Coste O(#geometrías): la
    unión de los bbox se calcula en el CRS PROYECTADO (una llamada a
    ``sp.bounds`` por geometría; NUNCA se transforman los ~1.7M vértices de
    un escenario real) y luego se transforman a WGS84 SOLO 20 puntos
    muestreados del perímetro de ese rectángulo (esquinas + puntos a 0/25/
    50/75/100 % de cada lado), con un margen del 1 % del lado mayor
    (mínimo 1 m) para cubrir la curvatura de la proyección dentro del
    rectángulo. Devuelve ``None`` si no hay geometrías. Se usa para
    descartar en `read_globfp_shapefile` los polígonos del tile GloBFP
    totalmente fuera del escenario ANTES de construir sus geometrías
    shapely. Mismo manejo de ``PopulationError`` que
    `reproject_globfp_records`.
    """
    sp = _shapely_or_raise()
    source = str(crs or "").strip()
    try:
        backend = require_backend()
    except NoCrsBackendError as exc:
        raise _bbox_no_backend_error(source, exc) from exc
    bulk = getattr(backend, "transform_points", None)
    if not callable(bulk):
        bulk = None
    min_lon = min_lat = math.inf
    max_lon = max_lat = -math.inf
    seen = 0
    pending: list[tuple[float, float]] = []

    def _consume(points, transformed):
        nonlocal min_lon, max_lon, min_lat, max_lat, seen
        for point in transformed:
            lon, lat = float(point[0]), float(point[1])
            if not (math.isfinite(lon) and math.isfinite(lat)):
                raise PopulationError(
                    "3D-GloBFP: el bbox del escenario en WGS84 tiene "
                    "coordenadas no finitas; revisá el CRS del escenario y "
                    "la extensión de los radios y edificios.")
            if lon < min_lon:
                min_lon = lon
            if lon > max_lon:
                max_lon = lon
            if lat < min_lat:
                min_lat = lat
            if lat > max_lat:
                max_lat = lat
        seen += len(points)

    def _flush():
        nonlocal pending
        if not pending:
            return
        points = pending
        pending = []
        if bulk is not None:
            result = bulk(source, "EPSG:4326", points)
            if result is None:          # backend que muta in-place
                result = points
            result = list(result)
            if len(result) != len(points):
                raise PopulationError(
                    "3D-GloBFP: el backend de CRS devolvió "
                    f"{len(result)} coordenadas transformadas para "
                    f"{len(points)} vértices al calcular el bbox del "
                    "escenario; revisá la transformación.")
            _consume(points, result)
        else:
            _consume(points, [
                backend.transform(x, y, source, "EPSG:4326")
                for x, y in points])

    def _add(x, y):
        pending.append((float(x), float(y)))
        if len(pending) >= _REPROJECT_CHUNK_VERTICES:
            _flush()

    def _accumulate_bounds(xmin, ymin, xmax, ymax):
        nonlocal min_x, min_y, max_x, max_y, seen
        seen += 1
        if xmin < min_x:
            min_x = xmin
        if ymin < min_y:
            min_y = ymin
        if xmax > max_x:
            max_x = xmax
        if ymax > max_y:
            max_y = ymax

    min_x = min_y = math.inf
    max_x = max_y = -math.inf
    try:
        for r in radios or ():
            poly = r.polygon
            if poly is None or poly.is_empty:
                continue
            _accumulate_bounds(*sp.bounds(poly))
        for b in buildings or ():
            poly = b.polygon
            if poly is None or poly.is_empty:
                continue
            _accumulate_bounds(*sp.bounds(poly))
        if seen == 0:
            return None
        # margen del 1 % del lado mayor (mínimo 1 m): la distorsión de la
        # proyección puede curvar los bordes del rectángulo en WGS84
        margen = max(0.01 * max(max_x - min_x, max_y - min_y), 1.0)
        min_x -= margen
        min_y -= margen
        max_x += margen
        max_y += margen
        ancho = max_x - min_x
        alto = max_y - min_y
        for f in (0.0, 0.25, 0.5, 0.75, 1.0):
            _add(min_x + f * ancho, min_y)
            _add(min_x + f * ancho, max_y)
            _add(min_x, min_y + f * alto)
            _add(max_x, min_y + f * alto)
        _flush()
    except PopulationError:
        raise
    except NoCrsBackendError as exc:
        raise _bbox_no_backend_error(source, exc) from exc
    except CrsError as exc:
        raise PopulationError(
            f"3D-GloBFP: no se pudo calcular el bbox del escenario en WGS84 "
            f"desde {source!r} ({exc}); revisá que el CRS sea válido.") \
            from exc
    except Exception as exc:  # noqa: BLE001 - backend/CRS roto
        raise PopulationError(
            "3D-GloBFP: no se pudo calcular el bbox del escenario en WGS84 "
            f"desde {source!r} ({type(exc).__name__}: {exc}); revisá que el "
            "CRS sea válido.") from exc
    if seen == 0:
        return None
    eps = 1e-6
    return (min_lon - eps, min_lat - eps,
            max_lon + eps, max_lat + eps)


#: `_coords_look_geographic` se consolidó en `matsimkit.crs.plausible_wgs84`:
#: para coord no vacías, `max(|x|) <= 180 y max(|y|) <= 90` es exactamente
#: `all(plausible_wgs84(x, y))` (mismos bordes inclusivos y NaN ⇒ False).
