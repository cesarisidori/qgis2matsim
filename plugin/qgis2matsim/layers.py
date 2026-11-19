"""Carga de las capas del GeoPackage importado en el proyecto QGIS.

Solo se usa desde el hilo GUI (antes de crear el `QgsTask` o tras
`taskCompleted`/`taskTerminated`): crea `QgsVectorLayer`, llama a
`QgsProject.addMapLayer` y libera el dataset destino antes de un reemplazo.
"""

import os

from qgis.core import (QgsDefaultValue, QgsFeatureRequest,
                       QgsFieldConstraints, QgsProject, QgsVectorLayer)
from qgis.PyQt.QtCore import QObject

from .edit_logic import (LINK_DEFAULTS, MANDATORY_FIELDS,
                         format_commit_blockers, mandatory_nulls,
                         next_numeric_id)

# Títulos legibles para las tablas espaciales de matsimkit (esquema C3).
LAYER_TITLES = {
    "mk_nodes": "MATSim nodes",
    "mk_links": "MATSim links",
    "mk_facilities": "MATSim facilities",
    "mk_stops": "MATSim stops",
}

#: Registro de slots vivos para que PyQt no los recolecte con la conexión
#: puesta (featureAdded/aboutToCommitChanges son señales de la capa, que vive
#: en el proyecto más allá del plugin): ``{layer_id: slot}``.
_SESSION_SLOTS: dict[str, object] = {}

#: Capas ya configuradas EN ESTA SESIÓN (``{(layer.id(), tabla)}``), NO en una
#: custom property de la capa: la custom property persistiría en el proyecto
#: y al reabrirlo bloquearía el rearme de las conexiones (que sí son de
#: sesión, PyQGIS no las serializa).
_SESSION_CONFIGURED: set = set()


def _prune_dead_slots():
    """Suelta los slots de capas ya destruidas (proyecto cerrado/reemplazado)."""
    try:
        import sip
    except ImportError:  # noqa: BLE001 - ambiente sin sip (no debería ocurrir)
        sip = None
    for key, slots in list(_SESSION_SLOTS.items()):
        if sip is not None and sip.isdeleted(slots._layer):
            _SESSION_SLOTS.pop(key, None)
            _SESSION_CONFIGURED.discard((key, slots.table))


def _pythonize(value):
    """QVariant NULL → None (PyQt no convierte los NULL a None en 3.44).

    Los valores no NULL llegan ya convertidos a python; solo los NULL quedan
    como `QVariant` y `str()` sobre ellos NO es la cadena vacía.
    """
    if value is not None and hasattr(value, "isNull") and value.isNull():
        return None
    return value


def _python_attrs(feature) -> dict:
    """Atributos del feature con los QVariant NULL ya convertidos a None."""
    return {field.name(): _pythonize(feature.attribute(field.name()))
            for field in feature.fields()}


def _layer_table(layer) -> str | None:
    """Nombre de tabla matsimkit de una capa del GPKG de sesión.

    Las capas OGR llevan ``|layername=mk_links`` en la fuente; las de memoria
    (tests, plantillas) se reconocen por el título de la capa.
    """
    source = layer.source() or ""
    if "|layername=" in source:
        name = source.rsplit("|layername=", 1)[1]
        return name if name in MANDATORY_FIELDS else None
    for table, title in LAYER_TITLES.items():
        if layer.name() == title and table in MANDATORY_FIELDS:
            return table
    return None


def _session_autoid(layer, fid):
    """Slot de `featureAdded`: completa el ``id`` NULL con el siguiente libre.

    Ids numéricos existentes definen el máximo; ids con texto se ignoran.
    Se llama en el hilo GUI (señal del buffer de edición).
    """
    try:
        feature = layer.getFeature(fid)
        if not feature.isValid() or feature.fields().indexOf("id") < 0:
            return
        current = _pythonize(feature["id"])
        if current is not None and str(current) != "":
            return
        # Escaneo ligero: sin geometría y solo el campo id (dibujar N links
        # hace N escaneos; sin el subset sería la capa completa por feature).
        request = QgsFeatureRequest()
        request.setFlags(QgsFeatureRequest.NoGeometry)
        request.setSubsetOfAttributes(["id"], layer.fields())
        existing = []
        for other in layer.getFeatures(request):
            if other.id() != fid:
                existing.append(_pythonize(other["id"]))
        layer.changeAttributeValue(fid, feature.fields().indexOf("id"),
                                   next_numeric_id(existing))
    except Exception as exc:  # noqa: BLE001 - un slot no puede tirar a QGIS
        from qgis.core import Qgis, QgsMessageLog
        QgsMessageLog.logMessage(f"autoid falló: {exc}", "QGIS2MATSim",
                                 Qgis.Warning)


def _session_commit_guard(layer):
    """Slot de `beforeCommitChanges`: avisa de obligatorios NULL al guardar.

    El veto nativo del commit (`QgsVectorLayer.setAllowCommit`) NO está
    expuesto en los bindings de PyQGIS 3.44, así que este guardia AVISA con la
    lista de filas inválidas; la red MATSim queda protegida igualmente porque
    «Registrar ediciones de red» rechaza las ediciones con id ilegible y el
    XML se genera desde el journal, no desde la tabla.
    """
    try:
        blockers = []
        buffer = layer.editBuffer()
        if buffer is not None:
            for fid, feature in buffer.addedFeatures().items():
                missing = mandatory_nulls(_python_attrs(feature))
                if missing:
                    blockers.append({"fid": fid, "fields": missing})
            for fid, changes in buffer.changedAttributeValues().items():
                feature = layer.getFeature(fid)
                if not feature.isValid():
                    continue
                fields = layer.fields()
                values = {f.name(): _pythonize(feature.attribute(f.name()))
                          for f in fields}
                for index, value in changes.items():
                    if 0 <= index < len(fields):
                        values[fields.at(index).name()] = _pythonize(value)
                missing = mandatory_nulls(values)
                if missing:
                    blockers.append({"fid": fid, "fields": missing})
        if blockers:
            detail = format_commit_blockers(blockers)
            from qgis.core import Qgis, QgsMessageLog
            message = (f"«{layer.name()}» guarda cambios con campos "
                       f"obligatorios vacíos ({detail}): esos features NO son "
                       "válidos como nodo/link de MATSim (id consecutivo, "
                       "from_id y to_id del extremo). Corrígelos en la "
                       "tabla; «Registrar ediciones de red» rechazará los "
                       "cambios con id ilegible.")
            QgsMessageLog.logMessage(message, "QGIS2MATSim", Qgis.Critical)
            iface = None
            try:
                from qgis.utils import iface as iface
            except Exception:  # noqa: BLE001 - sin GUI (tests) no hay barra
                iface = None
            if iface is not None:
                iface.messageBar().pushCritical("QGIS2MATSim", message)
    except Exception as exc:  # noqa: BLE001 - un slot no puede tirar a QGIS
        from qgis.core import Qgis, QgsMessageLog
        QgsMessageLog.logMessage(f"guardia de commit falló: {exc}",
                                 "QGIS2MATSim", Qgis.Warning)


def configure_session_editing(layer) -> bool:
    """Configura la capa de sesión para crear nodos/links dibujando (0.9.1).

    - valores por defecto de «MATSim links»: ``modes='car'``,
      ``capacity=3600``, ``freespeed=13.89``, ``permlanes=1`` (solo al crear:
      sin `applyOnUpdate`, que pisaría ediciones del usuario);
    - restricciones NotNull duras de los campos obligatorios: el formulario
      de digitalización no acepta el feature hasta llenarlos;
    - autoid: `featureAdded` completa el ``id`` NULL con el siguiente número
      libre de la capa;
    - guardia de `beforeCommitChanges`: avisa de filas con obligatorios NULL
      al guardar.

    Idempotente POR SESIÓN (registro ``_SESSION_CONFIGURED``, no una custom
    property de la capa: esa persistiría en el proyecto y al reabrirlo
    bloquearía el rearme de las conexiones, que PyQGIS no serializa). Al
    reabrir el proyecto o refrescar la capa, `add_gpkg_layers`/`_on_project_read`
    vuelven a llamar aquí y las conexiones se rearman. Aplica solo a
    ``mk_nodes`` y ``mk_links``. Devuelve ``True`` si la capa quedó configurada.
    """
    table = _layer_table(layer)
    if table is None or not isinstance(layer, QgsVectorLayer):
        return False
    _prune_dead_slots()
    key = (layer.id(), table)
    if key in _SESSION_CONFIGURED and layer.id() in _SESSION_SLOTS:
        return False
    fields = layer.fields()
    if table == "mk_links":
        for name, value in LINK_DEFAULTS.items():
            index = fields.indexOf(name)
            if index >= 0:
                layer.setDefaultValueDefinition(index, QgsDefaultValue(value, False))
    for name in MANDATORY_FIELDS.get(table, ()):
        index = fields.indexOf(name)
        if index >= 0:
            layer.setFieldConstraint(index, QgsFieldConstraints.ConstraintNotNull,
                                     QgsFieldConstraints.ConstraintStrengthHard)
    slots = _SessionSlots(layer, table)
    layer.featureAdded.connect(slots.autoid)
    layer.beforeCommitChanges.connect(slots.commit_guard)
    _SESSION_SLOTS[layer.id()] = slots
    _SESSION_CONFIGURED.add(key)
    return True


class _SessionSlots(QObject):
    """Contenedor de slots con dueño: PyQt no recolecta los bound methods."""

    def __init__(self, layer, table: str):
        super().__init__()
        self._layer = layer
        self.table = table

    def autoid(self, fid):
        _session_autoid(self._layer, fid)

    def commit_guard(self):
        _session_commit_guard(self._layer)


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
                configure_session_editing(layer)
                loaded.append(name)
            continue
        layer = QgsVectorLayer(source, LAYER_TITLES.get(name, name), "ogr")
        if not layer.isValid():
            missing.append(name)
            continue
        project.addMapLayer(layer)
        configure_session_editing(layer)
        loaded.append(name)
    return loaded, missing
