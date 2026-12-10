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
from qgis.PyQt.QtCore import QProcess, Qt, QTimer, QUrl
from qgis.PyQt.QtGui import QDesktopServices
from qgis.PyQt.QtWidgets import (QDialog, QDialogButtonBox, QListWidgetItem,
                                 QMessageBox, QTableWidgetItem)

from .export_logic import read_gpkg_formats, validate_export_paths
from .import_logic import (large_import_warning, parse_pop_limit,
                           validate_gpkg_target)
from .layers import add_gpkg_layers, remove_gpkg_layers
from .qt_compat import FAILED_TO_START, MERGED_CHANNELS, NOT_RUNNING, as_int
from .run_logic import (DEFAULT_MAIN_CLASS, KEY_EXPORT_OUT_DIR, RunConfig,
                        java_version_summary, load_toolchain, save_toolchain,
                        validate_toolchain)
from .tasks import ExportScenarioTask, ImportScenarioTask
from .toolchain_logic import (MATSIM_JAR_INSTRUCTIONS, check_jar_static,
                              interpret_jar_check, jar_check_command,
                              norm_path)

LOG_TAG = "QGIS2MATSim"

# Tareas huérfanas (plugin descargado con la tarea en curso): un `QgsTask` no
# puede destruirse mientras `run()` sigue vivo, así que se retiene la
# referencia hasta que el gestor emite su fin.
_ORPHAN_TASKS = set()

FORM_CLASS, _ = uic.loadUiType(
    os.path.join(os.path.dirname(__file__), "dialog_import.ui"))
FORM_EXPORT_CLASS, _ = uic.loadUiType(
    os.path.join(os.path.dirname(__file__), "dialog_export.ui"))
FORM_CONFIG_CLASS, _ = uic.loadUiType(
    os.path.join(os.path.dirname(__file__), "dialog_config.ui"))

# Claves QgsSettings: prefijo del plugin para no colisionar con otros.
KEY_SCENARIO_DIR = "QGIS2MATSim/import/scenario_dir"
KEY_GPKG_PATH = "QGIS2MATSim/import/gpkg_path"
KEY_CRS = "QGIS2MATSim/import/crs"
KEY_OVERWRITE = "QGIS2MATSim/import/overwrite"

KEY_EXPORT_GPKG = "QGIS2MATSim/export/gpkg_path"
# `KEY_EXPORT_OUT_DIR` vive en `run_logic` (lo comparten el export y la
# sugerencia de salida de la ejecución): se importa, no se duplica.
KEY_EXPORT_OVERWRITE = "QGIS2MATSim/export/overwrite"

# CRS del diseño (Île-de-France); confirmado por el usuario en el load de F1.
DEFAULT_CRS = "EPSG:2154"

# Caracteres de sha256 que caben en la columna; el completo va en el tooltip.
SHA_PREVIEW = 12


def _detach_task(dialog, task):
    """Suelta una tarea en vuelo sin matar su hilo (plugin descargado).

    Desconecta las señales del diálogo y retiene la referencia en
    `_ORPHAN_TASKS` hasta el fin real: destruir un `QgsTask` en vuelo cae QGIS.
    El registro y las conexiones de limpieza se hacen ANTES de `cancel()`:
    cancelar una tarea en cola emite `taskTerminated` de forma síncrona y, si
    se conectara después, la referencia quedaría en el set para siempre.
    """
    pairs = (
        (task.progressChanged, getattr(dialog, "_on_progress", None)),
        (task.taskCompleted, dialog._on_task_completed),
        (task.taskTerminated, dialog._on_task_terminated),
    )
    for signal, slot in pairs:
        if slot is None:
            continue
        try:
            signal.disconnect(slot)
        except (TypeError, RuntimeError):
            pass
    _ORPHAN_TASKS.add(task)
    task.taskCompleted.connect(lambda t=task: _ORPHAN_TASKS.discard(t))
    task.taskTerminated.connect(lambda t=task: _ORPHAN_TASKS.discard(t))
    task.taskCompleted.connect(task.deleteLater)
    task.taskTerminated.connect(task.deleteLater)
    task.cancel()


def _warn_check_survivor(process, pid):
    """Avisa si el proceso de `java -version` no murió tras `kill()`.

    Se ejecuta en un `QTimer.singleShot` (hilo GUI): no bloquea y el objeto
    C++ puede haberse destruido ya, así que `state()` va protegido.
    """
    try:
        alive = process.state() != NOT_RUNNING
    except RuntimeError:  # el QProcess ya se destruyó
        return
    if alive:
        QgsMessageLog.logMessage(
            f"El proceso de comprobación de Java (pid {pid}) sigue vivo tras "
            "kill(); termínalo manualmente si persiste.",
            LOG_TAG, Qgis.Warning)


def load_imported_layers(iface, task):
    """Carga las capas espaciales del GPKG y reporta el resultado.

    Compartido por `ImportDialog._report_success` y la auto-importación de la
    red convertida desde OSM: ambos terminan en el hilo GUI con una tarea
    `ImportScenarioTask` ya finalizada (``task.layers``/``task.result_msg``).
    """
    if not task.layers:
        msg = task.result_msg or "Importación completada sin capas espaciales."
        QgsMessageLog.logMessage(msg, LOG_TAG, Qgis.Warning)
        iface.messageBar().pushWarning(LOG_TAG, msg)
        return
    added, missing = add_gpkg_layers(task.gpkg_path, task.layers)
    if missing:
        warning = f"Capas del GPKG no disponibles: {', '.join(missing)}."
        QgsMessageLog.logMessage(warning, LOG_TAG, Qgis.Warning)
        iface.messageBar().pushWarning(LOG_TAG, warning)
    msg = task.result_msg
    if added:
        msg += f" Capas cargadas: {', '.join(added)}."
    QgsMessageLog.logMessage(msg, LOG_TAG, Qgis.Success)
    iface.messageBar().pushSuccess(LOG_TAG, msg)


class ImportDialog(QDialog, FORM_CLASS):
    """Importa un escenario MATSim a GeoPackage en segundo plano.

    Modal: `exec()` bloquea la ventana principal pero la importación corre en un
    hilo aparte, así que la barra de progreso sigue viva. OK se deshabilita
    mientras la tarea está en curso; Cancelar pide la cancelación (matsimkit no
    puede interrumpir `Scenario.load`, así que el cierre se demora hasta que la
    tarea termina).
    """

    def __init__(self, iface, parent=None, scenario_dir: str = ""):
        super().__init__(parent)
        self.setupUi(self)
        self.iface = iface
        self._settings = QgsSettings()
        self._feedback = None
        self._task = None
        self._restore_settings()
        # Escenario preseleccionado (demo): se aplica DESPUÉS de restaurar los
        # settings, exactamente como si el usuario lo hubiera elegido.
        if scenario_dir:
            self.scenarioDirWidget.setFilePath(scenario_dir)
        self.scenarioDirWidget.fileChanged.connect(self._update_controls)
        self.gpkgWidget.fileChanged.connect(self._update_controls)
        self.overwriteCheck.toggled.connect(self._update_controls)
        self.popLimitEdit.textChanged.connect(self._update_controls)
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
        try:
            parse_pop_limit(self.popLimitEdit.text())
        except ValueError as exc:
            self._show_status(str(exc))
            return False
        self._show_status("")
        return True

    def _update_controls(self):
        running = self._task is not None
        for widget in (self.scenarioDirWidget, self.gpkgWidget, self.crsWidget,
                       self.overwriteCheck, self.popLimitEdit):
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
        # Antes del aviso: si el usuario declina continuar, la selección hecha
        # no debe perderse al siguiente intento.
        self._save_settings(scenario_dir, gpkg_path, crs_authid)

        # Límite de seguridad: el XML se expande ≈13× en RAM (tracemalloc). El
        # umbral y el texto viven en import_logic (puros); aquí solo se pinta.
        warning = large_import_warning(scenario_dir)
        if warning:
            answer = QMessageBox.question(
                self, "Escenario grande", warning,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return  # el diálogo sigue abierto, sin tocar el GPKG ni el log
            QgsMessageLog.logMessage(
                f"Importación grande confirmada: {scenario_dir}",
                LOG_TAG, Qgis.Warning)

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
        pop_limit = parse_pop_limit(self.popLimitEdit.text())
        task = ImportScenarioTask(scenario_dir, crs_authid or None, gpkg_path,
                                  self.overwriteCheck.isChecked(), self._feedback,
                                  pop_limit=pop_limit)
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
        load_imported_layers(self.iface, task)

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
        self.cleanPopulationButton.clicked.connect(self._clean_population)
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
    def _clean_population(self):
        """Limpia population.xml eliminando atributos 'undefined' (PlanRouter fix)."""
        if not self._json_path or not os.path.exists(self._json_path):
            self._show_status("export.json no disponible; exporta primero.")
            return
        # Buscar population.xml en el directorio de export.json
        export_dir = os.path.dirname(self._json_path)
        pop_path = os.path.join(export_dir, "population.xml")
        if not os.path.exists(pop_path):
            self._show_status("population.xml no encontrado en el directorio de exportación.")
            return
        
        from matsimkit.session import _normalize_population_times
        try:
            changed, notes = _normalize_population_times(pop_path)
            if changed:
                self._show_status(f"population.xml limpiado: {len(notes)} corrección(es).")
                QgsMessageLog.logMessage(
                    f"population.xml cleaned: {len(notes)} undefined times removed", 
                    LOG_TAG, Qgis.Success)
                # Refrescar la tabla si es necesario
            else:
                self._show_status("population.xml ya no tiene tiempos 'undefined'.")
        except Exception as exc:
            msg = f"Error limpiando population.xml: {exc}"
            self._show_status(msg)
            QgsMessageLog.logMessage(msg, LOG_TAG, Qgis.Critical)

    def shutdown(self):
        """Suelta la tarea en curso sin matar el hilo; el plugin se descarga."""
        task, self._task = self._task, None
        if task is not None:
            _detach_task(self, task)
        if self._feedback is not None:
            self._feedback.cancel()
        self._feedback = None
        self.close()


class ConfigDialog(QDialog, FORM_CONFIG_CLASS):
    """Configuración del motor MATSim (F3.0): Java, JAR, runner y memoria.

    Modal y ligero: no lanza tareas de larga duración. «Comprobar» ejecuta
    `java -version` con un `QProcess` asíncrono (señales + `QTimer`), así que
    la GUI nunca se congela. «Verificar JAR» valida el ZIP y luego lanza
    `java -cp <jar> <clase runner> --help` (el mismo contrato que la
    ejecución): la JVM debe cargar la clase runner, no el `Main-Class`.

    Persistencia en `QGIS2MATSim/matsim/*` (java, jar, mainclass, memory).
    La validación de rutas/memoria ocurre al aceptar con un error inline: el
    diálogo no se cierra si el motor no es utilizable. Las rutas se normalizan
    (``~`` incluido) al guardar para que comprobación y ejecución coincidan.
    """

    CHECK_TIMEOUT_MS = 5000
    #: El arranque de una JVM con el JAR del motor tarda más que `-version`.
    JAR_CHECK_TIMEOUT_MS = 15000
    CHECK_KILL_GRACE_MS = 1000

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.setupUi(self)
        self.iface = iface
        self._settings = QgsSettings()
        self._check_process = None
        self._check_output = ""
        self._check_kind = "java"
        self._check_timer = QTimer(self)
        self._check_timer.setSingleShot(True)
        self._check_timer.timeout.connect(self._on_check_timeout)
        self._restore_settings()
        self.javaWidget.fileChanged.connect(self._on_java_changed)
        self.jarWidget.fileChanged.connect(self._on_toolchain_changed)
        self.mainClassEdit.textChanged.connect(self._on_toolchain_changed)
        self.checkButton.clicked.connect(self._start_check)
        self.jarCheckButton.clicked.connect(self._start_jar_check)
        self.buttonBox.accepted.connect(self.accept)
        self.buttonBox.rejected.connect(self.reject)
        # Una sola fuente del texto de instalación: el .ui no lo duplica.
        self.jarHelpLabel.setText(MATSIM_JAR_INSTRUCTIONS)
        self._show_error("")
        self._on_java_changed()

    # ------------------------------------------------------------ settings

    def _restore_settings(self):
        """Recupera java/jar/mainclass/memoria del perfil de QGIS."""
        config = load_toolchain(self._settings)
        if config.java:
            self.javaWidget.setFilePath(config.java)
        if config.jar:
            self.jarWidget.setFilePath(config.jar)
        self.mainClassEdit.setText(config.mainclass or DEFAULT_MAIN_CLASS)
        self.memorySpin.setValue(int(config.memory_gb))

    def _snapshot(self):
        java = self.javaWidget.filePath().strip()
        jar = self.jarWidget.filePath().strip()
        return RunConfig(
            java=norm_path(java) if java else "",
            jar=norm_path(jar) if jar else "",
            mainclass=self.mainClassEdit.text().strip(),
            memory_gb=self.memorySpin.value(),
        )

    # -------------------------------------------------------------- estado

    def _show_error(self, text):
        self.errorLabel.setText(text)
        self.errorLabel.setVisible(bool(text))

    def _show_check(self, text):
        self.checkLabel.setText(text)
        self.checkLabel.setVisible(bool(text))

    def _show_jar_check(self, text, ok=None):
        """Mensaje de «Verificar JAR» (verde válido, ámbar error)."""
        self.jarCheckLabel.setText(text)
        self.jarCheckLabel.setVisible(bool(text))
        if not text:
            self.jarCheckLabel.setStyleSheet("")
        elif ok is True:
            self.jarCheckLabel.setStyleSheet("color: #1b5e20;")
        else:
            self.jarCheckLabel.setStyleSheet("color: #8a4b00;")

    def _on_java_changed(self, *_args):
        self._update_check_buttons()
        self._show_check("")

    def _on_toolchain_changed(self, *_args):
        # Un resultado en vuelo describiría el snapshot anterior: si cambian el
        # JAR o la clase runner, se cancela la comprobación en curso.
        if self._check_process is not None and self._check_kind == "jar":
            self._release_check()
            self._show_jar_check(
                "Comprobación cancelada: cambiaste el JAR o la clase runner.",
                ok=False)
            self._update_check_buttons()
            return
        self._update_check_buttons()
        self._show_jar_check("")

    def _update_check_buttons(self):
        running = self._check_process is not None
        self.checkButton.setEnabled(
            bool(self.javaWidget.filePath().strip()) and not running)
        self.jarCheckButton.setEnabled(
            bool(self.jarWidget.filePath().strip()) and not running)

    # ------------------------------------------------------ comprobar java

    def _start_check(self):
        """Lanza `java -version` sin bloquear el hilo GUI."""
        java = self.javaWidget.filePath().strip()
        java = norm_path(java) if java else ""
        if not os.path.isfile(java):
            self._show_check(f"El ejecutable de Java no existe: {java}"
                             if java else "Selecciona el ejecutable de Java.")
            return
        self._start_check_process(
            java, ["-version"], "java", "Ejecutando java -version…")

    def _start_jar_check(self):
        """Verifica el JAR: primero estático (sin proceso), luego la JVM.

        Si la comprobación estática falla (ruta, ZIP o clase runner) NO se
        lanza la JVM: el error ya es accionable y determinista. En vivo usa el
        mismo contrato que la ejecución (``java -cp <jar> <clase> --help``).
        """
        config = self._snapshot()
        error = check_jar_static(config.jar, config.mainclass)
        if error:
            self._show_jar_check(error, ok=False)
            return
        java = config.java
        if not os.path.isfile(java):
            self._show_jar_check(
                f"El ejecutable de Java no existe: {java}" if java
                else "Selecciona el ejecutable de Java para verificar el JAR.",
                ok=False)
            return
        argv = jar_check_command(java, config.jar, config.mainclass)
        self._start_check_process(
            argv[0], argv[1:], "jar",
            "Ejecutando java -cp <jar> <clase runner> --help…")

    def _start_check_process(self, program, args, kind, pending_text):
        """Arranca un `QProcess` de comprobación (java o jar) y arma el timeout."""
        self._release_check()
        process = QProcess(self)
        process.setProcessChannelMode(MERGED_CHANNELS)
        self._check_process = process
        self._check_output = ""
        self._check_kind = kind
        process.readyRead.connect(self._collect_check_output)
        process.finished.connect(self._on_check_finished)
        process.errorOccurred.connect(self._on_check_error)
        self._update_check_buttons()
        if kind == "jar":
            self._show_jar_check(pending_text)
        else:
            self._show_check(pending_text)
        process.start(program, args)
        timeout_ms = (self.JAR_CHECK_TIMEOUT_MS if kind == "jar"
                      else self.CHECK_TIMEOUT_MS)
        self._check_timer.start(timeout_ms)

    def _collect_check_output(self):
        process = self._check_process
        if process is None:
            return
        data = bytes(process.readAll())
        if data:
            self._check_output += data.decode("utf-8", "replace")

    def _on_check_finished(self, exit_code, exit_status):
        process = self._check_process
        if process is None:
            return
        self._collect_check_output()
        exit_status = as_int(exit_status)
        if self._check_kind == "jar":
            ok, message = interpret_jar_check(
                exit_code, self._check_output, exit_status)
            self._show_jar_check(message, ok=ok)
        else:
            summary = java_version_summary(self._check_output)
            if exit_code == 0:
                self._show_check(f"Java OK: {summary}")
            else:
                self._show_check(f"java -version falló (exit code {exit_code}): "
                                 f"{summary}")
        self._release_check()

    def _on_check_error(self, error):
        process = self._check_process
        if process is None:
            return
        if error == FAILED_TO_START:
            text = f"No se pudo arrancar Java: {process.errorString()}"
            if self._check_kind == "jar":
                self._show_jar_check(text, ok=False)
            else:
                self._show_check(text)
            self._release_check()

    def _on_check_timeout(self):
        process = self._check_process
        if process is None:
            return
        self._collect_check_output()
        pid = int(process.processId() or 0)
        if self._check_kind == "jar":
            seconds = self.JAR_CHECK_TIMEOUT_MS // 1000
            self._show_jar_check(
                f"La JVM tardó demasiado ({seconds} s) en responder a la "
                f"verificación (pid {pid}); se cancela el proceso. Prueba de "
                "nuevo o verifica a mano con: "
                "java -cp <jar> <clase runner> --help", ok=False)
            self._release_check()
            return
        text = (f"Tiempo de espera agotado ({self.CHECK_TIMEOUT_MS // 1000} s) "
                f"ejecutando java -version (pid {pid}); se cancela el proceso.")
        self._show_check(text)
        self._release_check()

    def _release_check(self):
        """Mata (sin bloquear) el `QProcess` de la comprobación y lo libera.

        No hay `waitForFinished` en el hilo GUI: `kill()` es asíncrono, así que
        se comprueba el estado tras un margen y, si sigue vivo, se reporta el
        pid sin congelar el diálogo.
        """
        process, self._check_process = self._check_process, None
        self._check_timer.stop()
        self._update_check_buttons()
        if process is None:
            return
        if process.state() == NOT_RUNNING:
            process.deleteLater()
            return
        pid = int(process.processId() or 0)
        process.kill()
        process.finished.connect(process.deleteLater)
        QTimer.singleShot(
            self.CHECK_KILL_GRACE_MS,
            lambda p=process, child_pid=pid: _warn_check_survivor(p, child_pid))

    # -------------------------------------------------------------- cierre

    def accept(self):
        """Valida el motor; el error se muestra inline sin cerrar el diálogo."""
        config = self._snapshot()
        error = validate_toolchain(
            config.java, config.jar, config.mainclass, config.memory_gb)
        if error:
            # Las instrucciones de instalación viven SOLO en `jarHelpLabel`
            # (una fuente): el error no las repite.
            self._show_error(error)
            return
        self._show_error("")
        save_toolchain(self._settings, config)
        super().accept()

    def done(self, result):
        """Cualquier cierre (OK/Cancelar/X) libera la comprobación en vuelo."""
        self._release_check()
        super().done(result)
