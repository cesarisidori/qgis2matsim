"""Dock «Ejecución MATSim» (F3.1).

`RunPanel` es un `QDockWidget` persistente que:

- elige el `config.xml` (sugiere el del último export) y el directorio de
  salida, que se valida como ABSOLUTO antes de arrancar,
- ejecuta Java en un `QgsTask` (`RunSimulationTask`), con la configuración del
  motor de F3.0 accesible con «Configurar…»,
- pinta el log en tiempo real por polling (250 ms) del delta absoluto de
  `task.log_lines` (deque acotado en el worker); las señales de progreso del
  task nunca cruzan al GUI,
- cancela matando el árbol de procesos (solo completo en Windows) y ofrece
  «Abrir salida» al terminar. El resumen de cancelación (`run_logic.
  classify_run_end`) nunca afirma «árbol terminado» si el kill no se confirmó:
  el pid huérfano sale como crítico en la barra de mensajes.

El task retiene el `QProcess` en su propio hilo y usa solo la API bloqueante
(`waitForReadyRead`/`waitForFinished`): no hay event loop en el hilo de trabajo.
"""

import os

from qgis.core import (Qgis, QgsApplication, QgsFeedback, QgsMessageLog,
                       QgsSettings)
from qgis.PyQt import uic
from qgis.PyQt.QtCore import QTimer, QUrl
from qgis.PyQt.QtGui import QDesktopServices
from qgis.PyQt.QtWidgets import QDockWidget, QPlainTextEdit

from .dialogs import ConfigDialog, _detach_task
from .run_logic import (RunConfig, classify_run_end, load_run_paths,
                        load_toolchain, save_run_paths, validate_run_inputs)
from .tasks import LOG_MAX_LINES, RunSimulationTask

LOG_TAG = "QGIS2MATSim"

#: Atributo del `QgsApplication` que ancla el guard de ejecución. QGIS borra
#: los módulos del plugin en `unload`, así que un dict de módulo se perdería al
#: reactivar el plugin (justo el caso que el guard cubre). El `QgsApplication`
#: vive hasta cerrar QGIS.
_ACTIVE_RUN_ATTR = "_qgis2matsim_active_run"

#: Ejecución en vuelo: `task` (viva aunque el dock se haya descargado) y `pid`.
_ACTIVE_RUN = {"task": None, "pid": 0}
_app = QgsApplication.instance()
if _app is not None:
    _persisted = getattr(_app, _ACTIVE_RUN_ATTR, None)
    if not isinstance(_persisted, dict):
        setattr(_app, _ACTIVE_RUN_ATTR, _ACTIVE_RUN)
    else:
        _ACTIVE_RUN = _persisted

FORM_CLASS, _ = uic.loadUiType(
    os.path.join(os.path.dirname(__file__), "run_dock.ui"))


# --------------------------------------------------------- guard de ejecución


def _register_active_run(task):
    """Registra la tarea en vuelo; el guard sobrevive al `unload` del plugin."""
    _ACTIVE_RUN["task"] = task
    _ACTIVE_RUN["pid"] = int(getattr(task, "pid", 0) or 0)
    task.taskCompleted.connect(lambda t=task: _release_active_run(t))
    task.taskTerminated.connect(lambda t=task: _release_active_run(t))


def _release_active_run(task):
    """Libera el guard solo si la tarea que termina es la registrada."""
    if _ACTIVE_RUN.get("task") is task:
        _ACTIVE_RUN["task"] = None
        _ACTIVE_RUN["pid"] = 0


def _live_active_run():
    """Tarea registrada que sigue viva (o None). Refresca el pid del guard."""
    task = _ACTIVE_RUN.get("task")
    if task is None:
        return None
    try:
        active = bool(task.isActive())
    except RuntimeError:  # el objeto C++ ya se destruyó
        active = False
    if active:
        _ACTIVE_RUN["pid"] = int(getattr(task, "pid", 0) or 0)
        return task
    _release_active_run(task)
    return None


def cancel_active_run():
    """Cancela la ejecución registrada (hook de `QgsApplication.aboutToQuit`).

    Devuelve True si había una tarea viva a la que pedir la cancelación; el
    bucle del task mata el proceso (árbol en Windows) en ≤ ~400 ms.
    """
    task = _live_active_run()
    if task is None:
        return False
    try:
        task.cancel()
    except RuntimeError:
        return False
    return True


class RunPanel(QDockWidget, FORM_CLASS):
    """Dock de ejecución: config del motor, salida absoluta y log en vivo."""

    LOG_POLL_MS = 250
    MAX_LOG_BLOCKS = 5000

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.setupUi(self)
        self.iface = iface
        self._settings = QgsSettings()
        self._config_dialog = None
        self._feedback = None
        self._task = None
        self._log_index = 0
        self._last_output = ""
        self._timer = QTimer(self)
        self._timer.setInterval(self.LOG_POLL_MS)
        self._timer.timeout.connect(self._poll_log)
        # Cola acotada: una simulación larga no puede crecer sin límite.
        self.logView.setReadOnly(True)
        self.logView.setMaximumBlockCount(self.MAX_LOG_BLOCKS)
        self.logView.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.runConfigWidget.fileChanged.connect(self._update_controls)
        self.outputWidget.fileChanged.connect(self._update_controls)
        self.configButton.clicked.connect(self._open_config)
        self.runButton.clicked.connect(self._start_run)
        self.cancelButton.clicked.connect(self._cancel_run)
        self.openOutputButton.clicked.connect(self._open_output)
        self._restore_settings()
        self._refresh_summary()
        self._update_controls()

    # ------------------------------------------------------------ settings

    def _restore_settings(self):
        """Recupera config.xml/salida; sin ellos sugiere el último export."""
        config, output = load_run_paths(self._settings)
        if config:
            self.runConfigWidget.setFilePath(config)
        if output:
            self.outputWidget.setFilePath(output)

    def _refresh_summary(self):
        """Resume el motor guardado (F3.0) y avisa si no es utilizable."""
        config = load_toolchain(self._settings)
        error = config.toolchain_error()
        java_name = os.path.basename(config.java) or "—"
        jar_name = os.path.basename(config.jar) or "—"
        text = (f"{java_name} · {jar_name} · "
                f"{config.mainclass or '—'} · -Xmx{config.memory_gb}g")
        if error:
            text += " (sin configurar)"
        self.configSummaryLabel.setText(text)
        detail = (f"java: {config.java or '—'}\njar: {config.jar or '—'}\n"
                  f"clase: {config.mainclass or '—'}\n"
                  f"memoria: {config.memory_gb} GB")
        self.configSummaryLabel.setToolTip(detail)

    # -------------------------------------------------------------- estado

    def _show_status(self, text):
        self.statusLabel.setText(text)
        self.statusLabel.setVisible(bool(text))

    def _update_controls(self, *_args):
        running = self._task is not None
        self.runConfigWidget.setEnabled(not running)
        self.outputWidget.setEnabled(not running)
        self.configButton.setEnabled(not running)
        self.runButton.setEnabled(not running)
        self.cancelButton.setEnabled(running)
        output = self.outputWidget.filePath().strip()
        self.openOutputButton.setEnabled(
            bool(output) and os.path.isabs(output) and os.path.isdir(output))

    # ------------------------------------------------------- configuración

    def _open_config(self):
        """Abre F3.0 y refresca el resumen del motor al volver."""
        if self._config_dialog is not None:
            return
        dialog = None
        try:
            dialog = ConfigDialog(self.iface, self.window())
            self._config_dialog = dialog
            dialog.exec()
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            QgsMessageLog.logMessage(str(exc), LOG_TAG, Qgis.Critical)
            if self.iface is not None:
                self.iface.messageBar().pushCritical(
                    LOG_TAG, f"No se pudo abrir la configuración: {exc}")
        finally:
            if dialog is not None:
                dialog.deleteLater()
            self._config_dialog = None
            self._refresh_summary()
            self._update_controls()

    # ---------------------------------------------------------- ejecución

    def _start_run(self):
        """Valida (salida ABSOLUTA) y lanza el task; nunca arranca inválido.

        El task inyecta `outputDirectory` en una copia temporal del config y
        borra la copia al terminar; aquí no se toca el archivo del usuario.
        """
        if self._task is not None:
            return
        pending = _live_active_run()
        if pending is not None:
            pid = int(_ACTIVE_RUN.get("pid", 0) or 0)
            where = f" (pid {pid})" if pid else ""
            msg = (f"Ya hay una simulación terminando{where}; espera a que el "
                   "proceso muera antes de lanzar otra. Si no desaparece, "
                   "termínalo a mano y vuelve a intentarlo.")
            QgsMessageLog.logMessage(msg, LOG_TAG, Qgis.Warning)
            self._show_status(msg)
            self._push("pushWarning", msg)
            return
        toolchain = load_toolchain(self._settings)
        config_path = self.runConfigWidget.filePath().strip()
        output = self.outputWidget.filePath().strip()
        error = validate_run_inputs(
            toolchain.java, toolchain.jar, toolchain.mainclass,
            toolchain.memory_gb, config_path, output)
        if error:
            self._show_status(error)
            return
        run_config = RunConfig(
            java=toolchain.java, jar=toolchain.jar,
            mainclass=toolchain.mainclass, memory_gb=toolchain.memory_gb,
            config=config_path, output=output)
        save_run_paths(self._settings, config_path, output)
        self.logView.clear()
        self._log_index = 0
        self._last_output = output

        self._feedback = QgsFeedback()  # sin parent: lo mantiene la tarea
        task = RunSimulationTask(run_config, self._feedback)
        self._task = task
        task.taskCompleted.connect(self._on_task_completed)
        task.taskTerminated.connect(self._on_task_terminated)
        _register_active_run(task)
        self._timer.start()
        self._show_status("Simulación en ejecución… (Cancelar mata el árbol "
                          "de procesos en Windows y solo el proceso directo "
                          "en POSIX)")
        self._update_controls()
        QgsApplication.taskManager().addTask(task)

    def _poll_log(self):
        """Vuelca el delta absoluto de `log_lines` (deque acotado) al widget."""
        task = self._task
        if task is None:
            return
        chunk, next_index, skipped = task.log_since(self._log_index)
        if skipped:
            self.logView.appendPlainText(
                f"[log] {skipped} líneas descartadas: la cola del worker "
                f"retiene {LOG_MAX_LINES} líneas y el log se lee cada "
                f"{self.LOG_POLL_MS} ms.")
        if chunk:
            self.logView.appendPlainText("\n".join(chunk))
        self._log_index = next_index

    def _cancel_run(self):
        """Pide la cancelación; el task mata el proceso y lo reporta en el log."""
        task = self._task
        if task is None or self._feedback is None:
            return
        self._feedback.cancel()
        task.cancel()
        # `cancel()` de una tarea en cola emite `taskTerminated` de forma
        # síncrona: `_handle_finished` ya limpió el estado y mostró el mensaje
        # de cancelación. No se pisa con una promesa de «matando…».
        if self._task is not task:
            return
        self.cancelButton.setEnabled(False)
        if os.name == "nt":
            text = "árbol de procesos (taskkill /T)"
        else:
            text = "proceso directo (POSIX: solo el proceso, no sus hijos)"
        self._show_status(f"Cancelación pedida: matando el {text}…")

    def _on_task_completed(self):
        self._handle_finished()

    def _on_task_terminated(self):
        self._handle_finished()

    def _handle_finished(self):
        """Vuelve al hilo GUI: último volcado, resumen y aviso al usuario."""
        task = self._task
        if task is None:
            return
        self._poll_log()
        self._timer.stop()
        self._task = None
        self._feedback = None
        self._last_output = task.output_dir
        self._update_controls()

        outcome = classify_run_end(
            killed=task.killed,
            finished_ok=task.finished_ok,
            exit_code=task.exit_code,
            error_msg=task.error_msg,
            orphan_pid=task.orphan_pid,
            kill_failed=task.kill_failed,
            duration_s=task.duration_s,
            windows=os.name == "nt",
        )
        levels = {"success": Qgis.Success, "warning": Qgis.Warning,
                  "critical": Qgis.Critical}
        pushes = {"success": "pushSuccess", "warning": "pushWarning",
                  "critical": "pushCritical"}
        level = levels.get(outcome.level, Qgis.Warning)
        # El resumen se registra y se muestra fuera del log del dock: un kill
        # fallido no puede quedar solo en `logView` (dock cerrado o descargado).
        QgsMessageLog.logMessage(outcome.message, LOG_TAG, level)
        self._push(pushes.get(outcome.level, "pushWarning"), outcome.message)
        self._show_status(outcome.message)

    def _push(self, method, message):
        if self.iface is None:
            return
        try:
            getattr(self.iface.messageBar(), method)(LOG_TAG, message)
        except Exception:  # noqa: BLE001 - la barra nunca debe tumbar el cierre
            pass

    def _open_output(self):
        """Abre el directorio de salida con la aplicación asociada."""
        output = self._last_output or self.outputWidget.filePath().strip()
        if not output or not os.path.isdir(output):
            self._show_status("El directorio de salida todavía no existe.")
            return
        if QDesktopServices.openUrl(QUrl.fromLocalFile(output)):
            return
        msg = f"No se pudo abrir '{output}'."
        QgsMessageLog.logMessage(msg, LOG_TAG, Qgis.Warning)
        self._push("pushWarning", msg)

    # -------------------------------------------------------------- cierre

    def hideEvent(self, event):
        """Cerrado con la X: deja de sondear el log (el task sigue vivo)."""
        self._timer.stop()
        super().hideEvent(event)

    def showEvent(self, event):
        """Reabierto: reanuda el polling y recupera el delta pendiente."""
        super().showEvent(event)
        if self._task is not None:
            self._timer.start()
            self._poll_log()

    def shutdown(self):
        """Cancela (árbol de procesos) y suelta la tarea sin matar su hilo.

        La tarea se retiene en `_ORPHAN_TASKS` y en el guard `_ACTIVE_RUN`, que
        sobrevive al `unload`: reactivar el plugin no lanza un segundo JVM
        mientras muere el primero.
        """
        self._timer.stop()
        if self._feedback is not None:
            self._feedback.cancel()
        task, self._task = self._task, None
        if task is not None:
            _detach_task(self, task)
        self._feedback = None
        if self._config_dialog is not None:
            self._config_dialog.reject()
            self._config_dialog = None
        self.close()
