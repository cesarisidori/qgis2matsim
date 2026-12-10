"""UI de isócronas: «Calcular Isócrona…» sobre la red del GPKG de sesión.

`matsimkit.isochrones` implementa el cálculo puro (`isochrone_reachable`
sobre la tupla de links); este módulo aporta la parte de sesión y la UI
(siguiendo el patrón de `changesets_actions`):

- extracción de links/nodos desde las capas del proyecto
  (capas de sesión reconocidas por su fuente mk_nodes/mk_links o, por
  fallback, por sus campos);
- `IsochroneDialog` (Qt a demanda, programático como `ChangesetsDialog`) y
  `IsochroneActions`, el mixin que abre el diálogo desde el menú «Análisis»;
- materialización en el proyecto de la capa de puntos alcanzables y su
  polígono (`convexHull` de `QgsGeometry`, sin shapely).

`IsochroneError` se importa del núcleo con fallback propio si
`matsimkit.isochrones` no es importable, de modo que el módulo sigue
cargándose sin el núcleo."""

from __future__ import annotations

import re

from .qt_compat import ACCEPTED

ISOCHRONE_ACTION = "qgis2matsimIsochrone"
ISOCHRONE_TITLE = "Calcular Isócrona…"

#: Modos soportados, en el orden del combo (coincide con `MODE_SPEEDS`).
ISOCHRONE_MODES = ("car", "bike", "walk")

DEFAULT_MINUTES = 15
MIN_MINUTES = 5
MAX_MINUTES = 120

#: Fuente OGR de las tablas de sesión: ``ruta.gpkg|layername=mk_nodes``.
#: El NOMBRE de la capa en el proyecto es irrelevante (puede ser
#: «Resultados», «Output Network», …); lo que cuenta es el GPKG y su
#: tabla interna.
_SOURCE_TABLE_RE = re.compile(
    r"(.+\.gpkg)\|[^|]*layername=(mk_nodes|mk_links)\b", re.IGNORECASE)

#: Cualquier tabla mk_* del GPKG de sesión en la fuente (para excluir
#: mk_stops/mk_facilities del fallback por campos).
_SESSION_TABLE_RE = re.compile(r"[^|]*layername=(mk_\w+)\b", re.IGNORECASE)

#: Mensaje crítico cuando no hay red en el proyecto.
NO_SESSION_NETWORK_MESSAGE = (
    "No encontré capas de la red MATSim (tabla mk_nodes/mk_links del "
    "GeoPackage de sesión, o capas con campos id/x/y y from_id/to_id). "
    "Abre el GeoPackage de la sesión o carga un escenario de "
    "demostración (menú Datos).")

#: Nombres alternativos aceptados por campo (mk_links usa id/from_id/to_id).
_LINK_FIELDS = {
    "id": ("id", "link_id"),
    "from": ("from_id", "from"),
    "to": ("to_id", "to"),
    "length": ("length",),
    "freespeed": ("freespeed",),
}

#: Campos mínimos que debe tener una capa para usarse por fallback
#: (sin match por fuente): nodos = id + x + y; links = id/from_id/to_id
#: (con las variantes de `_LINK_FIELDS`).
_NODE_REQUIRED_FIELDS = (("id",), ("x",), ("y",))
_LINK_REQUIRED_FIELDS = (_LINK_FIELDS["id"], _LINK_FIELDS["from"],
                         _LINK_FIELDS["to"])


try:
    from matsimkit.isochrones import IsochroneError
except ImportError:  # el núcleo no está importable: fallback mínimo equivalente
    class IsochroneError(ValueError):
        """Datos de red insuficientes o campo esperado ausente."""


# ------------------------------------------------------------ nombres de capas

def isochrone_layer_names(node_id: str, minutes: int, mode: str) -> tuple:
    """Nombres de las capas de puntos y de polígono de la isócrona."""
    base = f"Isócrona ({node_id}, {minutes} min, {mode})"
    return base + ": nodos", base


# ------------------------------------------------------- lectura de las capas

def _collect_nodes(nodes_layer) -> dict:
    """``{node_id: (x, y)}`` desde la capa «MATSim nodes» (mk_nodes)."""
    if nodes_layer is None or not nodes_layer.isValid():
        return {}
    names = [f.name() for f in nodes_layer.fields()]
    out: dict = {}
    for feature in nodes_layer.getFeatures():
        attrs = dict(zip(names, feature.attributes()))
        node_id = attrs.get("id")
        if node_id in (None, ""):
            continue
        x, y = attrs.get("x"), attrs.get("y")
        try:
            point = (float(x), float(y))
        except (TypeError, ValueError):
            point = None
        if point is None or point[0] is None:
            geom = feature.geometry()
            if geom is not None and not geom.isNull() and not geom.isEmpty():
                p = geom.asPoint()
                point = (p.x(), p.y())
        if point is not None:
            out[str(node_id)] = point
    return out


def _collect_links(links_layer) -> list:
    """Links como ``(id, from, to, length, freespeed)`` desde «MATSim links».

    Acepta los nombres de campo del GPKG de sesión (`id`, `from_id`,
    `to_id`, `length`, `freespeed`) y variantes históricas (`link_id`,
    `from`, `to`). Lanza `IsochroneError` si falta alguno de los cinco o
    si `length` no es numérico. Un link sin `from_id`/`to_id` (NULL o
    vacío) se descarta silenciosamente. `freespeed` NULL no es error:
    se pasa ``inf`` (en car el coste resulta inviable y la arista se
    excluye; bike/walk ignoran el freespeed).
    """
    if links_layer is None or not links_layer.isValid():
        raise IsochroneError(
            "No hay una capa «MATSim links» (mk_links) válida en el "
            "proyecto: importa la red o activa una sesión QGIS2MATSim "
            "antes de calcular una isócrona.")
    names = {f.name(): i for i, f in enumerate(links_layer.fields())}
    idx = {}
    missing = []
    for key, candidates in _LINK_FIELDS.items():
        found = next((names[c] for c in candidates if c in names), None)
        if found is None:
            missing.append(key)
        else:
            idx[key] = found
    if missing:
        raise IsochroneError(
            "La capa «MATSim links» no trae los campos esperados "
            f"({', '.join(missing)}): recalcula la isócrona sobre una red "
            "importada por QGIS2MATSim.")

    def _num(value, key):
        try:
            return float(value)
        except (TypeError, ValueError):
            raise IsochroneError(
                f"Link con «{key}» no numérico ({value!r}): la isócrona "
                "necesita length y freespeed numéricos en mk_links.") \
                from None

    links = []
    for feature in links_layer.getFeatures():
        attrs = feature.attributes()
        link_id = attrs[idx["id"]]
        if link_id in (None, ""):
            continue
        from_id = attrs[idx["from"]]
        to_id = attrs[idx["to"]]
        if from_id in (None, "") or to_id in (None, ""):
            continue  # sin nodo origen/destino no puede entrar al grafo
        length = _num(attrs[idx["length"]], "length")
        if attrs[idx["freespeed"]] in (None, ""):
            # inf → en car el coste es inviable (arista excluida, el link
            # nunca es alcanzable); bike/walk no usan el freespeed.
            freespeed = float("inf")
        else:
            freespeed = _num(attrs[idx["freespeed"]], "freespeed")
        links.append((str(link_id), str(from_id), str(to_id),
                      length, freespeed))
    if not links:
        raise IsochroneError(
            "La capa «MATSim links» no tiene links: importa la red antes "
            "de calcular una isócrona.")
    return links


# ----------------------------------------------------------------- validación

def validate_fields(source, minutes, mode) -> str:
    """Error de validación del diálogo o cadena vacía si todo es válido."""
    if not str(source or "").strip():
        return "Selecciona el nodo de origen."
    try:
        value = int(minutes)
    except (TypeError, ValueError):
        return "El tiempo límite debe ser un número de minutos (5–120)."
    if not MIN_MINUTES <= value <= MAX_MINUTES:
        return f"El tiempo límite debe estar entre {MIN_MINUTES} y " \
               f"{MAX_MINUTES} minutos."
    if mode not in ISOCHRONE_MODES:
        return f"Modo no soportado: {mode!r}. Usa car, bike o walk."
    return ""


# ------------------------------------------------------------- cálculo + capas

def compute_isochrone(links, nodes, source: str, seconds: float, mode: str):
    """`(node_id, tiempo_s)` ordenado de los nodos alcanzables.

    Delega en `matsimkit.isochrones.isochrone_reachable` (import diferido:
    este módulo es importable sin el núcleo de isócronas). Lanza
    `IsochroneError` con mensaje accionable si el origen no está en mk_nodes.
    """
    if source not in nodes:
        raise IsochroneError(
            f"El nodo de origen «{source}» no existe en «MATSim nodes» "
            "(mk_nodes): elige un id de la lista.")
    from matsimkit.isochrones import isochrone_reachable  # noqa: PLC0415

    reachable = isochrone_reachable(links, source, seconds, mode=mode)
    return sorted((node_id, float(seconds_time))
                  for node_id, seconds_time in reachable.items())


def create_isochrone_layers(project, reachable, nodes, node_id: str,
                            minutes: int, mode: str, crs) -> dict:
    """Crea en `project` las capas de puntos y (si ≥3 puntos) el polígono.

    Devuelve ``{"points": layer, "polygon": layer_or_None}``. Los puntos se
    estilan verdes y el polígono semitransparente (renderer simple).
    """
    from qgis.core import (QgsCoordinateReferenceSystem, QgsFeature,
                           QgsFillSymbol, QgsGeometry, QgsMarkerSymbol,
                           QgsPointXY, QgsSingleSymbolRenderer,
                           QgsVectorLayer)

    points_name, polygon_name = isochrone_layer_names(node_id, minutes, mode)
    points_uri = "Point?field=id:string&field=tiempo_s:double"
    points = QgsVectorLayer(points_uri, points_name, "memory")
    if not points.isValid():
        raise RuntimeError("no se pudo crear la capa de memoria de nodos")
    crs = crs if (crs is not None and crs.isValid()
                  and isinstance(crs, QgsCoordinateReferenceSystem)) \
        else QgsCoordinateReferenceSystem()
    points.setCrs(crs)
    provider = points.dataProvider()
    features = []
    coords = []
    for node, seconds_time in reachable:
        xy = nodes.get(node)
        if xy is None:
            continue
        coords.append(QgsPointXY(xy[0], xy[1]))
        feature = QgsFeature(points.fields())
        feature.setAttributes([node, seconds_time])
        feature.setGeometry(QgsGeometry.fromPointXY(coords[-1]))
        features.append(feature)
    provider.addFeatures(features)
    points.updateExtents()
    points.renderer().setSymbol(
        QgsMarkerSymbol.createSimple({"name": "circle", "color": "0,170,0,255",
                                      "outline_color": "0,90,0,255"}))
    project.addMapLayer(points)

    polygon = None
    if len(coords) >= 3:
        hull = QgsGeometry.fromMultiPointXY(coords).convexHull()
        if hull is not None and not hull.isNull() and not hull.isEmpty():
            polygon = QgsVectorLayer("Polygon?field=nodo:string"
                                     "&field=minutos:int&field=modo:string",
                                     polygon_name, "memory")
            if polygon.isValid():
                polygon.setCrs(crs)
                feature = QgsFeature(polygon.fields())
                feature.setAttributes([node_id, int(minutes), mode])
                feature.setGeometry(hull)
                polygon.dataProvider().addFeature(feature)
                polygon.updateExtents()
                polygon.setRenderer(QgsSingleSymbolRenderer(
                    QgsFillSymbol.createSimple(
                        {"color": "0,170,0,80",
                         "outline_color": "0,90,0,255",
                         "outline_width": "0.4"})))
                project.addMapLayer(polygon)
            else:
                polygon = None
    return {"points": points, "polygon": polygon}


def _nodes_from_links(links_layer) -> dict:
    """``{node_id: (x, y)}`` derivado de los EXTREMOS de los links.

    Cuando solo hay capa de links (p. ej. la red de resultados
    «Resultados» con id/from_id/to_id y geometría de línea), las
    coordenadas de los nodos salen del primer y último vértice de cada
    link. El primer seen gana (``setdefault``); los links sin from/to o
    sin geometría válida se saltan.
    """
    if links_layer is None or not links_layer.isValid():
        return {}
    names = {f.name(): i for i, f in enumerate(links_layer.fields())}
    idx = {}
    for key in ("id", "from", "to"):
        found = next((names[c] for c in _LINK_FIELDS[key] if c in names),
                     None)
        if found is None:
            return {}  # sin id/from/to no se pueden identificar extremos
        idx[key] = found
    out: dict = {}
    for feature in links_layer.getFeatures():
        attrs = feature.attributes()
        from_id = attrs[idx["from"]]
        to_id = attrs[idx["to"]]
        if from_id in (None, "") or to_id in (None, ""):
            continue
        geom = feature.geometry()
        if geom is None or geom.isNull() or geom.isEmpty():
            continue
        points = geom.asPolyline()
        if not points and geom.isMultipart():
            parts = geom.asMultiPolyline()
            points = parts[0] if parts else []
        if len(points) < 2:
            continue
        out.setdefault(str(from_id), (points[0].x(), points[0].y()))
        out.setdefault(str(to_id), (points[-1].x(), points[-1].y()))
    return out


def _layer_source_table(layer) -> str | None:
    """Tabla mk_* del GPKG de sesión desde la FUENTE de la capa, o ``None``.

    Las capas de resultados de simulación aparecen con nombres arbitrarios
    («Resultados», «Output Network», …), pero su source lleva
    ``ruta.gpkg|layername=mk_nodes``/``mk_links``: se reconoce por el
    GeoPackage y la tabla interna, ignorando el nombre de la capa.
    """
    match = _SOURCE_TABLE_RE.match(layer.source() or "")
    return match.group(2) if match else None


def _layer_has_fields(layer, required) -> bool:
    """``True`` si la capa trae los `required` (tupla de slots con alias)."""
    present = {f.name().lower() for f in layer.fields()}
    return all(any(alias.lower() in present for alias in options)
               for options in required)


def _session_layers():
    """(nodes_layer, links_layer) de la red de sesión en el proyecto.

    Se reconoce en primer lugar por FUENTE: capas OGR cuyo source apunta a
    la tabla interna ``mk_nodes``/``mk_links`` de un GeoPackage de sesión
    (con cualquier nombre de capa). Si no hay match por fuente, acepta por
    CAMPOS: cualquier capa vectorial con id/x/y (nodos) o
    id/from_id/to_id (links). Preferencia: fuente mk_* > campos.

    El fallback de campos acepta INTENCIONALMENTE la capa de red de
    resultados de simulación («Resultados», con id/capacity/from_id/to_id
    y los nodos con id/x/y): calcular isócronas sobre la red simulada es
    el objetivo. En cambio, las tablas `mk_stops`/`mk_facilities` (que
    también traen id/x/y) quedan EXCLUIDAS por fuente negativa: no son
    nodos de red.
    """
    from qgis.core import QgsProject

    by_source: dict = {}
    by_fields: dict = {}
    for layer in QgsProject.instance().mapLayers().values():
        if not hasattr(layer, "fields"):
            continue
        table = _layer_source_table(layer)
        if table is not None:
            by_source.setdefault(table, layer)
            continue
        match = _SESSION_TABLE_RE.search(layer.source() or "")
        if match and match.group(1).lower() in ("mk_stops",
                                                "mk_facilities"):
            continue  # id/x/y de paradas/instalaciones no son nodos de red
        if _layer_has_fields(layer, _NODE_REQUIRED_FIELDS):
            by_fields.setdefault("nodes", layer)
        if _layer_has_fields(layer, _LINK_REQUIRED_FIELDS):
            by_fields.setdefault("links", layer)
    nodes_layer = by_source.get("mk_nodes") or by_fields.get("nodes")
    links_layer = by_source.get("mk_links") or by_fields.get("links")
    return nodes_layer, links_layer


# ---------------------------------------------------------------------- UI

def create_isochrone_dialog(iface, node_ids):
    """Diálogo programático (estilo `ChangesetsDialog`) con los valores.

    Devuelve el `QDialog` sin mostrar; los campos expuestos son
    ``sourceCombo`` (editable, con búsqueda), ``minutesSpin`` y ``modeCombo``.
    """
    from qgis.PyQt.QtWidgets import (QComboBox, QDialog, QDialogButtonBox,
                                     QFormLayout, QLabel, QSpinBox,
                                     QVBoxLayout)

    class IsochroneDialog(QDialog):
        def __init__(self, dialog_parent=None):
            super().__init__(dialog_parent)
            self.setWindowTitle(ISOCHRONE_TITLE)
            self.iface = iface

            layout = QVBoxLayout(self)
            layout.addWidget(QLabel(
                "Área alcanzable desde un nodo de la red de sesión "
                "(mk_nodes/mk_links), por modo y tiempo límite.", self))
            form = QFormLayout()
            self.sourceCombo = QComboBox(self)
            self.sourceCombo.setEditable(True)
            self.sourceCombo.addItems(node_ids)
            self.sourceCombo.setInsertPolicy(
                QComboBox.InsertPolicy.NoInsert)
            form.addRow("Nodo de origen", self.sourceCombo)
            self.minutesSpin = QSpinBox(self)
            self.minutesSpin.setRange(MIN_MINUTES, MAX_MINUTES)
            self.minutesSpin.setValue(DEFAULT_MINUTES)
            form.addRow("Tiempo límite (min)", self.minutesSpin)
            self.modeCombo = QComboBox(self)
            self.modeCombo.addItems(ISOCHRONE_MODES)
            form.addRow("Modo", self.modeCombo)
            layout.addLayout(form)

            self.errorLabel = QLabel("", self)
            self.errorLabel.setWordWrap(True)
            layout.addWidget(self.errorLabel)
            buttons = QDialogButtonBox(
                QDialogButtonBox.StandardButton.Ok
                | QDialogButtonBox.StandardButton.Cancel, self)
            buttons.accepted.connect(self._accept)
            buttons.rejected.connect(self.reject)
            layout.addWidget(buttons)

        def _accept(self):
            error = validate_fields(self.sourceCombo.currentText(),
                                    self.minutesSpin.value(),
                                    self.modeCombo.currentText())
            if error:
                self.errorLabel.setText(error)
                return
            self.accept()

        def values(self) -> tuple:
            return (str(self.sourceCombo.currentText()).strip(),
                    self.minutesSpin.value(),
                    self.modeCombo.currentText())

    return IsochroneDialog(iface.mainWindow() if iface is not None else None)


class IsochroneActions:
    """Mixin de `mainPlugin`: abre el diálogo y materializa las capas."""

    def _open_isochrone(self, _checked=False):
        """«Calcular Isócrona…»: puntos alcanzables + polígono convexo."""
        iface = self.iface
        try:
            nodes_layer, links_layer = _session_layers()
            if links_layer is None:
                iface.messageBar().pushCritical(
                    "QGIS2MATSim", NO_SESSION_NETWORK_MESSAGE)
                return
            nodes = _collect_nodes(nodes_layer) \
                if nodes_layer is not None else {}
            if not nodes:
                # Sin capa de nodos (o vacía): deriva las coordenadas de
                # los EXTREMOS de la geometría de los links (red simulada
                # «Resultados» sin mk_nodes).
                nodes = _nodes_from_links(links_layer)
            links = _collect_links(links_layer)
            if not nodes:
                if nodes_layer is None:
                    iface.messageBar().pushCritical(
                        "QGIS2MATSim",
                        "No hay capa de nodos y los links no traen "
                        "coordenadas en sus extremos (geometría de línea "
                        "ausente o vacía): las isócronas necesitan las "
                        "coordenadas de los extremos de los links. Abre "
                        "el GeoPackage de la sesión o carga un escenario "
                        "de demostración (menú Datos).")
                else:
                    iface.messageBar().pushCritical(
                        "QGIS2MATSim",
                        "La capa «MATSim nodes» no tiene nodos con id/x/y "
                        "y los links no traen coordenadas en sus extremos: "
                        "importa la red antes de calcular una isócrona.")
                return
            dialog = create_isochrone_dialog(
                iface, sorted(nodes))
            if dialog.exec() != ACCEPTED:
                return
            source, minutes, mode = dialog.values()
            reachable = compute_isochrone(links, nodes, source,
                                          minutes * 60, mode)
            from qgis.core import QgsProject

            created = create_isochrone_layers(
                QgsProject.instance(),
                reachable, nodes, source, minutes, mode,
                nodes_layer.crs() if nodes_layer is not None
                else links_layer.crs())
            if created["polygon"] is None:
                iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    f"Isócrona: menos de 3 nodos alcanzables con "
                    f"coordenada (capa de nodos o extremos de los links) "
                    f"desde «{source}» en "
                    f"{minutes} min ({mode}); solo se creó la capa de "
                    "puntos, sin polígono.")
            else:
                pintados = sum(1 for node_id, _ in reachable
                               if node_id in nodes)
                iface.messageBar().pushInfo(
                    "QGIS2MATSim",
                    f"Isócrona calculada: {pintados} nodos alcanzables "
                    f"desde «{source}» en {minutes} min ({mode}).")
        except IsochroneError as exc:
            iface.messageBar().pushCritical("QGIS2MATSim", str(exc))
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot
            try:
                from .action_errors import report_action_error

                report_action_error(iface, exc, "calcular la isócrona")
            except ImportError:
                iface.messageBar().pushCritical(
                    "QGIS2MATSim", f"Error al calcular la isócrona: {exc}")
