"""Acción «Generar Escenario con Eqasim…» (Hito 11): lanzador genérico.

El plugin NO sabe generar población. Este módulo solo:

1. Ejecuta, con un `QgsTask` + `QProcess`, el comando que el usuario configure
   (editable en el diálogo y en el asistente de herramientas), con ``cwd`` =
   carpeta de su repositorio de Eqasim. El comando se lanza TAL CUAL: el plugin
   no inyecta la carpeta de salida ni toca el pipeline ni sus datos.
2. Al terminar con éxito, busca en la carpeta de salida el `config.xml` (el
   escenario) y el `.jar` (el motor). Si el `.jar` declara `Main-Class` en su
   manifiesto, se guarda también como clase runner.
3. Persiste el motor con las claves de `runner.py` (`KEY_JAR`, opcionalmente
   `KEY_MAIN_CLASS`) y abre la importación con el pipeline existente
   (`preload_import_settings` + el slot `_open_import_dialog` del host).

El `QProcess` se crea DENTRO de ``run()`` (hilo de trabajo), la salida viaja al
diálogo por la señal `log_line` y la cancelación mata el árbol de procesos con
`run_logic.kill_process_tree`, igual que `osm_actions.OsmConvertTask`.

Sin timeout a propósito: synpp puede tardar horas; la salida del usuario es
cancelar (obligatorio) o cerrar el diálogo, que también mata el proceso.
"""

from __future__ import annotations

import collections
import os
import threading
import time
import traceback

from qgis.core import (Qgis, QgsApplication, QgsFeedback, QgsMessageLog,
                       QgsSettings, QgsTask)
from qgis.PyQt.QtCore import QProcess, QProcessEnvironment, pyqtSignal
from qgis.PyQt.QtWidgets import (QDialog, QDialogButtonBox, QFormLayout,
                                 QLabel, QLineEdit, QMessageBox,
                                 QPlainTextEdit, QProgressBar, QVBoxLayout)
from qgis.gui import QgsFileWidget

from .osm_actions import (LOG_MAX_LINES, LOG_TAG, POSIX_KILL_NOTE,
                          preload_import_settings)
from .qt_compat import MERGED_CHANNELS, NORMAL_EXIT, NOT_RUNNING
from .run_logic import format_command, kill_process_tree
from .runner import KEY_JAR, KEY_MAIN_CLASS
from .toolchain_logic import (DEFAULT_EQASIM_COMMAND,
                              PYTHON_ENV_KEYS_TO_STRIP,
                              detect_eqasim_outputs, file_storage_mode,
                              missing_eqasim_config_message, norm_path,
                              resolve_eqasim_argv, save_eqasim_settings,
                              split_command, stored_eqasim_command,
                              stored_eqasim_dir, stored_eqasim_uv,
                              unclosed_quote, validate_eqasim_inputs)

#: ObjectName de la acción (contrato de integración con `mainPlugin.py`).
EQASIM_ACTION = "qgis2matsimEqasimGenerate"

#: Título exacto de la acción y submenú donde se registra («Datos»).
ACTION_TITLE = "Generar Escenario con Eqasim…"
ACTION_GROUP = "Datos"

#: Atributos de diálogo que `unload()` debe liberar (el diálogo expone
#: `shutdown()` y suelta la tarea en curso sin matar el hilo).
DIALOG_ATTRS = ("eqasim_dialog",)

ERROR_COLOR = "#8a4b00"
OK_COLOR = "#1b5e20"


def _standard_button(name):
    """Botón de `QMessageBox` como enum plano (PyQt5) o scoped (PyQt6)."""
    holder = getattr(QMessageBox, "StandardButton", None)
    return getattr(holder, name) if holder is not None else getattr(QMessageBox,
                                                                   name)


class EqasimRunTask(QgsTask):
    """Lanza el comando de Eqasim en un hilo de QGIS.

    ``run()`` solo hace E/S de proceso: no toca GUI, no detecta la salida y no
    escribe ajustes (eso ocurre en ``finished()``, en el hilo GUI). Sin
    timeout: la cancelación es la salida y mata el árbol de procesos.
    """

    #: Cada línea de salida del proceso (worker → GUI, conexión queued).
    log_line = pyqtSignal(str)

    POLL_MS = 200
    START_TIMEOUT_MS = 15000
    KILL_WAIT_MS = 5000

    def __init__(self, command, work_dir, out_dir="", feedback=None,
                 uv_exe=""):
        super().__init__(ACTION_TITLE, QgsTask.CanCancel)
        self.command = str(command or "")
        self.work_dir = str(work_dir or "")
        self.out_dir = str(out_dir or "")
        self.feedback = feedback  # QgsFeedback opcional del diálogo
        #: Ruta opcional de `uv` configurada en el asistente (``""`` = buscar).
        self.uv_exe = str(uv_exe or "")
        self.log_lines = collections.deque(maxlen=LOG_MAX_LINES)
        self.log_total = 0
        self.log_dropped = 0
        self._log_lock = threading.Lock()
        self.exit_code = None
        self.exit_status = ""
        self.duration_s = 0.0
        self.killed = False
        self.error_msg = ""
        self.finished_ok = None  # None: no llegó a ejecutarse (cancelada antes)
        self.pid = 0
        self.orphan_pid = 0
        self.kill_failed = False
        self._pending = ""
        self._process = None

    # --------------------------------------------------------------- log

    def _append_line(self, text):
        line = str(text)
        with self._log_lock:
            if len(self.log_lines) == LOG_MAX_LINES:
                self.log_dropped += 1
            self.log_lines.append(line)
            self.log_total += 1
        try:
            self.log_line.emit(line)
        except RuntimeError:  # el receptor C++ ya se destruyó
            pass

    def _drain(self, process):
        """Vuelca lo disponible; conserva la línea incompleta en `_pending`."""
        data = bytes(process.readAll())
        if not data:
            return
        self._pending += data.decode("utf-8", "replace")
        lines = self._pending.split("\n")
        self._pending = lines.pop()
        for line in lines:
            self._append_line(line.rstrip("\r"))

    def _flush_pending(self):
        if self._pending:
            self._append_line(self._pending.rstrip("\r"))
            self._pending = ""

    # ----------------------------------------------------- cancelación

    def _cancel_requested(self):
        return self.isCanceled() or (self.feedback is not None
                                     and self.feedback.isCanceled())

    # ---------------------------------------------------------- proceso

    def run(self):  # noqa: D401 - contrato de QgsTask
        """Ejecuta el comando; hilo de trabajo, sin GUI. Nunca lanza."""
        started = time.monotonic()
        try:
            if self._cancel_requested():
                # Contrato: `finished_ok is None` = no llegó a ejecutarse
                # (cancelación, no fallo); el diálogo cierra con aviso.
                self.duration_s = round(time.monotonic() - started, 1)
                self.error_msg = "Ejecución cancelada antes de arrancar."
                self._append_line(f"[cancelación] {self.error_msg}")
                return False
            self.setProgress(0)
            argv = split_command(self.command)
            if not argv:
                quote = unclosed_quote(self.command)
                if quote:
                    return self._fail_expected(
                        "El comando de Eqasim tiene una comilla sin cerrar "
                        f"({quote}): ciérrala.", started)
                return self._fail_expected(
                    "El comando de Eqasim no es válido: no tiene programa.",
                    started)
            if not os.path.isdir(self.work_dir):
                return self._fail_expected(
                    f"La carpeta de Eqasim no existe: {self.work_dir}",
                    started)
            # Un `uv` sin ruta absoluta muere en QProcess.start con el error
            # críptico de Windows: se resuelve ANTES y se falla accionable.
            program = argv[0]
            argv, uv_error = resolve_eqasim_argv(argv, self.uv_exe)
            if uv_error:
                return self._fail_expected(uv_error, started)
            self._append_line(f"$ {format_command(argv)}")
            if argv[0] != program:
                self._append_line(f"[uv] {argv[0]}")
            self._append_line(f"[cwd] {self.work_dir}")
            self._append_line(
                "[nota] se ejecuta tal cual: el plugin no inyecta la carpeta "
                "de salida ni modifica tu pipeline.")
            return self._run_process(argv, started)
        except Exception as exc:  # noqa: BLE001 - QgsTask.run nunca propaga
            self.finished_ok = False
            self.duration_s = round(time.monotonic() - started, 1)
            self.error_msg = f"Error al ejecutar Eqasim: {exc}"
            self._append_line(f"[error] {self.error_msg}")
            QgsMessageLog.logMessage(
                f"{self.error_msg}\n{traceback.format_exc()}", LOG_TAG,
                Qgis.Critical)
            return False
        finally:
            self._finalize(self._process)

    def _fail_expected(self, message, started):
        """Fallo previsto y accionable: solo el mensaje, sin traceback."""
        self.finished_ok = False
        self.duration_s = round(time.monotonic() - started, 1)
        self.error_msg = str(message)
        self._append_line(f"[error] {self.error_msg}")
        QgsMessageLog.logMessage(self.error_msg, LOG_TAG, Qgis.Critical)
        return False

    def _run_process(self, argv, started):
        """Lanza el comando y bombea su salida; False si falla o se cancela."""
        process = QProcess()  # sin parent: pertenece a este hilo
        self._process = process
        process.setProcessChannelMode(MERGED_CHANNELS)
        process.setWorkingDirectory(self.work_dir)
        # QGIS exporta el PYTHONHOME/PYTHONPATH de SU Python; heredarlos hace
        # que el Python del venv de Eqasim cargue módulos de QGIS y muera con
        # «ImportError: SRE module mismatch». El resto del entorno se hereda.
        # La fuente de las claves es la constante pura (única fuente).
        environment = QProcessEnvironment.systemEnvironment()
        names = {key.upper() for key in PYTHON_ENV_KEYS_TO_STRIP}
        for key in environment.keys():
            if str(key).upper() in names:
                environment.remove(key)
        process.setProcessEnvironment(environment)
        process.start(argv[0], argv[1:])
        if not process.waitForStarted(self.START_TIMEOUT_MS):
            self.finished_ok = False
            self.error_msg = (f"No se pudo arrancar '{argv[0]}': "
                              f"{process.errorString()}")
            self._append_line(f"[error] {self.error_msg}")
            return False
        try:
            self.pid = int(process.processId() or 0)
        except (TypeError, ValueError):
            self.pid = 0
        while process.state() != NOT_RUNNING:
            if self._cancel_requested():
                self._kill_tree(process)
                break
            process.waitForReadyRead(self.POLL_MS)
            self._drain(process)
            if process.state() == NOT_RUNNING:
                break
            process.waitForFinished(self.POLL_MS)
        self._drain(process)
        self._flush_pending()
        duration = round(time.monotonic() - started, 1)
        self.duration_s = duration
        self.exit_code = process.exitCode()
        self.exit_status = ("normal" if process.exitStatus() == NORMAL_EXIT
                            else "crash")
        if self.killed:
            self.finished_ok = False
            self.error_msg = f"Ejecución cancelada tras {duration} s."
            self._append_line(f"[cancelación] {self.error_msg}")
            return False
        if self.exit_code != 0:
            self.finished_ok = False
            self.error_msg = (f"'{os.path.basename(argv[0])}' terminó con "
                              f"exit code {self.exit_code} "
                              f"({self.exit_status}) en {duration} s.")
            self._append_line(f"[error] {self.error_msg}")
            return False
        self.finished_ok = True
        self.setProgress(100)
        self._append_line(
            f"[fin] comando terminado con exit code 0 ({self.exit_status}) "
            f"en {duration} s.")
        return True

    # -------------------------------------------------------- limpieza

    def _kill_tree(self, process):
        """Mata el proceso (árbol solo en Windows) y registra lo no confirmado.

        Réplica mínima de `osm_actions.OsmConvertTask._kill_tree` (la fuente
        única del contrato es `run_logic.kill_process_tree`); no se importa el
        método privado de otra tarea a propósito.
        """
        self.killed = True
        try:
            pid = int(process.processId() or 0)
        except (TypeError, ValueError):
            pid = 0
        if os.name != "nt":
            self._append_line(POSIX_KILL_NOTE)
        if pid <= 0:
            self.kill_failed = True
            self._append_line(
                "[cancelación] no hay pid; se termina QProcess directamente "
                "(puede quedar algún hijo vivo).")
            process.kill()
        else:
            scope = "árbol de procesos" if os.name == "nt" else "proceso"
            self._append_line(
                f"[cancelación] matando el {scope} (pid {pid})…")
            ok, detail = kill_process_tree(pid)
            if ok:
                self._append_line(f"[cancelación] kill ok: {detail}")
            else:
                self.kill_failed = True
                self._append_line(f"[cancelación] kill falló: {detail}")
        if (not process.waitForFinished(self.KILL_WAIT_MS)
                and process.state() != NOT_RUNNING):
            process.kill()
            process.waitForFinished(1000)
        if process.state() != NOT_RUNNING:
            self.kill_failed = True
            if pid > 0:
                self.orphan_pid = pid
            self._append_line(
                f"[cancelación] ALERTA: pid huérfano {pid or '(desconocido)'} "
                "sin confirmar.")

    def _finalize(self, process):
        """`finally` de `run`: nunca deja un proceso vivo al volver del hilo."""
        try:
            if process is None or process.state() == NOT_RUNNING:
                return
            try:
                pid = int(process.processId() or 0)
            except (TypeError, ValueError):
                pid = 0
            if pid > 0:
                ok, detail = kill_process_tree(pid)
                if not ok:
                    self.kill_failed = True
                self._append_line(f"[limpieza] kill: {detail}")
            if (not process.waitForFinished(2000)
                    and process.state() != NOT_RUNNING):
                process.kill()
                process.waitForFinished(1000)
            if process.state() != NOT_RUNNING:
                self.kill_failed = True
                if pid > 0:
                    self.orphan_pid = pid
                self._append_line(
                    f"[limpieza] ALERTA: pid huérfano "
                    f"{pid or '(desconocido)'} sigue vivo al salir del task.")
        except Exception as exc:  # noqa: BLE001 - el finally nunca propaga
            self._append_line(f"[limpieza] no se pudo terminar el proceso: {exc}")
            QgsMessageLog.logMessage(
                f"No se pudo terminar el proceso de Eqasim: {exc}",
                LOG_TAG, Qgis.Critical)
        finally:
            self._process = None


class EqasimDialog(QDialog):
    """Carpeta + comando editable + salida, con log en vivo y cancelación."""

    def __init__(self, iface, parent=None, settings=None):
        super().__init__(parent)
        self.setWindowTitle(ACTION_TITLE.rstrip("…"))
        self.setMinimumWidth(760)
        self.iface = iface
        self._settings = settings if settings is not None else QgsSettings()
        self._task = None
        self._feedback = None
        #: ``(carpeta_de_salida, None)`` cuando el escenario quedó listo.
        self.import_target = None
        self._build_ui()
        self._restore_settings()
        self._connect_signals()
        self._refresh()

    # ------------------------------------------------------------- UI

    def _build_ui(self):
        layout = QVBoxLayout(self)
        intro = QLabel(
            "Lanza tu pipeline de Eqasim tal cual y, al terminar, carga el "
            "escenario que haya dejado en la carpeta de salida. El plugin no "
            "genera población ni modifica tu pipeline: tú eliges el comando y "
            "dónde debe escribir. Si tu comando debe dejar el resultado en "
            "otra carpeta, indícalo en tu pipeline o en el propio comando.")
        intro.setWordWrap(True)
        layout.addWidget(intro)

        form = QFormLayout()
        self.dirWidget = QgsFileWidget()
        self.dirWidget.setObjectName("eqasimDirWidget")
        self.dirWidget.setStorageMode(file_storage_mode(QgsFileWidget,
                                                        "GetDirectory"))
        self.dirWidget.setToolTip(
            "Carpeta del repositorio de Eqasim clonado (donde está "
            "config.yml). Es el directorio de trabajo del comando; el "
            "usuario es responsable del pipeline y de sus datos.")
        form.addRow("Carpeta de Eqasim", self.dirWidget)

        self.commandEdit = QLineEdit()
        self.commandEdit.setObjectName("eqasimCommandEdit")
        self.commandEdit.setPlaceholderText(DEFAULT_EQASIM_COMMAND)
        self.commandEdit.setToolTip(
            "Comando que se ejecuta tal cual en la carpeta de Eqasim. "
            "Ejemplos: uv run -m synpp config.yml, "
            "conda run -n eqasim python -m synpp config.yml. Si `uv` no está "
            "en el PATH, configura su ruta en «Configurar herramientas…» "
            "(sección Eqasim).")
        form.addRow("Comando", self.commandEdit)

        self.outWidget = QgsFileWidget()
        self.outWidget.setObjectName("eqasimOutWidget")
        self.outWidget.setStorageMode(file_storage_mode(QgsFileWidget,
                                                        "GetDirectory"))
        self.outWidget.setToolTip(
            "Carpeta donde tu pipeline deja el resultado — el plugin buscará "
            "allí el config.xml y el .jar. El plugin NO inyecta esta ruta en "
            "el comando: tu pipeline debe escribir en ella.")
        form.addRow("Carpeta de salida", self.outWidget)
        layout.addLayout(form)

        self.noteLabel = QLabel(
            "El plugin lanza el comando tal cual; no genera población ni toca "
            "tu pipeline. Sin timeout: synpp puede tardar horas; usa "
            "«Cancelar» para terminarlo.")
        self.noteLabel.setObjectName("eqasimNoteLabel")
        self.noteLabel.setWordWrap(True)
        layout.addWidget(self.noteLabel)

        self.statusLabel = QLabel()
        self.statusLabel.setObjectName("statusLabel")
        self.statusLabel.setWordWrap(True)
        layout.addWidget(self.statusLabel)

        self.logEdit = QPlainTextEdit()
        self.logEdit.setObjectName("logEdit")
        self.logEdit.setReadOnly(True)
        self.logEdit.setMaximumBlockCount(5000)
        self.logEdit.setMinimumHeight(220)
        self.logEdit.setPlaceholderText(
            "La salida del comando de Eqasim aparecerá aquí.")
        layout.addWidget(self.logEdit)

        self.progressBar = QProgressBar()
        self.progressBar.setVisible(False)
        layout.addWidget(self.progressBar)

        self.buttonBox = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel)
        ok = self.buttonBox.button(QDialogButtonBox.StandardButton.Ok)
        ok.setText("Lanzar")
        self.buttonBox.accepted.connect(self._start)
        self.buttonBox.rejected.connect(self.reject)
        layout.addWidget(self.buttonBox)

    def _connect_signals(self):
        self.dirWidget.fileChanged.connect(self._refresh)
        self.outWidget.fileChanged.connect(self._refresh)
        self.commandEdit.textChanged.connect(self._refresh)

    # ------------------------------------------------------- settings

    def _restore_settings(self):
        directory = stored_eqasim_dir(self._settings)
        if directory:
            self.dirWidget.setFilePath(directory)
        self.commandEdit.setText(stored_eqasim_command(self._settings))

    def _save_settings(self):
        return save_eqasim_settings(
            self._settings, self.dirWidget.filePath().strip(),
            self.commandEdit.text().strip())

    # ---------------------------------------------------------- estado

    def _eqasim_dir(self) -> str:
        return self.dirWidget.filePath().strip()

    def _eqasim_command(self) -> str:
        return self.commandEdit.text().strip()

    def _out_dir(self) -> str:
        return self.outWidget.filePath().strip()

    def _show_status(self, text, color=None):
        self.statusLabel.setText(text)
        self.statusLabel.setStyleSheet(f"color: {color};" if color else "")
        self.statusLabel.setVisible(bool(text))

    def _refresh(self):
        """Habilita «Lanzar» según la validación pura; nunca lanza."""
        try:
            running = self._task is not None
            for widget in (self.dirWidget, self.commandEdit, self.outWidget):
                widget.setEnabled(not running)
            error = "" if running else validate_eqasim_inputs(
                self._eqasim_dir(), self._eqasim_command(), self._out_dir())
            if running:
                self._show_status(
                    "Ejecutando… puedes cancelar con el botón Cancelar.")
            elif error:
                self._show_status(error, ERROR_COLOR)
            else:
                self._show_status(
                    "Listo para lanzar el comando en la carpeta de Eqasim.",
                    OK_COLOR)
            ok = self.buttonBox.button(QDialogButtonBox.StandardButton.Ok)
            ok.setEnabled(not running and not error)
            cancel = self.buttonBox.button(
                QDialogButtonBox.StandardButton.Cancel)
            cancel.setEnabled(True)
        except Exception as exc:  # noqa: BLE001 - nunca desde un slot Qt
            QgsMessageLog.logMessage(
                f"No se pudo validar la configuración de Eqasim: {exc}",
                LOG_TAG, Qgis.Critical)
            self._show_status(f"No se pudo validar la configuración: {exc}",
                              ERROR_COLOR)

    # ------------------------------------------------------- ejecución

    def _start(self):
        if self._task is not None:
            return
        self._refresh()
        ok = self.buttonBox.button(QDialogButtonBox.StandardButton.Ok)
        if not ok.isEnabled():
            return
        self.logEdit.clear()
        try:
            self._save_settings()
        except Exception as exc:  # noqa: BLE001 - persistir es best-effort
            message = f"No se pudo guardar la configuración de Eqasim: {exc}"
            QgsMessageLog.logMessage(message, LOG_TAG, Qgis.Warning)
            self._append_log(f"[aviso] {message}")
        out_dir = norm_path(self._out_dir())
        try:
            os.makedirs(out_dir, exist_ok=True)
        except OSError as exc:
            message = (f"No se pudo crear la carpeta de salida '{out_dir}': "
                       f"{exc}")
            self._append_log(f"[error] {message}")
            self._report("critical", message)
            self._show_status(message, ERROR_COLOR)
            return
        try:
            self.import_target = None
            self.progressBar.setRange(0, 0)
            self.progressBar.setVisible(True)
            self._feedback = QgsFeedback()
            task = EqasimRunTask(
                self._eqasim_command(), norm_path(self._eqasim_dir()),
                out_dir, feedback=self._feedback,
                uv_exe=stored_eqasim_uv(self._settings))
            self._task = task
            # Handlers con nombre (no lambdas): `dialogs._detach_task` los
            # desconecta al descargar el plugin y retiene la tarea.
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
                         f"No se pudo iniciar la ejecución de Eqasim: {exc}")

    def _append_log(self, line):
        self.logEdit.appendPlainText(str(line))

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
            message = "Ejecución cancelada antes de arrancar."
            self._show_status(message)
            self._report("warning", message)
            self.reject()
            return
        if not task.finished_ok:
            message = task.error_msg or "La ejecución de Eqasim falló."
            killed = bool(getattr(task, "killed", False))
            self._show_status(message, None if killed else ERROR_COLOR)
            self._report("warning" if killed else "critical", message)
            if killed:
                # La cancelación ya avisó de que el diálogo se cerraría al
                # terminar el proceso: no exigir una segunda pulsación.
                self.reject()
                self._report_survivor(task)
            return
        self._load_result(task)

    def _report_survivor(self, task):
        """Tras cerrar por cancelación, avisa si el proceso pudo sobrevivir.

        El log del widget muere con el diálogo; la barra de mensajes y el log
        de QGIS siguen visibles, así que un pid huérfano nunca queda mudo.
        """
        orphan_pid = int(getattr(task, "orphan_pid", 0) or 0)
        if orphan_pid:
            self._report(
                "critical",
                "Ejecución de Eqasim cancelada, pero NO se pudo confirmar la "
                f"muerte del proceso (pid {orphan_pid} podría seguir vivo). "
                "Revisa el log y termínalo a mano.")
        elif getattr(task, "kill_failed", False):
            self._report(
                "warning",
                "Ejecución de Eqasim cancelada; el kill no confirmó que el "
                "proceso terminara. Revisa el log.")

    def _load_result(self, task):
        """Detecta config.xml/.jar, configura el motor y abre la importación.

        Un fallo aquí es previsto y accionable: el log completo del comando
        sigue en el diálogo para depurar el pipeline, sin traceback. La E/S
        (`os.listdir`, lectura del manifiesto) va protegida: un slot Qt no
        propaga excepciones.
        """
        out_dir = norm_path(task.out_dir or self._out_dir())
        try:
            self._finish_with_outputs(out_dir)
        except Exception as exc:  # noqa: BLE001 - nunca desde un slot Qt
            message = (f"No se pudo procesar la salida de Eqasim en "
                       f"'{out_dir}': {exc}")
            self._append_log(f"[error] {message}")
            QgsMessageLog.logMessage(
                f"{message}\n{traceback.format_exc()}", LOG_TAG,
                Qgis.Critical)
            self._report("critical", message)
            self._show_status(message, ERROR_COLOR)

    def _finish_with_outputs(self, out_dir):
        """Cuerpo de `_load_result`: puede lanzar; el llamador lo protege."""
        outputs = detect_eqasim_outputs(out_dir)
        if not outputs.has_config:
            message = missing_eqasim_config_message(outputs)
            self._append_log(f"[error] {message}")
            self._report("critical", message)
            self._show_status(message, ERROR_COLOR)
            return
        previous_jar = str(
            self._settings.value(KEY_JAR, "", type=str) or "").strip()
        previous_class = str(
            self._settings.value(KEY_MAIN_CLASS, "", type=str) or "").strip()
        notices = []
        if not outputs.has_jar:
            if previous_jar:
                previous_name = os.path.basename(previous_jar)
                engine = (f"se conserva el motor ya configurado "
                          f"('{previous_name}')")
                notices.append(
                    f"No se encontró ningún .jar en '{out_dir}': el escenario "
                    f"se cargará con el motor ya configurado "
                    f"('{previous_name}'). Si este escenario necesita otro "
                    "JAR, elige el correcto en la configuración del motor o "
                    "haz que tu pipeline lo deje en esa carpeta.")
            else:
                engine = "motor no configurado"
                notices.append(
                    f"No se encontró ningún .jar en '{out_dir}': el escenario "
                    "se cargará, pero no hay motor configurado. Elige el JAR "
                    "en la configuración del motor o haz que tu pipeline lo "
                    "deje en esa carpeta.")
        else:
            self._settings.setValue(KEY_JAR, outputs.jar)
            jar_name = os.path.basename(outputs.jar)
            engine = f"motor configurado con '{jar_name}'"
            if outputs.jar_ambiguous:
                names = ", ".join(os.path.basename(path)
                                  for path in outputs.jars)
                notices.append(
                    f"Se encontraron varios .jar ({names}); se usa "
                    f"'{jar_name}' (preferencia: nombre con 'run').")
            if outputs.mainclass:
                self._settings.setValue(KEY_MAIN_CLASS, outputs.mainclass)
                engine += f" (clase runner {outputs.mainclass})"
            elif previous_class:
                notices.append(
                    f"El .jar '{jar_name}' no declara Main-Class en su "
                    f"manifiesto: se conserva la clase runner previa "
                    f"('{previous_class}'). Ajusta «Clase runner» en la "
                    "configuración del motor si este .jar necesita otra.")
            else:
                notices.append(
                    f"El .jar '{jar_name}' no declara Main-Class en su "
                    "manifiesto y no hay clase runner previa: revisa «Clase "
                    "runner» en la configuración del motor antes de ejecutar.")
        for notice in notices:
            self._append_log(f"[aviso] {notice}")
            self._report("warning", notice)
        message = f"Escenario listo en '{out_dir}'; {engine}."
        self._append_log(f"[fin] {message}")
        self._report("success", message)
        self._show_status(message, OK_COLOR)
        self.import_target = (out_dir, None)
        self.accept()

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

    def done(self, result):
        """Cualquier cierre (X, Esc, Lanzar, Cancelar) guarda dir y comando."""
        try:
            self._save_settings()
        except Exception as exc:  # noqa: BLE001 - nunca desde un slot Qt
            QgsMessageLog.logMessage(
                f"No se pudo guardar la configuración de Eqasim: {exc}",
                LOG_TAG, Qgis.Warning)
        super().done(result)

    def _confirm_cancel(self):
        """Pregunta antes de matar una ejecución que puede llevar horas."""
        answer = QMessageBox.question(
            self, "Cancelar la ejecución de Eqasim",
            "La ejecución de Eqasim está en curso y puede tardar horas.\n\n"
            "¿Cancelar la ejecución y cerrar el diálogo?")
        return answer == _standard_button("Yes")

    def reject(self):
        """Cancelar/cerrar durante la ejecución confirma y pide el kill."""
        if self._task is None:
            super().reject()
            return
        try:
            confirmed = self._confirm_cancel()
        except Exception as exc:  # noqa: BLE001 - nunca desde un slot Qt
            QgsMessageLog.logMessage(
                f"No se pudo pedir confirmación al cancelar Eqasim: {exc}",
                LOG_TAG, Qgis.Warning)
            confirmed = False
        if not confirmed:
            return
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
        self._show_status(
            "Cancelación solicitada: se termina el proceso en curso; el "
            "diálogo se cerrará al acabar.")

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
            except Exception as exc:  # noqa: BLE001 - unload nunca propaga
                QgsMessageLog.logMessage(
                    f"No se pudo soltar la tarea de Eqasim: {exc}", LOG_TAG,
                    Qgis.Warning)
        if self._feedback is not None:
            self._feedback.cancel()
        self._feedback = None
        self.close()


class EqasimActions:
    """Mixin del plugin: abre el lanzador y encadena la importación.

    Requiere que el host (``MatsimPlugin``) tenga ``iface`` y el slot
    ``_open_import_dialog`` (ya existe en `mainPlugin.py`). El diálogo se
    declara en `DIALOG_ATTRS` y como atributo de clase, para que `unload()` lo
    encuentre aunque nunca se abra.
    """

    eqasim_dialog = None

    def _open_eqasim_generate(self, _checked=False):
        dialog = None
        target = None
        try:
            existing = getattr(self, "eqasim_dialog", None)
            if existing is not None:
                existing.show()
                existing.raise_()
                existing.activateWindow()
                return
            iface = getattr(self, "iface", None)
            window = iface.mainWindow() if iface is not None else None
            dialog = EqasimDialog(iface, window)
            self.eqasim_dialog = dialog
            dialog.exec()
            target = dialog.import_target
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot
            self._report_eqasim_error(
                exc, "abrir la generación de escenario con Eqasim")
        finally:
            if dialog is not None:
                if getattr(self, "eqasim_dialog", None) is dialog:
                    self.eqasim_dialog = None
                dialog.deleteLater()
        if target:
            try:
                self._open_eqasim_import_prefilled(target[0])
            except Exception as exc:  # noqa: BLE001 - nunca desde un slot Qt
                self._report_eqasim_error(
                    exc, "abrir la importación con el escenario de Eqasim")

    def _report_eqasim_error(self, exc, action):
        iface = getattr(self, "iface", None)
        if iface is None:
            QgsMessageLog.logMessage(
                f"{type(exc).__name__}: {exc}", LOG_TAG, Qgis.Critical)
            return
        from .action_errors import report_action_error

        report_action_error(iface, exc, action)

    def _open_eqasim_import_prefilled(self, scenario_dir):
        """Precarga el diálogo de importación y lo abre (pipeline existente)."""
        preload_import_settings(QgsSettings(), scenario_dir, None)
        opener = getattr(self, "_open_import_dialog", None)
        if opener is None:
            raise RuntimeError(
                "El plugin no expone _open_import_dialog: no se puede "
                "reutilizar el pipeline de importación.")
        opener()


def action_specs(plugin):
    """Specs para que `mainPlugin.py` cree la acción en el submenú «Datos»."""
    slot = getattr(plugin, "_open_eqasim_generate", None)
    if slot is None:
        raise AttributeError(
            "El plugin debe componer EqasimActions "
            "(slot _open_eqasim_generate).")
    return [{
        "title": ACTION_TITLE,
        "object_name": EQASIM_ACTION,
        "slot": slot,
        "checkable": False,
    }]


__all__ = [
    "ACTION_GROUP",
    "ACTION_TITLE",
    "DIALOG_ATTRS",
    "EQASIM_ACTION",
    "EqasimActions",
    "EqasimDialog",
    "EqasimRunTask",
    "action_specs",
]
