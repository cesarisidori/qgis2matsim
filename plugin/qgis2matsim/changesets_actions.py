"""UI de changesets (Hito 3.3, Oleada 3): variantes del journal del GPKG.

`changeset_logic` ya implementa guardar/listar/activar/comparar sobre el
``mk_journal``. Este módulo aporta la parte de sesión y la UI:

- `activate_variant` (puro): cambia el journal activo;
- `replay_activated_changeset` (puro, matsimkit): reaplica el journal activo
  al árbol y reescribe ``mk_links``/``mk_nodes`` con
  `Scenario.sync_links_table`/`sync_nodes_table` — activar una variante exige
  ESTE paso antes de editar o exportar;
- `reload_gpkg_layers` (QGIS): recarga las capas del proyecto cuyo origen es
  el GPKG;
- `ChangesetsDialog` (Qt a demanda) y `ChangesetsActions`, el mixin que abre
  el diálogo desde el menú.
"""

from __future__ import annotations

from . import changeset_logic


class ChangesetsError(ValueError):
    """Sesión sin journal o nombre de variante inválido."""


# ------------------------------------------------------------ API de sesión

def save_variant(gpkg: str, name: str, *, overwrite: bool = False) -> dict:
    """Guarda el journal actual como variante (delega en changeset_logic)."""
    return changeset_logic.save_changeset(gpkg, name, overwrite=overwrite)


def list_variants(gpkg: str) -> list[dict]:
    """Variantes guardadas, con ``active`` marcando la última activada."""
    return changeset_logic.list_changesets(gpkg)


def activate_variant(gpkg: str, name: str) -> dict:
    """Activa una variante (reemplaza mk_journal). No recarga el escenario."""
    return changeset_logic.activate_changeset(gpkg, name)


def diff_variants(gpkg: str, name_a: str, name_b: str) -> list[dict]:
    """Diferencias de efecto neto entre dos variantes."""
    return changeset_logic.diff_changesets(gpkg, name_a, name_b)


def replay_activated_changeset(gpkg: str) -> dict:
    """Reaplica el journal recién activado y reescribe las tablas de red.

    Sin este paso las capas del GPKG seguirían mostrando la variante anterior
    (activar solo reemplaza ``mk_journal``). Devuelve los conteos de filas
    sincronizadas.
    """
    from matsimkit import Scenario

    scenario = Scenario.edit_session(gpkg)
    try:
        counts = {"links": int(scenario.sync_links_table()),
                  "nodes": int(scenario.sync_nodes_table()),
                  # Entradas del journal que el replay NO pudo reaplicar:
                  # activar una variante las silencia si nadie las mira.
                  "ignored": list((scenario.journal_report or {})
                                  .get("ignored") or [])}
        scenario.conn.commit()
        return counts
    finally:
        scenario.close()


def editable_session_layers(gpkg: str) -> list[str]:
    """Nombres de las capas del GPKG de sesión que están EN EDICIÓN.

    Activar una variante reescribe ``mk_links``/``mk_nodes`` y recarga las
    capas: un buffer sin confirmar se perdería en silencio. La UI debe
    bloquear la activación mientras existan (hilo GUI).
    """
    from qgis.core import QgsProject

    from .session_layers import _dataset_path, _normalized

    key = _normalized(gpkg)
    editable: list[str] = []
    for layer in QgsProject.instance().mapLayers().values():
        source = layer.source() or ""
        if not source:
            continue
        if _normalized(_dataset_path(source)) != key:
            continue
        if getattr(layer, "isEditable", lambda: False)() \
                and layer.editBuffer() is not None:
            editable.append(layer.name())
    return editable


def reload_gpkg_layers(gpkg: str) -> int:
    """Recarga en el proyecto las capas cuyo origen es ``gpkg`` (hilo GUI)."""
    from qgis.core import QgsProject

    from .session_layers import _dataset_path, _normalized

    key = _normalized(gpkg)
    reloaded = 0
    for layer in QgsProject.instance().mapLayers().values():
        source = layer.source() or ""
        if not source:
            continue
        if _normalized(_dataset_path(source)) != key:
            continue
        if not hasattr(layer, "reload"):
            continue
        layer.reload()
        layer.triggerRepaint()
        reloaded += 1
    return reloaded


def format_diff_rows(rows) -> list[dict]:
    """Filas planas para la tabla del diálogo.

    Cada fila lleva ``kind`` (``modified``/``only_in_a``/``only_in_b``),
    ``entity_type``, ``entity_id``, ``param``, ``attr``, ``a`` y ``b``. Un
    cambio de varios atributos produce una fila por atributo; un alta/baja
    una sola fila con ``attr = "*"``.
    """
    display = []
    for row in rows or []:
        base = {"kind": row.get("kind"),
                "entity_type": row.get("entity_type"),
                "entity_id": row.get("entity_id"),
                "param": row.get("param")}
        changes = row.get("changes") or {}
        if changes:
            for attr, values in changes.items():
                display.append({**base, "attr": attr,
                                "a": values.get("a"), "b": values.get("b")})
        else:
            display.append({**base, "attr": "*",
                            "a": row.get("a"), "b": row.get("b")})
    return display


# ------------------------------------------------------------------ diálogo

def create_changesets_dialog(iface, parent=None):
    """Construye el diálogo de changesets (Qt importado a demanda)."""
    from qgis.PyQt.QtWidgets import (QCheckBox, QComboBox, QDialog,
                                     QDialogButtonBox, QFormLayout,
                                     QHBoxLayout, QLabel, QLineEdit,
                                     QMessageBox, QPushButton, QTableWidget,
                                     QTableWidgetItem, QVBoxLayout)

    class ChangesetsDialog(QDialog):
        def __init__(self, dialog_parent=None):
            super().__init__(dialog_parent)
            self.iface = iface
            self.setWindowTitle("Changesets de la sesión")
            self.resize(820, 560)
            self.gpkg = ""
            self._build()
            self.refresh()

        def _build(self):
            layout = QVBoxLayout(self)
            self.sessionLabel = QLabel("Sesión: —", self)
            self.sessionLabel.setWordWrap(True)
            layout.addWidget(self.sessionLabel)

            save_row = QHBoxLayout()
            self.nameEdit = QLineEdit(self)
            self.nameEdit.setPlaceholderText("nombre de la variante")
            self.overwriteCheck = QCheckBox("Reemplazar si existe", self)
            self.saveButton = QPushButton("Guardar variante actual", self)
            self.saveButton.clicked.connect(self._save)
            save_row.addWidget(self.nameEdit)
            save_row.addWidget(self.overwriteCheck)
            save_row.addWidget(self.saveButton)
            layout.addLayout(save_row)

            layout.addWidget(QLabel("Variantes guardadas", self))
            self.listTable = QTableWidget(0, 3, self)
            self.listTable.setHorizontalHeaderLabels(
                ["Nombre", "Entradas", "Activa"])
            self.listTable.setSelectionBehavior(
                QTableWidget.SelectionBehavior.SelectRows)
            self.listTable.setSelectionMode(
                QTableWidget.SelectionMode.SingleSelection)
            layout.addWidget(self.listTable)
            self.activateButton = QPushButton(
                "Activar (recarga la sesión)", self)
            self.activateButton.clicked.connect(self._activate)
            layout.addWidget(self.activateButton)

            compare_form = QFormLayout()
            self.comboA = QComboBox(self)
            self.comboB = QComboBox(self)
            compare_form.addRow("Variante A", self.comboA)
            compare_form.addRow("Variante B", self.comboB)
            layout.addLayout(compare_form)
            self.compareButton = QPushButton("Comparar A vs B", self)
            self.compareButton.clicked.connect(self._compare)
            layout.addWidget(self.compareButton)

            self.diffTable = QTableWidget(0, 7, self)
            self.diffTable.setHorizontalHeaderLabels(
                ["Tipo", "Entidad", "Id", "Param", "Atributo", "A", "B"])
            layout.addWidget(self.diffTable)
            self.statusLabel = QLabel("", self)
            self.statusLabel.setWordWrap(True)
            layout.addWidget(self.statusLabel)
            buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close,
                                       self)
            buttons.rejected.connect(self.reject)
            layout.addWidget(buttons)

        # ------------------------------------------------------------ datos

        def _active_gpkg(self) -> str:
            from qgis.core import QgsProject

            from .transit_actions import _session_gpkg_from_layer

            if self.iface is not None:
                gpkg = _session_gpkg_from_layer(self.iface.activeLayer())
                if gpkg:
                    return gpkg
            for layer in QgsProject.instance().mapLayers().values():
                gpkg = _session_gpkg_from_layer(layer)
                if gpkg:
                    return gpkg
            return ""

        def refresh(self):
            try:
                self.gpkg = self._active_gpkg()
                if not self.gpkg:
                    self.sessionLabel.setText(
                        "Sesión: ninguna capa de sesión cargada.")
                    self.listTable.setRowCount(0)
                    return
                self.sessionLabel.setText(f"Sesión: {self.gpkg}")
                variants = list_variants(self.gpkg)
                self.listTable.setRowCount(len(variants))
                for row, item in enumerate(variants):
                    for column, value in enumerate(
                            (item["name"], str(item["entries"]),
                             "sí" if item.get("active") else "")):
                        self.listTable.setItem(
                            row, column, QTableWidgetItem(value))
                self.comboA.clear()
                self.comboB.clear()
                names = [item["name"] for item in variants]
                self.comboA.addItems(names)
                self.comboB.addItems(names)
                if names:
                    self.comboB.setCurrentIndex(len(names) - 1)
                self._set_status(f"{len(variants)} variante(s) guardada(s).")
            except Exception as exc:  # noqa: BLE001 - un diálogo no tumba QGIS
                self.listTable.setRowCount(0)
                self._set_status(f"No se pudo leer la sesión: {exc}")

        def _set_status(self, text):
            self.statusLabel.setText(text)

        # --------------------------------------------------------- acciones

        def _save(self):
            try:
                if not self.gpkg:
                    raise ChangesetsError(
                        "no hay sesión cargada: abre el escenario importado.")
                name = self.nameEdit.text().strip()
                info = save_variant(self.gpkg, name,
                                    overwrite=self.overwriteCheck.isChecked())
                self._set_status(
                    f"Variante '{info['name']}' guardada "
                    f"({info['entries']} entrada(s)"
                    + (", reemplazada" if info["replaced"] else "") + ").")
                self.refresh()
            except Exception as exc:  # noqa: BLE001
                self._set_status(f"No se pudo guardar la variante: {exc}")

        def _selected_name(self) -> str:
            rows = self.listTable.selectionModel().selectedRows()
            if not rows:
                return ""
            item = self.listTable.item(rows[0].row(), 0)
            return item.text() if item is not None else ""

        def _activate(self):
            try:
                name = self._selected_name()
                if not name:
                    raise ChangesetsError(
                        "selecciona una variante en la lista para activarla.")
                editable = editable_session_layers(self.gpkg)
                if editable:
                    raise ChangesetsError(
                        "capas de sesión en edición (" + ", ".join(editable)
                        + "): confirma o descarta sus cambios antes de "
                        "activar la variante, o se perderían sin aviso.")
                answer = QMessageBox.question(
                    self, "Activar changeset",
                    f"Activar '{name}' reemplaza el journal actual y recarga "
                    "las capas de la sesión. ¿Continuar?",
                    QMessageBox.StandardButton.Yes
                    | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No)
                if answer != QMessageBox.StandardButton.Yes:
                    return
                result = activate_variant(self.gpkg, name)
                synced = replay_activated_changeset(self.gpkg)
                reloaded = reload_gpkg_layers(self.gpkg)
                self._set_status(
                    f"Variante '{result['name']}' activa "
                    f"({result['entries']} entrada(s)); tablas "
                    f"links={synced['links']}, nodes={synced['nodes']}; "
                    f"{reloaded} capa(s) recargada(s).")
                ignored = synced.get("ignored") or []
                if ignored and self.iface is not None:
                    detail = "; ".join(
                        f"{entry.get('entity_type')} "
                        f"'{entry.get('entity_id')}': {entry.get('reason')}"
                        for entry in ignored[:5])
                    if len(ignored) > 5:
                        detail += f" …y {len(ignored) - 5} más"
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        f"{len(ignored)} entrada(s) del journal no se "
                        f"pudieron reaplicar ({detail}): el GPKG puede quedar "
                        "desincronizado del journal.")
                if self.iface is not None:
                    self.iface.messageBar().pushSuccess(
                        "QGIS2MATSim",
                        f"Changeset '{result['name']}' activo y sesión "
                        "recargada.")
                self.refresh()
            except Exception as exc:  # noqa: BLE001
                self._set_status(f"No se pudo activar la variante: {exc}")

        def _compare(self):
            try:
                if not self.gpkg:
                    raise ChangesetsError("no hay sesión cargada.")
                name_a = self.comboA.currentText()
                name_b = self.comboB.currentText()
                if not name_a or not name_b:
                    raise ChangesetsError(
                        "guarda al menos dos variantes para compararlas.")
                rows = format_diff_rows(diff_variants(
                    self.gpkg, name_a, name_b))
                self.diffTable.setRowCount(len(rows))
                for row, item in enumerate(rows):
                    values = (item["kind"], item["entity_type"],
                              item["entity_id"], item["param"] or "",
                              item["attr"],
                              json_text(item["a"]), json_text(item["b"]))
                    for column, value in enumerate(values):
                        self.diffTable.setItem(
                            row, column, QTableWidgetItem(str(value)))
                self._set_status(
                    f"{len(rows)} diferencia(s) entre '{name_a}' y "
                    f"'{name_b}'.")
            except Exception as exc:  # noqa: BLE001
                self.diffTable.setRowCount(0)
                self._set_status(f"No se pudo comparar: {exc}")

    return ChangesetsDialog(parent)


def json_text(value) -> str:
    """Texto corto de un valor del diff (dicts como JSON compacto)."""
    import json

    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


class ChangesetsActions:
    """Abre el diálogo de changesets (mixin del plugin)."""

    def _open_changesets(self, _checked=False):
        """«Changesets»: guardar/activar/comparar variantes del journal."""
        if getattr(self, "changesets_dialog", None) is not None:
            return
        try:
            dialog = create_changesets_dialog(
                self.iface, self.iface.mainWindow())
            self.changesets_dialog = dialog
            dialog.exec()
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            from .action_errors import report_action_error

            report_action_error(self.iface, exc, "abrir los changesets")
        finally:
            if getattr(self, "changesets_dialog", None) is not None:
                self.changesets_dialog.deleteLater()
                self.changesets_dialog = None
