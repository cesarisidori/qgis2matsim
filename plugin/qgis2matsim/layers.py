"""Carga de las capas del GeoPackage importado en el proyecto QGIS.

Solo se usa desde el hilo GUI (antes de crear el `QgsTask` o tras
`taskCompleted`/`taskTerminated`): crea `QgsVectorLayer`, llama a
`QgsProject.addMapLayer` y libera el dataset destino antes de un reemplazo.
"""

import os

from qgis.core import (QgsDefaultValue, QgsFeature, QgsFeatureRequest,
                       QgsFieldConstraints, QgsGeometry, QgsPointXY,
                       QgsProject, QgsVectorLayer, QgsVectorLayerJoinInfo,
                       QgsRasterLayer, QgsMessageLog, Qgis,
                       QgsGraduatedSymbolRenderer, QgsRendererRange, QgsSymbol,
                       QgsRuleBasedRenderer, QgsLineSymbol,
                       QgsExpression, QgsExpressionContext, QgsExpressionContextUtils,
                       QgsProperty)
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtCore import QObject

from .edit_logic import (EDITABLE_LINK_ATTRS, LINK_DEFAULTS,
                         MANDATORY_FIELDS, NODE_DEFAULTS,
                         endpoint_node_expression, format_commit_blockers,
                         mandatory_nulls, next_id_expression, next_numeric_id)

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


def _blank(value):
    """NULL QGIS o cadena vacía → ``True`` (campo sin llenar por el usuario)."""
    value = _pythonize(value)
    return value is None or str(value).strip() == ""


def _meter_tolerance(layer):
    """1 m expresado en las unidades de la capa (tolerancia de snapping).

    Con CRS proyectado es 1.0 (unidades = metros); con CRS geográfico el
    factor metros→grados (≈9e-6). Si el CRS no declara unidades, 0.01.
    """
    try:
        from qgis.core import Qgis, QgsUnitTypes
        factor = QgsUnitTypes.fromUnitToUnitFactor(
            Qgis.DistanceUnit.Meters, layer.crs().mapUnits())
        if factor and factor > 0:
            return factor
    except Exception:  # noqa: BLE001 - CRS raro: tolerancia conservadora
        pass
    return 0.01


def _sibling_session_layer(layer, table):
    """Capa de sesión `table` del MISMO dataset, o ``None``.

    Las capas OGR se emparejan por ruta del dataset normalizada; las de
    memoria (tests, plantillas) por título («MATSim nodes»/«MATSim links»).
    """
    source = layer.source() or ""
    path = _normalized(_dataset_path(source)) if "|layername=" in source else None
    for other in QgsProject.instance().mapLayers().values():
        if other is layer:
            continue
        if _layer_table(other) != table:
            continue
        other_path = _normalized(_dataset_path(other.source() or "")) \
            if "|layername=" in (other.source() or "") else None
        if path is not None and other_path is not None:
            if other_path == path:
                return other
        elif path is None and other_path is None:
            return other  # dos memory layers del mismo título (tests)
    return None


def _link_endpoint_defaults(links_layer, nodes_layer):
    """Defaults de ``from_id``/``to_id`` apuntando a `nodes_layer`."""
    tolerance = _meter_tolerance(links_layer)
    return {"from_id": endpoint_node_expression(nodes_layer.id(),
                                                 "start_point", tolerance),
            "to_id": endpoint_node_expression(nodes_layer.id(),
                                               "end_point", tolerance)}


def _patch_sibling_links_defaults(nodes_layer):
    """Completa from/to de los ``mk_links`` del dataset cuando llegan tarde.

    El import añade las capas en orden de tabla: ``mk_links`` se configura
    ANTES de que exista ``mk_nodes`` en el proyecto y sus defaults de
    extremos quedan sin armar. Aquí se corrigen al configurar la capa de
    nodos, sea desde el import, el reimport (Reemplazar) o la reapertura
    del proyecto. Idempotente: un links que ya tiene el default no se toca
    (respeta una versión que apunte a otra capa de nodos).
    """
    for links in QgsProject.instance().mapLayers().values():
        if links is nodes_layer or _layer_table(links) != "mk_links":
            continue
        source = links.source() or ""
        nodes_source = nodes_layer.source() or ""
        links_path = (_normalized(_dataset_path(source))
                      if "|layername=" in source else None)
        nodes_path = (_normalized(_dataset_path(nodes_source))
                      if "|layername=" in nodes_source else None)
        if (links_path, nodes_path) != (None, None) \
                and links_path != nodes_path:
            continue  # datasets distintos: no es su hermano
        fields = links.fields()
        index = fields.indexOf("from_id")
        if index < 0:
            continue
        current = fields.at(index).defaultValueDefinition().expression()
        if "geometry(@parent)" in current:
            continue  # ya armado
        for name, value in _link_endpoint_defaults(links, nodes_layer).items():
            index = fields.indexOf(name)
            if index >= 0:
                links.setDefaultValueDefinition(
                    index, QgsDefaultValue(value, False))


def _nearest_node_id(nodes_layer, point, tolerance):
    """Id del nodo más cercano a ``point`` (QgsPointXY) dentro de tolerance.

    ``None`` si no hay nodo cerca (el extremo queda a mano del usuario).
    Incluye nodos sin confirmar del buffer (recién dibujados).
    """
    point_geom = None
    best = best_distance = None
    for node in nodes_layer.getFeatures():
        geom = node.geometry()
        if geom.isEmpty():
            continue
        if point_geom is None:
            from qgis.core import QgsGeometry, QgsPointXY
            point_geom = QgsGeometry.fromPointXY(point)
        distance = point_geom.distance(geom)
        if distance <= tolerance and (best_distance is None
                                      or distance < best_distance):
            best, best_distance = node, distance
    return None if best is None else _pythonize(best["id"])


def _session_autofill(layer, fid):
    """Slot de `featureAdded`: completa los campos vacíos del feature nuevo.

    - ``id`` (nodos y links): siguiente número libre; ids numéricos
      existentes definen el máximo, los de texto se ignoran.
    - ``x``/``y`` (nodos): coordenadas de la geometría dibujada (unidades
      de la capa, las mismas con las que el export materializa el <node>).
    - ``length`` (links): longitud planar de la geometría dibujada.
    - ``from_id``/``to_id`` (links): id del nodo más cercano a cada extremo
      dentro de 1 m; sin nodo cerca quedan NULL para llenar a mano.

    Solo completa campos VACÍOS: lo que el usuario escribió en la forma
    gana. Se llama en el hilo GUI (señal del buffer de edición).
    """
    try:
        feature = layer.getFeature(fid)
        if not feature.isValid():
            return
        fields = layer.fields()
        if fields.indexOf("id") < 0:
            return
        if _blank(feature["id"]):
            # Escaneo ligero: sin geometría y solo el campo id (dibujar N
            # links hace N escaneos; sin el subset sería la capa completa).
            request = QgsFeatureRequest()
            request.setFlags(QgsFeatureRequest.NoGeometry)
            request.setSubsetOfAttributes(["id"], fields)
            existing = []
            for other in layer.getFeatures(request):
                if other.id() != fid:
                    existing.append(_pythonize(other["id"]))
            layer.changeAttributeValue(fid, fields.indexOf("id"),
                                       next_numeric_id(existing))
        table = _layer_table(layer)
        geometry = feature.geometry()
        if geometry is None or geometry.isEmpty():
            return
        if table == "mk_nodes":
            point = geometry.constGet()
            if not hasattr(point, "x"):
                return
            for name, value in (("x", point.x()), ("y", point.y())):
                index = fields.indexOf(name)
                if index >= 0 and _blank(feature[name]):
                    layer.changeAttributeValue(fid, index, value)
            return
        if table != "mk_links":
            return
        index = fields.indexOf("length")
        if index >= 0 and _blank(feature["length"]):
            layer.changeAttributeValue(fid, index, geometry.length())
        nodes = _sibling_session_layer(layer, "mk_nodes")
        if nodes is None:
            return
        curve = geometry.constGet()
        if not hasattr(curve, "startPoint"):
            return
        from qgis.core import QgsPointXY
        tolerance = _meter_tolerance(layer)
        for name, point in (("from_id", curve.startPoint()),
                            ("to_id", curve.endPoint())):
            index = fields.indexOf(name)
            if index < 0 or not _blank(feature[name]):
                continue
            node_id = _nearest_node_id(
                nodes, QgsPointXY(point.x(), point.y()), tolerance)
            if node_id is not None:
                layer.changeAttributeValue(fid, index, node_id)
    except Exception as exc:  # noqa: BLE001 - un slot no puede tirar a QGIS
        from qgis.core import Qgis, QgsMessageLog
        QgsMessageLog.logMessage(f"autofill falló: {exc}", "QGIS2MATSim",
                                 Qgis.Warning)


def _session_commit_guard(layer):
    """Slot de `beforeCommitChanges`: avisa al guardar directo.

    El veto nativo del commit (`QgsVectorLayer.setAllowCommit`) NO está
    expuesto en los bindings de PyQGIS 3.44, así que este guardia AVISA y no
    veta. Dos avisos:

    - obligatorios NULL en las filas que se guardan;
    - guardado directo (0.9.4): el buffer trae altas o ediciones de links
      registrables y NO es el commit del propio «Registrar ediciones de
      red» — es el «Guardar» de QGIS, que escribe la tabla SIN pasar por el
      journal, y el export NO incluiría esos cambios.
    """
    try:
        blockers = []
        direct_added = direct_changed = 0
        buffer = layer.editBuffer()
        if buffer is not None:
            table = _layer_table(layer)
            for fid, feature in buffer.addedFeatures().items():
                direct_added += 1
                missing = mandatory_nulls(_python_attrs(feature))
                if missing:
                    blockers.append({"fid": fid, "fields": missing})
            changed = buffer.changedAttributeValues()
            editable = set()
            if table == "mk_links":
                fields = layer.fields()
                editable = {fields.indexOf(name)
                            for name in EDITABLE_LINK_ATTRS}
            for fid, changes in changed.items():
                if any(index in editable for index in changes):
                    direct_changed += 1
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
            iface = _message_bar()
            if iface is not None:
                iface.messageBar().pushCritical("QGIS2MATSim", message)
        if (direct_added or direct_changed) and not _JOURNAL_COMMIT["active"]:
            from qgis.core import Qgis, QgsMessageLog
            message = (f"Guardado directo en «{layer.name()}»: "
                       f"{direct_added} alta(s) y {direct_changed} cambio(s) "
                       "de red quedan en la tabla SIN pasar por «Registrar "
                       "ediciones de red» — el journal no los vio y el "
                       "export NO los incluirá. Para que lleguen al XML: "
                       "borra esos features, redibuja/corrige y usa "
                       "«Registrar ediciones de red».")
            QgsMessageLog.logMessage(message, "QGIS2MATSim", Qgis.Warning)
            iface = _message_bar()
            if iface is not None:
                iface.messageBar().pushWarning("QGIS2MATSim", message)
    except Exception as exc:  # noqa: BLE001 - un slot no puede tirar a QGIS
        from qgis.core import Qgis, QgsMessageLog
        QgsMessageLog.logMessage(f"guardia de commit falló: {exc}",
                                 "QGIS2MATSim", Qgis.Warning)


_JOURNAL_COMMIT = {"active": False}


def set_journal_commit(active: bool):
    """Marca (des)activa el commit del handler «Registrar ediciones de red».

    `beforeCommitChanges` del propio handler dispararía el aviso de guardado
    directo; con la marca puesta, el guardia sabe que ese commit SÍ pasa por
    el journal.
    """
    _JOURNAL_COMMIT["active"] = bool(active)


def _message_bar():
    """`iface` de QGIS si hay GUI (tests headless: None)."""
    try:
        from qgis.utils import iface
        return iface
    except Exception:  # noqa: BLE001 - sin GUI (tests) no hay barra
        return None

def pending_node_altas(links_layer):
    """Ids de nodos dibujados SIN confirmar en la capa «MATSim nodes» hermana.

    Vacío si no hay hermana, no está en edición o no trae altas. Sirve para
    que «Registrar ediciones de red» sobre links pueda explicar que los
    extremos faltantes están dibujados pero aún sin registrar (el alta de un
    link exige que sus nodos ya estén en el journal).
    """
    nodes = _sibling_session_layer(links_layer, "mk_nodes")
    if nodes is None:
        return set()
    buffer = nodes.editBuffer()
    if buffer is None:
        return set()
    ids = set()
    for feature in buffer.addedFeatures().values():
        value = _pythonize(feature["id"])
        if value is not None and str(value) != "":
            ids.add(str(value))
    return ids

def configure_session_editing(layer) -> bool:
    """Configura la capa de sesión para crear nodos/links dibujando (0.9.1).

    - valores por defecto de «MATSim links»: ``modes='car'``,
      ``capacity=3600``, ``freespeed=13.89``, ``permlanes=1`` (solo al crear:
      sin `applyOnUpdate`, que pisaría ediciones del usuario);
    - autollenado al crear (0.9.4): ``length=length($geometry)`` (longitud
      PLANAR dibujada — ``$length`` es elipsoidal y devuelve NaN en escenarios
      con CRS geográfico y coordenadas planares, p. ej. equil en 4326),
      ``id`` = siguiente número libre y, si la capa «MATSim nodes» está en el
      proyecto, ``from_id``/``to_id`` = id del nodo más cercano a cada
      extremo dentro de 1 m; la forma de digitalización trae los valores
      precargados (editables) y satisfacen las restricciones NotNull. Si
      ``mk_nodes`` llega DESPUÉS al proyecto (el import añade las tablas en
      orden), configurar la capa de nodos completa los defaults del hermano
      links (`_patch_sibling_links_defaults`) — el orden de carga jamás
      deja los extremos sin autodetectar;
    - restricciones NotNull duras de los campos obligatorios: el formulario
      de digitalización no acepta el feature hasta llenarlos;
    - autofill: `featureAdded` completa los campos VACÍOS del feature nuevo
      (id consecutivo, length de la geometría, extremos por nodo cercano) —
      cubre la creación sin formulario y es la vía si el default no evaluó;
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
    defaults: dict[str, str] = {}
    if table == "mk_links":
        defaults = dict(LINK_DEFAULTS)
        defaults["length"] = "length($geometry)"
        defaults["id"] = next_id_expression(layer.id())
        nodes = _sibling_session_layer(layer, "mk_nodes")
        if nodes is not None:
            defaults.update(_link_endpoint_defaults(layer, nodes))
        # sin nodos todavía NO se avisa: el import añade mk_nodes después y
        # su propio configure completa estos defaults (patch del hermano);
        # add_gpkg_layers avisa al final si el GPKG no trae mk_nodes.
    else:
        defaults["id"] = next_id_expression(layer.id())
        defaults.update(NODE_DEFAULTS)  # x/y de la geometría ($x/$y)
    for name, value in defaults.items():
        index = fields.indexOf(name)
        if index >= 0:
            layer.setDefaultValueDefinition(index, QgsDefaultValue(value, False))
    for name in MANDATORY_FIELDS.get(table, ()):
        index = fields.indexOf(name)
        if index >= 0:
            layer.setFieldConstraint(index, QgsFieldConstraints.ConstraintNotNull,
                                     QgsFieldConstraints.ConstraintStrengthHard)
    slots = _SessionSlots(layer, table)
    layer.featureAdded.connect(slots.autofill)
    layer.beforeCommitChanges.connect(slots.commit_guard)
    _SESSION_SLOTS[layer.id()] = slots
    _SESSION_CONFIGURED.add(key)
    if table == "mk_nodes":
        # llegó (o se recargó) la capa de nodos: arma los extremos de los
        # links del mismo dataset que se configuraron antes sin ella.
        _patch_sibling_links_defaults(layer)
    return True


class _SessionSlots(QObject):
    """Contenedor de slots con dueño: PyQt no recolecta los bound methods."""

    def __init__(self, layer, table: str):
        super().__init__()
        self._layer = layer
        self.table = table

    def autofill(self, fid):
        _session_autofill(self._layer, fid)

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
    # mk_links sin extremos armados tras cargar todo: el dataset no trajo
    # mk_nodes (o no se pudo abrir) — sin nodos no hay from/to que detectar.
    for layer in project.mapLayers().values():
        if not isinstance(layer, QgsVectorLayer) \
                or _layer_table(layer) != "mk_links":
            continue
        if _normalized(_dataset_path(layer.source())) != _normalized(gpkg_path):
            continue
        index = layer.fields().indexOf("from_id")
        current = (layer.fields().at(index).defaultValueDefinition()
                   .expression() if index >= 0 else "")
        if "geometry(@parent)" in current:
            continue
        from qgis.core import Qgis, QgsMessageLog
        QgsMessageLog.logMessage(
            "El GPKG no trae una capa «MATSim nodes» utilizable: "
            "from_id/to_id de los links nuevos quedan a mano (el resto "
            "del autollenado funciona igual).",
            "QGIS2MATSim", Qgis.Warning)
        break
    return loaded, missing
def _read_csv_with_detection(csv_path: str) -> tuple[list[dict], list[str]]:
    """Lee un CSV detectando separador y convirtiendo decimales con coma a punto.
    
    Returns:
        (rows, fieldnames): lista de diccionarios y lista de nombres de campo
    """
    import csv
    import io
    
    # Leer primeras líneas para detectar dialecto
    with open(csv_path, 'r', encoding='utf-8', errors='replace') as f:
        sample = f.read(8192)
        f.seek(0)
        
        try:
            sniffer = csv.Sniffer()
            dialect = sniffer.sniff(sample, delimiters=',;\t')
        except csv.Error:
            # Fallback: asumir coma
            dialect = csv.get_dialect('excel')
    
    # Leer CSV con el dialecto detectado
    rows = []
    fieldnames = []
    numeric_fields = {'length', 'freespeed', 'capacity', 'vol_car', 'from_id', 'to_id', 'permlanes'}
    
    with open(csv_path, 'r', encoding='utf-8', errors='replace') as f:
        reader = csv.DictReader(f, dialect=dialect)
        fieldnames = reader.fieldnames or []
        
        for row in reader:
            # Convertir campos numéricos: reemplazar coma decimal por punto
            converted_row = {}
            for key, value in row.items():
                if value is None:
                    converted_row[key] = None
                elif key in numeric_fields and isinstance(value, str):
                    # Intentar convertir: reemplazar ',' por '.' y parsear
                    try:
                        converted_row[key] = float(value.replace(',', '.'))
                    except ValueError:
                        converted_row[key] = value  # Mantener original si falla
                else:
                    converted_row[key] = value
            rows.append(converted_row)
    
    return rows, fieldnames


def _create_memory_layer_from_csv(rows, fieldnames, layer_name):
    """Crea una capa de memoria a partir de filas CSV ya parseadas."""
    from qgis.core import QgsVectorLayer, QgsFeature, QgsField
    from qgis.PyQt.QtCore import QVariant
    
    # Mapear tipos Python a tipos QVariant
    def python_type_to_qvariant(val):
        if val is None:
            return QVariant()
        elif isinstance(val, bool):
            return QVariant(val)
        elif isinstance(val, int):
            return QVariant(val)
        elif isinstance(val, float):
            return QVariant(val)
        else:
            return QVariant(str(val))
    
    # Determinar tipos de campo a partir de la primera fila
    field_defs = []
    if rows:
        first_row = rows[0]
        for field_name in fieldnames:
            val = first_row.get(field_name)
            if isinstance(val, bool):
                field_type = 'bool'
            elif isinstance(val, int):
                field_type = 'integer'
            elif isinstance(val, float):
                field_type = 'double'
            else:
                field_type = 'string'
            field_defs.append(f'field={field_name}:{field_type}')
    else:
        # Sin datos: usar string para todos
        for field_name in fieldnames:
            field_defs.append(f'field={field_name}:string')
    
    uri_mem = 'LineString?crs=EPSG:4326&' + '&'.join(field_defs)
    layer = QgsVectorLayer(uri_mem, layer_name, 'memory')
    
    if not layer.isValid():
        return None
    
    provider = layer.dataProvider()
    features = []
    for row in rows:
        feat = QgsFeature(layer.fields())
        for field_name in fieldnames:
            val = row.get(field_name)
            feat.setAttribute(field_name, python_type_to_qvariant(val))
        features.append(feat)
    
    if features:
        provider.addFeatures(features)
        layer.updateExtents()
    
    return layer


def _decompress_to_temp(compressed_path: str) -> str | None:
    """Descomprime un archivo .gz o .zst a un archivo temporal.
    
    Returns:
        Ruta al archivo temporal descomprimido, o None si falla.
    """
    import tempfile
    from matsimkit.compress import open_binary, is_zst_available
    
    try:
        with open_binary(compressed_path) as f_in:
            content = f_in.read()
        # Determinar el sufijo según el tipo de archivo
        suffix = '.csv'  # default para links
        base = os.path.basename(compressed_path)
        if base.endswith('.zst'):
            base_no_zst = base[:-4]
        elif base.endswith('.gz'):
            base_no_zst = base[:-3]
        else:
            base_no_zst = base
        
        # Si es un archivo de red (output_network), usar .xml
        if 'output_network' in base_no_zst or 'network' in base_no_zst:
            suffix = '.xml'
        elif 'output_links' in base_no_zst or 'link' in base_no_zst:
            suffix = '.csv'
        elif 'output_trips' in base_no_zst or 'trip' in base_no_zst:
            suffix = '.xml'
        
        temp_suffix = f'_{base_no_zst}{suffix}'
        with tempfile.NamedTemporaryFile(mode='wb', suffix=temp_suffix, delete=False) as f_out:
            f_out.write(content)
            return f_out.name
    except Exception as e:
        if "zstandard" in str(e).lower() or "zst" in str(e).lower():
            if not is_zst_available():
                return None  # zstd no disponible
        return None


def _apply_volume_symbology(layer, network_layer=None):
    """Aplica simbología de volumen (vol_car) a la capa de links.
    
    - Grosor de línea proporcional al volumen (0.5 para 0, 3.0 para 1000+)
    - Color con rampa: verde (bajo) → amarillo (medio) → rojo (alto)
    """
    # Verificar que existe el campo vol_car
    field_names = [f.name() for f in layer.fields()]
    if 'vol_car' not in field_names:
        return
    
    # Obtener estadísticas del campo vol_car usando aggregate
    from qgis.core import Qgis
    min_val, min_ok = layer.aggregate(Qgis.Aggregate.Min, 'vol_car')
    max_val, max_ok = layer.aggregate(Qgis.Aggregate.Max, 'vol_car')
    if not min_ok or not max_ok or min_val is None or max_val is None:
        return
    
    # Crear rangos para renderer graduado
    # 5 clases usando modo EqualInterval para simplicidad
    ranges = []
    num_classes = 5
    
    # Colores: verde -> amarillo -> rojo
    colors = [
        QColor('#2e7d32'),  # verde oscuro (bajo)
        QColor('#8bc34a'),  # verde claro
        QColor('#ffeb3b'),  # amarillo
        QColor('#ff9800'),  # naranja
        QColor('#c62828'),  # rojo (alto)
    ]
    
    for i in range(num_classes):
        lower = min_val + (max_val - min_val) * i / num_classes
        upper = min_val + (max_val - min_val) * (i + 1) / num_classes
        
        symbol = QgsLineSymbol.createSimple({
            'color': colors[i].name(),
            'width': '0.5',  # ancho base, se sobrescribe con data-defined
            'line_style': 'solid',
        })
        
        # Configurar ancho de línea data-defined basado en vol_car
        # Expresión: escala lineal de 0.5 (vol=0) a 3.0 (vol>=1000)
        width_expr = f'coalesce("vol_car", 0) * 2.5 / 1000 + 0.5'
        symbol_layer = symbol.symbolLayer(0)
        symbol_layer.setDataDefinedProperty(
            symbol_layer.Property.StrokeWidth,
            QgsProperty.fromExpression(width_expr)
        )
        
        ranges.append(QgsRendererRange(lower, upper, symbol, f'{lower:.0f} - {upper:.0f}'))
    
    renderer = QgsGraduatedSymbolRenderer('', ranges)
    renderer.setClassAttribute('vol_car')
    renderer.setMode(QgsGraduatedSymbolRenderer.EqualInterval)
    layer.setRenderer(renderer)
    layer.triggerRepaint()

# Las funciones de cálculo asíncrono (_VcRatioLosCalculationTask y _add_vc_ratio_and_los_fields_async)
# ya no son necesarias porque usamos campos virtuales (addExpressionField) que se calculan
# de forma nativa y eficiente en el hilo principal sin bloquear la UI.


def _add_vc_ratio_and_los_fields(layer):
    """Añade campos virtuales v_c_ratio (double) y LOS (string) a la capa de links.
    
    Usa addExpressionField para crear campos virtuales calculados automáticamente
    por QGIS (mucho más rápido, sin bloquear la UI, y se actualizan solos si cambian los datos).
    """
    from qgis.core import QgsField
    from qgis.PyQt.QtCore import QVariant
    
    field_names = [f.name() for f in layer.fields()]
    
    # Expresión para v_c_ratio (campo virtual double)
    # Usa nullif para evitar división por cero y devuelve NULL si capacity es 0 o nulo
    vc_expression = 'coalesce("vol_car", 0) / nullif("capacity", 0)'
    
    # Expresión para LOS (campo virtual string) - Clasificación HCM
    los_expression = '''
        CASE 
            WHEN "capacity" <= 0 OR "capacity" IS NULL THEN ''
            WHEN coalesce("vol_car", 0) / "capacity" < 0.4 THEN 'A'
            WHEN coalesce("vol_car", 0) / "capacity" < 0.6 THEN 'B'
            WHEN coalesce("vol_car", 0) / "capacity" < 0.7 THEN 'C'
            WHEN coalesce("vol_car", 0) / "capacity" < 0.9 THEN 'D'
            WHEN coalesce("vol_car", 0) / "capacity" < 1.0 THEN 'E'
            ELSE 'F'
        END
    '''
    
    # Añadir campo virtual v_c_ratio
    if 'v_c_ratio' not in field_names:
        ok = layer.addExpressionField(vc_expression, QgsField('v_c_ratio', QVariant.Double, len=10, prec=4))
        if not ok:
            raise Exception("Error añadiendo campo virtual v_c_ratio")
    
    # Añadir campo virtual LOS
    if 'LOS' not in field_names:
        ok = layer.addExpressionField(los_expression, QgsField('LOS', QVariant.String, len=1))
        if not ok:
            raise Exception("Error añadiendo campo virtual LOS")

def _cleanup_duplicate_links_layers():
    """Elimina capas duplicadas vacías de 'MATSim Output Links' que no tengan v_c_ratio."""
    from qgis.core import QgsProject
    
    project = QgsProject.instance()
    # Buscar todas las capas con nombre que empiece por "MATSim Output Links"
    layers_to_check = project.mapLayersByName("MATSim Output Links")
    
    # También buscar por patrón más específico
    all_layers = list(project.mapLayers().values())
    for layer in all_layers:
        if layer.name().startswith("MATSim Output Links") and "v/c ratio" not in layer.name().lower():
            # Verificar si tiene el campo v_c_ratio
            field_names = [f.name() for f in layer.fields()]
            if 'v_c_ratio' not in field_names or layer.featureCount() == 0:
                # Es una capa duplicada vacía o sin v_c_ratio, eliminarla
                project.removeMapLayer(layer.id())


def _apply_vc_ratio_symbology(layer):
    """Aplica simbología de relación Volumen/Capacidad (V/C) a la capa de links.
    
    Clasificación LOS estándar (Highway Capacity Manual):
    - A: < 0.4 (Verde oscuro #1b5e20)
    - B: 0.4 - 0.6 (Verde #4caf50)
    - C: 0.6 - 0.7 (Amarillo #ffeb3b)
    - D: 0.7 - 0.9 (Naranja #ff9800)
    - E: 0.9 - 1.0 (Rojo #e53935)
    - F: >= 1.0 (Rojo oscuro #b71c1c)
    - Sin dato: #a0a0a0 (gris, dashed)
    """
    field_names = [f.name() for f in layer.fields()]
    
    # Verificar si existe el campo LOS (preferible) o v_c_ratio
    use_los_field = 'LOS' in field_names
    use_vc_field = 'v_c_ratio' in field_names
    
    if not use_los_field and not use_vc_field:
        # Fallback a expresión si no hay campos calculados
        vc_expr = 'coalesce("vol_car", 0) / nullif("capacity", 0)'
    else:
        vc_expr = None
    
    # Crear reglas para rule-based renderer con clasificación HCM LOS
    root_rule = QgsRuleBasedRenderer.Rule(None)
    
    # Definición de clases LOS: (label, filter_expression, color, width)
    los_classes = [
        ('LOS A: V/C < 0.4 (Flujo libre)', 
         '"LOS" = \'A\'' if use_los_field else f'({vc_expr}) < 0.4',
         '#1b5e20', '0.5'),
        ('LOS B: 0.4 ≤ V/C < 0.6 (Flujo razonable)', 
         '"LOS" = \'B\'' if use_los_field else f'({vc_expr}) >= 0.4 AND ({vc_expr}) < 0.6',
         '#4caf50', '0.55'),
        ('LOS C: 0.6 ≤ V/C < 0.7 (Flujo estable)', 
         '"LOS" = \'C\'' if use_los_field else f'({vc_expr}) >= 0.6 AND ({vc_expr}) < 0.7',
         '#ffeb3b', '0.6'),
        ('LOS D: 0.7 ≤ V/C < 0.9 (Aproximación a capacidad)', 
         '"LOS" = \'D\'' if use_los_field else f'({vc_expr}) >= 0.7 AND ({vc_expr}) < 0.9',
         '#ff9800', '0.65'),
        ('LOS E: 0.9 ≤ V/C < 1.0 (Capacidad)', 
         '"LOS" = \'E\'' if use_los_field else f'({vc_expr}) >= 0.9 AND ({vc_expr}) < 1.0',
         '#e53935', '0.7'),
        ('LOS F: V/C ≥ 1.0 (Congestión severa)', 
         '"LOS" = \'F\'' if use_los_field else f'({vc_expr}) >= 1.0',
         '#b71c1c', '0.75'),
    ]
    
    for label, filter_expr, color, width in los_classes:
        symbol = QgsLineSymbol.createSimple({
            'color': color,
            'width': width,
            'line_style': 'solid',
        })
        rule = QgsRuleBasedRenderer.Rule(symbol)
        rule.setFilterExpression(filter_expr)
        rule.setLabel(label)
        root_rule.appendChild(rule)
    
    # Regla ELSE: Sin dato (capacidad 0 o nula)
    symbol_else = QgsLineSymbol.createSimple({
        'color': '#a0a0a0',
        'width': '0.5',
        'line_style': 'dash',
    })
    rule_else = QgsRuleBasedRenderer.Rule(symbol_else)
    rule_else.setFilterExpression('ELSE')
    rule_else.setLabel('Sin dato (capacidad nula/0)')
    root_rule.appendChild(rule_else)
    
    renderer = QgsRuleBasedRenderer(root_rule)
    layer.setRenderer(renderer)
    layer.triggerRepaint()


def _join_links_to_network(links_layer, network_layer):
    """Une la capa de links (volúmenes) a la capa de red por link_id.

    Canonicaliza los IDs en ambas capas para que 1, "1", 1.0 casen correctamente.
    Loggea cuántos links casaron y cuáles no.
    """
    from qgis.core import QgsMessageLog, Qgis

    if not links_layer or not network_layer:
        return False

    # Buscar campo de ID en la red
    network_id_fields = ('id', 'link_id', 'link')
    network_id_field = None
    for fname in network_id_fields:
        if network_layer.fields().indexFromName(fname) >= 0:
            network_id_field = fname
            break

    if not network_id_field:
        QgsMessageLog.logMessage(
            f"Join links→red: no se encontró campo de ID en la red (buscados: {network_id_fields})",
            "QGIS2MATSim", Qgis.Warning)
        return False

    # Buscar campo de ID en links (output_links.csv usa 'link' o 'link_id')
    links_id_field = None
    for fname in ('link', 'link_id'):
        if links_layer.fields().indexFromName(fname) >= 0:
            links_id_field = fname
            break
    if not links_id_field:
        QgsMessageLog.logMessage(
            f"Join links→red: no se encontró campo 'link' ni 'link_id' en la capa de volúmenes",
            "QGIS2MATSim", Qgis.Warning)
        return False
    # Canonicalizar IDs en la capa de links (crear mapa canónico → feature)
    from qgis2matsim.counts_logic import canonical_link_id
    links_by_canonical = {}
    links_total = 0
    for feat in links_layer.getFeatures():
        links_total += 1
        raw_id = feat[links_id_field]
        canon = canonical_link_id(raw_id)
        if canon:
            links_by_canonical[canon] = feat

    # Contar IDs en la red
    network_total = 0
    network_canonical = set()
    for feat in network_layer.getFeatures():
        network_total += 1
        raw_id = feat[network_id_field]
        canon = canonical_link_id(raw_id)
        if canon:
            network_canonical.add(canon)

    # Verificar coincidencias
    matched = set(links_by_canonical.keys()) & network_canonical
    matched_count = len(matched)
    links_only = len(links_by_canonical) - matched_count
    network_only = len(network_canonical) - matched_count

    QgsMessageLog.logMessage(
        f"Join links→red: {matched_count} de {len(links_by_canonical)} links de volúmenes unidos a la red "
        f"(red tiene {len(network_canonical)} links únicos; solo en volúmenes: {links_only}, solo en red: {network_only})",
        "QGIS2MATSim", Qgis.Info if matched_count > 0 else Qgis.Warning)

    if matched_count == 0:
        # Log de ejemplos para diagnóstico
        sample_links = list(links_by_canonical.keys())[:5]
        sample_network = list(network_canonical)[:5]
        QgsMessageLog.logMessage(
            f"Join fallido — ejemplos IDs volúmenes: {sample_links} | ejemplos IDs red: {sample_network} "
            f"| campo red: '{network_id_field}' | campo volúmenes: '{links_id_field}'",
            "QGIS2MATSim", Qgis.Warning)
    # Configurar join - Para que el join nativo de QGIS funcione con IDs
    # como "1" vs "1.0" vs 1, creamos un campo canónico temporal en ambas capas
    # usando valores calculados en Python (no expresiones QGIS que no funcionan bien)
    from qgis.core import QgsField
    from qgis.PyQt.QtCore import QVariant
    from qgis2matsim.counts_logic import canonical_link_id
    
    canon_field_name = '_canonical_id'
    
    # Añadir campo canónico a la capa de links (valor calculado en Python)
    if canon_field_name not in [f.name() for f in links_layer.fields()]:
        links_layer.startEditing()
        links_layer.addAttribute(QgsField(canon_field_name, QVariant.String))
        links_layer.commitChanges()
        
        canon_idx = links_layer.fields().indexFromName(canon_field_name)
        links_layer.startEditing()
        for feat in links_layer.getFeatures():
            raw_id = feat[links_id_field]
            canon = canonical_link_id(raw_id)
            links_layer.changeAttributeValue(feat.id(), canon_idx, canon)
        links_layer.commitChanges()
    
    # Añadir campo canónico a la capa de red
    if canon_field_name not in [f.name() for f in network_layer.fields()]:
        network_layer.startEditing()
        network_layer.addAttribute(QgsField(canon_field_name, QVariant.String))
        network_layer.commitChanges()
        
        canon_idx = network_layer.fields().indexFromName(canon_field_name)
        network_layer.startEditing()
        for feat in network_layer.getFeatures():
            raw_id = feat[network_id_field]
            canon = canonical_link_id(raw_id)
            network_layer.changeAttributeValue(feat.id(), canon_idx, canon)
        network_layer.commitChanges()
    
    # Configurar join usando los campos canónicos
    join_info = QgsVectorLayerJoinInfo()
    join_info.setJoinLayer(links_layer)
    join_info.setJoinFieldName(canon_field_name)
    join_info.setTargetFieldName(canon_field_name)
    join_info.setPrefix('')
    
    if not network_layer.addJoin(join_info):
        QgsMessageLog.logMessage(
            f"Join links→red: falló al añadir el join a la capa de red",
            "QGIS2MATSim", Qgis.Warning)
        return False
    
def _transfer_volumes_to_network(links_by_canon: dict, network_layer) -> int:
    """Transfiere vol_car, v_c_ratio y LOS directamente a la capa de red usando IDs canónicos.
    
    Esto evita el join nativo de QGIS que es lento con miles de features.
    Los datos se escriben directamente en los campos de la capa de red.
    
    Args:
        links_by_canon: dict {canonical_id: row_dict} con vol_car, capacity, etc.
        network_layer: capa de red con geometría
        
    Returns:
        Número de links actualizados
    """
    from qgis.core import QgsField
    from qgis.PyQt.QtCore import QVariant
    from matsimkit.calibration import canonical_link_id
    
    # Verificar/añadir campos necesarios en la capa de red
    field_names = [f.name() for f in network_layer.fields()]
    network_layer.startEditing()
    try:
        if 'vol_car' not in field_names:
            network_layer.addAttribute(QgsField('vol_car', QVariant.Double))
        if 'v_c_ratio' not in field_names:
            network_layer.addAttribute(QgsField('v_c_ratio', QVariant.Double, len=10, prec=4))
        if 'LOS' not in field_names:
            network_layer.addAttribute(QgsField('LOS', QVariant.String, len=1))
        network_layer.commitChanges()
    except Exception as e:
        network_layer.rollback()
        return 0
    
    # Obtener índices de campos
    vol_car_idx = network_layer.fields().indexFromName('vol_car')
    vc_ratio_idx = network_layer.fields().indexFromName('v_c_ratio')
    los_idx = network_layer.fields().indexFromName('LOS')
    id_field = None
    for fname in ('id', 'link_id', 'link'):
        if network_layer.fields().indexFromName(fname) >= 0:
            id_field = fname
            break
    
    if not id_field:
        return 0
    
    # Transferir datos
    network_layer.startEditing()
    updated = 0
    for feat in network_layer.getFeatures():
        raw_id = feat[id_field]
        canon = canonical_link_id(raw_id)
        if canon in links_by_canon:
            row = links_by_canon[canon]
            vol_car = row.get('vol_car')
            capacity = row.get('capacity')
            
            # Escribir vol_car
            if vol_car is not None:
                network_layer.changeAttributeValue(feat.id(), vol_car_idx, vol_car)
            
            # Calcular y escribir v_c_ratio y LOS
            if capacity and capacity > 0 and vol_car is not None:
                vc_ratio = vol_car / capacity
                network_layer.changeAttributeValue(feat.id(), vc_ratio_idx, vc_ratio)
                
                # Clasificación HCM LOS
                if vc_ratio < 0.4:
                    los = 'A'
                elif vc_ratio < 0.6:
                    los = 'B'
                elif vc_ratio < 0.7:
                    los = 'C'
                elif vc_ratio < 0.9:
                    los = 'D'
                elif vc_ratio < 1.0:
                    los = 'E'
                else:
                    los = 'F'
                network_layer.changeAttributeValue(feat.id(), los_idx, los)
            else:
                network_layer.changeAttributeValue(feat.id(), vc_ratio_idx, 0.0)
                network_layer.changeAttributeValue(feat.id(), los_idx, '')
            
            updated += 1
    
    if network_layer.commitChanges():
        return updated
    else:
        return 0


def load_simulation_outputs(output_dir, iface=None) -> tuple[list[str], list[str]]:
    """Carga los resultados de una simulación MATSim como capas en QGIS.

    Busca y carga (en este orden, si existen):
    1. ``output_network.xml*`` → capa vectorial de red (QgsVectorLayer)
    2. ``output_links.csv*`` → capa vectorial de volúmenes (QgsVectorLayer, joinable a la red)
    3. ``output_trips.xml*`` → capa vectorial de trips (QgsVectorLayer)

    Returns:
        ``(cargadas, avisos)``: nombres de capas cargadas y mensajes de aviso.
    """
    from .run_logic import (find_output_network, find_output_links,
                            find_output_trips, NETWORK_OUTPUT_SUFFIXES,
                            LINKS_OUTPUT_SUFFIXES, TRIPS_OUTPUT_SUFFIXES)
    from matsimkit.compress import is_zst_available
    from qgis.core import QgsProject, QgsCoordinateReferenceSystem

    # Determinar el CRS a usar: prioridad 1 = CRS del proyecto, 2 = CRS del canvas, 3 = EPSG:4326
    project = QgsProject.instance()
    crs = project.crs()
    if not crs.isValid() and iface is not None:
        canvas = iface.mapCanvas()
        if canvas is not None:
            crs = canvas.mapSettings().destinationCrs()
    if not crs.isValid():
        crs = QgsCoordinateReferenceSystem("EPSG:4326")
    crs_authid = crs.authid()

    if not output_dir or not os.path.isdir(output_dir):
        return [], ["Directorio de salida no existe o no es válido"]
    loaded = []
    warnings = []
    network_layer = None
    links_layer = None
    temp_files = []  # Archivos temporales para limpieza

    # 1. Red de salida
    network_file = find_output_network(output_dir)
    if network_file:
        network_path = os.path.join(output_dir, network_file)
        # Si es .gz, intentar descomprimir o buscar versión sin comprimir
        if network_file.endswith('.gz'):
            uncompressed = network_file[:-3]
            uncompressed_path = os.path.join(output_dir, uncompressed)
            if os.path.exists(uncompressed_path):
                network_path = uncompressed_path
                network_file = uncompressed
            else:
                warnings.append(f"Red comprimida detectada ({network_file}): QGIS no la carga directamente. Descomprímala a {uncompressed} o use 'output_network.xml' sin comprimir.")
                network_file = None
        # Manejar .zst para red
        elif network_file.endswith('.zst'):
            if not is_zst_available():
                warnings.append(f"Red comprimida en .zst ({network_file}): zstandard no está instalado. Descomprímala manualmente.")
                network_file = None
            else:
                temp_path = _decompress_to_temp(network_path)
                if temp_path:
                    network_path = temp_path
                    temp_files.append(temp_path)
                    network_file = os.path.basename(temp_path)
                else:
                    warnings.append(f"No se pudo descomprimir la red: {network_file}")
                    network_file = None
        if network_file:
            # Cargar con matsimkit y crear capa de memoria con nombre "Resultados"
            try:
                from matsimkit.io import load_file
                doc = load_file(network_path)
                if getattr(doc, "format", "") == "network" and doc.links and doc.nodes:
                    # Crear capa de memoria con los links y nombre "Resultados"
                    layer = QgsVectorLayer(
                        f'LineString?crs={crs_authid}'
                        '&field=id:string(20)'
                        '&field=capacity:double'
                        '&field=freespeed:double'
                        '&field=length:double'
                        '&field=permlanes:integer'
                        '&field=modes:string(50)'
                        '&field=from_id:string(20)'
                        '&field=to_id:string(20)'
                        '&field=vol_car:double'
                        '&field=v_c_ratio:double'
                        '&field=LOS:string(1)',
                        "Resultados",
                        "memory"
                    )
                    if layer.isValid():
                        provider = layer.dataProvider()
                        features = []
                        node_coords = {}
                        for node_id, entity in doc.nodes.items():
                            n = entity.node
                            x = float(n.get('x', 0))
                            y = float(n.get('y', 0))
                            node_coords[node_id] = (x, y)
                        
                        for link_id, entity in doc.links.items():
                            l = entity.node
                            from_id = l.get('from', '')
                            to_id = l.get('to', '')
                            if from_id in node_coords and to_id in node_coords:
                                start = node_coords[from_id]
                                end = node_coords[to_id]
                                feat = QgsFeature(layer.fields())
                                feat.setAttributes([
                                    link_id,
                                    float(l.get('capacity', 0)),
                                    float(l.get('freespeed', 0)),
                                    float(l.get('length', 0)),
                                    int(float(l.get('permlanes', 1))),  # Handle float strings like "1.0"
                                    l.get('modes', ''),
                                    from_id,
                                    to_id,
                                    0.0,  # vol_car placeholder
                                    0.0,  # v_c_ratio placeholder
                                    '',   # LOS placeholder
                                ])
                                feat.setGeometry(QgsGeometry.fromPolylineXY([QgsPointXY(*start), QgsPointXY(*end)]))
                                features.append(feat)
                        if features:
                            provider.addFeatures(features)
                            layer.updateExtents()
                            QgsProject.instance().addMapLayer(layer)
                            network_layer = layer
                            loaded.append(f"Resultados ({network_file})")
                            if iface:
                                iface.messageBar().pushSuccess("QGIS2MATSim",
                                    f"Cargada red de resultados: {network_file}")
                        else:
                            warnings.append(f"La red no tiene links con geometría válida: {network_file}")
                    else:
                        warnings.append(f"No se pudo crear capa de memoria para la red: {network_file}")
                else:
                    warnings.append(f"El archivo no es una red MATSim válida: {network_file}")
            except Exception as e:
                warnings.append(f"No se pudo cargar la red: {network_file} ({e})")

    # 2. Volúmenes de links
    links_file = find_output_links(output_dir)
    if links_file:
        links_path = os.path.join(output_dir, links_file)
        original_links_file = links_file
        
        # Manejar compresión .gz y .zst
        if links_file.endswith('.gz') or links_file.endswith('.zst'):
            if links_file.endswith('.zst') and not is_zst_available():
                warnings.append(f"Links comprimidos en .zst ({links_file}): zstandard no está instalado. Descomprímalos manualmente.")
                links_file = None
            else:
                temp_path = _decompress_to_temp(links_path)
                if temp_path:
                    links_path = temp_path
                    temp_files.append(temp_path)
                    links_file = os.path.basename(temp_path)
                else:
                    warnings.append(f"No se pudo descomprimir volúmenes de links: {links_file}")
                    links_file = None
        
        if links_file:
            # output_links.csv es CSV, leer con detección de separador y conversión de decimales
            try:
                rows, fieldnames = _read_csv_with_detection(links_path)
                
                # Crear diccionario de volúmenes indexado por ID canónico para acceso O(1)
                from matsimkit.calibration import canonical_link_id
                links_by_canon = {}
                links_id_field = None
                for fname in ('link', 'link_id'):
                    if fname in fieldnames:
                        links_id_field = fname
                        break
                if not links_id_field:
                    warnings.append("No se encontró campo 'link' ni 'link_id' en el CSV de links")
                else:
                    for row in rows:
                        raw_id = row[links_id_field]
                        canon = canonical_link_id(raw_id)
                        if canon:
                            links_by_canon[canon] = row
                
                layer = _create_memory_layer_from_csv(
                    rows, fieldnames, f"MATSim Output Links ({original_links_file})"
                )
                if layer is not None and layer.isValid():
                    # Añadir al proyecto para que el join funcione correctamente (opcional)
                    QgsProject.instance().addMapLayer(layer)
                    links_layer = layer
                    loaded.append(f"Output Links (table): {original_links_file}")
                    if iface:
                        iface.messageBar().pushSuccess("QGIS2MATSim",
                            f"Cargados volúmenes de links: {original_links_file}")
                    # Aplicar simbología de volumen (vol_car) a la capa de links (tabla)
                    _apply_volume_symbology(layer, network_layer)
                    
                    # Calcular y añadir campo v_c_ratio y LOS (campos virtuales nativos)
                    _add_vc_ratio_and_los_fields(layer)
                    
                    # Transferir datos directamente a la capa de red (sin join QGIS lento)
                    if network_layer:
                        _transfer_volumes_to_network(links_by_canon, network_layer)
                        # Aplicar simbología V/C ratio a la capa de red
                        _apply_vc_ratio_symbology(network_layer)
                    
                    # NO eliminamos la capa de links: puede ser útil como tabla de atributos
                    # Si se desea ocultar la tabla, se puede hacer con setLayerVisibility
                    # if iface:
                    #     iface.layerTreeView().setLayerVisible(layer, False)
                
                else:
                    warnings.append(f"No se pudo crear capa de memoria para volúmenes: {original_links_file}")
            except Exception as e:
                warnings.append(f"No se pudo cargar volúmenes de links: {original_links_file} ({e})")
    # 3. Trips
    trips_file = find_output_trips(output_dir)
    if trips_file:
        trips_path = os.path.join(output_dir, trips_file)
        original_trips_file = trips_file
        
        if trips_file.endswith('.gz'):
            uncompressed = trips_file[:-3]
            uncompressed_path = os.path.join(output_dir, uncompressed)
            if os.path.exists(uncompressed_path):
                trips_path = uncompressed_path
                trips_file = uncompressed
            else:
                warnings.append(f"Trips comprimidos ({trips_file}): QGIS no los carga directamente. Descomprímalos a {uncompressed} o use 'output_trips.xml' sin comprimir.")
                trips_file = None
        elif trips_file.endswith('.zst'):
            if not is_zst_available():
                warnings.append(f"Trips comprimidos en .zst ({trips_file}): zstandard no está instalado. Descomprímalos manualmente.")
                trips_file = None
            else:
                temp_path = _decompress_to_temp(trips_path)
                if temp_path:
                    trips_path = temp_path
                    temp_files.append(temp_path)
                    trips_file = os.path.basename(temp_path)
                else:
                    warnings.append(f"No se pudo descomprimir trips: {trips_file}")
                    trips_file = None
        if trips_file:
            layer = QgsVectorLayer(trips_path, f"MATSim Output Trips ({original_trips_file})", "ogr")
            if layer.isValid():
                QgsProject.instance().addMapLayer(layer)
                loaded.append(f"Output Trips: {original_trips_file}")
                if iface:
                    iface.messageBar().pushSuccess("QGIS2MATSim",
                        f"Cargados trips: {original_trips_file}")
            else:
                warnings.append(f"No se pudo cargar trips: {original_trips_file}")

    # Limpiar archivos temporales (opcional: se borran al cerrar QGIS)
    # Nota: Los archivos temporales se dejan para que la capa pueda leerlos
    # Se podrían registrar para limpieza posterior si se desea
    
    if not loaded:
        warnings.append("No se encontraron archivos de salida de MATSim en el directorio")

    return loaded, warnings
