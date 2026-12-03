"""Editor de transporte público (Hito 3.3, Oleada 3): UI + escritura al GPKG.

`transit_panel.TransitPanel` construye la ruta (links/`routeProfile`) y las
salidas; este módulo aporta lo que faltaba para usarlo desde el plugin:

- `read_transit_inputs(gpkg)`: lee de `mk_links`/`mk_stops` los datos PLANOS
  que consume `TransitPanel` (los stops guardan ``linkRefId`` en
  ``attrs_json``, igual que el XML);
- `write_transit_plan(gpkg, plan)`: vuelca el dict de `TransitPanel.plan` a
  `mk_transit_lines`/`mk_transit_routes`/`mk_departures` dentro de una
  transacción (reemplaza la línea/ruta y sus salidas si ya existían). La
  geometría del recorrido va en ``attrs_json`` de la ruta
  (``route_links``/``route_profile``), porque las tablas de matsimkit no
  tienen columnas para esos nodos XML;
- `create_transit_dock` (Qt, importado a demanda) y `TransitActions`, el
  mixin que abre el dock desde el menú.

El export los lleva al XML: `matsimkit.session.Scenario.export` lee
`mk_transit_lines`/`mk_transit_routes`/`mk_departures` del GPKG de sesión y
fusiona en `transitSchedule.xml` las líneas/rutas/salidas cuyo id aún no está
en el documento original (la línea original queda intacta). El journal de red
no cambia: estas altas viven en su tabla, no en `mk_journal` (no son
undoables). El dock avisa de que basta con exportar para verlas en el XML.
"""

from __future__ import annotations

import json
import os
import sqlite3

TRANSIT_DOCK_OBJECT_NAME = "qgis2matsimTransitDock"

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
    ``stops`` es ``{stop_id: {"linkRefId": ..., "name": ...}}``. Las paradas
    sin link declarado se omiten: `TransitPanel` no puede enrutarlas y una
    sola parada rota dejaría el editor inutilizable. Sin ``mk_links`` no hay
    ruta posible (`TransitWriteError`).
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
            for stop_id, name, raw in conn.execute(
                    "SELECT id, name, attrs_json FROM mk_stops"):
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
                stops[str(stop_id)] = attrs
        return links, stops
    finally:
        conn.close()


def _ensure_tables(conn) -> None:
    for name, schema in _TABLES.items():
        if not _table_exists(conn, name):
            conn.execute(f"CREATE TABLE {name} {schema}")


def _existing_transit_ids(gpkg: str):
    """``(line_ids, route_ids)`` del transitSchedule ORIGINAL del escenario.

    El export solo AÑADE ids ausentes: reutilizar el id de una línea o ruta
    original guarda la versión nueva en el GPKG pero el XML exportado queda
    con la original. Con esto el guardado puede avisar. Devuelve ``None`` si
    no hay escenario conocido o no hay transitSchedule legible: entonces no
    hay nada que advertir.
    """
    src = None
    conn = sqlite3.connect(gpkg)
    try:
        if _table_exists(conn, "mk_scenario_meta"):
            row = conn.execute(
                "SELECT value FROM mk_scenario_meta WHERE key='scenario:src'"
            ).fetchone()
            src = row[0] if row else None
    finally:
        conn.close()
    if not src or not os.path.isdir(src):
        return None
    try:
        from matsimkit.io import discover_scenario, load_file

        for path in discover_scenario(src):
            doc = load_file(path)
            if doc.format != "transitSchedule":
                continue
            line_ids = {str(entity.id) for entity in doc.lines}
            route_ids = {
                str(route_node.get("id") or "")
                for entity in doc.lines
                for route_node in entity.node.find_all("transitRoute")
            } - {""}
            return line_ids, route_ids
    except Exception:  # noqa: BLE001 - solo es un aviso: no bloquear el guardado
        return None
    return None


def write_transit_plan(gpkg: str, plan: dict) -> dict:
    """Escribe ``plan`` (salida de `TransitPanel.plan`) en las tablas mk_*.

    Reemplaza la línea/ruta indicadas y TODAS las salidas de esa ruta (la UI
    guarda el estado completo del editor, no un delta). Devuelve conteos y
    ``warnings``: reutilizar el id de una línea/ruta ORIGINAL del
    transitSchedule no la actualiza al exportar (el merge solo añade ids
    ausentes), así que el guardado lo advierte.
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
        original_lines, original_routes = existing
        if line_id in original_lines:
            warnings.append(
                f"la TransitLine '{line_id}' ya existe en el transitSchedule "
                "original: al exportar NO se actualiza (el merge solo añade "
                "ids nuevos); usa otro id si quieres que la versión editada "
                "aparezca en el XML.")
        if route_id in original_routes:
            warnings.append(
                f"la transitRoute '{route_id}' ya existe en el "
                "transitSchedule original: al exportar NO se actualiza (el "
                "merge solo añade ids nuevos).")

    conn = sqlite3.connect(gpkg)
    try:
        _ensure_tables(conn)
        with conn:
            conn.execute("DELETE FROM mk_departures WHERE line_id=?"
                         " AND route_id=?", (line_id, route_id))
            conn.execute("DELETE FROM mk_transit_routes WHERE id=?",
                         (route_id,))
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
            for row in plan.get("departures") or []:
                attrs = _json_object(row.get("attrs_json"))
                extra = extra_by_id.get(str(row.get("id")))
                if extra:
                    attrs.update({key: value for key, value in extra.items()
                                  if key not in ("id", "departureTime")})
                conn.execute(
                    "INSERT INTO mk_departures(id, route_id, line_id,"
                    " departure_time, attrs_json) VALUES (?, ?, ?, ?, ?)",
                    (str(row.get("id") or ""), route_id, line_id,
                     str(row.get("departure_time") or ""),
                     json.dumps(attrs, ensure_ascii=False, sort_keys=True)))
        return {"line_id": line_id, "route_id": route_id,
                "links": len(plan.get("route_links") or []),
                "departures": len(plan.get("departures") or []),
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


def create_transit_dock(iface, parent=None):
    """Construye el dock del editor (Qt importado solo al abrir la acción)."""
    from qgis.PyQt.QtWidgets import (QDockWidget, QDoubleSpinBox, QFormLayout,
                                     QHBoxLayout, QLabel, QLineEdit,
                                     QListWidget, QPushButton, QVBoxLayout,
                                     QWidget)

    from .transit_panel import TransitPanel

    class TransitDock(QDockWidget):
        def __init__(self, dock_parent=None):
            super().__init__(dock_parent)
            self.iface = iface
            self.setWindowTitle("Editor de Transporte Público")
            self.setObjectName(TRANSIT_DOCK_OBJECT_NAME)
            self.gpkg = ""
            self.panel = None
            self._build()
            self.refresh()

        def _build(self):
            body = QWidget(self)
            layout = QVBoxLayout(body)
            intro = QLabel(
                "Construye una transitRoute sobre la red de la sesión: elige "
                "paradas consecutivas (por id), calcula la ruta mínima y "
                "programa salidas. «Guardar» escribe mk_transit_lines/"
                "mk_transit_routes/mk_departures del GPKG; el export del "
                "escenario las vuelca a transitSchedule.xml.", body)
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
            self.stopsEdit = QLineEdit(body)
            self.stopsEdit.setPlaceholderText("id_parada1, id_parada2, …")
            form.addRow("Línea (id)", self.lineIdEdit)
            form.addRow("Nombre de la línea", self.lineNameEdit)
            form.addRow("Ruta (id)", self.routeIdEdit)
            form.addRow("Modo", self.modeEdit)
            form.addRow("Paradas en orden", self.stopsEdit)
            layout.addLayout(form)
            self.stopsLabel = QLabel("", body)
            self.stopsLabel.setWordWrap(True)
            layout.addWidget(self.stopsLabel)

            buttons = QHBoxLayout()
            self.calculateButton = QPushButton("Calcular ruta", body)
            self.calculateButton.clicked.connect(self._calculate)
            self.addDeparturesButton = QPushButton("Añadir salidas", body)
            self.addDeparturesButton.clicked.connect(self._add_departures)
            buttons.addWidget(self.calculateButton)
            buttons.addWidget(self.addDeparturesButton)
            layout.addLayout(buttons)

            dep_form = QFormLayout()
            self.firstDepartureEdit = QLineEdit("06:00", body)
            self.headwaySpin = QDoubleSpinBox(body)
            self.headwaySpin.setDecimals(2)
            self.headwaySpin.setRange(0.1, 600.0)
            self.headwaySpin.setValue(10.0)
            self.headwaySpin.setSuffix(" min")
            self.untilEdit = QLineEdit("09:00", body)
            dep_form.addRow("Primera salida (HH:MM)", self.firstDepartureEdit)
            dep_form.addRow("Headway", self.headwaySpin)
            dep_form.addRow("Hasta (HH:MM)", self.untilEdit)
            layout.addLayout(dep_form)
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

        # ---------------------------------------------------------- datos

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

        def refresh(self):
            """Relee links/stops del GPKG y reinicia el modelo del editor."""
            try:
                self.gpkg = self._active_gpkg()
                if not self.gpkg:
                    self.panel = None
                    self.scenarioLabel.setText(
                        "Sesión: ninguna capa de sesión cargada.")
                    self._set_status(
                        "Activa una capa «MATSim links»/«MATSim nodes» del "
                        "GeoPackage importado.")
                    return
                links, stops = read_transit_inputs(self.gpkg)
                self.panel = TransitPanel(links, stops)
                self.departuresView.clear()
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
                self._set_status(f"No se pudo leer la sesión: {exc}")

        def _set_status(self, text):
            self.statusLabel.setText(text)

        def _panel(self):
            if self.panel is None:
                self.refresh()
            if self.panel is None:
                raise TransitWriteError(
                    "no hay una red de sesión cargada: abre el escenario y "
                    "pulsa «Recargar red y paradas».")
            return self.panel

        @staticmethod
        def _stop_ids(text):
            return [part.strip() for part in str(text).split(",")
                    if part.strip()]

        # -------------------------------------------------------- acciones

        def _calculate(self):
            try:
                panel = self._panel()
                links = panel.set_stops(self._stop_ids(self.stopsEdit.text()))
                self._set_status(
                    f"Ruta calculada: {len(links)} link(s) y "
                    f"{len(panel.route_profile)} parada(s) en el perfil.")
            except Exception as exc:  # noqa: BLE001
                self._set_status(f"No se pudo calcular la ruta: {exc}")

        def _add_departures(self):
            try:
                panel = self._panel()
                added = panel.add_departures(
                    self.firstDepartureEdit.text().strip(),
                    self.headwaySpin.value(),
                    self.untilEdit.text().strip())
                self._fill_departures(panel)
                self._set_status(
                    f"{len(added)} salida(s) añadida(s); "
                    f"{len(panel.departures)} en total.")
            except Exception as exc:  # noqa: BLE001
                self._set_status(f"No se pudieron añadir salidas: {exc}")

        def _fill_departures(self, panel):
            self.departuresView.clear()
            for departure in panel.departures:
                self.departuresView.addItem(
                    f"{departure.get('id')} · {departure.get('departureTime')}")

        def _save(self):
            try:
                panel = self._panel()
                plan = panel.plan(
                    self.lineIdEdit.text().strip(),
                    self.routeIdEdit.text().strip(),
                    line_name=self.lineNameEdit.text().strip(),
                    mode=self.modeEdit.text().strip() or "pt")
                summary = write_transit_plan(self.gpkg, plan)
                message = (
                    f"TransitLine '{summary['line_id']}' y ruta "
                    f"'{summary['route_id']}' guardadas en el GPKG "
                    f"({summary['links']} links, "
                    f"{summary['departures']} salidas).")
                self._set_status(message)
                if self.iface is not None:
                    self.iface.messageBar().pushSuccess("QGIS2MATSim", message)
                    for warning in summary.get("warnings") or []:
                        self.iface.messageBar().pushWarning(
                            "QGIS2MATSim", warning)
                    self.iface.messageBar().pushInfo(
                        "QGIS2MATSim",
                        "Las líneas/rutas/salidas NUEVAS ya están en el GPKG: "
                        "al exportar el escenario se añaden a "
                        "transitSchedule.xml; las originales no se tocan.")
            except Exception as exc:  # noqa: BLE001
                message = f"No se pudo guardar el plan de transporte: {exc}"
                self._set_status(message)
                if self.iface is not None:
                    self.iface.messageBar().pushCritical("QGIS2MATSim", message)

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
            self.iface.removeDockWidget(dock)
            dock.deleteLater()
        except Exception:  # noqa: BLE001 - nunca romper el unload
            pass
