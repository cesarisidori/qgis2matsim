"""Carga de las capas del GeoPackage importado en el proyecto QGIS.

Solo se usa desde el hilo GUI (tras `taskCompleted`/`taskTerminated`): crea
`QgsVectorLayer` y llama a `QgsProject.addMapLayer`, objetos de la GUI.
"""

from qgis.core import QgsProject, QgsVectorLayer

# Títulos legibles para las tablas espaciales de matsimkit (esquema C3).
LAYER_TITLES = {
    "mk_nodes": "MATSim nodes",
    "mk_links": "MATSim links",
    "mk_facilities": "MATSim facilities",
    "mk_stops": "MATSim stops",
}


def add_gpkg_layers(gpkg_path, layer_names):
    """Añade al proyecto las capas del GPKG que existan de verdad.

    Returns:
        ``(agregadas, ausentes)``: nombres agregados y nombres que el proveedor
        OGR no pudo abrir. Las capas ya presentes con el mismo origen se omiten
        para no duplicar.
    """
    project = QgsProject.instance()
    sources = {layer.source() for layer in project.mapLayers().values()}
    added, missing = [], []
    for name in layer_names:
        source = f"{gpkg_path}|layername={name}"
        if source in sources:
            continue
        layer = QgsVectorLayer(source, LAYER_TITLES.get(name, name), "ogr")
        if not layer.isValid():
            missing.append(name)
            continue
        project.addMapLayer(layer)
        sources.add(source)
        added.append(name)
    return added, missing
