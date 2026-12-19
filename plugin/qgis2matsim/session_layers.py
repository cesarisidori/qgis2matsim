"""Gestión de las capas de sesión del GeoPackage importado.

Configura la edición de `mk_nodes`/`mk_links` (valores por defecto,
autollenado y guardia de commit), añade/retira del proyecto las capas del
GeoPackage de sesión y limpia capas de salida duplicadas.
"""

import os

from qgis.core import (QgsDefaultValue, QgsFeatureRequest,
                       QgsFieldConstraints, QgsProject, QgsVectorLayer)
from qgis.PyQt.QtCore import QObject

from .edit_logic import (EDITABLE_LINK_ATTRS, LINK_DEFAULTS,
                         MANDATORY_FIELDS, NODE_DEFAULTS,
                         endpoint_node_expression, format_commit_blockers,
                         mandatory_nulls, next_id_expression, next_numeric_id)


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
    from qgis.PyQt import sip

    for key, slots in list(_SESSION_SLOTS.items()):
        if sip.isdeleted(slots._layer):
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
        return name if name in LAYER_TITLES else None
    for table, title in LAYER_TITLES.items():
        if layer.name() == title:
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
    Incluye nodos sin confirmar del buffer (recién dibujados). El
    ``setFilterRect`` apoya la preselección en el índice espacial del
    proveedor; la distancia exacta y el fid ascendente mantienen el resultado
    del barrido lineal.
    """
    if tolerance < 0:
        return None
    from qgis.core import QgsGeometry, QgsRectangle

    point_geom = QgsGeometry.fromPointXY(point)
    rect = QgsRectangle(point.x() - tolerance, point.y() - tolerance,
                        point.x() + tolerance, point.y() + tolerance)
    request = QgsFeatureRequest().setFilterRect(rect)
    best = None
    for node in nodes_layer.getFeatures(request):
        geom = node.geometry()
        if geom is None or geom.isEmpty():
            continue
        distance = point_geom.distance(geom)
        if distance <= tolerance:
            key = (distance, node.id())
            if best is None or key < best[0]:
                best = (key, node)
    return None if best is None else _pythonize(best[1]["id"])


#: Radio (metros) con el que un stop nuevo se asocia al link más cercano: un
#: clic «sobre» una calle puede caer a varios metros de su eje.
_STOP_SNAP_METERS = 100.0


def _nearest_link_id(links_layer, point, tolerance):
    """Id del link más cercano a ``point`` dentro de ``tolerance`` o ``None``."""
    if tolerance < 0:
        return None
    from qgis.core import QgsGeometry, QgsRectangle

    point_geom = QgsGeometry.fromPointXY(point)
    rect = QgsRectangle(point.x() - tolerance, point.y() - tolerance,
                        point.x() + tolerance, point.y() + tolerance)
    request = QgsFeatureRequest().setFilterRect(rect)
    best = None
    for link in links_layer.getFeatures(request):
        geom = link.geometry()
        if geom is None or geom.isEmpty():
            continue
        distance = point_geom.distance(geom)
        if distance <= tolerance:
            key = (distance, link.id())
            if best is None or key < best[0]:
                best = (key, link)
    return None if best is None else _pythonize(best[1]["id"])


def _stops_link_attr(feature, fields, links_layer, point):
    """``attrs_json`` del stop con ``linkRefId`` del link más cercano.

    Respeta un ``linkRefId`` ya escrito (XML/GPKG usan esa clave) y conserva el
    resto del JSON. Sin link dentro de la tolerancia devuelve ``None``: el stop
    queda sin link y la UI del editor de transporte lo marcará al usarlo.
    """
    import json

    index = fields.indexOf("attrs_json")
    if index < 0:
        return None
    raw = _pythonize(feature["attrs_json"])
    try:
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if any(data.get(key) for key in ("linkRefId", "linkrefid", "link_ref_id",
                                     "link_id", "link")):
        return None
    link_id = _nearest_link_id(links_layer, point,
                               _meter_tolerance(links_layer) * _STOP_SNAP_METERS)
    if link_id is None:
        return None
    data["linkRefId"] = link_id
    return json.dumps(data, ensure_ascii=False, sort_keys=True)


def _session_autofill(layer, fid):
    """Slot de `featureAdded`: completa los campos vacíos del feature nuevo.

    - ``id`` (nodos y links): siguiente número libre; ids numéricos
      existentes definen el máximo, los de texto se ignoran.
    - ``x``/``y`` (nodos y stops): coordenadas de la geometría dibujada
      (unidades de la capa, las mismas con las que el export materializa el
      <node>). En ``mk_stops`` además se autollena ``attrs_json.linkRefId``
      con el id del link más cercano dentro de 100 m (F5.3: stop editable con
      snapping a «MATSim links»); un ``linkRefId`` ya escrito se respeta.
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
        if table in ("mk_nodes", "mk_facilities"):
            point = geometry.constGet()
            if not hasattr(point, "x"):
                return
            for name, value in (("x", point.x()), ("y", point.y())):
                index = fields.indexOf(name)
                if index >= 0 and _blank(feature[name]):
                    layer.changeAttributeValue(fid, index, value)
            if table == "mk_facilities":
                # link_id del link más cercano (radio _STOP_SNAP_METERS,
                # mismo criterio que el linkRefId de los stops): una facility
                # dibujada sobre una calle queda asociada a ella; sin link
                # dentro del radio queda a mano (el export la deja sin
                # linkReference).
                links = _sibling_session_layer(layer, "mk_links")
                if links is not None:
                    from qgis.core import QgsPointXY

                    link_id = _nearest_link_id(
                        links, QgsPointXY(point.x(), point.y()),
                        _meter_tolerance(layer) * _STOP_SNAP_METERS)
                    index = fields.indexOf("link_id")
                    if link_id is not None and index >= 0 \
                            and _blank(feature["link_id"]):
                        layer.changeAttributeValue(fid, index, link_id)
            return
        if table == "mk_stops":
            # F5.3: el stop se crea dibujando un punto; x/y salen de la
            # geometría y `linkRefId` del link más cercano (snap entre capas
            # hermanas, igual que from/to de los links).
            point = geometry.constGet()
            if not hasattr(point, "x"):
                return
            for name, value in (("x", point.x()), ("y", point.y())):
                index = fields.indexOf(name)
                if index >= 0 and _blank(feature[name]):
                    layer.changeAttributeValue(fid, index, value)
            links = _sibling_session_layer(layer, "mk_links")
            if links is None:
                return
            from qgis.core import QgsPointXY

            value = _stops_link_attr(
                feature, fields, links, QgsPointXY(point.x(), point.y()))
            index = fields.indexOf("attrs_json")
            if value is not None and index >= 0:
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


def _committed_features_by_fid(layer, fids):
    """Features CONFIRMADOS por fid en UNA pasada por chunk del provider.

    Sustituye a `layer.getFeature(fid)` por feature: con una edición masiva
    (decenas de miles de filas cambiadas) eran decenas de miles de lecturas
    individuales al GPKG dentro de `commitChanges()` — hilo GUI — y el
    commit parecía un cuelgue. Los chunks (10k fids) acotan el tamaño del
    filtro sin cambiar el resultado.

    Devuelve ``{fid: QgsFeature}``; los fids ausentes del provider no están.
    """
    if not fids:
        return {}
    result = {}
    for start in range(0, len(fids), 10_000):
        chunk = fids[start:start + 10_000]
        request = QgsFeatureRequest(chunk)
        for feature in layer.dataProvider().getFeatures(request):
            result[feature.id()] = feature
    return result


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
            elif table == "mk_facilities":
                # CUALQUIER cambio de facility (x/y = movimiento, attrs_json
                # = atributos) viaja al XML: el guardado directo sin journal
                # desincroniza la tabla del árbol, igual que en links.
                fields = layer.fields()
                editable = set(range(fields.count()))
            committed = _committed_features_by_fid(
                layer, [fid for fid in changed if fid >= 0])
            for fid, changes in changed.items():
                if any(index in editable for index in changes):
                    direct_changed += 1
                feature = committed.get(fid)
                if feature is None:
                    # fid negativo (alta del buffer) o feature borrado:
                    # igual que layer.getFeature(fid) invalido antes.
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
    vuelven a llamar aquí y las conexiones se rearman. Aplica a ``mk_nodes``,
    ``mk_links`` y (F5.3) ``mk_stops``: un stop dibujado recibe id/x/y y
    ``attrs_json.linkRefId`` del link más cercano. Devuelve ``True`` si la capa
    quedó configurada.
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
    # migración de columnas nuevas (mk_facilities.link_id, F5.2) ANTES de
    # abrir las capas: un GPKG de una versión anterior ya ve ``link_id`` al
    # refrescar. sqlite3 concurrente con OGR es seguro para ALTER breve.
    try:
        from matsimkit.storage import ensure_columns

        import sqlite3 as _sqlite3

        conn = _sqlite3.connect(gpkg_path)
        try:
            ensure_columns(conn)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - sin migración, edit_session la aplica igual
        pass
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

