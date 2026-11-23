"""Dock del panel de validación MATSim (F2.3).

`ValidationPanel` es un `QDockWidget` persistente (no modal) que:

- lee los findings ya persistidos en el GPKG (`mk_findings`) al elegir sesión,
- relanza la validación completa en un `QgsTask` (*Revalidar*),
- exporta SARIF 2.1.0 con el mismo formateador que la CLI de matsimkit,
- crea/quita waivers por regla en `matsimkit.rules.json` (con justificación
  obligatoria y confirmación del usuario) y revalida al terminar.

El hilo de trabajo (`ValidationTask` en `tasks.py`) nunca toca widgets: el
resultado llega por `taskCompleted`/`taskTerminated` al hilo GUI. Mismo patrón
de ciclo de vida que F2.1/F2.2: `shutdown()` suelta la tarea en curso sin matar
el hilo y el plugin la retiene hasta su fin real.
"""

import os

from qgis.core import (Qgis, QgsApplication, QgsFeedback, QgsMessageLog,
                       QgsSettings)
from qgis.PyQt import uic
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QBrush, QColor
from qgis.PyQt.QtWidgets import (QAbstractItemView, QDockWidget, QFileDialog,
                                 QInputDialog, QMenu, QMessageBox,
                                 QTableWidgetItem)

from .dialogs import _detach_task
from .export_logic import GpkgReadError
from .tasks import ValidationTask
from .validate_logic import (filter_findings, load_findings, set_waiver,
                             should_auto_revalidate, summarize,
                             waiver_rules_path, write_sarif)

LOG_TAG = "QGIS2MATSim"

FORM_CLASS, _ = uic.loadUiType(
    os.path.join(os.path.dirname(__file__), "panel_validation.ui"))

# Claves QgsSettings (prefijo del plugin). El panel recuerda su GPKG y filtro;
# si no hay GPKG propio precarga el que dejó la última importación.
KEY_VALIDATE_GPKG = "QGIS2MATSim/validate/gpkg_path"
KEY_VALIDATE_TIMEOUT = "QGIS2MATSim/validate/timeout_s"
KEY_VALIDATE_FILTER = "QGIS2MATSim/validate/severity_filter"
KEY_VALIDATE_AUTO = "QGIS2MATSim/validate/auto_revalidate"
KEY_IMPORT_GPKG = "QGIS2MATSim/import/gpkg_path"

COL_RULE, COL_SEVERITY, COL_ENTITY, COL_MESSAGE = range(4)

# Cap de filas pintadas: POP-003/POP-004 emiten por persona/leg y un escenario
# grande congelaría el hilo GUI. El resto sigue accesible en el SARIF exportado.
MAX_TABLE_ROWS = 500

# Colores sobrios por severidad (fondo de la celda «Severidad»).
SEVERITY_BG = {
    "error": QColor(244, 204, 204),   # rojo suave
    "warn": QColor(252, 232, 178),    # ámbar
    "info": QColor(228, 228, 228),    # gris
}
WAIVED_FG = QColor(128, 128, 128)

# (texto del combo, severidad real); None = todas.
SEVERITY_CHOICES = (
    ("Todas", None),
    ("Error", "error"),
    ("Warn", "warn"),
    ("Info", "info"),
)


class ValidationPanel(QDockWidget, FORM_CLASS):
    """Panel de findings con revalidación en background, SARIF y waivers."""

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.setupUi(self)
        self.iface = iface
        self._settings = QgsSettings()
        self._findings = []
        self._summary = None
        self._severity = None
        self._task = None
        self._feedback = None
        self._setup_table()
        self._setup_filter()
        self.findingsTable.customContextMenuRequested.connect(self._on_context_menu)
        self.gpkgWidget.fileChanged.connect(self._on_gpkg_changed)
        self.loadButton.clicked.connect(self._load_persisted)
        self.revalidateButton.clicked.connect(self._start_revalidate)
        self.exportButton.clicked.connect(self._export_sarif)
        self.severityCombo.currentIndexChanged.connect(self._on_filter_changed)
        self.autoRevalidateCheck.toggled.connect(self._on_auto_toggled)
        self._restore_settings()
        self._update_controls()

    # ------------------------------------------------------------- montaje

    def _setup_table(self):
        """Columnas y estilos de tabla en código: ninguna propiedad de header
        en el .ui (lección F2.2: uic no resuelve
        `horizontalHeaderStretchLastSection` en QTableWidget)."""
        self.findingsTable.setColumnCount(4)
        self.findingsTable.setHorizontalHeaderLabels(
            ["Regla", "Severidad", "Entidad", "Mensaje"])
        self.findingsTable.horizontalHeader().setStretchLastSection(True)
        self.findingsTable.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        self.findingsTable.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        self.findingsTable.verticalHeader().setVisible(False)
        self.findingsTable.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu)

    def _setup_filter(self):
        self.severityCombo.blockSignals(True)
        self.severityCombo.clear()
        for text, severity in SEVERITY_CHOICES:
            self.severityCombo.addItem(text, severity)
        self.severityCombo.blockSignals(False)

    def _on_filter_changed(self, _index=0):
        self._severity = self.severityCombo.currentData()
        self._settings.setValue(KEY_VALIDATE_FILTER, self._severity or "")
        self._render()

    def _restore_settings(self):
        """Recupera auto/GPKG/filtro; precarga el GPKG de la última importación."""
        self.autoRevalidateCheck.blockSignals(True)
        self.autoRevalidateCheck.setChecked(
            bool(self._settings.value(KEY_VALIDATE_AUTO, True, type=bool)))
        self.autoRevalidateCheck.blockSignals(False)
        gpkg_path = self._settings.value(KEY_VALIDATE_GPKG, "", type=str)
        if not gpkg_path:
            gpkg_path = self._settings.value(KEY_IMPORT_GPKG, "", type=str)
        saved = self._settings.value(KEY_VALIDATE_FILTER, "", type=str)
        index = 0
        for position, (_text, severity) in enumerate(SEVERITY_CHOICES):
            if (severity or "") == saved:
                index = position
        self.severityCombo.blockSignals(True)
        self.severityCombo.setCurrentIndex(index)
        self.severityCombo.blockSignals(False)
        self._severity = self.severityCombo.currentData()
        if gpkg_path:
            # Sin señales: la carga (y el auto-revalidado) se hace una sola vez abajo.
            self.gpkgWidget.blockSignals(True)
            self.gpkgWidget.setFilePath(gpkg_path)
            self.gpkgWidget.blockSignals(False)
            # SIN auto-revalidado al restaurar: el GPKG recordado puede ser un
            # escenario enorme (Hannover) y bloquear el panel en cada apertura
            # del dock. El auto queda solo para acciones del usuario (cambiar
            # el GPKG o encender la casilla).
            self._load_persisted(allow_auto=False)

    def _on_auto_toggled(self, checked):
        self._settings.setValue(KEY_VALIDATE_AUTO, bool(checked))
        if not checked or self._task is not None:
            return
        gpkg_path = self.gpkgWidget.filePath().strip()
        if not gpkg_path:
            return
        if not should_auto_revalidate(gpkg_path, self._findings, True):
            return
        # Encender la casilla con un GPKG ya cargado sin findings debe validar
        # ya, no en el siguiente cambio de GPKG.
        message = "Sin findings persistidos: validando en segundo plano…"
        QgsMessageLog.logMessage(message, LOG_TAG, Qgis.Info)
        self._show_status(message)
        self._start_revalidate()

    # -------------------------------------------------------------- estado

    def _show_status(self, text):
        self.statusLabel.setText(text)
        self.statusLabel.setVisible(bool(text))

    def _update_controls(self):
        gpkg_path = self.gpkgWidget.filePath().strip()
        running = self._task is not None
        # El widget del GPKG queda SIEMPRE habilitado: cambiarlo mientras una
        # revalidación corre la cancela (_on_gpkg_changed) y libera el panel;
        # bloquearlo era lo que dejaba al usuario clavado en el GPKG anterior.
        self.loadButton.setEnabled(not running and bool(gpkg_path))
        self.revalidateButton.setEnabled(not running and bool(gpkg_path))
        self.exportButton.setEnabled(not running and bool(self._findings))
        # Con una tarea en curso no se toca la tabla: un waiver desde el menú
        # contextual quedaría en disco con una foto obsoleta en pantalla.
        self.findingsTable.setEnabled(not running)
        self.severityCombo.setEnabled(True)

    def _update_summary(self):
        if not self._findings:
            self.summaryLabel.setText("Sin findings.")
            return
        summary = self._summary or summarize(self._findings)
        counts = summary.get("counts") or {}
        code = summary.get("exit_code")
        text = (f"{counts.get('error', 0)} error · {counts.get('warn', 0)} warn · "
                f"{counts.get('info', 0)} info · "
                f"exit_code={'?' if code is None else code}")
        waived = int(summary.get("waived") or 0)
        if waived:
            text += f" · {waived} waived"
        if summary.get("persisted") is False:
            text += " · no persistido en el GPKG"
        self.summaryLabel.setText(text)

    # ------------------------------------------------------------ pintado

    def _render(self):
        findings = filter_findings(self._findings, self._severity)
        shown = findings[:MAX_TABLE_ROWS]
        self.findingsTable.setRowCount(len(shown))
        for row, finding in enumerate(shown):
            severity = str(finding.get("severity") or "warn")
            waived = bool(finding.get("waived"))
            justification = finding.get("justification") or ""
            rule_item = QTableWidgetItem(str(finding.get("rule_id") or "?"))
            severity_item = QTableWidgetItem(severity)
            color = SEVERITY_BG.get(severity)
            if color is not None:
                severity_item.setBackground(QBrush(color))
            entity_type = finding.get("entity_type") or ""
            entity_id = finding.get("entity_id") or ""
            entity_text = (f"{entity_type}:{entity_id}" if entity_id
                           else str(entity_type))
            entity_item = QTableWidgetItem(entity_text)
            message = str(finding.get("message") or "")
            message_item = QTableWidgetItem(message)
            message_item.setToolTip(message)
            items = (rule_item, severity_item, entity_item, message_item)
            if waived:
                waiver_text = (f"Waiver: {justification}" if justification
                               else "Waiver sin justificación")
                for item in items:
                    font = item.font()
                    font.setStrikeOut(True)
                    item.setFont(font)
                    item.setForeground(QBrush(WAIVED_FG))
                    item.setToolTip(waiver_text)
            for column, item in enumerate(items):
                self.findingsTable.setItem(row, column, item)
        for column in (COL_RULE, COL_SEVERITY, COL_ENTITY):
            self.findingsTable.resizeColumnToContents(column)
        self._update_table_info(len(shown), len(findings))
        self._update_summary()
        self._update_controls()

    def _update_table_info(self, shown, total):
        """Avisa del cap de filas («mostrando N de M»); el filtro no recorta."""
        if not total:
            self.tableInfoLabel.setText("")
            self.tableInfoLabel.setVisible(False)
            return
        text = f"Mostrando {shown} de {total} findings"
        if shown < total:
            text += f" (máximo {MAX_TABLE_ROWS} filas en la tabla)"
        self.tableInfoLabel.setText(text + ".")
        self.tableInfoLabel.setVisible(True)

    # ------------------------------------------------------------ lectura

    def _on_gpkg_changed(self):
        self._settings.setValue(KEY_VALIDATE_GPKG,
                                self.gpkgWidget.filePath().strip())
        if self._task is not None:
            # El usuario eligió OTRO GPKG mientras una revalidación corre:
            # cancelarla (el watchdog/cancelación del task libera en ~0.5 s)
            # para no seguir bloqueando load/revalidate con el GPKG viejo.
            task = self._task
            if self._feedback is not None:
                self._feedback.cancel()
            task.cancel()
            self._show_status("GPKG cambiado: se canceló la revalidación en "
                              "curso y se carga el nuevo.")
        self._load_persisted()

    def _load_persisted(self, _checked=False, allow_auto=True):
        """Lee `mk_findings` del GPKG (sin cargar el escenario)."""
        gpkg_path = self.gpkgWidget.filePath().strip()
        self._settings.setValue(KEY_VALIDATE_GPKG, gpkg_path)
        self._summary = None
        if gpkg_path and not os.path.exists(gpkg_path):
            # El GPKG recordado ya no existe (se movió o borró): no intentar
            # leerlo ni revalidarlo; limpiar el recuerdo y pedir otro.
            self._settings.setValue(KEY_VALIDATE_GPKG, "")
            self.gpkgWidget.setFilePath("")
            self._findings = []
            self._render()
            message = (f"El GPKG recordado '{gpkg_path}' ya no existe: elige "
                       "otro GeoPackage de sesión.")
            self._show_status(message)
            QgsMessageLog.logMessage(message, LOG_TAG, Qgis.Warning)
            return
        if not gpkg_path:
            self._findings = []
            self._render()
            self._show_status("Elige el GPKG de sesión.")
            return
        ok, message, findings = load_findings(gpkg_path)
        self._findings = list(findings) if ok else []
        self._render()
        if not ok:
            self._show_status(message)
            QgsMessageLog.logMessage(message, LOG_TAG, Qgis.Warning)
            return
        if (allow_auto and self._task is None
                and should_auto_revalidate(gpkg_path, self._findings,
                                           self.autoRevalidateCheck.isChecked())):
            # GPKG recién importado: el import no persiste findings (verificado),
            # así que el panel valida en background en vez de dejar la tabla vacía.
            auto_message = ("Sin findings persistidos: validando en segundo "
                            "plano…")
            self._start_revalidate()
            if self._task is not None:
                QgsMessageLog.logMessage(auto_message, LOG_TAG, Qgis.Info)
                if self.iface is not None:
                    self.iface.messageBar().pushInfo(LOG_TAG, auto_message)
                self._show_status(auto_message)
                return
        self._show_status(message)

    # -------------------------------------------------------- revalidación
    def _start_revalidate(self, _checked=False):
        if self._task is not None:
            return
        gpkg_path = self.gpkgWidget.filePath().strip()
        if not gpkg_path:
            self._show_status("Elige el GPKG de sesión.")
            return
        self._settings.setValue(KEY_VALIDATE_GPKG, gpkg_path)
        self._feedback = QgsFeedback()  # sin parent: la tarea la mantiene viva
        # Leer timeout del spin box (0 = sin límite)
        # Leer timeout del spin box (0 = sin límite)
        timeout = self.timeoutSpin.value() if hasattr(self, 'timeoutSpin') else 0
        # 0 = sin límite (None), >0 = segundos
        timeout_s = None if timeout <= 0 else timeout
        task = ValidationTask(gpkg_path, feedback=self._feedback,
                              timeout_s=timeout_s)
        self._task = task
        task.progressChanged.connect(self._on_progress)
        task.taskCompleted.connect(self._on_task_completed)
        task.taskTerminated.connect(self._on_task_terminated)
        self.progressBar.setValue(0)
        self.progressBar.setVisible(True)
        self._show_status("Revalidando escenario…")
        self._update_controls()
        QgsApplication.taskManager().addTask(task)

    def _on_progress(self, value):
        self.progressBar.setValue(int(value))

    def _on_task_completed(self):
        self._handle_finished()

    def _on_task_terminated(self):
        self._handle_finished()

    def _handle_finished(self):
        """Vuelve al hilo GUI con el resultado real de `run()`."""
        task = self._task
        if task is None:
            return
        self._task = None
        self._feedback = None
        self.progressBar.setVisible(False)
        self._update_controls()
        if task.finished_ok is None:
            message = "Revalidación cancelada antes de empezar."
            QgsMessageLog.logMessage(message, LOG_TAG, Qgis.Warning)
            if self.iface is not None:
                self.iface.messageBar().pushWarning(LOG_TAG, message)
            self._show_status(message)
            return
        if task.finished_ok:
            self._summary = task.summary
            self._findings = list((task.summary or {}).get("findings") or [])
            self._render()
            message = task.result_msg or "Revalidación completada."
            if (task.summary or {}).get("persisted") is False:
                # Los findings están en memoria (por eso `ok` es True) pero la
                # foto no quedó en `mk_findings`: avisar, no reportar éxito.
                QgsMessageLog.logMessage(message, LOG_TAG, Qgis.Warning)
                if self.iface is not None:
                    self.iface.messageBar().pushWarning(LOG_TAG, message)
                self._show_status(message)
            else:
                QgsMessageLog.logMessage(message, LOG_TAG, Qgis.Success)
                if self.iface is not None:
                    self.iface.messageBar().pushSuccess(LOG_TAG, message)
                self._show_status(message)
        else:
            message = task.error_msg or "La revalidación falló."
            QgsMessageLog.logMessage(message, LOG_TAG, Qgis.Critical)
            if self.iface is not None:
                self.iface.messageBar().pushCritical(LOG_TAG, message)
            self._show_status(message)
        self._update_controls()

    # --------------------------------------------------------------- SARIF

    def _export_sarif(self, _checked=False):
        """Escribe el SARIF de la vista mostrada (JSON pequeño: hilo GUI)."""
        findings = filter_findings(self._findings, self._severity)
        if not findings:
            self._show_status(
                "No hay findings mostrados para exportar: ajusta el filtro de "
                "severidad o carga el GPKG.")
            return
        gpkg_path = self.gpkgWidget.filePath().strip()
        directory = os.path.dirname(os.path.abspath(gpkg_path or "."))
        default_path = os.path.join(directory, "validation.sarif")
        path, _selected = QFileDialog.getSaveFileName(
            self, "Exportar SARIF", default_path,
            "SARIF 2.1.0 (*.sarif *.json);;Todos los archivos (*)")
        if not path:
            return
        ok, message = write_sarif(findings, path)
        if ok:
            QgsMessageLog.logMessage(message, LOG_TAG, Qgis.Success)
            if self.iface is not None:
                self.iface.messageBar().pushSuccess(LOG_TAG, message)
        else:
            QgsMessageLog.logMessage(message, LOG_TAG, Qgis.Critical)
            if self.iface is not None:
                self.iface.messageBar().pushCritical(LOG_TAG, message)
        self._show_status(message)

    # ------------------------------------------------------------ waivers

    def _on_context_menu(self, position):
        item = self.findingsTable.itemAt(position)
        if item is None:
            return
        rule_item = self.findingsTable.item(item.row(), COL_RULE)
        if rule_item is None:
            return
        rule_id = rule_item.text()
        menu = QMenu(self)
        waive_action = menu.addAction(f"Waive regla {rule_id}…")
        remove_action = menu.addAction(f"Quitar waiver de {rule_id}")
        has_waiver = any(str(finding.get("rule_id")) == rule_id
                         and finding.get("waived") for finding in self._findings)
        remove_action.setEnabled(has_waiver)
        chosen = menu.exec(self.findingsTable.viewport().mapToGlobal(position))
        if chosen is waive_action:
            self._apply_waiver(rule_id, waive=True)
        elif chosen is remove_action:
            self._apply_waiver(rule_id, waive=False)

    def _apply_waiver(self, rule_id, waive):
        """Pide justificación (obligatoria), confirma y persiste el waiver."""
        if self._task is not None:
            message = ("Hay una revalidación en curso: espera a que termine "
                       "para cambiar waivers.")
            QgsMessageLog.logMessage(message, LOG_TAG, Qgis.Warning)
            if self.iface is not None:
                self.iface.messageBar().pushWarning(LOG_TAG, message)
            self._show_status(message)
            return
        gpkg_path = self.gpkgWidget.filePath().strip()
        if not gpkg_path:
            self._show_status("Elige el GPKG de sesión.")
            return
        justification = None
        if waive:
            text, accepted = QInputDialog.getText(
                self, f"Waive regla {rule_id}",
                f"Justificación del waiver para {rule_id} (obligatoria):")
            if not accepted:
                return
            justification = text.strip()
            if not justification:
                QMessageBox.warning(
                    self, "Waiver de validación",
                    "La justificación es obligatoria y no puede estar vacía.")
                return
        try:
            rules_path = waiver_rules_path(gpkg_path)
        except GpkgReadError as exc:
            message = ("GPKG bloqueado o corrupto: no se pudo leer el escenario "
                       f"del GeoPackage ({exc}).")
            QgsMessageLog.logMessage(message, LOG_TAG, Qgis.Critical)
            if self.iface is not None:
                self.iface.messageBar().pushCritical(LOG_TAG, message)
            self._show_status(message)
            return
        if not rules_path:
            message = ("El GPKG no registra un escenario: no hay directorio "
                       "donde escribir matsimkit.rules.json.")
            QgsMessageLog.logMessage(message, LOG_TAG, Qgis.Critical)
            self._show_status(message)
            return
        question = (f"Se {'escribirá' if waive else 'retirará'} el waiver de "
                    f"{rule_id} en:\n{rules_path}\n\n¿Continuar?")
        answer = QMessageBox.question(
            self, "Waiver de validación", question,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        ok, message, _path = set_waiver(
            gpkg_path, rule_id, justification=justification, waive=waive)
        if not ok:
            QgsMessageLog.logMessage(message, LOG_TAG, Qgis.Critical)
            if self.iface is not None:
                self.iface.messageBar().pushCritical(LOG_TAG, message)
            self._show_status(message)
            return
        if self.iface is not None:
            self.iface.messageBar().pushInfo(LOG_TAG, message)
        self._show_status(f"{message} Revalidando…")
        self._start_revalidate()

    # -------------------------------------------------------------- cierre

    def shutdown(self):
        """Suelta la tarea en curso sin matar el hilo; el plugin se descarga."""
        task, self._task = self._task, None
        if task is not None:
            _detach_task(self, task)
        if self._feedback is not None:
            self._feedback.cancel()
        self._feedback = None
        for signal, slot in (
            (self.gpkgWidget.fileChanged, self._on_gpkg_changed),
            (self.loadButton.clicked, self._load_persisted),
            (self.revalidateButton.clicked, self._start_revalidate),
            (self.exportButton.clicked, self._export_sarif),
            (self.severityCombo.currentIndexChanged, self._on_filter_changed),
            (self.autoRevalidateCheck.toggled, self._on_auto_toggled),
            (self.findingsTable.customContextMenuRequested,
             self._on_context_menu),
        ):
            try:
                signal.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
