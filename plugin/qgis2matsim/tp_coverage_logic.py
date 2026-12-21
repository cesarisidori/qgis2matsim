"""Cobertura de Transporte Público (idea PTV Lines) — lógica pura.

Dadas líneas de transporte (geometrías de línea con id/nombre) y zonas de
población (polígonos con población por zona), calcula cuántas personas
quedan servidas por cada línea y en agregado:

- Buffer configurable (default 400/500 m) alrededor de cada línea.
- Reparto PROPORCIONAL AL ÁREA: una zona aporta
  ``población × área(zona ∩ buffer) / área(zona)`` (asume distribución
  uniforme dentro de la zona; no sobrecuenta la zona completa si el buffer
  solo la roza).
- Agregado: unión de los buffers de todas las líneas (una zona cubierta por
  dos líneas se cuenta UNA vez, sin doble conteo).
- Geometrías nulas/vacías/inválidas de líneas o zonas se ignoran y quedan
  reportadas en ``warnings`` (no rompen el cálculo).
- Sin QGIS/PyQt: recibe WKT (o coordenadas) planos y devuelve dicts. El
  caller valida CRS (el buffer en metros exige CRS proyectado) y materializa
  la capa de memoria.
"""

from __future__ import annotations

#: Buffers que ofrece la UI, en metros.
TP_COVERAGE_BUFFERS = (400.0, 500.0)

#: Nombre de la capa de memoria con el resultado.
TP_COVERAGE_LAYER_NAME = "Cobertura TP"


class TpCoverageError(ValueError):
    """Entrada inservible (sin líneas válidas, buffer no positivo, etc.)."""


def _shapely():
    try:
        import shapely
        from shapely import wkt as shapely_wkt
        from shapely.geometry import LineString, Polygon
    except ImportError as exc:  # pragma: no cover - depende del entorno
        raise TpCoverageError(
            "shapely no está disponible: instálalo (pip install shapely) "
            "para usar la cobertura de TP.") from exc
    return shapely, shapely_wkt, LineString, Polygon


def _geom_of(item: dict, _wkt, _LineString, _Polygon):
    """Geometría válida de un dict con ``wkt`` o ``coords``; None si falla."""
    raw = item.get("wkt")
    if raw:
        try:
            return _wkt.loads(raw)
        except Exception:  # noqa: BLE001 - WKT corrupto: zona/línea descartada
            return None
    coords = item.get("coords")
    if coords and len(coords) >= 2:
        return _LineString(coords)
    return None


def _zone_weight(zone_geom, zone_area, coverage_geom) -> float:
    """Fracción de la zona dentro del área cubierta (0..1).

    Zona sin área útil o sin intersección aporta 0; un ``pop == 0`` da 0 sin
    NaN porque la fracción nunca divide por la población.
    """
    if zone_area <= 0:
        return 0.0
    intersection = zone_geom.intersection(coverage_geom)
    if intersection.is_empty:
        return 0.0
    return min(1.0, max(0.0, intersection.area / zone_area))


def compute_tp_coverage(lines: list[dict], zones: list[dict],
                        buffer_m: float) -> dict:
    """Calcula la población servida por línea y en agregado.

    Args:
        lines: ``[{'line_id': str, 'name': str|None, 'wkt': str, ...}]``.
            ``wkt`` también admite ``coords=[(x, y), ...]`` (≥2 puntos).
        zones: ``[{'population': float|None, 'wkt': str}]``; población
            ``None`` se trata como 0 (y queda avisada).
        buffer_m: radio del buffer en metros (debe ser > 0).

    Returns:
        dict con::

            lines: [{'line_id', 'name', 'buffer_m', 'served', 'zones'}]
            total: población servida por la UNIÓN de los buffers
            warnings: ['...'] con líneas/zonas descartadas y poblaciones nulas

    Raises:
        TpCoverageError: buffer no positivo o ninguna línea con geometría
            válida.
    """
    if not isinstance(buffer_m, (int, float)) or buffer_m <= 0:
        raise TpCoverageError(f"Buffer inválido: {buffer_m!r} (metros > 0).")

    _sh, shapely_wkt, _LineString, _Polygon = _shapely()
    from shapely.ops import unary_union

    warnings: list[str] = []
    prepared_lines: list[tuple[str, str | None, object]] = []
    for line in lines or []:
        line_id = str(line.get("line_id") or "?")
        geom = _geom_of(line, shapely_wkt, _LineString, _Polygon)
        if geom is None or geom.is_empty:
            warnings.append(f"Línea '{line_id}' sin geometría válida: "
                            "no entra en el cálculo.")
            continue
        if not geom.is_valid:
            geom = geom.buffer(0)  # reparación estándar de autointersecciones
        prepared_lines.append((line_id, line.get("name"), geom))
    if not prepared_lines:
        raise TpCoverageError(
            "Ninguna línea con geometría válida: revisá la capa de líneas.")

    prepared_zones: list[tuple[object, float, float]] = []
    for index, zone in enumerate(zones or []):
        geom = _geom_of(zone, shapely_wkt, _LineString, _Polygon)
        if geom is None or geom.is_empty:
            warnings.append(
                f"Zona #{index + 1} sin geometría válida: fuera del cálculo.")
            continue
        if not geom.is_valid:
            geom = geom.buffer(0)
        population = zone.get("population")
        if population is None:
            warnings.append(
                f"Zona #{index + 1} sin población (campo vacío o NULL): "
                "cuenta como 0.")
            population = 0.0
        prepared_zones.append((geom, geom.area, float(population)))

    results = []
    union_buffers = []
    for line_id, name, geom in prepared_lines:
        buffer_geom = geom.buffer(float(buffer_m))
        union_buffers.append(buffer_geom)
        served = 0.0
        zones_hit = 0
        for zone_geom, zone_area, population in prepared_zones:
            if population <= 0:
                continue
            weight = _zone_weight(zone_geom, zone_area, buffer_geom)
            if weight > 0:
                zones_hit += 1
                served += population * weight
        results.append({
            "line_id": line_id,
            "name": name,
            "buffer_m": float(buffer_m),
            "served": served,
            "zones": zones_hit,
        })

    coverage_union = unary_union(union_buffers)
    total = 0.0
    for zone_geom, zone_area, population in prepared_zones:
        if population <= 0:
            continue
        total += population * _zone_weight(zone_geom, zone_area,
                                           coverage_union)

    return {
        "lines": results,
        "total": total,
        "warnings": warnings,
        "buffer_m": float(buffer_m),
        "zones_used": len(prepared_zones),
    }


def format_tp_summary(result: dict) -> str:
    """Resumen de una línea para la barra de mensajes de QGIS."""
    parts = []
    for row in result.get("lines", []):
        name = row.get("name") or row["line_id"]
        parts.append(f"{name} {row['served']:,.0f}")
    return (f"Cobertura TP ({result['buffer_m']:.0f} m): "
            + " · ".join(parts)
            + f" · TOTAL {result['total']:,.0f} personas servidas "
              "(agregado sin doble conteo).").replace(",", ".")
