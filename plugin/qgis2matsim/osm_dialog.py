"""Diálogo «Importar red desde OSM…» (Hito 6.2).

Construido en código (sin .ui) para no añadir formularios ni tocar
`dialog_import.ui`: el diálogo solo orquesta opciones, muestra el log en vivo
y la cancelación. La conversión corre en `osm_actions.OsmConvertTask`; al
terminar con éxito, `import_target` indica al mixin la carpeta y el CRS, y
`auto_import` (casilla «Importar la red convertida al terminar», marcada por
defecto) decide si importa la red directamente o abre el `ImportDialog`
existente precargado.

Comprobación de dependencias al abrir y en cada cambio: `matsimkit.osm_import`
decide si java+jar (pt2matsim) o netconvert (SUMO) están disponibles; si
faltan, el mensaje de instalación se muestra y «Convertir» queda deshabilitado.
"""

from __future__ import annotations

import os

from qgis.core import (Qgis, QgsApplication, QgsCoordinateReferenceSystem,
                       QgsFeedback, QgsMessageLog, QgsProject, QgsSettings)
from qgis.gui import QgsFileWidget, QgsProjectionSelectionWidget
from qgis.PyQt.QtWidgets import (QCheckBox, QComboBox, QDialog,
                                 QDialogButtonBox, QFormLayout, QLabel,
                                 QPlainTextEdit, QProgressBar, QPushButton,
                                 QVBoxLayout)

from .osm_actions import LOG_TAG, OsmConvertTask
from .run_logic import load_toolchain
from .toolchain_logic import (JAR_FILTER, KEY_OSM_JAR, KEY_OSM_JAVA,
                              KEY_OSM_NETCONVERT, file_storage_mode,
                              save_pt2matsim_jar)

#: Claves QgsSettings del dominio OSM (mismo patrón que `runner.py`).
#: `KEY_OSM_NETCONVERT` vive en `toolchain_logic`: la guarda el asistente tras
#: instalar `eclipse-sumo` y aquí solo se lee/escribe.
KEY_OSM_TOOL = "QGIS2MATSim/osm/tool"
KEY_OSM_FILE = "QGIS2MATSim/osm/osm_file"
KEY_OSM_OUT_DIR = "QGIS2MATSim/osm/out_dir"
KEY_OSM_GTFS = "QGIS2MATSim/osm/gtfs"
KEY_OSM_CRS = "QGIS2MATSim/osm/crs"
KEY_OSM_AUTO_IMPORT = "QGIS2MATSim/osm/auto_import"

_OSM_FILTER = ("OpenStreetMap (*.osm *.osm.xml *.xml *.osm.gz *.pbf);;"
               "Todos los archivos (*)")
_GTFS_FILTER = ("GTFS (*.zip);;Carpeta GTFS (*);;Todos los archivos (*)")
_EXE_FILTER = "Todos los archivos (*)"


def _file_widget(mode, filter_text):
    widget = QgsFileWidget()
    widget.setStorageMode(file_storage_mode(QgsFileWidget, mode))
    widget.setFilter(filter_text)
    return widget


class OsmImportDialog(QDialog):
    """Opciones + log + cancelación de la conversión OSM."""

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Importar red desde OSM")
        self.setMinimumWidth(760)
        self.iface = iface
        self._settings = QgsSettings()
        self._task = None
        self._feedback = None
        self._last_crs = ""
        #: ``(carpeta_de_escenario, crs)`` cuando la conversión terminó bien.
        self.import_target = None
        #: ``True`` si el usuario pidió importar la red al terminar. El mixin
        #: lee ``getattr(dialog, "auto_import", False)`` para no romper fakes.
        self.auto_import = False
        self._build_ui()
        self._restore_settings()
        self._connect_signals()
        self._refresh()

    # ------------------------------------------------------------- UI

    def _build_ui(self):
        layout = QVBoxLayout(self)
        intro = QLabel(
            "Convierte un archivo de OpenStreetMap a una red MATSim con "
            "pt2matsim (Java + jar) o netconvert (SUMO). El log se actualiza "
            "en vivo y la conversión se puede cancelar. Con «Importar la red "
            "convertida al terminar» la red se importa directamente al "
            "escenario; si no, se abre la importación precargada con la "
            "carpeta y el CRS elegidos.")
        intro.setWordWrap(True)
        layout.addWidget(intro)

        form = QFormLayout()
        self.osmWidget = _file_widget("GetFile", _OSM_FILTER)
        self.osmWidget.setToolTip(
            "Archivo .osm/.osm.xml/.osm.gz de OpenStreetMap. netconvert y "
            "pt2matsim leen XML: un .pbf debe convertirse antes con osmium.")
        form.addRow("Archivo OSM", self.osmWidget)

        self.toolCombo = QComboBox()
        self.toolCombo.addItem("pt2matsim (jar de Java)", "pt2matsim")
        self.toolCombo.addItem("netconvert (SUMO)", "netconvert")
        form.addRow("Herramienta", self.toolCombo)

        self.gtfsLabel = QLabel("GTFS (opcional: .zip o carpeta)")
        self.gtfsWidget = _file_widget("GetFile", _GTFS_FILTER)
        self.gtfsWidget.setToolTip(
            "GTFS opcional: un .zip (se extrae a la carpeta de trabajo) o la "
            "ruta de una carpeta ya descomprimida (agency.txt, stops.txt, "
            "routes.txt, trips.txt, stop_times.txt y calendar.txt o "
            "calendar_dates.txt). El botón abre el selector de archivos; para "
            "una carpeta, escribe o pega su ruta. Solo con pt2matsim; el "
            "horario queda sin mapear.")
        form.addRow(self.gtfsLabel, self.gtfsWidget)

        self.outWidget = _file_widget("GetDirectory", "")
        self.outWidget.setToolTip(
            "Carpeta donde se escriben network.xml y, si hay GTFS, "
            "transitSchedule.xml.")
        form.addRow("Carpeta de salida", self.outWidget)

        self.autoImportCheck = QCheckBox(
            "Importar la red convertida al terminar")
        self.autoImportCheck.setToolTip(
            "Marcado: al terminar la conversión, la red se importa "
            "directamente al escenario (GeoPackage y capas), sin abrir el "
            "diálogo de importación. Si el GeoPackage ya existe o el escenario "
            "es grande, se abre el diálogo para que decidas. Desmarcado: se "
            "abre el diálogo de importación con la carpeta y el CRS "
            "precargados.")
        form.addRow("", self.autoImportCheck)

        self.crsWidget = QgsProjectionSelectionWidget()
        self.crsWidget.setToolTip(
            "CRS proyectado de la red (metros). Con netconvert se traduce a "
            "proj4; con pt2matsim se pasa como outputCoordinateSystem.")
        form.addRow("CRS de la red", self.crsWidget)

        self.javaWidget = _file_widget("GetFile", _EXE_FILTER)
        self.javaWidget.setToolTip(
            "Ejecutable de java para pt2matsim. Vacío = PATH/JAVA_HOME.")
        form.addRow("Java (pt2matsim)", self.javaWidget)

        self.jarWidget = _file_widget("GetFile", JAR_FILTER)
        self.jarWidget.setToolTip(
            "Ruta al -shaded.jar de pt2matsim (releases de matsim-org).")
        form.addRow("Jar de pt2matsim", self.jarWidget)

        self.assistantButton = QPushButton(
            "Abrir asistente de configuración…")
        self.assistantButton.setToolTip(
            "Configura el motor MATSim y el JAR de pt2matsim en un solo "
            "sitio; al volver se revalidan las dependencias de este diálogo.")
        form.addRow("", self.assistantButton)

        self.netconvertWidget = _file_widget("GetFile", _EXE_FILTER)
        self.netconvertWidget.setToolTip(
            "Ejecutable de netconvert. Vacío = PATH/SUMO_HOME.")
        form.addRow("netconvert (SUMO)", self.netconvertWidget)
        layout.addLayout(form)

        self.statusLabel = QLabel()
        self.statusLabel.setObjectName("statusLabel")
        self.statusLabel.setWordWrap(True)
        self.statusLabel.setStyleSheet("color: #8a4b00;")
        layout.addWidget(self.statusLabel)

        self.logEdit = QPlainTextEdit()
        self.logEdit.setObjectName("logEdit")
        self.logEdit.setReadOnly(True)
        self.logEdit.setMaximumBlockCount(5000)
        self.logEdit.setMinimumHeight(220)
        self.logEdit.setPlaceholderText(
            "La salida de pt2matsim/netconvert aparecerá aquí.")
        layout.addWidget(self.logEdit)

        self.progressBar = QProgressBar()
        self.progressBar.setVisible(False)
        layout.addWidget(self.progressBar)

        self.buttonBox = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel)
        ok = self.buttonBox.button(QDialogButtonBox.StandardButton.Ok)
        ok.setText("Convertir")
        self.buttonBox.accepted.connect(self._start)
        self.buttonBox.rejected.connect(self.reject)
        layout.addWidget(self.buttonBox)

    def _connect_signals(self):
        self.osmWidget.fileChanged.connect(self._on_osm_changed)
        self.toolCombo.currentIndexChanged.connect(self._refresh)
        self.gtfsWidget.fileChanged.connect(self._refresh)
        self.outWidget.fileChanged.connect(self._refresh)
        self.crsWidget.crsChanged.connect(self._refresh)
        self.javaWidget.fileChanged.connect(self._refresh)
        self.jarWidget.fileChanged.connect(self._refresh)
        self.assistantButton.clicked.connect(self._open_toolchain_assistant)
        self.netconvertWidget.fileChanged.connect(self._refresh)

    # ------------------------------------------------------- settings

    def _restore_settings(self):
        # Primera vez (sin preferencia guardada): netconvert, la vía que no
        # exige Java ni el JAR de pt2matsim. Quien ya eligió, conserva su
        # elección; el combo mantiene su orden.
        tool = (self._settings.value(KEY_OSM_TOOL, "netconvert", type=str)
                or "netconvert")
        index = self.toolCombo.findData(tool)
        self.toolCombo.setCurrentIndex(index if index >= 0 else 0)
        for widget, key in (
                (self.osmWidget, KEY_OSM_FILE),
                (self.outWidget, KEY_OSM_OUT_DIR),
                (self.gtfsWidget, KEY_OSM_GTFS),
                (self.netconvertWidget, KEY_OSM_NETCONVERT)):
            value = self._settings.value(key, "", type=str)
            if value:
                widget.setFilePath(value)
        toolchain = load_toolchain(self._settings)
        java = self._settings.value(KEY_OSM_JAVA, "", type=str) or toolchain.java
        if java:
            self.javaWidget.setFilePath(java)
        jar = self._settings.value(KEY_OSM_JAR, "", type=str)
        if jar:
            self.jarWidget.setFilePath(jar)
        self.autoImportCheck.setChecked(
            self._settings.value(KEY_OSM_AUTO_IMPORT, True, type=bool))
        self.crsWidget.setCrs(QgsCoordinateReferenceSystem(
            self._restore_crs()))

    def _restore_crs(self):
        stored = self._settings.value(KEY_OSM_CRS, "", type=str)
        if stored:
            crs = QgsCoordinateReferenceSystem(stored)
            if crs.isValid() and not crs.isGeographic():
                return crs.authid() or stored
        project = QgsProject.instance()
        if project is not None:
            crs = project.crs()
            if crs.isValid() and not crs.isGeographic() and crs.authid():
                return crs.authid()
        from matsimkit.osm_import import DEFAULT_OSM_CRS

        return DEFAULT_OSM_CRS

    def _save_settings(self):
        self._settings.setValue(KEY_OSM_TOOL, self._tool())
        self._settings.setValue(KEY_OSM_FILE,
                                self.osmWidget.filePath().strip())
        self._settings.setValue(KEY_OSM_OUT_DIR,
                                self.outWidget.filePath().strip())
        self._settings.setValue(KEY_OSM_GTFS,
                                self.gtfsWidget.filePath().strip())
        crs = self.crsWidget.crs()
        self._settings.setValue(KEY_OSM_CRS,
                                crs.authid() if crs.isValid() else "")
        save_pt2matsim_jar(self._settings, self.jarWidget.filePath().strip())
        self._settings.setValue(KEY_OSM_JAVA,
                                self.javaWidget.filePath().strip())
        self._settings.setValue(KEY_OSM_NETCONVERT,
                                self.netconvertWidget.filePath().strip())
        self._settings.setValue(KEY_OSM_AUTO_IMPORT,
                                self.autoImportCheck.isChecked())

    # ---------------------------------------------------------- estado

    def _tool(self):
        value = self.toolCombo.currentData()
        return str(value or "pt2matsim")

    def _options(self):
        from matsimkit.osm_import import OsmConversionOptions

        crs = self.crsWidget.crs()
        return OsmConversionOptions(
            tool=self._tool(),
            osm_path=self.osmWidget.filePath().strip(),
            out_dir=self.outWidget.filePath().strip(),
            jar_path=self.jarWidget.filePath().strip(),
            java_exe=self.javaWidget.filePath().strip(),
            gtfs_path=self.gtfsWidget.filePath().strip(),
            crs=(crs.authid() if crs.isValid() else ""),
            netconvert_exe=self.netconvertWidget.filePath().strip())

    def _show_status(self, text):
        self.statusLabel.setText(text)
        self.statusLabel.setVisible(bool(text))

    def _on_osm_changed(self, _path=None):
        """Sugiere una carpeta de salida la primera vez que se elige el OSM."""
        if not self.outWidget.filePath().strip():
            osm = self.osmWidget.filePath().strip()
            if osm:
                self.outWidget.setFilePath(
                    os.path.join(os.path.dirname(os.path.abspath(osm)),
                                 "osm2matsim"))
        self._refresh()

    def _open_toolchain_assistant(self):
        """Abre el asistente compartido y sincroniza el JAR al volver (Hito 7).

        El campo se precarga con lo que el usuario escribió aquí; el asistente
        persiste en `KEY_OSM_JAR` (mismo ajuste) y, al cerrar, se revalidan las
        dependencias con `_refresh()`.
        """
        from .toolchain_assistant import ToolchainAssistantDialog

        dialog = None
        try:
            dialog = ToolchainAssistantDialog(
                self.iface, self,
                jar=self.jarWidget.filePath().strip(),
                java=self.javaWidget.filePath().strip(),
                settings=self._settings)
            dialog.exec()
            if dialog.saved_jar is not None:
                self.jarWidget.setFilePath(dialog.saved_jar)
            # El asistente puede haber guardado KEY_OSM_NETCONVERT (botón
            # «Instalar SUMO (netconvert)»): reflejarlo aquí, o _save_settings
            # pisaría la ruta recién guardada con el campo aún vacío.
            netconvert = self._settings.value(
                KEY_OSM_NETCONVERT, "", type=str)
            if str(netconvert or "").strip():
                self.netconvertWidget.setFilePath(str(netconvert).strip())
            if not self.javaWidget.filePath().strip():
                java = load_toolchain(self._settings).java
                if java:
                    self.javaWidget.setFilePath(java)
        except Exception as exc:  # noqa: BLE001 - nunca desde un slot Qt
            QgsMessageLog.logMessage(
                f"No se pudo abrir el asistente de herramientas: {exc}",
                LOG_TAG, Qgis.Critical)
        finally:
            if dialog is not None:
                dialog.deleteLater()
            self._refresh()

    def _refresh(self):
        """Habilita según herramienta y muestra errores de dependencias."""
        from matsimkit.osm_import import (OsmImportError, check_gtfs_input,
                                          check_netconvert, check_osm_input,
                                          check_pt2matsim, proj4_for_crs)

        running = self._task is not None
        pt = self._tool() == "pt2matsim"
        for widget in (self.osmWidget, self.toolCombo, self.outWidget,
                       self.crsWidget, self.autoImportCheck):
            widget.setEnabled(not running)
        for widget in (self.gtfsWidget, self.javaWidget, self.jarWidget,
                       self.assistantButton):
            widget.setEnabled(not running and pt)
        self.netconvertWidget.setEnabled(not running and not pt)

        errors = []
        osm = self.osmWidget.filePath().strip()
        osm_error = check_osm_input(osm, self._tool()) if osm else None
        if osm_error:
            errors.append(osm_error)
        if not self.outWidget.filePath().strip():
            errors.append("Elige la carpeta de salida de la conversión.")
        crs = self.crsWidget.crs()
        if not crs.isValid():
            errors.append("Elige un CRS proyectado para la red.")
        elif crs.isGeographic():
            errors.append(
                f"La red necesita un CRS proyectado: '{crs.authid()}' es "
                "geográfico (lat/lon). Elige p. ej. EPSG:2154 o un UTM.")
        elif not crs.authid():
            errors.append(
                "El CRS elegido no tiene identificador (authid); usa un "
                "EPSG proyectado (p. ej. EPSG:2154).")
        if pt:
            gtfs = self.gtfsWidget.filePath().strip()
            if gtfs:
                error = check_gtfs_input(gtfs)
                if error:
                    errors.append(error)
            error = check_pt2matsim(self.jarWidget.filePath().strip(),
                                    self.javaWidget.filePath().strip())
            if error:
                errors.append(error)
        else:
            error = check_netconvert(self.netconvertWidget.filePath().strip())
            if error:
                errors.append(error)
            elif crs.isValid() and not crs.isGeographic() and crs.authid():
                # netconvert necesita proj4 (`--proj`). Un EPSG que no está en
                # `_KNOWN_PROJ4`/UTM y sin pyproj fallaría ya en el task: se
                # detecta aquí, antes de habilitar «Convertir».
                try:
                    proj4_for_crs(crs.authid())
                except OsmImportError as exc:
                    errors.append(str(exc))

        if errors and not running:
            self._show_status("\n".join(errors))
        elif not running:
            target = ("netconvert" if not pt
                      else "pt2matsim" + (" + GTFS" if self.gtfsWidget.filePath().strip() else ""))
            self._show_status(f"Listo para convertir con {target}.")
        else:
            self._show_status("Convirtiendo… puedes cancelar con el botón "
                              "Cancelar.")

        ok = self.buttonBox.button(QDialogButtonBox.StandardButton.Ok)
        ok.setEnabled(not running and not errors)
        cancel = self.buttonBox.button(QDialogButtonBox.StandardButton.Cancel)
        cancel.setEnabled(True)

    # ------------------------------------------------------- ejecución

    def _start(self):
        if self._task is not None:
            return
        self._refresh()
        ok = self.buttonBox.button(QDialogButtonBox.StandardButton.Ok)
        if not ok.isEnabled():
            return
        self._save_settings()
        try:
            options = self._options()
            self._last_crs = options.crs
            self.import_target = None
            self.auto_import = False
            self.logEdit.clear()
            self.progressBar.setValue(0)
            self.progressBar.setRange(0, 100)
            self.progressBar.setVisible(True)
            self._feedback = QgsFeedback()
            task = OsmConvertTask(options, feedback=self._feedback)
            self._task = task
            task.progressChanged.connect(self._on_progress)
            task.taskCompleted.connect(self._on_task_completed)
            task.taskTerminated.connect(self._on_task_terminated)
            task.log_line.connect(self._append_log)
            self._refresh()
            QgsApplication.taskManager().addTask(task)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot
            self._task = None
            self._feedback = None
            self.progressBar.setVisible(False)
            self._refresh()
            self._report("critical",
                         f"No se pudo iniciar la conversión: {exc}")

    def _append_log(self, line):
        self.logEdit.appendPlainText(str(line))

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
        self._refresh()
        if task.finished_ok is None:
            self._report("warning", "Conversión cancelada antes de arrancar.")
            self._show_status("Conversión cancelada antes de arrancar.")
            self.reject()
            return
        if task.finished_ok:
            out_dir = (task.outputs.out_dir if task.outputs is not None
                       else self.outWidget.filePath().strip())
            self.import_target = (out_dir, self._last_crs or None)
            self.auto_import = self.autoImportCheck.isChecked()
            message = f"Red MATSim creada en '{out_dir}'."
            if task.outputs is not None and task.outputs.transit_schedule:
                message += " También se generó transitSchedule.xml."
            self._report("success", message)
            self._show_status(message)
            self.accept()
            return
        message = task.error_msg or "La conversión OSM falló."
        killed = bool(getattr(task, "killed", False))
        self._report("warning" if killed else "critical", message)
        self._show_status(message)
        if killed:
            # El estado de cancelación ya avisó de que el diálogo se cerraría
            # al terminar el proceso: no exigir una segunda pulsación.
            self.reject()

    def _report(self, kind, message):
        level = {"success": Qgis.Success, "warning": Qgis.Warning,
                 "critical": Qgis.Critical}.get(kind, Qgis.Info)
        QgsMessageLog.logMessage(message, LOG_TAG, level)
        try:
            if self.iface is None:
                return
            bar = self.iface.messageBar()
            if kind == "success":
                bar.pushSuccess(LOG_TAG, message)
            elif kind == "warning":
                bar.pushWarning(LOG_TAG, message)
            elif kind == "critical":
                bar.pushCritical(LOG_TAG, message)
            else:
                bar.pushInfo(LOG_TAG, message)
        except Exception:  # noqa: BLE001 - la barra nunca tumba el diálogo
            pass

    # ---------------------------------------------------------- cierre

    def reject(self):
        """Cancelar/cerrar durante la conversión pide la cancelación."""
        if self._task is not None:
            if self._feedback is not None:
                self._feedback.cancel()
            self._task.cancel()
            if self._task is None:
                # `cancel()` de una tarea aún no arrancada emite
                # `taskTerminated` de forma síncrona y ya se cerró el diálogo.
                return
            cancel = self.buttonBox.button(
                QDialogButtonBox.StandardButton.Cancel)
            cancel.setEnabled(False)
            self._show_status("Cancelación solicitada: se termina el proceso "
                              "en curso; el diálogo se cerrará al acabar.")
            return
        super().reject()

    def closeEvent(self, event):
        if self._task is not None:
            self.reject()
            event.ignore()
            return
        super().closeEvent(event)

    def shutdown(self):
        """Suelta la tarea en curso sin matar el hilo (plugin descargado)."""
        task, self._task = self._task, None
        if task is not None:
            try:
                from .dialogs import _detach_task

                _detach_task(self, task)
            except Exception:  # noqa: BLE001 - unload nunca propaga
                pass
        if self._feedback is not None:
            self._feedback.cancel()
        self._feedback = None
        self.close()
