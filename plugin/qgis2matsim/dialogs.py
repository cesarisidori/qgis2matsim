"""Diálogos del plugin QGIS2MATSim.

- `ImportDialog`: formulario Qt Designer `dialog_import.ui` que lanza la
  importación de matsimkit en un `QgsTask` (F2.1).
- `ExportDialog`: formulario `dialog_export.ui` que exporta el escenario del
  GPKG de sesión (journal incluido) y muestra el resumen de `export.json` (F2.2).
"""

import os

from qgis.core import (Qgis, QgsApplication, QgsCoordinateReferenceSystem,
                       QgsFeedback, QgsMessageLog, QgsSettings)
from qgis.PyQt import uic
from qgis.PyQt.QtCore import Qt, QUrl
from qgis.PyQt.QtGui import QDesktopServices
from qgis.PyQt.QtWidgets import (QDialog, QDialogButtonBox, QListWidgetItem,
                                 QTableWidgetItem)

from .export_logic import read_gpkg_formats, validate_export_paths
from .import_logic import validate_gpkg_target
from .layers import add_gpkg_layers, remove_gpkg_layers
from .tasks import ExportScenarioTask, ImportScenarioTask

LOG_TAG = "QGIS2MATSim"

# Tareas huérfanas (plugin descargado con la tarea en curso): un `QgsTask` no
# puede destruirse mientras `run()` sigue vivo, así que se retiene la
# referencia hasta que el gestor emite su fin.
_ORPHAN_TASKS = set()

FORM_CLASS, _ = uic.loadUiType(
    os.path.join(os.path.dirname(__file__), "dialog_import.ui"))
FORM_EXPORT_CLASS, _ = uic.loadUiType(
    os.path.join(os.path.dirname(__file__), "dialog_export.ui"))

# Claves QgsSettings: prefijo del plugin para no colisionar con otros.
KEY_SCENARIO_DIR = "QGIS2MATSim/import/scenario_dir"
KEY_GPKG_PATH = "QGIS2MATSim/import/gpkg_path"
KEY_CRS = "QGIS2MATSim/import/crs"
KEY_OVERWRITE = "QGIS2MATSim/import/overwrite"

KEY_EXPORT_GPKG = "QGIS2MATSim/export/gpkg_path"
KEY_EXPORT_OUT_DIR = "QGIS2MATSim/export/out_dir"
KEY_EXPORT_OVERWRITE = "QGIS2MATSim/export/overwrite"

# CRS del diseño (Île-de-France); confirmado por el usuario en el load de F1.
DEFAULT_CRS = "EPSG:2154"

# Caracteres de sha256 que caben en la columna; el completo va en el tooltip.
SHA_PREVIEW = 12


def _detach_task(dialog, task):
    """Suelta una tarea en vuelo sin matar su hilo (plugin descargado).

    Desconecta las señales del diálogo, pide cancelación (solo efectiva antes de
    empezar) y retiene la referencia en `_ORPHAN_TASKS` hasta el fin real:
    destruir un `QgsTask` en vuelo cae QGIS.
    """
    try:
        task.progressChanged.disconnect(dialog._on_progress)
        task.taskCompleted.disconnect(dialog._on_task_completed)
        task.taskTerminated.disconnect(dialog._on_task_terminated)
    except (TypeError, RuntimeError):
        pass
    task.cancel()
    _ORPHAN_TASKS.add(task)
    task.taskCompleted.connect(lambda t=task: _ORPHAN_TASKS.discard(t))
    task.taskTerminated.connect(lambda t=task: _ORPHAN_TASKS.discard(t))
    task.taskCompleted.connect(task.deleteLater)
    task.taskTerminated.connect(task.deleteLater)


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
            _detach_task(self, task)
        if self._feedback is not None:
            self._feedback.cancel()
        self._feedback = None
        self.close()


class ExportDialog(QDialog, FORM_EXPORT_CLASS):
    """Exporta el escenario del GPKG de sesión en segundo plano (F2.2).

    Modal: `exec()` bloquea la ventana principal pero el export corre en un hilo
    aparte, así que la barra de progreso sigue viva. Al terminar con éxito el
    diálogo NO se cierra: muestra el resumen de `export.json` (estado por
    archivo y journal aplicado/ignorado), deshabilita las entradas y convierte
    OK en "Cerrar" para que el usuario lea el resultado.

    Formatos: la lista se lee del GPKG (`file:<nombre>:format`) y se marca
    entera por defecto. Todo marcado equivale a exportar el escenario completo
    (incluidos los archivos no interpretados); si se desmarca algún formato, los
    archivos excluidos quedan como `orphan` en `export.json`.
    """

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.setupUi(self)
        # La última columna (sha256) absorbe el ancho restante; se hace aquí y
        # no en el .ui porque Designer emite la propiedad
        # `horizontalHeaderStretchLastSection`, que uic traduce a un setter
        # inexistente en QTableWidget.
        self.filesTable.horizontalHeader().setStretchLastSection(True)
        self.iface = iface
        self._settings = QgsSettings()
        self._feedback = None
        self._task = None
        self._completed = False
        self._formats_gpkg = None
        self._json_path = ""
        self._restore_settings()
        self.gpkgWidget.fileChanged.connect(self._on_gpkg_changed)
        self.outDirWidget.fileChanged.connect(self._update_controls)
        self.overwriteCheck.toggled.connect(self._update_controls)
        self.formatsList.itemChanged.connect(lambda *_: self._update_controls())
        self.jsonButton.clicked.connect(self._open_export_json)
        self.buttonBox.accepted.connect(self._on_accepted)
        self.buttonBox.rejected.connect(self.reject)
        self._refresh_formats()
        self._update_controls()

    # ------------------------------------------------------------ settings

    def _restore_settings(self):
        """Recupera el último GPKG/directorio/overwrite usados."""
        gpkg_path = self._settings.value(KEY_EXPORT_GPKG, "", type=str)
        if gpkg_path:
            self.gpkgWidget.setFilePath(gpkg_path)
        out_dir = self._settings.value(KEY_EXPORT_OUT_DIR, "", type=str)
        if out_dir:
            self.outDirWidget.setFilePath(out_dir)
        self.overwriteCheck.setChecked(
            bool(self._settings.value(KEY_EXPORT_OVERWRITE, False, type=bool)))

    def _save_settings(self, gpkg_path, out_dir):
        self._settings.setValue(KEY_EXPORT_GPKG, gpkg_path)
        self._settings.setValue(KEY_EXPORT_OUT_DIR, out_dir)
        self._settings.setValue(KEY_EXPORT_OVERWRITE, self.overwriteCheck.isChecked())

    # ------------------------------------------------------------- estado

    def _show_status(self, text):
        self.statusLabel.setText(text)
        self.statusLabel.setVisible(bool(text))

    def _on_gpkg_changed(self):
        self._refresh_formats()
        self._update_controls()

    def _refresh_formats(self):
        """Repuebla la lista solo cuando cambia el GPKG (conserva lo marcado)."""
        gpkg_path = self.gpkgWidget.filePath().strip()
        if gpkg_path == self._formats_gpkg:
            return
        self._formats_gpkg = gpkg_path
        formats = read_gpkg_formats(gpkg_path) if gpkg_path else ()
        self.formatsList.blockSignals(True)
        self.formatsList.clear()
        for fmt in formats:
            item = QListWidgetItem(fmt)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked)
            self.formatsList.addItem(item)
        self.formatsList.blockSignals(False)

    def _checked_formats(self):
        """Formatos marcados; ``None`` = todos (lista vacía o todo marcado)."""
        count = self.formatsList.count()
        if not count:
            return None
        checked = [self.formatsList.item(row).text() for row in range(count)
                   if self.formatsList.item(row).checkState() == Qt.CheckState.Checked]
        return None if len(checked) == count else checked

    def _inputs_valid(self):
        """Exige GPKG con escenario, directorio válido y al menos un formato."""
        gpkg_path = self.gpkgWidget.filePath().strip()
        out_dir = self.outDirWidget.filePath().strip()
        if not gpkg_path or not out_dir:
            self._show_status("")
            return False
        error = validate_export_paths(gpkg_path, out_dir,
                                      self.overwriteCheck.isChecked())
        if error:
            self._show_status(error)
            return False
        checked = self._checked_formats()
        if checked is not None and not checked:
            self._show_status("Marca al menos un formato a exportar.")
            return False
        self._show_status("")
        return True

    def _update_controls(self):
        ok_button = self.buttonBox.button(QDialogButtonBox.StandardButton.Ok)
        cancel_button = self.buttonBox.button(QDialogButtonBox.StandardButton.Cancel)
        if self._completed:
            for widget in (self.gpkgWidget, self.outDirWidget, self.formatsList,
                           self.overwriteCheck):
                widget.setEnabled(False)
            ok_button.setText("Cerrar")
            ok_button.setEnabled(True)
            cancel_button.setVisible(False)
            return
        running = self._task is not None
        for widget in (self.gpkgWidget, self.outDirWidget, self.formatsList,
                       self.overwriteCheck):
            widget.setEnabled(not running)
        ok_button.setEnabled(not running and self._inputs_valid())
        cancel_button.setEnabled(True)

    # ------------------------------------------------------------- arranque

    def _on_accepted(self):
        if self._completed:
            self.accept()
            return
        self._start_export()

    def _start_export(self):
        if self._task is not None or not self._inputs_valid():
            return
        gpkg_path = self.gpkgWidget.filePath().strip()
        out_dir = self.outDirWidget.filePath().strip()
        self._save_settings(gpkg_path, out_dir)

        self._feedback = QgsFeedback()  # sin parent: la tarea la mantiene viva
        task = ExportScenarioTask(gpkg_path, out_dir,
                                  formats=self._checked_formats(),
                                  overwrite=self.overwriteCheck.isChecked(),
                                  feedback=self._feedback)
        self._task = task
        task.progressChanged.connect(self._on_progress)
        task.taskCompleted.connect(self._on_task_completed)
        task.taskTerminated.connect(self._on_task_terminated)

        self.progressBar.setValue(0)
        self.progressBar.setVisible(True)
        self._show_status("Exportando escenario…")
        self._update_controls()
        QgsApplication.taskManager().addTask(task)

    def _on_progress(self, value):
        self.progressBar.setValue(int(value))

    # -------------------------------------------------------------- cierre

    def reject(self):
        """Cancelar: pide la cancelación y espera al fin de la tarea."""
        if self._task is not None:
            if self._feedback is not None:
                self._feedback.cancel()
            self._task.cancel()
            cancel_button = self.buttonBox.button(
                QDialogButtonBox.StandardButton.Cancel)
            cancel_button.setEnabled(False)
            self._show_status("Cancelación solicitada: matsimkit no puede "
                              "interrumpir el trabajo; el diálogo se cerrará al "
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
        if task.finished_ok is None:
            # Cancelada antes de empezar: no se escribió nada.
            msg = "Exportación cancelada antes de empezar."
            QgsMessageLog.logMessage(msg, LOG_TAG, Qgis.Warning)
            self.iface.messageBar().pushWarning(LOG_TAG, msg)
            self._update_controls()
            self.reject()
        elif task.finished_ok:
            self._report_success(task)
        else:
            msg = task.error_msg or "La exportación falló."
            QgsMessageLog.logMessage(msg, LOG_TAG, Qgis.Critical)
            self.iface.messageBar().pushCritical(LOG_TAG, msg)
            # `_update_controls` revalida las entradas y escribe el status:
            # primero los controles, después el error para no borrarlo.
            self._update_controls()
            self._show_status(msg)

    # ------------------------------------------------------------ resultado

    def _report_success(self, task):
        """Pinta la tabla de `export.json` y deja el diálogo en modo resultado."""
        summary = task.summary or {}
        files = summary.get("files") or []
        self.filesTable.setRowCount(len(files))
        for row, entry in enumerate(files):
            self.filesTable.setItem(row, 0, QTableWidgetItem(
                str(entry.get("file", "?"))))
            status_item = QTableWidgetItem(str(entry.get("status", "?")))
            status_item.setToolTip(self._entry_detail(entry))
            self.filesTable.setItem(row, 1, status_item)
            sha = entry.get("sha256") or ""
            sha_item = QTableWidgetItem(sha[:SHA_PREVIEW] if sha else "—")
            if sha:
                sha_item.setToolTip(sha)
            elif entry.get("status") == "reserialized":
                sha_item.setToolTip(
                    "reserializado: el sha256 del original ya no aplica")
            self.filesTable.setItem(row, 2, sha_item)
        self.filesTable.resizeColumnsToContents()
        self.journalLabel.setText(
            self._journal_text(summary.get("journal") or {}))
        self._json_path = summary.get("export_json") or ""
        self.jsonButton.setEnabled(
            bool(self._json_path and os.path.exists(self._json_path)))
        self.jsonButton.setToolTip(self._json_path or "export.json no disponible")
        self.resultsGroup.setVisible(True)

        self._completed = True
        msg = task.result_msg or "Exportación completada."
        QgsMessageLog.logMessage(msg, LOG_TAG, Qgis.Success)
        self.iface.messageBar().pushSuccess(LOG_TAG, msg)
        self._show_status(msg)
        self._update_controls()

    @staticmethod
    def _entry_detail(entry):
        detail = str(entry.get("format") or "")
        if entry.get("schema_version"):
            detail = f"{detail} (schema {entry['schema_version']})".strip()
        if entry.get("size") is not None:
            detail = f"{detail} · {entry['size']} bytes".strip(" ·")
        return detail

    @staticmethod
    def _journal_text(journal):
        applied = int(journal.get("applied", 0) or 0)
        ignored = journal.get("ignored") or []
        text = f"Journal: applied={applied}, ignored={len(ignored)}."
        if ignored:
            ids = ", ".join(str(item.get("entity_id", "?")) for item in ignored[:8])
            if len(ignored) > 8:
                ids += f" (+{len(ignored) - 8})"
            text += f" Entidades ignoradas: {ids}."
        return text

    def _open_export_json(self):
        """Abre export.json con la aplicación asociada del sistema."""
        if not self._json_path or not os.path.exists(self._json_path):
            self._show_status("export.json no está disponible.")
            return
        if QDesktopServices.openUrl(QUrl.fromLocalFile(self._json_path)):
            return
        msg = f"No se pudo abrir '{self._json_path}'."
        QgsMessageLog.logMessage(msg, LOG_TAG, Qgis.Warning)
        self.iface.messageBar().pushWarning(LOG_TAG, msg)

    def shutdown(self):
        """Suelta la tarea en curso sin matar el hilo; el plugin se descarga."""
        task, self._task = self._task, None
        if task is not None:
            _detach_task(self, task)
        if self._feedback is not None:
            self._feedback.cancel()
        self._feedback = None
        self.close()
