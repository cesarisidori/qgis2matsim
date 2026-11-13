"""Diálogos del plugin QGIS2MATSim.

- `ImportDialog`: formulario Qt Designer `dialog_import.ui` que lanza la
  importación de matsimkit en un `QgsTask` (F2.1).
- `MatSimDialog`: stub de exportación (F2.2 lo sustituye por su formulario).
"""

import os

from qgis.core import (Qgis, QgsApplication, QgsCoordinateReferenceSystem,
                       QgsFeedback, QgsMessageLog, QgsSettings)
from qgis.PyQt import uic
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import QDialog, QDialogButtonBox, QVBoxLayout

from .import_logic import validate_gpkg_target
from .layers import add_gpkg_layers, remove_gpkg_layers
from .tasks import ImportScenarioTask

LOG_TAG = "QGIS2MATSim"

# Tareas huérfanas (plugin descargado con la tarea en curso): un `QgsTask` no
# puede destruirse mientras `run()` sigue vivo, así que se retiene la
# referencia hasta que el gestor emite su fin.
_ORPHAN_TASKS = set()

FORM_CLASS, _ = uic.loadUiType(
    os.path.join(os.path.dirname(__file__), "dialog_import.ui"))

# Claves QgsSettings: prefijo del plugin para no colisionar con otros.
KEY_SCENARIO_DIR = "QGIS2MATSim/import/scenario_dir"
KEY_GPKG_PATH = "QGIS2MATSim/import/gpkg_path"
KEY_CRS = "QGIS2MATSim/import/crs"
KEY_OVERWRITE = "QGIS2MATSim/import/overwrite"

# CRS del diseño (Île-de-France); confirmado por el usuario en el load de F1.
DEFAULT_CRS = "EPSG:2154"


class ImportDialog(QDialog, FORM_CLASS):
    """Importa un escenario MATSim a GeoPackage en segundo plano.

    Modal: `exec()` bloquea la ventana principal pero la importación corre en un
    hilo aparte, así que la barra de progreso sigue viva. OK se deshabilita
    mientras la tarea está en curso; Cancelar pide la cancelación (matsimkit no
    puede interrumpir `Scenario.load`, así que el cierre se demora hasta que la
    tarea termina).
    """

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.setupUi(self)
        self.iface = iface
        self._settings = QgsSettings()
        self._feedback = None
        self._task = None
        self._restore_settings()
        self.scenarioDirWidget.fileChanged.connect(self._update_controls)
        self.gpkgWidget.fileChanged.connect(self._update_controls)
        self.overwriteCheck.toggled.connect(self._update_controls)
        self.buttonBox.accepted.connect(self._start_import)
        self.buttonBox.rejected.connect(self.reject)
        self._update_controls()

    # ------------------------------------------------------------ settings

    def _restore_settings(self):
        """Recupera el último escenario/GPKG/CRS/overwrite usados."""
        scenario_dir = self._settings.value(KEY_SCENARIO_DIR, "", type=str)
        if scenario_dir:
            self.scenarioDirWidget.setFilePath(scenario_dir)
        gpkg_path = self._settings.value(KEY_GPKG_PATH, "", type=str)
        if gpkg_path:
            self.gpkgWidget.setFilePath(gpkg_path)
        authid = self._settings.value(KEY_CRS, DEFAULT_CRS, type=str)
        crs = QgsCoordinateReferenceSystem(authid)
        if not crs.isValid():
            crs = QgsCoordinateReferenceSystem(DEFAULT_CRS)
        self.crsWidget.setCrs(crs)
        self.overwriteCheck.setChecked(
            bool(self._settings.value(KEY_OVERWRITE, False, type=bool)))

    def _save_settings(self, scenario_dir, gpkg_path, crs_authid):
        self._settings.setValue(KEY_SCENARIO_DIR, scenario_dir)
        self._settings.setValue(KEY_GPKG_PATH, gpkg_path)
        self._settings.setValue(KEY_CRS, crs_authid or DEFAULT_CRS)
        self._settings.setValue(KEY_OVERWRITE, self.overwriteCheck.isChecked())

    # ------------------------------------------------------------- estado

    def _show_status(self, text):
        self.statusLabel.setText(text)
        self.statusLabel.setVisible(bool(text))

    def _inputs_valid(self):
        """Exige directorio existente y destino .gpkg libre (o con Reemplazar)."""
        scenario_dir = self.scenarioDirWidget.filePath().strip()
        gpkg_path = self.gpkgWidget.filePath().strip()
        if scenario_dir and not os.path.isdir(scenario_dir):
            self._show_status("El directorio del escenario no existe.")
            return False
        if not scenario_dir or not gpkg_path:
            self._show_status("")
            return False
        # Falla en el diálogo, sin gastar el round-trip del QgsTask.
        error = validate_gpkg_target(gpkg_path, self.overwriteCheck.isChecked())
        if error:
            self._show_status(error)
            return False
        self._show_status("")
        return True

    def _update_controls(self):
        running = self._task is not None
        for widget in (self.scenarioDirWidget, self.gpkgWidget, self.crsWidget,
                       self.overwriteCheck):
            widget.setEnabled(not running)
        ok_button = self.buttonBox.button(QDialogButtonBox.StandardButton.Ok)
        cancel_button = self.buttonBox.button(QDialogButtonBox.StandardButton.Cancel)
        ok_button.setEnabled(not running and self._inputs_valid())
        cancel_button.setEnabled(True)

    # ------------------------------------------------------------- arranque

    def _start_import(self):
        if self._task is not None or not self._inputs_valid():
            return
        scenario_dir = self.scenarioDirWidget.filePath().strip()
        gpkg_path = self.gpkgWidget.filePath().strip()
        crs = self.crsWidget.crs()
        crs_authid = crs.authid() if crs.isValid() else ""
        self._save_settings(scenario_dir, gpkg_path, crs_authid)

        # P1: liberar el dataset OGR antes de que el hilo haga os.remove
        # (Windows bloquea el archivo si sigue abierto) y avisar del refresco.
        if self.overwriteCheck.isChecked():
            removed = remove_gpkg_layers(gpkg_path)
            if removed:
                notice = (f"GPKG ya cargado: se quitaron {removed} capa(s) del "
                          "proyecto para poder reemplazarlo; se recargarán al "
                          "terminar.")
                QgsMessageLog.logMessage(notice, LOG_TAG, Qgis.Info)
                self.iface.messageBar().pushInfo(LOG_TAG, notice)
        if crs.isValid() and not crs.authid():
            warning = ("CRS sin identificador (authid): la importación seguirá "
                       "sin CRS confirmado y el export quedará bloqueado hasta "
                       "confirmarlo.")
            QgsMessageLog.logMessage(warning, LOG_TAG, Qgis.Warning)
            self.iface.messageBar().pushWarning(LOG_TAG, warning)

        self._feedback = QgsFeedback()  # sin parent: la tarea la mantiene viva
        task = ImportScenarioTask(scenario_dir, crs_authid or None, gpkg_path,
                                  self.overwriteCheck.isChecked(), self._feedback)
        self._task = task
        task.progressChanged.connect(self._on_progress)
        task.taskCompleted.connect(self._on_task_completed)
        task.taskTerminated.connect(self._on_task_terminated)

        self.progressBar.setValue(0)
        self.progressBar.setVisible(True)
        self._show_status("Importando escenario…")
        self._update_controls()
        QgsApplication.taskManager().addTask(task)

    def _on_progress(self, value):
        self.progressBar.setValue(int(value))

    # -------------------------------------------------------------- cierre

    def reject(self):
        """Cancelar/cerrar: pide la cancelación y espera al fin de la tarea."""
        if self._task is not None:
            if self._feedback is not None:
                self._feedback.cancel()
            self._task.cancel()
            cancel_button = self.buttonBox.button(
                QDialogButtonBox.StandardButton.Cancel)
            cancel_button.setEnabled(False)
            self._show_status("Cancelación solicitada: matsimkit no puede "
                              "interrumpir la carga; el diálogo se cerrará al "
                              "terminar.")
            return
        super().reject()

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
            # Cancelada antes de empezar: no se escribió nada.
            msg = "Importación cancelada antes de empezar."
            QgsMessageLog.logMessage(msg, LOG_TAG, Qgis.Warning)
            self.iface.messageBar().pushWarning(LOG_TAG, msg)
            self.reject()
        elif task.finished_ok:
            self._report_success(task)
            self.accept()
        else:
            msg = task.error_msg or "La importación falló."
            QgsMessageLog.logMessage(msg, LOG_TAG, Qgis.Critical)
            self.iface.messageBar().pushCritical(LOG_TAG, msg)
            self._show_status(msg)

    def _report_success(self, task):
        """Carga las capas espaciales del GPKG y reporta el resultado."""
        if not task.layers:
            msg = task.result_msg or "Importación completada sin capas espaciales."
            QgsMessageLog.logMessage(msg, LOG_TAG, Qgis.Warning)
            self.iface.messageBar().pushWarning(LOG_TAG, msg)
            return
        added, missing = add_gpkg_layers(task.gpkg_path, task.layers)
        if missing:
            warning = f"Capas del GPKG no disponibles: {', '.join(missing)}."
            QgsMessageLog.logMessage(warning, LOG_TAG, Qgis.Warning)
            self.iface.messageBar().pushWarning(LOG_TAG, warning)
        msg = task.result_msg
        if added:
            msg += f" Capas cargadas: {', '.join(added)}."
        QgsMessageLog.logMessage(msg, LOG_TAG, Qgis.Success)
        self.iface.messageBar().pushSuccess(LOG_TAG, msg)

    def shutdown(self):
        """Suelta la tarea en curso sin matar el hilo; el plugin se descarga."""
        task, self._task = self._task, None
        if task is not None:
            try:
                task.progressChanged.disconnect(self._on_progress)
                task.taskCompleted.disconnect(self._on_task_completed)
                task.taskTerminated.disconnect(self._on_task_terminated)
            except (TypeError, RuntimeError):
                pass
            task.cancel()
            # Retener la referencia hasta el fin real: `cancel()` no interrumpe
            # `Scenario.load` y destruir el QgsTask en vuelo cae QGIS.
            _ORPHAN_TASKS.add(task)
            task.taskCompleted.connect(lambda t=task: _ORPHAN_TASKS.discard(t))
            task.taskTerminated.connect(lambda t=task: _ORPHAN_TASKS.discard(t))
            task.taskCompleted.connect(task.deleteLater)
            task.taskTerminated.connect(task.deleteLater)
        if self._feedback is not None:
            self._feedback.cancel()
        self._feedback = None
        self.close()


class MatSimDialog(QDialog):
    """Stub de exportación: solo título y botón Cerrar (F2.2 lo sustituye)."""

    def __init__(self, title, parent=None):
        super().__init__(parent)
        self.setObjectName("qgis2matsimDialog")
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setWindowTitle(title)
        self.setMinimumWidth(360)

        layout = QVBoxLayout(self)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close,
                                   parent=self)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
