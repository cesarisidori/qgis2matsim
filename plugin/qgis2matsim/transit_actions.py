"""Editor de transporte público (Hito 3.3 / F5.3): UI + escritura al GPKG.

`transit_panel.TransitPanel` construye la ruta (links/`routeProfile`) y las
salidas; este módulo aporta lo que falta para usarlo desde el plugin:

- `read_transit_inputs(gpkg)`: lee de `mk_links`/`mk_stops` los datos PLANOS
  que consume `TransitPanel` (los stops guardan ``linkRefId`` en
  ``attrs_json``, igual que el XML) y sus coordenadas para el clic/feedback;
- `read_transit_nodes(gpkg)`: coordenadas de `mk_nodes` para pintar la ruta
  con `QgsRubberBand` (si faltan, el editor degrada a solo texto);
- `write_transit_plan(gpkg, plan)`: vuelca el dict de `TransitPanel.plan` a
  `mk_transit_lines`/`mk_transit_routes`/`mk_departures` dentro de una
  transacción (reemplaza la línea/ruta y sus salidas si ya existían). La
  geometría del recorrido va en ``attrs_json`` de la ruta
  (``route_links``/``route_profile``), porque las tablas de matsimkit no
  tienen columnas para esos nodos XML;
- `create_transit_dock` (Qt, importado a demanda) y `TransitActions`, el
  mixin que abre el dock desde el menú.

La UI es fluida: lista ORDENADA de paradas (botones y «añadir por clic»),
recálculo de ruta tras cada cambio, resaltado de la ruta y longitud total.
Las franjas horarias generan salidas consecutivas con
`transit_logic.make_departures_bands`.

El export los lleva al XML: `matsimkit.session.Scenario.export` lee
`mk_transit_lines`/`mk_transit_routes`/`mk_departures` (y las paradas nuevas
de `mk_stops`) del GPKG de sesión y fusiona en `transitSchedule.xml` solo los
ids que aún no están (la línea original queda intacta). Si el escenario no
traía `transitSchedule`, el export crea uno válido con las paradas del GPKG.
El journal de red no cambia: estas altas viven en su tabla, no en
`mk_journal` (no son undoables).
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3

TRANSIT_DOCK_OBJECT_NAME = "qgis2matsimTransitDock"

#: Título de los avisos en la barra de mensajes de QGIS.
_TITLE = "QGIS2MATSim"

#: Tolerancia del clic para elegir una parada, en píxeles del canvas.
CLICK_TOLERANCE_PIXELS = 12.0

#: Esquema mínimo (idéntico a `matsimkit.storage`) para crear las tablas si el
#: escenario no traía transporte público. Son tablas NO espaciales.
_TABLES = {
    "mk_transit_lines":
        "(fid INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,"
        " name TEXT, attrs_json TEXT DEFAULT '{}')",
    "mk_transit_routes":
        "(fid INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL,"
        " line_id TEXT NOT NULL, mode TEXT, attrs_json TEXT DEFAULT '{}')",
    "mk_departures":
        "(fid INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL,"
        " route_id TEXT NOT NULL, line_id TEXT NOT NULL,"
        " departure_time TEXT, attrs_json TEXT DEFAULT '{}')",
}

#: Claves del stop donde el XML/GPKG guardan el link de la parada.
_STOP_LINK_KEYS = ("linkRefId", "linkrefid", "link_ref_id", "link_id", "link")


class TransitWriteError(ValueError):
    """GPKG sin tablas de red/transporte o plan incompleto."""


def _table_exists(conn, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone() is not None


def _json_object(raw) -> dict:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def read_transit_inputs(gpkg: str):
    """``(links_rows, stops)`` desde el GPKG, en el formato de `TransitPanel`.

    ``links_rows`` son mappings ``{id, from_id, to_id, length, freespeed}``;
    ``stops`` es ``{stop_id: {"linkRefId": ..., "name": ..., "x": ..., "y":
    ...}}``. Las paradas sin link declarado se omiten: `TransitPanel` no puede
    enrutarlas y una sola parada rota dejaría el editor inutilizable. Sin
    ``mk_links`` no hay ruta posible (`TransitWriteError`).
    """
    if not gpkg:
        raise TransitWriteError("no hay GeoPackage de sesión.")
    conn = sqlite3.connect(gpkg)
    try:
        if not _table_exists(conn, "mk_links"):
            raise TransitWriteError(
                f"'{gpkg}' no contiene la tabla mk_links: importa el "
                "escenario antes de editar transporte público.")
        links = [
            {"id": row[0], "from_id": row[1], "to_id": row[2],
             "length": row[3], "freespeed": row[4]}
            for row in conn.execute(
                "SELECT id, from_id, to_id, length, freespeed FROM mk_links")
        ]
        stops: dict[str, dict] = {}
        if _table_exists(conn, "mk_stops"):
            for stop_id, x, y, name, raw in conn.execute(
                    "SELECT id, x, y, name, attrs_json FROM mk_stops"):
                attrs = _json_object(raw)
                link = ""
                for key in _STOP_LINK_KEYS:
                    if attrs.get(key):
                        link = str(attrs[key])
                        break
                if not link:
                    continue
                attrs["linkRefId"] = link
                attrs.setdefault("name", name or "")
                attrs["x"] = x
                attrs["y"] = y
                stops[str(stop_id)] = attrs
        return links, stops
    finally:
        conn.close()


def read_transit_nodes(gpkg: str) -> dict[str, tuple[float, float]]:
    """``{node_id: (x, y)}`` de `mk_nodes` para dibujar la ruta.

    Sin tabla o sin coordenadas devuelve lo que haya (posiblemente vacío): el
    feedback visual es opcional y el editor sigue con el texto.
    """
    if not gpkg:
        return {}
    conn = sqlite3.connect(gpkg)
    try:
        if not _table_exists(conn, "mk_nodes"):
            return {}
        nodes: dict[str, tuple[float, float]] = {}
        for node_id, x, y in conn.execute("SELECT id, x, y FROM mk_nodes"):
            if x is None or y is None:
                continue
            try:
                nodes[str(node_id)] = (float(x), float(y))
            except (TypeError, ValueError):
                continue
        return nodes
    finally:
        conn.close()


def _ensure_tables(conn) -> None:
    for name, schema in _TABLES.items():
        if not _table_exists(conn, name):
            conn.execute(f"CREATE TABLE {name} {schema}")


def _register_transit_file(conn) -> None:
    """Anota el archivo de transit en la meta del GPKG para el diálogo de export.

    En un proyecto creado desde cero no hay `transitSchedule` entre los XML de
    origen, así que el selector de formatos no lo ofrecería y el export
    filtrado no lo generaría. Si el escenario ya registra un transitSchedule
    (aunque su archivo se llame distinto) no se toca nada; si no, se anotan
    las tres claves COHERENTES (``format``/``path``/``edited``) del archivo
    que el export creará en el escenario. Sin escenario registrado no se anota
    un archivo fantasma.
    """
    if not _table_exists(conn, "mk_scenario_meta"):
        return
    registered = conn.execute(
        "SELECT 1 FROM mk_scenario_meta WHERE key LIKE 'file:%:format'"
        " AND value='transitSchedule'").fetchone()
    if registered:
        return
    row = conn.execute(
        "SELECT value FROM mk_scenario_meta WHERE key='scenario:src'").fetchone()
    src = row[0] if row else ""
    if not src or not os.path.isdir(src):
        return
    for key, value in (
            ("file:transitSchedule.xml:format", "transitSchedule"),
            ("file:transitSchedule.xml:path",
             os.path.join(src, "transitSchedule.xml")),
            ("file:transitSchedule.xml:edited", "1")):
        conn.execute(
            "INSERT OR REPLACE INTO mk_scenario_meta(key, value) VALUES (?, ?)",
            (key, value))


def _existing_transit_ids(gpkg: str):
    """Ids del transitSchedule ORIGINAL y de las rutas ya guardadas en el GPKG.

    Devuelve ``(line_ids, routes_by_line, session_routes_by_line)`` o ``None``
    si el GPKG no existe. El árbol original se lee SOLO del archivo de
    transitSchedule registrado en ``mk_scenario_meta`` (no se re-parsea todo
    el escenario en el hilo de la GUI): sin archivo registrado/legible no hay
    ids originales y tampoco hay aviso que dar. ``session_routes_by_line`` son
    las rutas ya escritas en ``mk_transit_routes``, para avisar de colisiones
    con el alcance del DTD (``transitRoute.id`` único por línea).
    """
    if not gpkg or not os.path.isfile(gpkg):
        return None
    conn = sqlite3.connect(gpkg)
    try:
        meta: dict[str, str] = {}
        if _table_exists(conn, "mk_scenario_meta"):
            meta = {str(key): str(value or "") for key, value in conn.execute(
                "SELECT key, value FROM mk_scenario_meta")}
        session_routes: dict[str, set[str]] = {}
        if _table_exists(conn, "mk_transit_routes"):
            for route_id, line_id in conn.execute(
                    "SELECT id, line_id FROM mk_transit_routes"):
                session_routes.setdefault(str(line_id or "").strip(), set()).add(
                    str(route_id or "").strip())
    finally:
        conn.close()

    line_ids: set[str] = set()
    routes_by_line: dict[str, set[str]] = {}
    paths = [value for key, value in meta.items()
             if key.startswith("file:") and key.endswith(":path")
             and meta.get(f"file:{key[5:-5]}:format") == "transitSchedule"]
    for path in paths:
        if not path or not os.path.isfile(path):
            continue
        try:
            from matsimkit.io import load_file

            doc = load_file(path)
        except Exception:  # noqa: BLE001 - solo es un aviso: no bloquear
            continue
        if doc.format != "transitSchedule":
            continue
        for entity in doc.lines:
            line_id = str(entity.id).strip()
            line_ids.add(line_id)
            routes_by_line[line_id] = {
                str(route_node.get("id") or "").strip()
                for route_node in entity.node.find_all("transitRoute")} - {""}
        break
    return line_ids, routes_by_line, session_routes


def write_transit_plan(gpkg: str, plan: dict) -> dict:
    """Escribe ``plan`` (salida de `TransitPanel.plan`) en las tablas mk_*.

    Reemplaza la ruta indicada y TODAS sus salidas (la UI guarda el estado
    completo del editor, no un delta). La ruta se identifica por
    ``(line_id, route_id)``: el DTD solo exige unicidad DENTRO de la línea,
    así que dos líneas pueden tener una ruta con el mismo id y ninguna borra a
    la otra. Las salidas se renombran si su id choca con el de otra ruta de la
    misma línea (el DTD exige ``departure.id`` único por línea) y se avisa.

    Devuelve conteos y ``warnings``: reutilizar el id de una línea o de una
    ruta ORIGINAL del transitSchedule no la actualiza al exportar (el merge
    solo añade ids ausentes); guardar una ruta cuyo id ya existe en otra línea
    del GPKG también se avisa (coexistirán, cada una en su línea).
    """
    if not gpkg:
        raise TransitWriteError("no hay GeoPackage de sesión.")
    try:
        line = dict(plan["transit_line"])
        route = dict(plan["transit_route"])
    except (KeyError, TypeError) as exc:
        raise TransitWriteError(
            "el plan no trae transit_line/transit_route: fija la ruta y las "
            "paradas antes de guardar.") from exc
    line_id = str(line.get("id") or "").strip()
    route_id = str(route.get("id") or "").strip()
    if not line_id or not route_id:
        raise TransitWriteError(
            "la línea y la ruta necesitan id antes de guardar el plan.")

    route_attrs = _json_object(route.get("attrs_json"))
    route_attrs["route_links"] = list(plan.get("route_links") or [])
    route_attrs["route_profile"] = list(plan.get("route_profile") or [])
    extra_by_id = {
        str(item.get("id")): item
        for item in plan.get("departure_attributes") or []
        if isinstance(item, dict) and item.get("id") is not None
    }

    warnings: list[str] = []
    existing = _existing_transit_ids(gpkg)
    if existing is not None:
        original_lines, original_routes, session_routes = existing
        if line_id in original_lines:
            warnings.append(
                f"la TransitLine '{line_id}' ya existe en el transitSchedule "
                "original: al exportar NO se actualiza (el merge solo añade "
                "ids nuevos); usa otro id si quieres que la versión editada "
                "aparezca en el XML.")
        if route_id in original_routes.get(line_id, set()):
            warnings.append(
                f"la transitRoute '{route_id}' ya existe en la línea "
                f"'{line_id}' del transitSchedule original: al exportar NO se "
                "actualiza (el merge solo añade ids nuevos).")
        other_lines = sorted(
            other for other, routes in session_routes.items()
            if other != line_id and route_id in routes)
        if other_lines:
            warnings.append(
                f"la ruta '{route_id}' ya existe en la(s) línea(s) "
                f"{', '.join(repr(value) for value in other_lines)} del GPKG: "
                "los ids de transitRoute son únicos por línea, así que se "
                f"guardará una ruta '{route_id}' propia de la línea "
                f"'{line_id}' (ambas se exportan completas).")

    conn = sqlite3.connect(gpkg)
    try:
        _ensure_tables(conn)
        _register_transit_file(conn)
        with conn:
            taken = {
                str(row[0]) for row in conn.execute(
                    "SELECT id FROM mk_departures"
                    " WHERE line_id=? AND route_id<>?", (line_id, route_id))
            }
            rows: list[tuple[str, str, dict]] = []
            renamed: list[str] = []
            for row in plan.get("departures") or []:
                original_id = str(row.get("id") or "")
                departure_id = original_id
                if departure_id and departure_id in taken:
                    base = f"{route_id}_{departure_id}"
                    departure_id = base
                    suffix = 2
                    while departure_id in taken:
                        departure_id = f"{base}_{suffix}"
                        suffix += 1
                    renamed.append(f"'{original_id}'→'{departure_id}'")
                taken.add(departure_id)
                rows.append((departure_id, original_id, row))
            if renamed:
                warnings.append(
                    "los ids de salida chocaban con los de otra ruta de la "
                    f"línea '{line_id}': se guardaron como "
                    f"{', '.join(renamed)} (departure.id es único por línea).")

            conn.execute("DELETE FROM mk_departures WHERE line_id=?"
                         " AND route_id=?", (line_id, route_id))
            conn.execute("DELETE FROM mk_transit_routes"
                         " WHERE id=? AND line_id=?", (route_id, line_id))
            conn.execute("DELETE FROM mk_transit_lines WHERE id=?",
                         (line_id,))
            conn.execute(
                "INSERT INTO mk_transit_lines(id, name, attrs_json)"
                " VALUES (?, ?, ?)",
                (line_id, str(line.get("name") or ""),
                 json.dumps(_json_object(line.get("attrs_json")),
                            ensure_ascii=False, sort_keys=True)))
            conn.execute(
                "INSERT INTO mk_transit_routes(id, line_id, mode, attrs_json)"
                " VALUES (?, ?, ?, ?)",
                (route_id, line_id, str(route.get("mode") or ""),
                 json.dumps(route_attrs, ensure_ascii=False, sort_keys=True)))
            for departure_id, original_id, row in rows:
                attrs = _json_object(row.get("attrs_json"))
                extra = extra_by_id.get(original_id)
                if extra:
                    attrs.update({key: value for key, value in extra.items()
                                  if key not in ("id", "departureTime")})
                # `readers.transit_rows` deja `vehicleRefId` en attrs_json; el
                # contrato plano de `TransitPanel.plan` lo pone de primer
                # nivel: ambos se respetan (attrs_json manda).
                for key, value in row.items():
                    if (key in ("id", "route_id", "line_id", "departure_time",
                                "attrs_json") or value is None):
                        continue
                    attrs.setdefault(key, value)
                conn.execute(
                    "INSERT INTO mk_departures(id, route_id, line_id,"
                    " departure_time, attrs_json) VALUES (?, ?, ?, ?, ?)",
                    (departure_id, route_id, line_id,
                     str(row.get("departure_time") or ""),
                     json.dumps(attrs, ensure_ascii=False, sort_keys=True)))
        return {"line_id": line_id, "route_id": route_id,
                "links": len(plan.get("route_links") or []),
                "departures": len(rows),
                "warnings": warnings}
    finally:
        conn.close()


def _session_gpkg_from_layer(layer):
    """Ruta del GPKG de una capa de sesión (o ``None``)."""
    if layer is None:
        return None
    from .edit_logic import layer_gpkg_path
    from .session_layers import _layer_table

    if _layer_table(layer) is None:
        return None
    return layer_gpkg_path(layer.source())


# --------------------------------------------------------------- feedback Qt
#
# Factores a nivel de módulo: el dock los usa para crear la banda/herramienta
# y los tests inyectan dobles sin arrancar el canvas real.

def _new_rubber_band(canvas):
    """`QgsRubberBand` de la ruta (lineal, azul y semitransparente)."""
    from qgis.core import QgsWkbTypes
    from qgis.gui import QgsRubberBand
    from qgis.PyQt.QtGui import QColor

    band = QgsRubberBand(canvas, QgsWkbTypes.LineGeometry)
    band.setColor(QColor(0, 122, 204, 220))
    band.setWidth(3)
    return band


def _new_stops_tool(canvas, on_click, on_cancel, target_crs=None):
    from .transit_stops_tool import TransitStopsTool

    return TransitStopsTool(canvas, on_click, on_cancel, target_crs)


def create_transit_dock(iface, parent=None):
    """Construye el dock del editor (Qt importado solo al abrir la acción)."""
    from qgis.PyQt.QtCore import Qt
    from qgis.PyQt.QtWidgets import (QComboBox, QDockWidget, QFormLayout,
                                     QHBoxLayout, QLabel, QLineEdit,
                                     QListWidget, QListWidgetItem, QPushButton,
                                     QTableWidget, QTableWidgetItem,
                                     QVBoxLayout, QWidget)

    from .transit_logic import (TransitLogicError, _index_links,
                                route_polyline, total_route_length)
    from .transit_panel import TransitPanel

    class TransitDock(QDockWidget):
        def __init__(self, dock_parent=None):
            super().__init__(dock_parent)
            self.iface = iface
            self.setWindowTitle("Editor de Transporte Público")
            self.setObjectName(TRANSIT_DOCK_OBJECT_NAME)
            self.gpkg = ""
            self.panel = None
            self._links: list[dict] = []
            self._link_index: dict[str, tuple[str, str, float]] = {}
            self._link_lengths: dict[str, object] = {}
            self._stops: dict[str, dict] = {}
            self._nodes: dict[str, tuple[float, float]] = {}
            self._stops_layer = None
            self._rubberBand = None
            self._tool = None
            self._previous_tool = None
            self._build()
            self.refresh()

        # ------------------------------------------------------------ UI

        def _build(self):
            body = QWidget(self)
            layout = QVBoxLayout(body)
            intro = QLabel(
                "Construye una transitRoute sobre la red de la sesión: añade "
                "paradas EN ORDEN (clic en el mapa o por id), revisa la ruta "
                "resaltada y programa salidas por franjas. «Guardar» escribe "
                "mk_transit_lines/mk_transit_routes/mk_departures del GPKG; el "
                "export del escenario las vuelca a transitSchedule.xml.",
                body)
            intro.setWordWrap(True)
            layout.addWidget(intro)
            self.scenarioLabel = QLabel("Sesión: —", body)
            self.scenarioLabel.setWordWrap(True)
            layout.addWidget(self.scenarioLabel)
            self.refreshButton = QPushButton("Recargar red y paradas", body)
            self.refreshButton.clicked.connect(self.refresh)
            layout.addWidget(self.refreshButton)

            form = QFormLayout()
            self.lineIdEdit = QLineEdit(body)
            self.lineNameEdit = QLineEdit(body)
            self.routeIdEdit = QLineEdit(body)
            self.modeEdit = QLineEdit("pt", body)
            form.addRow("Línea (id)", self.lineIdEdit)
            form.addRow("Nombre de la línea", self.lineNameEdit)
            form.addRow("Ruta (id)", self.routeIdEdit)
            form.addRow("Modo", self.modeEdit)
            layout.addLayout(form)

            layout.addWidget(QLabel("Paradas en orden (la lista manda)", body))
            self.stopsView = QListWidget(body)
            layout.addWidget(self.stopsView)

            pick_row = QHBoxLayout()
            self.addStopButton = QPushButton(
                "Añadir parada (clic en el mapa)", body)
            self.addStopButton.setCheckable(True)
            self.addStopButton.toggled.connect(self._on_pick_toggled)
            self.stopIdEdit = QLineEdit(body)
            self.stopIdEdit.setPlaceholderText("id de parada (Enter para añadir)")
            self.stopIdEdit.returnPressed.connect(self._add_stop_by_id)
            self.addStopIdButton = QPushButton("Añadir id", body)
            self.addStopIdButton.clicked.connect(self._add_stop_by_id)
            pick_row.addWidget(self.addStopButton)
            pick_row.addWidget(self.stopIdEdit)
            pick_row.addWidget(self.addStopIdButton)
            layout.addLayout(pick_row)

            order_row = QHBoxLayout()
            self.removeStopButton = QPushButton("Quitar seleccionada", body)
            self.removeStopButton.clicked.connect(self._remove_selected_stop)
            self.upStopButton = QPushButton("Subir", body)
            self.upStopButton.clicked.connect(lambda: self._move_selected_stop(-1))
            self.downStopButton = QPushButton("Bajar", body)
            self.downStopButton.clicked.connect(lambda: self._move_selected_stop(1))
            self.clearStopsButton = QPushButton("Limpiar", body)
            self.clearStopsButton.clicked.connect(self._clear_stops)
            for button in (self.removeStopButton, self.upStopButton,
                           self.downStopButton, self.clearStopsButton):
                order_row.addWidget(button)
            layout.addLayout(order_row)

            self.stopsLabel = QLabel("", body)
            self.stopsLabel.setWordWrap(True)
            layout.addWidget(self.stopsLabel)
            self.lengthLabel = QLabel("", body)
            self.lengthLabel.setWordWrap(True)
            layout.addWidget(self.lengthLabel)
            self.recalculateButton = QPushButton("Recalcular ruta", body)
            self.recalculateButton.clicked.connect(self._sync_stops)
            layout.addWidget(self.recalculateButton)

            layout.addWidget(QLabel(
                "Franjas horarias (inicio, hasta, headway); las salidas son "
                "semiabiertas [inicio, hasta) y consecutivas entre franjas.",
                body))
            self.bandsView = QTableWidget(0, 3, body)
            self.bandsView.setHorizontalHeaderLabels(
                ["Inicio (HH:MM)", "Hasta (HH:MM)", "Headway (min)"])
            self.bandsView.setColumnWidth(0, 120)
            self.bandsView.setColumnWidth(1, 120)
            self.bandsView.setColumnWidth(2, 120)
            layout.addWidget(self.bandsView)

            band_row = QHBoxLayout()
            self.addBandButton = QPushButton("Añadir franja", body)
            self.addBandButton.clicked.connect(self._add_band_row)
            self.removeBandButton = QPushButton("Quitar franja", body)
            self.removeBandButton.clicked.connect(self._remove_selected_band)
            band_row.addWidget(self.addBandButton)
            band_row.addWidget(self.removeBandButton)
            layout.addLayout(band_row)

            vehicle_row = QHBoxLayout()
            self.vehicleModeCombo = QComboBox(body)
            self.vehicleModeCombo.addItem("Sin vehicleRefId", None)
            self.vehicleModeCombo.addItem(
                "Autogenerado (veh_<línea>_<ruta>_<n>)", "auto")
            self.vehicleModeCombo.addItem("Id fijo", "fixed")
            self.vehicleModeCombo.currentIndexChanged.connect(
                self._vehicle_mode_changed)
            self.vehicleRefEdit = QLineEdit(body)
            self.vehicleRefEdit.setPlaceholderText("id fijo de vehículo")
            self.vehicleRefEdit.setEnabled(False)
            vehicle_row.addWidget(self.vehicleModeCombo)
            vehicle_row.addWidget(self.vehicleRefEdit)
            layout.addLayout(vehicle_row)

            departures_row = QHBoxLayout()
            self.generateDeparturesButton = QPushButton(
                "Generar salidas", body)
            self.generateDeparturesButton.clicked.connect(
                self._generate_departures)
            self.clearDeparturesButton = QPushButton("Limpiar salidas", body)
            self.clearDeparturesButton.clicked.connect(self._clear_departures)
            departures_row.addWidget(self.generateDeparturesButton)
            departures_row.addWidget(self.clearDeparturesButton)
            layout.addLayout(departures_row)
            self.departuresView = QListWidget(body)
            layout.addWidget(self.departuresView)

            actions = QHBoxLayout()
            self.saveButton = QPushButton("Guardar en la sesión (GPKG)", body)
            self.saveButton.clicked.connect(self._save)
            self.closeButton = QPushButton("Cerrar", body)
            self.closeButton.clicked.connect(self.close)
            actions.addWidget(self.saveButton)
            actions.addWidget(self.closeButton)
            layout.addLayout(actions)
            self.statusLabel = QLabel("", body)
            self.statusLabel.setWordWrap(True)
            layout.addWidget(self.statusLabel)
            self.setWidget(body)
            self._add_band_row("06:00", "10:00", 10.0)

        # ---------------------------------------------------------- datos

        def _canvas(self):
            if self.iface is None:
                return None
            try:
                return self.iface.mapCanvas()
            except Exception:  # noqa: BLE001 - iface de tests sin canvas
                return None

        def _active_gpkg(self) -> str:
            gpkg = _session_gpkg_from_layer(self.iface.activeLayer()) \
                if self.iface is not None else None
            if gpkg:
                return gpkg
            from qgis.core import QgsProject

            for layer in QgsProject.instance().mapLayers().values():
                gpkg = _session_gpkg_from_layer(layer)
                if gpkg:
                    return gpkg
            return ""

        def _find_layer(self, table: str):
            """Capa válida del proyecto para ``table`` del GPKG de la sesión."""
            from qgis.core import QgsProject

            from .session_layers import _layer_table

            for layer in QgsProject.instance().mapLayers().values():
                try:
                    if not layer.isValid() or _layer_table(layer) != table:
                        continue
                    if (self.gpkg
                            and _session_gpkg_from_layer(layer) != self.gpkg):
                        continue
                    return layer
                except Exception:  # noqa: BLE001 - capas ajenas al plugin
                    continue
            return None

        def _find_stops_layer(self):
            """Capa `mk_stops` del GPKG de la sesión (CRS y tolerancia del clic)."""
            return self._find_layer("mk_stops")

        def _session_crs(self):
            """CRS de las coordenadas de la sesión (nodos/paradas), o ``None``."""
            for table in ("mk_nodes", "mk_stops"):
                layer = self._find_layer(table)
                if layer is None:
                    continue
                try:
                    crs = layer.crs()
                except Exception:  # noqa: BLE001 - capa sin CRS utilizable
                    continue
                if crs is not None and crs.isValid():
                    return crs
            return None

        def refresh(self):
            """Relee links/stops del GPKG y reinicia el modelo del editor."""
            try:
                self.gpkg = self._active_gpkg()
                self._clear_route_feedback()
                self.stopsView.clear()
                self.departuresView.clear()
                if not self.gpkg:
                    self.panel = None
                    self._links, self._stops, self._nodes = [], {}, {}
                    self._link_index = {}
                    self._link_lengths = {}
                    self._stops_layer = None
                    self.scenarioLabel.setText(
                        "Sesión: ninguna capa de sesión cargada.")
                    self._set_status(
                        "Activa una capa «MATSim links»/«MATSim nodes» del "
                        "GeoPackage importado.")
                    return
                links, stops = read_transit_inputs(self.gpkg)
                self._links = links
                self._link_index = _index_links(links)
                self._link_lengths = {
                    str(link.get("id")): link.get("length") for link in links}
                self._stops = stops
                self._nodes = read_transit_nodes(self.gpkg)
                self._stops_layer = self._find_stops_layer()
                self.panel = TransitPanel(links, stops)
                self.scenarioLabel.setText(f"Sesión: {self.gpkg}")
                available = ", ".join(
                    f"{stop_id}→{attrs.get('linkRefId', '?')}"
                    for stop_id, attrs in stops.items())
                self.stopsLabel.setText(
                    f"Paradas disponibles: {available or 'ninguna'}")
                self._set_status(
                    f"Red: {len(links)} links · Paradas: {len(stops)}")
            except Exception as exc:  # noqa: BLE001 - un dock no tumba QGIS
                self.panel = None
                self._links, self._stops, self._nodes = [], {}, {}
                self._link_index = {}
                self._link_lengths = {}
                self._stops_layer = None
                self._set_status(f"No se pudo leer la sesión: {exc}")

        def _set_status(self, text):
            self.statusLabel.setText(text)

        def _notify(self, level, text):
            """``Info``/``Warning``/``Critical``/``Success`` en la messageBar."""
            if self.iface is None:
                return
            try:
                bar = self.iface.messageBar()
                getattr(bar, f"push{level}")(_TITLE, text)
            except Exception:  # noqa: BLE001 - la barra es opcional
                pass

        def _panel(self):
            if self.panel is None:
                self.refresh()
            if self.panel is None:
                raise TransitWriteError(
                    "no hay una red de sesión cargada: abre el escenario y "
                    "pulsa «Recargar red y paradas».")
            return self.panel

        # -------------------------------------------------------- paradas

        def _stop_ids_from_view(self) -> list[str]:
            ids: list[str] = []
            for row in range(self.stopsView.count()):
                item = self.stopsView.item(row)
                if item is None:
                    continue
                stored = item.data(Qt.ItemDataRole.UserRole)
                ids.append(str(stored) if stored is not None
                           else item.text().split(" · ", 1)[0].strip())
            return [value for value in ids if value]

        def _has_stop(self, stop_id: str) -> bool:
            return stop_id in self._stop_ids_from_view()

        def _append_stop(self, stop_id: str) -> bool:
            """Añade la parada a la lista ordenada (False si ya estaba)."""
            if self._has_stop(stop_id):
                return False
            name = str((self._stops.get(stop_id) or {}).get("name") or "")
            item = QListWidgetItem(
                f"{stop_id} · {name}" if name else str(stop_id))
            item.setData(Qt.ItemDataRole.UserRole, stop_id)
            self.stopsView.addItem(item)
            return True

        def _add_stop_by_id(self):
            try:
                raw = self.stopIdEdit.text().strip()
                ids = [part for part in re.split(r"[,;\s]+", raw) if part]
                if not ids:
                    self._set_status("Escribe el id de una parada.")
                    return
                missing = [stop_id for stop_id in ids
                           if stop_id not in self._stops]
                if missing:
                    available = ", ".join(self._stops) or "ninguna"
                    raise TransitWriteError(
                        f"la(s) parada(s) {', '.join(missing)} no existe(n) en "
                        f"«MATSim stops» (disponibles: {available}).")
                added: list[str] = []
                repeated: list[str] = []
                for stop_id in ids:
                    if self._append_stop(stop_id):
                        added.append(stop_id)
                    else:
                        repeated.append(stop_id)
                if not added:
                    message = ("Las parada(s) "
                               f"{', '.join(dict.fromkeys(repeated))} ya "
                               "están en la lista.")
                    self._set_status(message)
                    self._notify("Warning", message)
                    return
                self.stopIdEdit.clear()
                if repeated:
                    self._notify(
                        "Warning",
                        "Ya estaban en la lista: "
                        f"{', '.join(dict.fromkeys(repeated))}.")
                self._sync_stops()
            except Exception as exc:  # noqa: BLE001 - slot de Qt
                message = f"No se pudo añadir la parada: {exc}"
                self._set_status(message)
                self._notify("Warning", message)

        def _nearest_stop_id(self, point) -> str | None:
            tolerance = self._click_tolerance()
            best_key = None
            best_id = None
            for stop_id, attrs in self._stops.items():
                try:
                    x = float(attrs.get("x"))
                    y = float(attrs.get("y"))
                except (TypeError, ValueError):
                    continue
                distance = math.hypot(point.x() - x, point.y() - y)
                if distance > tolerance:
                    continue
                key = (distance, str(stop_id))
                if best_key is None or key < best_key:
                    best_key = key
                    best_id = str(stop_id)
            return best_id

        def _click_tolerance(self) -> float:
            canvas = self._canvas()
            if canvas is None:
                return 0.0
            if self._stops_layer is not None:
                from .quick_adjust_tool import pixel_tolerance

                try:
                    return pixel_tolerance(canvas, self._stops_layer)
                except Exception:  # noqa: BLE001 - cae al cálculo simple
                    pass
            return (CLICK_TOLERANCE_PIXELS
                    * float(canvas.mapSettings().mapUnitsPerPixel()))

        def _handle_map_click(self, point):
            """Clic del map tool: parada más cercana → lista → recálculo."""
            try:
                stop_id = self._nearest_stop_id(point)
                if stop_id is None:
                    self._set_status(
                        "No hay ninguna parada de «MATSim stops» a "
                        f"~{CLICK_TOLERANCE_PIXELS:.0f} px del clic.")
                    return
                if not self._append_stop(stop_id):
                    message = f"La parada '{stop_id}' ya está en la lista."
                    self._set_status(message)
                    self._notify("Warning", message)
                    return
                self._sync_stops()
            except Exception as exc:  # noqa: BLE001 - nunca un traceback
                message = f"No se pudo añadir la parada del clic: {exc}"
                self._set_status(message)
                self._notify("Warning", message)

        def _remove_selected_stop(self):
            try:
                row = self.stopsView.currentRow()
                if row < 0:
                    self._set_status("Selecciona una parada de la lista.")
                    return
                self.stopsView.takeItem(row)
                self._sync_stops()
            except Exception as exc:  # noqa: BLE001
                self._set_status(f"No se pudo quitar la parada: {exc}")

        def _move_selected_stop(self, delta: int):
            try:
                row = self.stopsView.currentRow()
                target = row + int(delta)
                if row < 0 or target < 0 or target >= self.stopsView.count():
                    self._set_status(
                        "Selecciona una parada que pueda moverse en esa "
                        "dirección.")
                    return
                item = self.stopsView.takeItem(row)
                self.stopsView.insertItem(target, item)
                self.stopsView.setCurrentRow(target)
                self._sync_stops()
            except Exception as exc:  # noqa: BLE001
                self._set_status(f"No se pudo reordenar la parada: {exc}")

        def _clear_stops(self):
            try:
                self.stopsView.clear()
                self._sync_stops()
            except Exception as exc:  # noqa: BLE001
                self._set_status(f"No se pudo limpiar la lista: {exc}")

        def _sync_stops(self):
            """Recalcula la ruta con el ORDEN de la lista y refresca feedback."""
            ids = self._stop_ids_from_view()
            self._clear_route_feedback()
            try:
                panel = self._panel()
                if not ids:
                    panel.clear_route()
                    self.lengthLabel.setText("")
                    self._set_status(
                        "Sin paradas: añade al menos una para calcular la ruta.")
                    return
                links = panel.set_stops(ids)
                self._update_route_feedback(panel)
                try:
                    length = total_route_length(
                        self._links, links, index=self._link_index,
                        lengths=self._link_lengths)
                except TransitLogicError:
                    # Un link sin `length` no invalida la ruta: se conserva
                    # para guardarla y solo se avisa de la longitud.
                    self.lengthLabel.setText(
                        "Longitud desconocida: algún link de la ruta no "
                        "declara un length válido.")
                    message = (f"Ruta: {len(links)} link(s) · "
                               f"{len(panel.route_profile)} parada(s) · "
                               "longitud desconocida")
                    self._set_status(message)
                    self._notify(
                        "Warning",
                        f"{message}: revisa el length de los links de la "
                        "sesión (la ruta se conserva).")
                    return
                kilometres = length / 1000.0
                self.lengthLabel.setText(
                    f"Longitud total: {length:,.0f} m ({kilometres:.2f} km)")
                message = (f"Ruta: {len(links)} link(s) · "
                           f"{len(panel.route_profile)} parada(s) · "
                           f"{kilometres:.2f} km")
                self._set_status(message)
                self._notify("Info", message)
            except Exception as exc:  # noqa: BLE001 - error previsto de ruta
                message = f"No se pudo calcular la ruta: {exc}"
                self._set_status(message)
                self._notify("Warning", message)
                self.lengthLabel.setText("")
                if self.panel is not None:
                    self.panel.clear_route()
                self._clear_route_feedback()

        # -------------------------------------------------- feedback ruta

        def _ensure_rubber_band(self):
            if self._rubberBand is None:
                canvas = self._canvas()
                if canvas is None:
                    return None
                self._rubberBand = _new_rubber_band(canvas)
            return self._rubberBand

        def _reset_band(self, band):
            from qgis.core import QgsWkbTypes

            band.reset(QgsWkbTypes.LineGeometry)

        def _clear_route_feedback(self):
            if self._rubberBand is not None:
                try:
                    self._reset_band(self._rubberBand)
                except Exception:  # noqa: BLE001 - banda ya destruida
                    self._rubberBand = None

        def _update_route_feedback(self, panel):
            band = self._ensure_rubber_band()
            if band is None:
                return
            self._reset_band(band)
            if panel is None or not panel.route_links:
                return
            points = route_polyline(
                self._links, panel.route_links, self._nodes,
                index=self._link_index)
            if len(points) < 2:
                return  # sin geometría de nodos: feedback de solo texto
            from qgis.core import QgsGeometry, QgsPointXY

            geometry = QgsGeometry.fromPolylineXY(
                [QgsPointXY(x, y) for x, y in points])
            # Los nodos vienen del GPKG de la sesión: sin su CRS, el canvas
            # interpretaría las coordenadas como propias y la ruta saldría
            # desplazada. Sin CRS conocido se degrada al comportamiento previo.
            band.setToGeometry(geometry, self._session_crs())

        # ----------------------------------------------------- map tool

        def _activate_stop_tool(self):
            canvas = self._canvas()
            if canvas is None:
                raise TransitWriteError(
                    "no hay un mapa activo donde elegir paradas.")
            if self._tool is not None:
                # El usuario pudo cambiar de herramienta con el botón aún
                # pulsado: se reactiva la nuestra para que el estado del botón
                # y el canvas no diverjan.
                try:
                    if canvas.mapTool() is not self._tool:
                        canvas.setMapTool(self._tool)
                except Exception:  # noqa: BLE001 - se recrea abajo
                    # No se toca el botón (sigue «on»): se descarta la tool y
                    # se crea de nuevo para mantener canvas/botón coherentes.
                    self._tool = None
                    self._previous_tool = None
                else:
                    self._set_status(
                        "Haz clic sobre una parada de «MATSim stops»; Esc "
                        "para terminar.")
                    return
            self._previous_tool = canvas.mapTool()
            self._tool = _new_stops_tool(
                canvas, self._handle_map_click, self._stop_tool_cancelled,
                self._session_crs())
            canvas.setMapTool(self._tool)
            self._set_status(
                "Haz clic sobre una parada de «MATSim stops»; Esc para "
                "terminar.")

        def _deactivate_stop_tool(self):
            tool = self._tool
            previous = self._previous_tool
            self._tool = None
            self._previous_tool = None
            canvas = self._canvas()
            if canvas is not None and tool is not None:
                try:
                    # Solo se restaura si NUESTRA herramienta sigue activa: si
                    # el usuario cambió de herramienta a mano, no se le pisa
                    # (mismo patrón que el tool de corte, network_edits_tools).
                    if canvas.mapTool() is tool:
                        canvas.unsetMapTool(tool)
                        if previous is not None:
                            canvas.setMapTool(previous)
                except Exception:  # noqa: BLE001 - restauración best-effort
                    pass
            button = getattr(self, "addStopButton", None)
            if button is not None:
                button.blockSignals(True)
                button.setChecked(False)
                button.blockSignals(False)

        def _stop_tool_cancelled(self):
            self._deactivate_stop_tool()
            self._set_status("Selección de paradas terminada.")

        def _on_pick_toggled(self, checked):
            try:
                if checked:
                    self._activate_stop_tool()
                else:
                    self._deactivate_stop_tool()
            except Exception as exc:  # noqa: BLE001 - slot de Qt
                self._deactivate_stop_tool()
                message = f"No se pudo activar el clic en el mapa: {exc}"
                self._set_status(message)
                self._notify("Warning", message)

        # ------------------------------------------------------- franjas

        def _add_band_row(self, start="06:00", until="10:00", headway=10.0):
            row = self.bandsView.rowCount()
            self.bandsView.insertRow(row)
            for column, value in enumerate((start, until, headway)):
                self.bandsView.setItem(
                    row, column, QTableWidgetItem(str(value)))

        def _remove_selected_band(self):
            try:
                row = self.bandsView.currentRow()
                if row < 0:
                    self._set_status("Selecciona una franja de la tabla.")
                    return
                self.bandsView.removeRow(row)
            except Exception as exc:  # noqa: BLE001
                self._set_status(f"No se pudo quitar la franja: {exc}")

        def _read_bands(self) -> list[tuple[str, str, float]]:
            bands: list[tuple[str, str, float]] = []
            for row in range(self.bandsView.rowCount()):
                values = []
                for column in range(3):
                    item = self.bandsView.item(row, column)
                    values.append("" if item is None else item.text().strip())
                if not any(values):
                    continue
                if not all(values):
                    raise TransitWriteError(
                        f"la franja {row + 1} está incompleta: rellena inicio, "
                        "hasta y headway.")
                try:
                    headway = float(values[2].replace(",", "."))
                except ValueError:
                    raise TransitWriteError(
                        f"el headway '{values[2]}' de la franja {row + 1} no "
                        "es un número de minutos.") from None
                bands.append((values[0], values[1], headway))
            if not bands:
                raise TransitWriteError(
                    "añade al menos una franja horaria (inicio, hasta, "
                    "headway).")
            return bands

        def _vehicle_mode_changed(self, _index=0):
            self.vehicleRefEdit.setEnabled(
                self.vehicleModeCombo.currentData() == "fixed")

        def _vehicle_scheme(self):
            data = self.vehicleModeCombo.currentData()
            if data == "fixed":
                value = self.vehicleRefEdit.text().strip()
                if not value:
                    raise TransitWriteError(
                        "escribe el id fijo de vehículo o elige otra opción.")
                return value
            if data == "auto":
                return "auto"
            return None

        def _departure_prefix(self, scheme):
            """Con vehículo autogenerado, ``<linea>_<ruta>_`` da ids únicos."""
            if scheme != "auto":
                return None
            line = "_".join(self.lineIdEdit.text().split())
            route = "_".join(self.routeIdEdit.text().split())
            if not line or not route:
                return None
            return f"{line}_{route}_"

        def _generate_departures(self):
            try:
                panel = self._panel()
                bands = self._read_bands()
                scheme = self._vehicle_scheme()
                # Reemplazo atómico: una franja inválida no borra las salidas
                # ya generadas (antes se limpiaba ANTES de validar).
                added = panel.replace_departures_bands(
                    bands, id_prefix=self._departure_prefix(scheme),
                    vehicle_id_scheme=scheme)
                self._fill_departures(panel)
                message = (f"{len(added)} salida(s) generadas en "
                           f"{len(bands)} franja(s); "
                           f"{len(panel.departures)} en total.")
                self._set_status(message)
                self._notify("Info", message)
            except Exception as exc:  # noqa: BLE001 - franja inválida es normal
                message = f"No se pudieron generar las salidas: {exc}"
                self._set_status(message)
                self._notify("Warning", message)

        def _clear_departures(self):
            try:
                panel = self._panel()
                panel.clear_departures()
                self._fill_departures(panel)
                self._set_status("Salidas borradas.")
            except Exception as exc:  # noqa: BLE001
                self._set_status(f"No se pudieron limpiar las salidas: {exc}")

        def _fill_departures(self, panel):
            self.departuresView.clear()
            for departure in panel.departures:
                self.departuresView.addItem(
                    f"{departure.get('id')} · {departure.get('departureTime')}")

        # -------------------------------------------------------- guardar

        def _save(self):
            try:
                panel = self._panel()
                plan = panel.plan(
                    self.lineIdEdit.text().strip(),
                    self.routeIdEdit.text().strip(),
                    line_name=self.lineNameEdit.text().strip(),
                    mode=self.modeEdit.text().strip() or "pt")
            except Exception as exc:  # noqa: BLE001 - plan incompleto es normal
                message = f"No se pudo preparar el plan de transporte: {exc}"
                self._set_status(message)
                self._notify("Warning", message)
                return
            try:
                summary = write_transit_plan(self.gpkg, plan)
            except Exception as exc:  # noqa: BLE001
                message = f"No se pudo guardar el plan de transporte: {exc}"
                self._set_status(message)
                self._notify("Critical", message)
                return
            message = (
                f"TransitLine '{summary['line_id']}' y ruta "
                f"'{summary['route_id']}' guardadas en el GPKG "
                f"({summary['links']} links, "
                f"{summary['departures']} salidas).")
            self._set_status(message)
            # Notificar SIEMPRE fuera del try de escritura: un fallo de la
            # messageBar no puede convertir un guardado correcto en error.
            self._notify("Success", message)
            for warning in summary.get("warnings") or []:
                self._notify("Warning", warning)
            if not plan.get("departures"):
                self._notify(
                    "Warning",
                    "El plan no tiene salidas: se guardó la ruta sin servicio "
                    "(el transitSchedule exportado será válido, con "
                    "<departures> vacío).")
            self._notify(
                "Info",
                "Las líneas/rutas/salidas NUEVAS ya están en el GPKG: al "
                "exportar el escenario se añaden a transitSchedule.xml; las "
                "originales no se tocan.")

        # -------------------------------------------------------- limpieza

        def cleanup(self):
            """Suelta la herramienta de mapa y la banda al cerrar el dock."""
            self._deactivate_stop_tool()
            band = self._rubberBand
            self._rubberBand = None
            if band is not None:
                try:
                    band.reset()
                except Exception:  # noqa: BLE001 - banda ya destruida
                    pass

        def closeEvent(self, event):
            try:
                self.cleanup()
            except Exception:  # noqa: BLE001 - cerrar nunca debe fallar
                pass
            super().closeEvent(event)

    return TransitDock(parent)


class TransitActions:
    """Abre el editor de transporte público como dock (mixin del plugin)."""

    def _open_transit_editor(self, _checked=False):
        try:
            dock = getattr(self, "transit_dock", None)
            if dock is None:
                from qgis.PyQt.QtCore import Qt

                dock = create_transit_dock(
                    self.iface, self.iface.mainWindow())
                self.iface.addDockWidget(
                    Qt.DockWidgetArea.RightDockWidgetArea, dock)
                self.transit_dock = dock
            else:
                dock.refresh()
            dock.show()
            dock.raise_()
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            from .action_errors import report_action_error

            report_action_error(self.iface, exc,
                                "abrir el editor de transporte público")

    def _close_transit_editor(self):
        """Descarga el dock en `unload` (no deja widgets huérfanos)."""
        dock = getattr(self, "transit_dock", None)
        self.transit_dock = None
        if dock is None:
            return
        try:
            cleanup = getattr(dock, "cleanup", None)
            if callable(cleanup):
                cleanup()
        except Exception:  # noqa: BLE001 - nunca romper el unload
            pass
        # El dock se retira SIEMPRE, aunque su cleanup falle: dejarlo
        # conectado al canvas tras el unload es una fuga de la herramienta.
        try:
            self.iface.removeDockWidget(dock)
            dock.deleteLater()
        except Exception:  # noqa: BLE001 - nunca romper el unload
            pass
