"""Acceso a las capas del panel de Ajuste Rápido (PyQGIS, sin widgets).

Separa del dock la lectura de datos QGIS: identificar el link, buscar la red
de sesión (``mk_links``), leer atributos de la capa actual/red/calibración y
los conteos horarios. El panel solo orquesta y pinta; así queda por debajo
del límite de tamaño y estas funciones se pueden probar con capas de memoria.
"""

from __future__ import annotations

from qgis.core import QgsFeatureRequest, QgsProject

from .counts_layers import (COUNTS_LAYER_NAME, GEH_LAYER_NAME,
                            counts_hours_for_link, is_network_layer,
                            network_id_field)
from .counts_logic import canonical_link_id
from .edit_logic import session_table
from .quick_adjust_logic import _quoted, hourly_volume_fields

#: Campos que el panel lee de Resultados/Calibración y de la red de sesión.
LINK_FIELDS = ("capacity", "freespeed", "length", "vol_car", "v_c_ratio",
               "LOS", "permlanes", "type", "modes")


def find_network_layer(iface, project=None):
    """``(capa, campo_id)`` de la red de sesión ``mk_links``, o ``(None, None)``.

    Prioriza la capa activa (la que el usuario está editando) y después
    cualquier ``mk_links`` del proyecto.
    """
    project = project if project is not None else QgsProject.instance()

    def is_session_mk_links(layer):
        return (session_table(layer.source()) == "mk_links" or
                layer.customProperty("qgis2matsim/session_table") == "mk_links")

    active = iface.activeLayer() if iface is not None else None
    if active and is_network_layer(active) and is_session_mk_links(active):
        id_field = network_id_field(active)
        if id_field:
            return active, id_field

    for layer in project.mapLayers().values():
        if is_session_mk_links(layer) and is_network_layer(layer):
            id_field = network_id_field(layer)
            if id_field:
                return layer, id_field
    return None, None


def link_id_from_feature(layer, feature) -> str | None:
    """Id canónico del feature (``id``/``link_id``/``link``), o ``None``."""
    if layer is None or feature is None:
        return None
    for name in ("id", "link_id", "link"):
        if layer.fields().indexFromName(name) < 0:
            continue
        value = feature[name]
        if value is not None:
            return canonical_link_id(value)
    return None


def _null(value) -> bool:
    """NULL de PyQt (``QVariant`` con ``isNull``) además de ``None``."""
    if value is None:
        return True
    return bool(hasattr(value, "isNull") and value.isNull())


def values_from_feature(layer, feature, names=LINK_FIELDS) -> dict:
    """Atributos presentes y no vacíos del feature (números cuando se puede)."""
    if layer is None or feature is None:
        return {}
    data: dict = {}
    for name in names:
        if layer.fields().indexFromName(name) < 0:
            continue
        value = feature[name]
        if _null(value) or str(value).strip() == "":
            continue
        try:
            data[name] = float(value)
        except (TypeError, ValueError):
            data[name] = value
    return data


def feature_for_link(layer, id_field, link_id):
    """Feature de ``link_id`` en la red, o ``None``."""
    if layer is None or not id_field:
        return None
    request = QgsFeatureRequest().setFilterExpression(
        f'"{id_field}" = {_quoted(link_id)}').setLimit(1)
    return next(layer.getFeatures(request), None)


def network_data(layer, id_field, link_id) -> dict:
    """Atributos del link en la red de sesión."""
    return values_from_feature(layer, feature_for_link(layer, id_field,
                                                       link_id))


def calibration_data(project, current_layer, link_id) -> dict:
    """``observado`` y ``geh_max_hora`` del link en la capa «Calibración GEH»."""
    cal_layers = project.mapLayersByName(GEH_LAYER_NAME)
    if cal_layers:
        layer = cal_layers[0]
    elif current_layer is not None and current_layer.name() == GEH_LAYER_NAME:
        layer = current_layer
    else:
        return {}

    wanted = tuple(
        name for name in ("observado", "geh_max_hora")
        if layer.fields().indexFromName(name) >= 0)
    if not wanted:
        return {}

    for name in ("link_id", "link", "id"):
        if layer.fields().indexFromName(name) < 0:
            continue
        request = QgsFeatureRequest().setFilterExpression(
            f'"{name}" = {_quoted(link_id)}').setLimit(1)
        for feature in layer.getFeatures(request):
            data = {}
            for field in wanted:
                value = feature[field]
                if _null(value) or str(value).strip() == "":
                    continue
                try:
                    data[field] = float(value)
                except (TypeError, ValueError):
                    continue
            return data
        break
    return {}


def counts_hours(project, current_layer, link_id):
    """``(hourly, daily)`` del link en la capa «Conteos» del proyecto."""
    layers = project.mapLayersByName(COUNTS_LAYER_NAME)
    layer = layers[0] if layers else None
    if (layer is None and current_layer is not None
            and current_layer.name() == COUNTS_LAYER_NAME):
        layer = current_layer
    if layer is None:
        return {}, None
    return counts_hours_for_link(layer, link_id)


def hourly_values(layer, feature) -> dict[int, float]:
    """``{hora: valor}`` de los campos horarios del feature (si existen)."""
    if layer is None or feature is None:
        return {}
    values: dict[int, float] = {}
    for hour, field_name in hourly_volume_fields(layer.fields()).items():
        value = feature[field_name]
        if _null(value) or str(value).strip() == "":
            continue
        try:
            values[hour] = float(value)
        except (TypeError, ValueError):
            continue
    return values


def simulated_hourly(current_layer, current_feature, network_layer,
                     network_id_field, link_id) -> dict[int, float]:
    """Volúmenes simulados por hora si las capas traen campos ``vol_<h>``.

    ``vol_car`` es DIARIO y no se reparte por hora: sin campos horarios
    explícitos no hay simulado por hora en las capas (el dock puede completar
    la hora con ``linkstats``).
    """
    values = hourly_values(current_layer, current_feature)
    if (network_layer is None or not network_id_field or
            not hourly_volume_fields(network_layer.fields())):
        return values
    feature = feature_for_link(network_layer, network_id_field, link_id)
    for hour, value in hourly_values(network_layer, feature).items():
        values.setdefault(hour, value)
    return values


def zoom_to_link(iface, layer, id_field, link_id) -> bool:
    """Ajusta el canvas al bounding box del link; ``False`` si no hay geometría."""
    feature = feature_for_link(layer, id_field, link_id)
    if feature is None:
        return False
    geometry = feature.geometry()
    if not geometry or geometry.isNull():
        return False
    canvas = iface.mapCanvas()
    canvas.setExtent(geometry.boundingBox())
    canvas.refresh()
    return True
