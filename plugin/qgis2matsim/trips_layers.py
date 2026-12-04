"""Capa de líneas OD de los viajes (`output_trips`) de una simulación."""

import math
import os
import xml.etree.ElementTree as ET

from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsVectorLayer


from .text_values import _to_float  # noqa: F401 - nombre histórico re-exportado


_TRIP_FIELDS = (
    ("person", "string", 80),
    ("trip_id", "string", 80),
    ("dep_time", "string", 16),
    ("trav_time", "string", 16),
    ("traveled_distance", "double", 0),
    ("main_mode", "string", 40),
    ("longest_distance_mode", "string", 40),
    ("start_activity_type", "string", 40),
    ("end_activity_type", "string", 40),
)


def _trip_field_defs():
    defs = []
    for name, field_type, length in _TRIP_FIELDS:
        if field_type == "string" and length:
            defs.append(f"field={name}:string({length})")
        else:
            defs.append(f"field={name}:{field_type}")
    return defs


def _new_trips_layer(layer_name, crs_authid):
    """Capa de líneas OD (una por trip) con el esquema `_TRIP_FIELDS`."""
    from qgis.core import QgsVectorLayer

    crs_part = f"crs={crs_authid}&" if crs_authid else ""
    uri = f"LineString?{crs_part}" + "&".join(_trip_field_defs())
    layer = QgsVectorLayer(uri, layer_name, "memory")
    return layer if layer.isValid() else None


def _trip_coordinates(row):
    """``((x1, y1), (x2, y2))`` del trip, o ``None`` si faltan coordenadas."""
    points = []
    for prefix in ("start", "end"):
        x = _to_float(row.get(f"{prefix}_x"))
        y = _to_float(row.get(f"{prefix}_y"))
        if x is None or y is None:
            return None
        points.append((x, y))
    return tuple(points)


def _trip_geometry(row):
    coordinates = _trip_coordinates(row)
    if coordinates is None:
        return None
    start, end = coordinates
    return QgsGeometry.fromPolylineXY(
        [QgsPointXY(*start), QgsPointXY(*end)])


def _trip_distance(row):
    distance = _to_float(row.get("traveled_distance"))
    if distance is not None:
        return distance
    coordinates = _trip_coordinates(row)
    if coordinates is None:
        return None
    (x1, y1), (x2, y2) = coordinates
    return math.hypot(x2 - x1, y2 - y1)


def _set_trip_attributes(feat, fields, row):
    main_mode = row.get("main_mode") or row.get("longest_distance_mode") or ""
    values = {
        "person": row.get("person"),
        "trip_id": row.get("trip_id"),
        "dep_time": row.get("dep_time"),
        "trav_time": row.get("trav_time"),
        "traveled_distance": _trip_distance(row),
        "main_mode": main_mode,
        "longest_distance_mode": row.get("longest_distance_mode") or "",
        "start_activity_type": row.get("start_activity_type") or "",
        "end_activity_type": row.get("end_activity_type") or "",
    }
    for name, value in values.items():
        index = fields.indexFromName(name)
        if index >= 0:
            feat.setAttribute(index, value)


def _trip_feature(fields, row):
    feat = QgsFeature(fields)
    _set_trip_attributes(feat, fields, row)
    geometry = _trip_geometry(row)
    if geometry is not None:
        feat.setGeometry(geometry)
    return feat


#: Color por ``main_mode`` para las líneas OD (opacidad baja para no tapar
#: la red debajo); todo modo no listado cae en la regla ELSE (gris).
TRIPS_MODE_COLORS = {
    "car": "#1976d2",
    "ride": "#ef6c00",
    "pt": "#7b1fa2",
    "walk": "#2e7d32",
    "bike": "#f9a825",
    "freight": "#5d4037",
}

#: Ancho por ``traveled_distance`` (metros, lineal y recortado): los viajes
#: cortos no se ven como agujas y los largos dominan el mapa sin espesarse
#: infinito. ``≤ min`` → ancho mínimo; ``≥ max`` → ancho máximo. Rango
#: `[VERIFICADO]` con la corrida de Rosario (p95 = 7.8 km): la mitad de la
#: escala quedaba desperdiciada con 15 km de tope.
TRIPS_WIDTH_MIN_M = 500.0
TRIPS_WIDTH_MAX_M = 7800.0
TRIPS_WIDTH_MIN_MM = 0.10
TRIPS_WIDTH_MAX_MM = 2.2


def _trips_width_expression() -> str:
    """Expresión del ancho de trazo (mm) por ``traveled_distance``.

    NULL (campo ausente) hace que la propiedad data-defined caiga al ancho
    estático del símbolo.
    """
    span = TRIPS_WIDTH_MAX_M - TRIPS_WIDTH_MIN_M
    return (f'({TRIPS_WIDTH_MIN_MM:g} + {TRIPS_WIDTH_MAX_MM - TRIPS_WIDTH_MIN_MM:g} '
            f'* clamp(0, ("traveled_distance" - {TRIPS_WIDTH_MIN_M:g}) '
            f'/ {span:g}, 1))')


def _apply_trips_symbology(layer):
    """Rule-based por ``main_mode`` (color) con ancho por ``traveled_distance``.

    300k líneas OD sin clasificar se ven como un bloque opaco; el color
    distingue el modo y el ancho muestra la jerarquía de distancia.
    """
    from qgis.core import QgsLineSymbol, QgsProperty, QgsRuleBasedRenderer

    field_names = [f.name() for f in layer.fields()]
    if "main_mode" not in field_names:
        return False
    width_expr = None
    if "traveled_distance" in field_names:
        width_expr = _trips_width_expression()

    def _symbol(color: str, width: str) -> QgsLineSymbol:
        symbol = QgsLineSymbol.createSimple(
            {"color": color, "width": width, "line_style": "solid"})
        if width_expr:
            symbol.symbolLayer(0).setDataDefinedProperty(
                symbol.symbolLayer(0).Property.StrokeWidth,
                QgsProperty.fromExpression(width_expr))
        return symbol

    root_rule = QgsRuleBasedRenderer.Rule(None)
    for mode, color in TRIPS_MODE_COLORS.items():
        symbol = _symbol(color, "0.26")
        symbol.setOpacity(0.4)
        rule = QgsRuleBasedRenderer.Rule(symbol)
        rule.setFilterExpression(f'"main_mode" = \'{mode}\'')
        rule.setLabel(mode)
        root_rule.appendChild(rule)
    symbol_else = _symbol("#9e9e9e", "0.22")
    symbol_else.setOpacity(0.4)
    rule_else = QgsRuleBasedRenderer.Rule(symbol_else)
    rule_else.setFilterExpression("ELSE")
    rule_else.setLabel("otros modos")
    root_rule.appendChild(rule_else)
    layer.setRenderer(QgsRuleBasedRenderer(root_rule))
    return True


def _create_trips_layer_from_rows(rows, layer_name, crs_authid):
    """Trips de un CSV/TSV (``output_trips.csv*``) como líneas OD."""
    layer = _new_trips_layer(layer_name, crs_authid)
    if layer is None:
        return None
    fields = layer.fields()
    features = [_trip_feature(fields, row) for row in rows]
    if features:
        layer.dataProvider().addFeatures(features)
        layer.updateExtents()
    _apply_trips_symbology(layer)
    return layer


def _trip_row_from_xml(person_id, trip, acts, attributes):
    """Fila normalizada de un ``<trip>`` (CSV y XML comparten consumidor)."""
    def attribute(*names):
        for name in names:
            for source in (attributes, trip.attrib):
                value = source.get(name)
                if value is not None and str(value).strip():
                    return str(value).strip()
        return None

    row = {
        "person": person_id,
        "trip_id": attribute("id", "trip_id"),
        "dep_time": attribute("dep_time"),
        "trav_time": attribute("trav_time"),
        "traveled_distance": attribute("traveled_distance", "distance"),
        "main_mode": attribute("main_mode"),
        "longest_distance_mode": attribute("longest_distance_mode"),
        "start_activity_type": attribute("start_activity_type"),
        "end_activity_type": attribute("end_activity_type"),
    }
    if acts:
        row["start_activity_type"] = (row["start_activity_type"]
                                      or acts[0].get("type"))
        row["end_activity_type"] = (row["end_activity_type"]
                                    or acts[-1].get("type"))
        row["start_x"] = acts[0].get("x")
        row["start_y"] = acts[0].get("y")
        row["end_x"] = acts[-1].get("x")
        row["end_y"] = acts[-1].get("y")
    if not row["main_mode"]:
        row["main_mode"] = row["longest_distance_mode"]
    return row


def _iter_trip_rows_from_xml(path):
    """Genera filas de ``output_trips.xml*`` con ``iterparse`` (streaming).

    No se materializa el árbol: cada ``<trip>`` se extrae, se convierte en fila
    y se limpia. Soporta ``.gz``/``.zst`` vía `matsimkit.compress`.
    """
    from matsimkit.compress import open_binary

    person_id = ""
    current = None
    acts = []
    attributes = {}
    with open_binary(path) as stream:
        for event, element in ET.iterparse(stream, events=("start", "end")):
            tag = element.tag.rsplit("}", 1)[-1]
            if event == "start":
                if tag == "person":
                    person_id = element.get("id", "")
                elif tag == "trip":
                    current = element
                    acts = []
                    attributes = {}
                elif current is not None and tag == "act":
                    acts.append(dict(element.attrib))
            else:
                if current is not None and tag in ("attribute", "param"):
                    # El texto solo está disponible al cerrar el elemento.
                    name = element.get("name") or element.get("key") or ""
                    if name:
                        attributes[name] = (element.text or "").strip()
                if tag == "trip" and current is not None:
                    yield _trip_row_from_xml(person_id, current, acts,
                                             attributes)
                    current = None
                    element.clear()
                elif tag == "person":
                    person_id = ""
                    element.clear()


def _create_trips_layer_from_xml(path, layer_name, crs_authid):
    """Trips de ``output_trips.xml*`` como líneas OD, en lotes."""
    layer = _new_trips_layer(layer_name, crs_authid)
    if layer is None:
        return None
    fields = layer.fields()
    provider = layer.dataProvider()
    batch = []
    for row in _iter_trip_rows_from_xml(path):
        batch.append(_trip_feature(fields, row))
        if len(batch) >= 5000:
            provider.addFeatures(batch)
            batch = []
    if batch:
        provider.addFeatures(batch)
    layer.updateExtents()
    _apply_trips_symbology(layer)
    return layer


def _is_csv_trips(path) -> bool:
    """El archivo de trips es CSV (``.csv``/``.csv.gz``/``.csv.zst``)."""
    lowered = os.path.basename(path).lower()
    for suffix in (".zst", ".gz"):
        if lowered.endswith(suffix):
            lowered = lowered[:-len(suffix)]
    return lowered.endswith(".csv") or lowered.endswith(".tsv")

