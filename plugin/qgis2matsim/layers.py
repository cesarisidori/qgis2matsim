"""Carga de las capas del GeoPackage importado en el proyecto QGIS.

Solo se usa desde el hilo GUI (antes de crear el `QgsTask` o tras
`taskCompleted`/`taskTerminated`): crea `QgsVectorLayer`, llama a
`QgsProject.addMapLayer` y libera el dataset destino antes de un reemplazo.
"""

import os

from qgis.core import QgsProject, QgsVectorLayer

# Títulos legibles para las tablas espaciales de matsimkit (esquema C3).
LAYER_TITLES = {
    "mk_nodes": "MATSim nodes",
    "mk_links": "MATSim links",
    "mk_facilities": "MATSim facilities",
    "mk_stops": "MATSim stops",
}


def _dataset_path(source):
    """Ruta del dataset de una capa, sin el sufijo ``|layername=…``."""
    return source.split("|")[0]


def _normalized(path):
    return os.path.normcase(os.path.abspath(path))


def remove_gpkg_layers(gpkg_path):
    """Quita del proyecto las capas OGR cuyo origen es `gpkg_path`.

    Necesario antes de reimportar con *Reemplazar*: en Windows no se puede
    borrar un GeoPackage mientras OGR mantiene abierto el dataset, y
    `Scenario.load(overwrite=True)` hace `os.remove` del destino.

    Returns:
        Número de capas eliminadas del proyecto (0 si no había ninguna).
    """
    if not gpkg_path:
        return 0
    project = QgsProject.instance()
    key = _normalized(gpkg_path)
    ids = [layer_id for layer_id, layer in project.mapLayers().items()
           if layer.source()
           and _normalized(_dataset_path(layer.source())) == key]
    if ids:
        project.removeMapLayers(ids)
    return len(ids)


def add_gpkg_layers(gpkg_path, layer_names):
    """Añade al proyecto las capas del GPKG que existan de verdad.

    Las capas ya cargadas desde el mismo origen no se duplican: se refresca su
    `setDataSource`, de modo que un reemplazo del GeoPackage muestre los datos
    nuevos en vez de los anteriores.

    Returns:
        ``(cargadas, ausentes)``: nombres agregados o refrescados y nombres que
        el proveedor OGR no pudo abrir.
    """
    project = QgsProject.instance()
    existing = {layer.source(): layer for layer in project.mapLayers().values()}
    loaded, missing = [], []
    for name in layer_names:
        source = f"{gpkg_path}|layername={name}"
        layer = existing.pop(source, None)
        if layer is not None:
            if isinstance(layer, QgsVectorLayer):
                layer.setDataSource(source, layer.name(), "ogr")
                loaded.append(name)
            continue
        layer = QgsVectorLayer(source, LAYER_TITLES.get(name, name), "ogr")
        if not layer.isValid():
            missing.append(name)
            continue
        project.addMapLayer(layer)
        loaded.append(name)
    return loaded, missing
