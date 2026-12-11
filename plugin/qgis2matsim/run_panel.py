"""Dock «Panel de Control MATSim» (F3.1/F3.2).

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
- N7: la carga automática de resultados corre en un `QgsTask`
  (`prepare_simulation_outputs` en el worker + `apply_simulation_outputs` en
  el hilo GUI), nunca bloquea el cierre del dock.
- «Abrir en SimWrapper» sirve la carpeta con `simwrapper_server` y abre el
  visor; el `stop_fn` se guarda en el dock y se apaga en `shutdown()`.
- F3.2: el checkbox «Limpiar carpeta de salida» viaja en
  `RunConfig.clean_output` (el task inyecta `overwriteFiles=
  deleteDirectoryIfExists` en la copia temporal) y, tras un cierre correcto,
  pregunta «¿Quieres ver los resultados?» desde el slot de fin (hilo de UI).
- Memoria: antes de crear el task avisa (heurística declarada, con «¿Lanzar
  igual?») si `-Xmx` queda por debajo de lo estimado para el ``plans`` o por
  encima de la RAM libre; un fallo de cálculo solo se registra y la corrida
  sigue. Al terminar, un fallo OOM-probable llega con diagnóstico y
  sugerencias desde `run_logic.classify_run_end` y queda en `logView`.

El task retiene el `QProcess` en su propio hilo y usa solo la API bloqueante
(`waitForReadyRead`/`waitForFinished`): no hay event loop en el hilo de trabajo.
"""

import os

from qgis.core import (Qgis, QgsApplication, QgsFeedback, QgsMessageLog,
                       QgsSettings, QgsTask)
from qgis.PyQt import uic
from qgis.PyQt.QtCore import QTimer, QUrl
from qgis.PyQt.QtGui import QDesktopServices
from qgis.PyQt.QtWidgets import QDockWidget, QMessageBox, QPlainTextEdit

from .counts_logic import (load_sample_percentage, read_counts_scale_factor,
                           sample_percentage_from_factor,
                           save_sample_percentage)
from .dialogs import ConfigDialog, _detach_task
from .plugin_tasks import TaskHost
from .results_layers import (apply_simulation_outputs,
                             prepare_simulation_outputs, _simulation_crs)
from .run_logic import (RunConfig, available_ram_mb, classify_run_end,
                        estimate_scenario_gb, find_output_links,
                        find_output_network, find_output_trips,
                        load_run_paths, load_toolchain, memory_warnings,
                        save_run_paths, validate_run_inputs)
from .vc_logic import (DEFAULT_SAMPLE_PERCENTAGE, SAMPLE_PERCENTAGES,
                       nearest_sample_percentage)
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


def _task_alive(task) -> bool:
    """True si la tarea sigue en cola o ejecutándose (ni completa ni terminada).

    `QgsTask.isActive()` es False para una tarea EN COLA todavía no arrancada, y
    el guard debe cubrir también ese hueco: entre `addTask` y el primer tick del
    task manager ya hay un `QProcess` reservado. Se prefiere `status()` y se cae
    a `isActive()` para dobles de test sin ese método.
    """
    try:
        status = task.status()
    except (AttributeError, RuntimeError):
        status = None
    if status is not None:
        return status in (QgsTask.Queued, QgsTask.Running)
    try:
        return bool(task.isActive())
    except RuntimeError:  # el objeto C++ ya se destruyó
        return False


def _live_active_run():
    """Tarea registrada que sigue viva (o None). Refresca el pid del guard."""
    task = _ACTIVE_RUN.get("task")
    if task is None:
        return None
    if _task_alive(task):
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


class RunPanel(QDockWidget, FORM_CLASS, TaskHost):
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
        self._memory_notice = ""  # último aviso de memoria mostrado al usuario
        self._timer = QTimer(self)
        self._timer.setInterval(self.LOG_POLL_MS)
        self._timer.timeout.connect(self._poll_log)
        # Cola acotada: una simulación larga no puede crecer sin límite.
        self.logView.setReadOnly(True)
        self.logView.setMaximumBlockCount(self.MAX_LOG_BLOCKS)
        self.logView.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.runConfigWidget.fileChanged.connect(self._on_config_changed)
        self.outputWidget.fileChanged.connect(self._update_controls)
        self._populate_sample_percentage_combo()
        self.samplePercentageCombo.currentIndexChanged.connect(
            self._on_sample_percentage_changed)
        self.configButton.clicked.connect(self._open_config)
        self.runButton.clicked.connect(self._start_run)
        self.cancelButton.clicked.connect(self._cancel_run)
        self.openOutputButton.clicked.connect(self._open_output)
        self.simwrapperButton.clicked.connect(self._open_simwrapper)
        self._restore_settings()
        self._refresh_summary()
        self._update_controls()

    # ------------------------------------------------------------ settings

    def _populate_sample_percentage_combo(self):
        """Opciones del combo de muestra (1 %…100 %, dato = porcentaje)."""
        combo = self.samplePercentageCombo
        combo.blockSignals(True)
        combo.clear()
        for percentage in SAMPLE_PERCENTAGES:
            combo.addItem(f"{percentage:g} %", percentage)
        combo.blockSignals(False)

    def _set_sample_percentage(self, percentage):
        """Muestra `percentage` (ajustado a las opciones) sin persistir."""
        target = nearest_sample_percentage(percentage)
        combo = self.samplePercentageCombo
        index = combo.findData(target)
        if index >= 0:
            combo.blockSignals(True)
            combo.setCurrentIndex(index)
            combo.blockSignals(False)

    def _current_sample_percentage(self) -> float:
        """Porcentaje elegido en el combo (100 % si el combo está vacío)."""
        data = self.samplePercentageCombo.currentData()
        try:
            return float(data)
        except (TypeError, ValueError):
            return DEFAULT_SAMPLE_PERCENTAGE

    def _restore_settings(self):
        """Recupera config.xml/salida y la muestra; sin ellos sugiere el export."""
        self._set_sample_percentage(
            load_sample_percentage(self._settings))
        config, output = load_run_paths(self._settings)
        if config:
            # fileChanged prellena la muestra desde counts.countsScaleFactor.
            self.runConfigWidget.setFilePath(config)
        if output:
            self.outputWidget.setFilePath(output)

    def _on_config_changed(self, *_args):
        """Cambió el config: refresca el estado y prellena la muestra."""
        self._update_controls()
        self._prefill_scale_from_config()

    def _prefill_scale_from_config(self):
        """Muestra del ``counts.countsScaleFactor`` del config, si lo trae.

        Sin el parámetro (o con un config ilegible) se conserva el valor actual:
        nunca se pisa una muestra elegida por el usuario con un default. El
        factor del config se convierte a porcentaje (×10 → 10 %).
        """
        factor = read_counts_scale_factor(
            self.runConfigWidget.filePath().strip())
        if factor is not None:
            self._set_sample_percentage(
                sample_percentage_from_factor(factor))
            self._on_sample_percentage_changed()

    def _on_sample_percentage_changed(self, *_args):
        """Persiste la muestra para «Ver Calibración» y la carga de resultados."""
        save_sample_percentage(self._settings,
                               self._current_sample_percentage())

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
        self.cleanOutputCheck.setEnabled(not running)
        self.configButton.setEnabled(not running)
        self.runButton.setEnabled(not running)
        self.cancelButton.setEnabled(running)
        output = self.outputWidget.filePath().strip()
        self.openOutputButton.setEnabled(
            bool(output) and os.path.isabs(output) and os.path.isdir(output))
        self.simwrapperButton.setEnabled(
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
        Con «Limpiar carpeta de salida» marcado se pide confirmación ANTES de
        crear el task si la carpeta ya tiene contenido (hilo de UI), y antes de
        crear el task se avisa si la memoria JVM parece insuficiente para el
        escenario o mayor que la RAM libre (`_confirm_memory`; heurística, no
        bloquea la corrida).
        """
        if self._task is not None:
            return
        pending = _live_active_run()
        if pending is not None:
            pid = int(_ACTIVE_RUN.get("pid", 0) or 0)
            where = f" (pid {pid})" if pid else ""
            msg = (f"Ya hay una simulación en ejecución o en cola{where}; "
                   "espera a que termine antes de lanzar otra. Si el guard no "
                   "se libera, cancela esa ejecución y vuelve a intentarlo.")
            QgsMessageLog.logMessage(msg, LOG_TAG, Qgis.Warning)
            self._show_status(msg)
            self._push("pushWarning", msg)
            return
        toolchain = load_toolchain(self._settings)
        config_path = self.runConfigWidget.filePath().strip()
        output = self.outputWidget.filePath().strip()
        clean_output = self.cleanOutputCheck.isChecked()
        error = validate_run_inputs(
            toolchain.java, toolchain.jar, toolchain.mainclass,
            toolchain.memory_gb, config_path, output,
            clean_output=clean_output)
        if error:
            self._show_status(error)
            return
        if clean_output and not self._confirm_clean_output(output):
            self._show_status("Ejecución cancelada: no se borra la carpeta "
                              "de salida.")
            return
        if not self._confirm_memory(config_path, toolchain.memory_gb):
            notice = (self._memory_notice or
                      "la memoria configurada no parece suficiente para este "
                      "escenario")
            message = f"Ejecución cancelada: {notice}"
            self._show_status(message)
            QgsMessageLog.logMessage(message, LOG_TAG, Qgis.Warning)
            return
        run_config = RunConfig(
            java=toolchain.java, jar=toolchain.jar,
            mainclass=toolchain.mainclass, memory_gb=toolchain.memory_gb,
            config=config_path, output=output,
            clean_output=clean_output)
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
        self._show_status("Simulación en ejecución (o terminando)… (Cancelar "
                          "mata el árbol de procesos en Windows y solo el "
                          "proceso directo en POSIX)")
        self._update_controls()
        QgsApplication.taskManager().addTask(task)

    def _confirm_clean_output(self, output):
        """Confirma que se puede borrar la carpeta de salida (hilo de UI).

        Con «Limpiar carpeta de salida» MATSim borra el directorio completo: si
        ya tiene contenido se pide confirmación mostrando la ruta ABSOLUTA.
        Devuelve True si se puede arrancar. Un directorio inexistente, vacío o
        ilegible no pregunta: no hay nada que perder y el diálogo extra solo
        estorbaría en el caso normal (primera corrida).
        """
        try:
            if not os.path.isdir(output) or not os.listdir(output):
                return True
        except OSError:
            return True
        question = (f"MATSim borrará TODO el contenido de {output} antes de "
                    "correr. ¿Continuar?")
        try:
            parent = (self.iface.mainWindow() if self.iface is not None
                      else self.window())
            answer = QMessageBox.warning(
                parent, "Limpiar carpeta de salida", question,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
        except Exception as exc:  # noqa: BLE001 - abortar es lo seguro
            QgsMessageLog.logMessage(
                f"No se pudo confirmar el borrado de la salida: {exc}",
                LOG_TAG, Qgis.Critical)
            return False
        return answer == QMessageBox.StandardButton.Yes

    def _confirm_memory(self, config_path, memory_gb):
        """Avisa de memoria JVM insuficiente o por encima de la RAM libre.

        Heurística declarada: `estimate_scenario_gb` cuenta los agentes del
        plans del config y `available_ram_mb` lee la RAM libre con la stdlib
        (sin psutil). Los dos chequeos son independientes: si la estimación
        falla se registra y la RAM libre se consulta igual. Si hay avisos se
        pregunta «¿Lanzar igual?» porque son estimaciones, no medidas; el
        texto del aviso se guarda en `_memory_notice` para que el aborto del
        `_start_run` lo recicle. Se ejecuta en el hilo de UI, antes de crear
        el task, y JAMÁS bloquea una corrida por un fallo de cálculo.
        """
        try:
            estimated_gb, description = estimate_scenario_gb(config_path)
        except Exception as exc:  # noqa: BLE001 - jamás bloquea la ejecución
            QgsMessageLog.logMessage(
                "No se pudo estimar la memoria del escenario "
                f"({type(exc).__name__}).", LOG_TAG, Qgis.Warning)
            estimated_gb, description = None, ""
        # La RAM libre se consulta aunque falle la estimación: son chequeos
        # independientes y un fallo del primero no debe silenciar el segundo.
        try:
            avail_mb = available_ram_mb()
        except Exception as exc:  # noqa: BLE001 - sin dato no hay aviso
            QgsMessageLog.logMessage(
                "No se pudo leer la RAM libre del sistema "
                f"({type(exc).__name__}).", LOG_TAG, Qgis.Warning)
            avail_mb = None
        avisos = memory_warnings(memory_gb, estimated_gb, avail_mb)
        self._memory_notice = ""
        if not avisos:
            return True
        if estimated_gb is None:
            head = "Estimación no disponible"
            head += (f": {description.rstrip('.')}." if description else ".")
        else:
            head = f"Estimación del escenario: {description}"
        if avail_mb is None:
            libre = "RAM libre: desconocida en esta plataforma."
        else:
            libre = f"RAM libre del sistema: {avail_mb} MB."
        detail = "\n".join(f"- {avisos_texto}" for avisos_texto in avisos)
        question = (f"{head}\n{libre}\n\n{detail}\n\n"
                    "¿Lanzar la simulación igual?")
        self._memory_notice = " ".join(avisos)
        QgsMessageLog.logMessage(
            f"{head} {libre} {self._memory_notice}", LOG_TAG, Qgis.Warning)
        try:
            parent = (self.iface.mainWindow() if self.iface is not None
                      else self.window())
            answer = QMessageBox.warning(
                parent, "Memoria de la simulación", question,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
        except Exception as exc:  # noqa: BLE001 - un diálogo no bloquea la corrida
            QgsMessageLog.logMessage(
                f"No se pudo preguntar por la memoria del escenario: {exc}",
                LOG_TAG, Qgis.Warning)
            return True
        return answer == QMessageBox.StandardButton.Yes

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
            exit_status=getattr(task, "exit_status", ""),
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
        if outcome.kind == "ok":
            self._offer_results(self._last_output)

    def _offer_results(self, output_dir):
        """F3.2 + F3.3: tras un cierre correcto, carga resultados y ofrece abrir carpeta.

        Se ejecuta en el hilo de UI (slot de `taskCompleted`/`taskTerminated`),
        nunca en el hilo del task: `iface` y los diálogos son objetos del GUI.
        Cancelada o fallida no pregunta nada (basta el `statusLabel`); un
        directorio inexistente tampoco, porque no hay nada que abrir.
        """
        if not output_dir or not os.path.isdir(output_dir):
            return

        # F3.3/N7: la lectura de los output_* va a un QgsTask y las capas se
        # crean en `apply_simulation_outputs` al volver al hilo GUI. El cierre
        # del dock nunca espera a la descompresión/parseo.
        self._load_results_async(output_dir)

        try:
            parent = (self.iface.mainWindow() if self.iface is not None
                      else self.window())
            answer = QMessageBox.question(
                parent, "Simulación completada",
                "Simulación completada. ¿Quieres ver los resultados?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
        except Exception as exc:  # noqa: BLE001 - un diálogo no tumba el cierre
            QgsMessageLog.logMessage(
                f"No se pudo preguntar por los resultados: {exc}", LOG_TAG,
                Qgis.Warning)
            return
        if answer == QMessageBox.StandardButton.Yes:
            self._open_output()

    def _load_results_async(self, output_dir):
        """Carga los ``output_*`` en background y crea las capas en el GUI.

        Mismo contrato que `ResultsActions`: `prepare_simulation_outputs`
        (solo I/O y cálculo) corre en el worker; `apply_simulation_outputs`
        (capas, simbología, registro) corre en ``done``. Un fallo no rompe el
        cierre del dock: se avisa en la barra y en el log.
        """
        try:
            if not (find_output_network(output_dir)
                    or find_output_links(output_dir)
                    or find_output_trips(output_dir)):
                return
            crs = _simulation_crs(self.iface)
            crs_authid = crs.authid()
            # La muestra se captura aquí (hilo GUI): el worker solo recibe
            # el float, nunca toca el combo.
            sample_percentage = self._current_sample_percentage()

            def work():
                return prepare_simulation_outputs(
                    output_dir, crs_authid,
                    sample_percentage=sample_percentage)

            def done(result):
                prepared, _prepare_warnings = result
                loaded, warnings = apply_simulation_outputs(
                    prepared, self.iface)
                for warning in warnings:
                    self._push("pushWarning", warning)
                if loaded:
                    message = (f"Resultados cargados: {len(loaded)} capa(s)")
                    QgsMessageLog.logMessage(message, LOG_TAG, Qgis.Success)
                    self._push("pushSuccess", message)

            def fail(exc):
                message = f"No se pudieron cargar los resultados: {exc}"
                QgsMessageLog.logMessage(message, LOG_TAG, Qgis.Warning)
                self._push("pushWarning", message)

            self._run_background("Cargando resultados MATSim", work, done, fail)
        except Exception as exc:  # noqa: BLE001 - nunca tumbar el cierre
            QgsMessageLog.logMessage(
                f"No se pudo lanzar la carga de resultados: {exc}", LOG_TAG,
                Qgis.Warning)

    def _open_simwrapper(self):
        """«Abrir en SimWrapper»: YAML + servidor local de la salida actual."""
        output = self._last_output or self.outputWidget.filePath().strip()
        if not output or not os.path.isdir(output):
            self._show_status("El directorio de salida todavía no existe.")
            return
        self._stop_simwrapper()
        try:
            from .simwrapper_actions import open_simwrapper

            ok, message, _port, stop = open_simwrapper(output)
            if not ok:
                self._push("pushWarning", message)
                return
            self._simwrapper_stop = stop
            self._push("pushSuccess", message)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot
            message = f"No se pudo abrir la salida en SimWrapper: {exc}"
            QgsMessageLog.logMessage(message, LOG_TAG, Qgis.Warning)
            self._push("pushWarning", message)

    def _stop_simwrapper(self):
        """Apaga el servidor abierto por el dock (idempotente)."""
        stop, self._simwrapper_stop = getattr(self, "_simwrapper_stop", None), None
        if stop is None:
            return
        try:
            stop()
        except Exception:  # noqa: BLE001 - nunca romper el cierre
            pass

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
        self._stop_simwrapper()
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
