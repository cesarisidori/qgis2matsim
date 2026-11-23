"""Tareas en segundo plano del plugin QGIS2MATSim.

Regla dura: `run()` se ejecuta en un hilo de trabajo y NO puede tocar `iface`,
`QgsProject` ni widgets (provoca segfaults). Aquí solo se llama a la lógica pura
de `import_logic`/`export_logic` y se actualiza el progreso de la propia tarea;
la carga de capas, la tabla de resultados y los mensajes al usuario ocurren en
el hilo GUI al recibir las señales.
"""

import collections
import logging
import os
import threading
import time
import traceback

from qgis.core import Qgis, QgsMessageLog, QgsTask
from qgis.PyQt.QtCore import QProcess

from .export_logic import do_export
from .import_logic import (_do_import, estimated_xml_bytes, gpkg_row_counts,
                           scenario_xml_bytes, scenario_xml_files)
from .run_logic import (RunConfigError, build_command, compat_fix_config,
                        ensure_simwrapper_viz, format_command,
                        inject_output_dir, kill_process_tree, oom_diagnosis)
from .validate_logic import revalidate

LOG_TAG = "QGIS2MATSim"

#: Líneas que retiene el worker. El dock pinta como mucho 5000 bloques; el
#: deque acota la memoria de una simulación larga (MATSim escribe mucho) y las
#: líneas descartadas se cuentan aparte para avisar en el log.
LOG_MAX_LINES = 10000

#: Aviso que se escribe al cancelar fuera de Windows (contrato POSIX).
POSIX_KILL_NOTE = (
    "[cancelación] POSIX: se mata solo el proceso directo (SIGKILL); el árbol "
    "completo (taskkill /T) es exclusivo de Windows, así que los hijos de la "
    "JVM pueden sobrevivir.")

#: Log de importación, junto al GPKG destino (append, con timestamp).
IMPORT_LOG_NAME = "qgis2matsim_import.log"


class _QgsMessageLogHandler(logging.Handler):
    """Espeja los registros a QgsMessageLog (seguro desde el hilo de trabajo)."""

    def emit(self, record):
        # Un fallo al formatear o publicar el registro no puede escapar del
        # handler (rompería `run()` y el contrato de que nunca lanza).
        try:
            if record.levelno >= logging.ERROR:
                level = Qgis.Critical
            elif record.levelno >= logging.WARNING:
                level = Qgis.Warning
            else:
                level = Qgis.Info
            QgsMessageLog.logMessage(self.format(record), LOG_TAG, level)
        except Exception:  # noqa: BLE001 - logging nunca propaga
            self.handleError(record)


def _import_logger(gpkg_path):
    """Logger de la importación: archivo junto al GPKG + QgsMessageLog.

    Devuelve ``(logger, log_path, handlers)``. Es una instancia propia (sin
    estado global compartido entre ejecuciones) y el llamador cierra los
    handlers en ``finally``: en Windows un archivo abierto no se puede
    reemplazar al reimportar sobre el mismo GPKG. Si el directorio no es
    escribible queda solo el espejo a QgsMessageLog.
    """
    logger = logging.Logger("qgis2matsim.import")
    logger.setLevel(logging.INFO)
    handlers = [_QgsMessageLogHandler()]
    directory = os.path.dirname(os.path.abspath(gpkg_path)) or os.getcwd()
    log_path = os.path.join(directory, IMPORT_LOG_NAME)
    try:
        file_handler = logging.FileHandler(log_path, mode="a", encoding="utf-8")
    except OSError as exc:
        logger.addHandler(handlers[0])
        logger.warning("No se pudo abrir el log '%s': %s", log_path, exc)
        return logger, log_path, handlers
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    handlers.append(file_handler)
    for handler in handlers:
        logger.addHandler(handler)
    logger.info("Log de importación: %s", log_path)
    return logger, log_path, handlers


def _close_logger(logger, handlers):
    """Cierra y desengancha los handlers (liberación del archivo de log)."""
    for handler in handlers:
        logger.removeHandler(handler)
        handler.close()


def _cancel_requested(task, feedback) -> bool:
    """Cancelación pedida por el task manager o por el `QgsFeedback` del diálogo."""
    return task.isCanceled() or (feedback is not None and feedback.isCanceled())


class ImportScenarioTask(QgsTask):
    """Importa un escenario MATSim a GeoPackage con matsimkit.

    `matsimkit` se importa de forma perezosa dentro de `run()` (vía
    `import_logic._do_import`): el plugin arranca aunque falte la dependencia y
    el error se explica en la barra de mensajes.

    Cancelación: `Scenario.load` no expone callback de progreso ni de
    cancelación, así que la cancelación solo se atiende antes de empezar. Si el
    usuario cancela con la carga en marcha, el trabajo termina igualmente y
    `finished_ok` refleja el resultado real para que el diálogo decida qué
    mostrar (nunca se mata el hilo a mitad de escritura del GPKG).

    Cada ejecución deja un rastro en ``qgis2matsim_import.log`` (junto al
    GPKG destino, append con timestamp) además de en `QgsMessageLog`: inicio
    con rutas y tamaños, fin con segundos y filas, y traceback completo ante
    cualquier fallo.
    """

    def __init__(self, scenario_dir, crs, gpkg_path, overwrite, feedback=None,
                 pop_limit=None):
        super().__init__("Importar escenario MATSim", QgsTask.CanCancel)
        self.scenario_dir = scenario_dir
        self.crs = crs
        self.gpkg_path = gpkg_path
        self.overwrite = overwrite
        self.feedback = feedback  # QgsFeedback opcional del diálogo
        # Mitigación real del pico de parseo (None = todas las personas).
        self.pop_limit = pop_limit
        self.layers = ()
        self.result_msg = ""
        self.error_msg = ""
        self.finished_ok = None  # None: no llegó a ejecutarse (cancelada antes)

    def run(self):  # noqa: D401 - contrato de QgsTask
        """Trabajo de matsimkit; hilo de trabajo, sin GUI. Nunca lanza.

        Registra inicio (rutas y tamaños), fin (segundos y filas) y, ante
        cualquier fallo, el traceback completo en QgsMessageLog y en
        ``qgis2matsim_import.log`` (append, junto al GPKG destino).
        """
        # Respaldo antes de abrir el log: si `_import_logger` falla, el
        # `except` de abajo necesita un logger vivo y `finished_ok` no puede
        # quedarse en None (contrato con el diálogo).
        logger = logging.getLogger(__name__)
        handlers = []
        started = time.monotonic()
        try:
            logger, _log_path, handlers = _import_logger(self.gpkg_path)
            if _cancel_requested(self, self.feedback):
                logger.info("Importación cancelada antes de empezar.")
                return False
            files = scenario_xml_files(self.scenario_dir)
            total = scenario_xml_bytes(self.scenario_dir)
            logger.info(
                "Inicio importación: escenario=%s (%d XML, %.2f MB "
                "descomprimidos estimados) gpkg=%s crs=%s overwrite=%s "
                "pop_limit=%s", self.scenario_dir, len(files),
                total / (1024 * 1024), self.gpkg_path,
                self.crs or "sin confirmar", bool(self.overwrite),
                self.pop_limit if self.pop_limit is not None else "sin límite")
            for name, size in files:
                logger.info("  %s: %.2f MB (estimado descomprimido)",
                            name, estimated_xml_bytes(name, size) / (1024 * 1024))
            self.setProgress(0)
            ok, msg, layers = _do_import(
                self.scenario_dir, self.crs, self.gpkg_path,
                overwrite=self.overwrite, progress=self.setProgress,
                on_error=logger.error, pop_limit=self.pop_limit)
            elapsed = time.monotonic() - started
            self.finished_ok = bool(ok)
            if ok:
                self.layers = tuple(layers)
                self.result_msg = msg
                self.setProgress(100)
                counts = gpkg_row_counts(self.gpkg_path)
                detail = (" filas: " + ", ".join(
                    f"{table}={rows}" for table, rows in counts.items())
                    if counts else "")
                logger.info("Fin importación en %.2fs: %s%s", elapsed, msg, detail)
            else:
                self.error_msg = msg
                logger.error("Fin con error en %.2fs: %s", elapsed, msg)
            return bool(ok)
        except Exception as exc:  # noqa: BLE001 - QgsTask.run nunca propaga
            detail = traceback.format_exc()
            self.finished_ok = False
            self.error_msg = f"Error inesperado en la importación: {exc}"
            logger.error("%s\n%s", self.error_msg, detail)
            return False
        finally:
            _close_logger(logger, handlers)


class ExportScenarioTask(QgsTask):
    """Exporta el escenario del GPKG de sesión con matsimkit.

    `run()` solo hace E/S (vía `export_logic.do_export`): no toca `iface`,
    `QgsProject` ni widgets, y matsimkit se importa de forma perezosa dentro de
    `do_export`. La tabla de `export.json` la pinta el diálogo al recibir
    `taskCompleted`/`taskTerminated`.

    Cancelación: `Scenario.load`/`export` no ofrecen puntos de interrupción, así
    que la cancelación solo se atiende antes de arrancar; con el trabajo en
    marcha, `finished_ok` refleja el resultado real y el diálogo decide qué
    mostrar (nunca se mata el hilo a mitad de escritura).
    """

    def __init__(self, gpkg_path, out_dir, formats=None, overwrite=False, feedback=None):
        super().__init__("Exportar escenario MATSim", QgsTask.CanCancel)
        self.gpkg_path = gpkg_path
        self.out_dir = out_dir
        self.formats = list(formats) if formats else None
        self.overwrite = overwrite
        self.feedback = feedback  # QgsFeedback opcional del diálogo
        self.summary = None
        self.result_msg = ""
        self.error_msg = ""
        self.finished_ok = None  # None: no llegó a ejecutarse (cancelada antes)

    def run(self):  # noqa: D401 - contrato de QgsTask
        """Trabajo de matsimkit; hilo de trabajo, sin GUI. Nunca lanza."""
        try:
            if _cancel_requested(self, self.feedback):
                return False
            self.setProgress(0)
            ok, msg, summary = do_export(
                self.gpkg_path, self.out_dir, formats=self.formats,
                overwrite=self.overwrite, progress=self.setProgress)
            self.finished_ok = bool(ok)
            if ok:
                self.summary = summary
                self.result_msg = msg
                self.setProgress(100)
            else:
                self.error_msg = msg
            return bool(ok)
        except Exception as exc:  # noqa: BLE001 - QgsTask.run nunca propaga
            self.finished_ok = False
            self.error_msg = f"Error inesperado en la exportación: {exc}"
            QgsMessageLog.logMessage(self.error_msg, LOG_TAG, Qgis.Critical)
            return False


class ValidationTask(QgsTask):
    """Revalida el escenario del GPKG y persiste los findings (F2.3).

    `run()` solo llama a `validate_logic.revalidate` (E/S + reglas, sin GUI) y
    actualiza el progreso de la propia tarea; el panel pinta la tabla y los
    mensajes al recibir `taskCompleted`/`taskTerminated`. matsimkit se importa
    de forma perezosa dentro de `revalidate`, así que el panel arranca aunque
    falte la dependencia.

    Cancelación: `Scenario.load`/`run_rules` no ofrecen puntos de interrupción,
    así que solo se atiende antes de arrancar y en el bucle de espera; nunca se
    mata el hilo a mitad de la escritura de `mk_findings`.

    Timeout: `revalidate` corre en un hilo trabajador propio y `run()` lo
    espera en pasos de 0.5 s hasta `timeout_s` (default 300). Si no termina —
    GPKG bloqueado, escenario enorme, disco lento — la tarea aborta y libera
    el panel con mensaje accionable en vez de dejar QGIS esperando; el hilo
    huérfano no se puede matar (los hilos de Python no se cancelan) pero la
    cancelación se pide y se registra.
    """

    #: Timeout por defecto (segundos); el panel lo lee de QgsSettings.
    DEFAULT_TIMEOUT_S = 300

    def __init__(self, gpkg_path, overrides=None, feedback=None,
                 timeout_s: int | None = None):
        super().__init__("Validar escenario MATSim", QgsTask.CanCancel)
        self.gpkg_path = gpkg_path
        self.overrides = overrides
        self.feedback = feedback  # QgsFeedback opcional del panel
        # None = sin límite (sin timeout)
        self.timeout_s = int(timeout_s) if timeout_s is not None else None
        self.findings = []
        self.summary = None
        self.result_msg = ""
        self.error_msg = ""
        self.finished_ok = None  # None: no llegó a ejecutarse (cancelada antes)

    def run(self):  # noqa: D401 - contrato de QgsTask
        """Trabajo de matsimkit; hilo de trabajo, sin GUI. Nunca lanza."""
        try:
            if _cancel_requested(self, self.feedback):
                return False
            self.setProgress(0)
            outcome: dict = {}

            def _work():
                try:
                    outcome["result"] = revalidate(
                        self.gpkg_path, overrides=self.overrides,
                        progress=self.setProgress)
                except Exception as exc:  # noqa: BLE001 - el hilo no propaga
                    outcome["error"] = exc

            worker = threading.Thread(target=_work, name="qgis2matsim-revalidate",
                                      daemon=True)
            worker.start()
            # None = sin deadline (sin timeout)
            deadline = time.monotonic() + self.timeout_s if self.timeout_s is not None else None
            while True:
                worker.join(0.5)
                if not worker.is_alive():
                    break
                if _cancel_requested(self, self.feedback):
                    # Pedido de cancelación mientras espera: soltar el panel.
                    self.feedback = None  # ya no hay panel que libere
                    self.finished_ok = False
                    self.error_msg = "Revalidación cancelada por el usuario."
                    return False
                if deadline is not None and time.monotonic() > deadline:
                    if self.feedback is not None:
                        self.feedback.cancel()
                    self.finished_ok = False
                    self.error_msg = (
                        f"La revalidación no terminó en {self.timeout_s} s y se "
                        "abortó la espera. Causas típicas: el GPKG está "
                        "bloqueado por otra aplicación (cierra las capas "
                        "abiertas del GPKG en QGIS y reintenta) o el escenario "
                        "de origen es muy grande. El log puede tener el "
                        "detalle del hilo interno.")
                    QgsMessageLog.logMessage(
                        f"timeout de revalidación ({self.timeout_s} s): "
                        f"gpkg='{self.gpkg_path}'; el hilo de trabajo queda "
                        "huérfano hasta que su E/S termine", LOG_TAG,
                        Qgis.Critical)
                    return False

            if "error" in outcome:
                raise outcome["error"]
            ok, msg, summary = outcome["result"]
            self.finished_ok = bool(ok)
            if ok:
                self.summary = summary
                self.findings = list((summary or {}).get("findings") or [])
                self.result_msg = msg
            else:
                self.error_msg = msg
            return bool(ok)
        except Exception as exc:  # noqa: BLE001 - QgsTask.run nunca propaga
            self.finished_ok = False
            self.error_msg = f"Error inesperado en la validación: {exc}"
            QgsMessageLog.logMessage(self.error_msg, LOG_TAG, Qgis.Critical)
            return False


class RunSimulationTask(QgsTask):
    """Ejecuta el motor MATSim con `QProcess` dentro del hilo del task (F3.1).

    El `QProcess` se crea DENTRO de `run()` y sin parent: vive en el hilo de
    trabajo, que no tiene event loop, así que se usa la API bloqueante
    (`waitForReadyRead`/`waitForFinished` con timeout corto) y se vuelca la
    salida a `log_lines`. Nada de señales propias ni de widgets: el dock lee el
    delta por polling desde el hilo GUI con `log_since`.

    `log_lines` es un `deque(maxlen=LOG_MAX_LINES)` con un contador absoluto
    (`log_total`) y otro de líneas descartadas (`log_dropped`); la primera
    línea es el comando exacto y la última resume exit code y duración.

    Recibe un `run_logic.RunConfig` (no un argv ya armado): dentro del hilo
    aplica los fixes de compatibilidad en una copia temporal del config
    (`run_logic.compat_fix_config`: `controler`→`controller` y modos
    teleportados fuera de `networkModes`, cada cambio en una línea `[compat]`),
    inyecta `outputDirectory` reescribiendo ESA copia
    (`run_logic.inject_output_dir(..., source_is_temp=True)`), construye el
    comando con ella y la borra siempre en `finally`. Si un fix de
    compatibilidad no verifica, el task no arranca Java. El config original
    nunca se escribe; el dock puede leer `patched_config_path` y `command` para
    el log.

    F3.2: `RunConfig.clean_output` (checkbox «Limpiar carpeta de salida») llega
    a `inject_output_dir`, que con ``True`` fuerza
    `controller.overwriteFiles="deleteDirectoryIfExists"` en la copia temporal.
    Tras un cierre con exit code 0 se deja además un
    `viz-links-qgis2matsim.yaml` mínimo para SimWrapper
    (`run_logic.ensure_simwrapper_viz`, línea `[viz]` en el log); ese fallo
    nunca cambia el resultado de la simulación.

    Cancelación: contrato de `run_logic.kill_process_tree` (Windows: árbol
    completo con `taskkill /T /F`; POSIX: solo el proceso directo). Si el kill
    no se confirma, `kill_failed` queda a True; si el proceso sobrevive,
    `orphan_pid` guarda su pid. El dock reporta ambos en la barra de mensajes,
    no solo en el log. `finally` garantiza que no quede un Java vivo al volver
    del hilo.
    """

    POLL_MS = 200
    START_TIMEOUT_MS = 10000
    KILL_WAIT_MS = 5000

    def __init__(self, run_config, feedback=None):
        super().__init__("Ejecutar simulación MATSim", QgsTask.CanCancel)
        self.run_config = run_config
        self.output_dir = run_config.output
        self.feedback = feedback  # QgsFeedback opcional del dock
        self.command = []       # argv efectivo (config temporal inyectado)
        self.patched_config_path = ""  # copia temporal; se borra en `finally`
        self.log_lines = collections.deque(maxlen=LOG_MAX_LINES)
        self.log_total = 0     # líneas producidas (absoluto, nunca se recorta)
        self.log_dropped = 0   # líneas descartadas al llenar el deque
        self._log_lock = threading.Lock()
        self.exit_code = None
        self.exit_status = ""
        self.duration_s = 0.0
        self.killed = False
        self.error_msg = ""
        self.finished_ok = None  # None: no llegó a ejecutarse
        self.pid = 0            # pid del proceso (para el guard de ejecución)
        self.orphan_pid = 0     # pid que sobrevivió al kill (0: ninguno)
        self.kill_failed = False  # True: el kill no se pudo confirmar
        self._pending = ""
        self._process = None

    # ------------------------------------------------------------- log

    def _append_line(self, text):
        """Añade una línea al deque acotado (seguro desde el hilo de trabajo)."""
        line = str(text)
        with self._log_lock:
            if len(self.log_lines) == LOG_MAX_LINES:
                self.log_dropped += 1
            self.log_lines.append(line)
            self.log_total += 1

    def log_since(self, index):
        """Delta del log desde `index` (absoluto) para el hilo GUI.

        Devuelve ``(chunk, next_index, skipped)``. `skipped` cuenta las líneas
        que el deque ya descartó antes de que el GUI las leyera (simulación que
        escribe más rápido que el polling de 250 ms). Se copia el deque bajo
        el lock: iterarlo mientras el worker escribe lanzaría
        ``RuntimeError: deque mutated during iteration``.
        """
        with self._log_lock:
            total = self.log_total
            lines = list(self.log_lines)
        if index is None or index < 0:
            index = 0
        first = total - len(lines)  # índice absoluto de `lines[0]`
        if index > total:
            index = total
        if index < first:
            skipped = first - index
            index = first
        else:
            skipped = 0
        chunk = lines[index - first:]
        return chunk, total, skipped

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

    # --------------------------------------------------- ciclo de proceso

    def run(self):  # noqa: D401 - contrato de QgsTask
        """Ejecuta Java; hilo de trabajo, sin GUI. Nunca lanza."""
        process = None
        try:
            if _cancel_requested(self, self.feedback):
                self.finished_ok = False
                self.error_msg = "Ejecución cancelada antes de arrancar."
                self._append_line(f"[cancelación] {self.error_msg}")
                return False
            # Segunda barrera (la primera es el dock): una tarea construida por
            # otra vía tampoco arranca con la salida dentro del escenario
            # cuando `clean_output` haría que MATSim lo borrase.
            error = self.run_config.validate()
            if error:
                self.finished_ok = False
                self.error_msg = error
                self._append_line(f"[error] {error}")
                return False
            ok, message, changes, compat_path = compat_fix_config(
                self.run_config.config)
            if not ok:
                self.finished_ok = False
                self.error_msg = message
                self._append_line(f"[error] {message}")
                return False
            # La copia de compatibilidad es el único temporal: `inject_output_dir`
            # la reescribe en el sitio (source_is_temp) en vez de duplicarla.
            # Se registra ya para que el `finally` la borre también si la
            # inyección falla antes de escribir.
            self.patched_config_path = compat_path
            for change in changes:
                self._append_line(f"[compat] {change}")
            ok, message, patched = inject_output_dir(
                compat_path, self.output_dir, source_is_temp=True,
                clean_output=bool(self.run_config.clean_output))
            if not ok:
                self.finished_ok = False
                self.error_msg = message
                self._append_line(f"[error] {message}")
                return False
            self.patched_config_path = patched
            self._append_line(f"[config] {message}")
            # El directorio se crea solo cuando la copia temporal ya está
            # validada: un config rechazado no debe dejar carpetas en disco.
            try:
                os.makedirs(self.output_dir, exist_ok=True)
            except OSError as exc:
                self.finished_ok = False
                self.error_msg = f"No se pudo crear la salida '{self.output_dir}': {exc}"
                self._append_line(f"[error] {self.error_msg}")
                return False
            try:
                self.command = build_command(
                    self.run_config.java, self.run_config.jar,
                    self.run_config.mainclass, self.run_config.memory_gb,
                    patched, self.output_dir)
            except RunConfigError as exc:
                self.finished_ok = False
                self.error_msg = str(exc)
                self._append_line(f"[error] {exc}")
                return False
            self.setProgress(0)
            self._append_line(f"$ {format_command(self.command)}")
            self._append_line(f"Salida: {self.output_dir}")

            process = QProcess()  # sin parent: pertenece a este hilo
            self._process = process
            process.setProcessChannelMode(QProcess.MergedChannels)
            process.start(self.command[0], self.command[1:])
            if not process.waitForStarted(self.START_TIMEOUT_MS):
                self.finished_ok = False
                self.error_msg = (f"No se pudo arrancar Java: "
                                  f"{process.errorString()}")
                self._append_line(f"[error] {self.error_msg}")
                return False
            try:
                self.pid = int(process.processId() or 0)
            except (TypeError, ValueError):
                self.pid = 0

            started = time.monotonic()
            while process.state() != QProcess.NotRunning:
                if _cancel_requested(self, self.feedback):
                    self._kill_tree(process)
                    break
                process.waitForReadyRead(self.POLL_MS)
                self._drain(process)
                if process.state() == QProcess.NotRunning:
                    break
                process.waitForFinished(self.POLL_MS)
            self._drain(process)
            self._flush_pending()
            self.duration_s = round(time.monotonic() - started, 1)
            self.exit_code = process.exitCode()
            self.exit_status = ("normal" if process.exitStatus() == QProcess.NormalExit
                                else "crash")
            finished_ok = self._report_end()
            if finished_ok:
                self._write_simwrapper_viz()
            return finished_ok
        except Exception as exc:  # noqa: BLE001 - QgsTask.run nunca propaga
            self.finished_ok = False
            self.error_msg = f"Error inesperado al ejecutar MATSim: {exc}"
            self._append_line(f"[error] {self.error_msg}")
            QgsMessageLog.logMessage(self.error_msg, LOG_TAG, Qgis.Critical)
            return False
        finally:
            self._finalize(process)

    def _finalize(self, process):
        """`finally` de `run`: limpia el proceso y borra la copia; NUNCA propaga.

        `_cleanup_process` toca `QProcess`/`ctypes` y puede lanzar (`RuntimeError`
        por un objeto C++ ya destruido, fallo de `ctypes`): el contrato «`run`
        nunca lanza» exige aislarlo. El borrado del temporal va en un `finally`
        interno para que un fallo de la limpieza no deje la copia en disco, y
        él mismo se protege: un borrado imposible se registra y no se propaga.
        """
        try:
            self._cleanup_process(process)
        except Exception as exc:  # noqa: BLE001 - el finally nunca propaga
            message = f"No se pudo terminar el proceso MATSim: {exc}"
            self._append_line(f"[limpieza] {message}")
            QgsMessageLog.logMessage(message, LOG_TAG, Qgis.Critical)
        finally:
            self._process = None
            try:
                self._remove_patched_config()
            except Exception as exc:  # noqa: BLE001 - el finally nunca propaga
                self._append_line(f"[temp] temporal no eliminado: {exc}")
                QgsMessageLog.logMessage(
                    f"Temporal del config no eliminado: {exc}", LOG_TAG,
                    Qgis.Critical)

    def _report_end(self):
        """Traduce el final del proceso a resultado y deja el resumen en el log."""
        if self.killed:
            self.finished_ok = False
            self.error_msg = f"Ejecución cancelada tras {self.duration_s} s."
            self._append_line(f"[cancelación] {self.error_msg}")
            return False
        if self.exit_code == 0:
            self.finished_ok = True
            self._append_line(
                f"[fin] exit code 0 ({self.exit_status}) en {self.duration_s} s.")
            return True
        self.finished_ok = False
        self.error_msg = (f"MATSim terminó con exit code {self.exit_code} "
                          f"({self.exit_status}) en {self.duration_s} s.")
        self._append_line(f"[error] {self.error_msg}")
        # Mismo diagnóstico que `classify_run_end` muestra al usuario, pero
        # persistido en el log del dock para que sobreviva al cierre del panel.
        diagnosis = oom_diagnosis(self.exit_code, self.exit_status,
                                  windows=os.name == "nt")
        if diagnosis:
            self._append_line(f"[OOM] {diagnosis}")
        return False

    def _write_simwrapper_viz(self):
        """F3.2: deja un `viz-links-qgis2matsim.yaml` mínimo si hay red.

        Corre en el hilo del task (lógica pura, sin Qt) justo después de un
        cierre con exit code 0: la red de MATSim ya está en disco. El YAML solo
        usa campos verificados contra SimWrapper (`network`, `title`,
        `description`); sin `*output_network.xml*` no se escribe nada y el
        motivo queda en el log como información (`Qgis.Info`), no como
        warning: una corrida sin red guardada es legítima. Un fallo real de
        escritura sí es warning, y nunca cambia el resultado de la simulación.
        """
        ok = False
        try:
            ok, message, _path = ensure_simwrapper_viz(self.output_dir)
        except Exception as exc:  # noqa: BLE001 - el viz no puede tumbar el final
            message = f"No se pudo generar el viz de SimWrapper: {exc}"
        self._append_line(f"[viz] {message}")
        if ok is None:
            QgsMessageLog.logMessage(message, LOG_TAG, Qgis.Info)
        elif not ok:
            QgsMessageLog.logMessage(message, LOG_TAG, Qgis.Warning)

    def _remove_patched_config(self):
        """`finally`: borra la copia temporal; el config original es intocable."""
        path = self.patched_config_path
        if not path:
            return
        original = os.path.abspath(self.run_config.config or "")
        if os.path.normcase(os.path.abspath(path)) == os.path.normcase(original):
            self._append_line(
                "[temp] ALERTA: la copia temporal coincide con el config "
                "original; no se borra.")
            return
        try:
            os.remove(path)
        except FileNotFoundError:
            self._append_line(f"[temp] la copia temporal ya no existe: {path}")
            return
        except OSError as exc:
            self._append_line(
                f"[temp] temporal no eliminado ({path}): {exc}")
            return
        self._append_line(f"[temp] copia temporal eliminada: {path}")

    # ------------------------------------------------------- cancelación

    def _kill_tree(self, process):
        """Mata el proceso (árbol solo en Windows) y registra lo no confirmado."""
        self.killed = True
        try:
            pid = int(process.processId() or 0)
        except (TypeError, ValueError):
            pid = 0
        if os.name != "nt":
            self._append_line(POSIX_KILL_NOTE)
        if pid <= 0:
            # Sin pid solo se puede matar el hijo directo de QProcess: el árbol
            # no está confirmado y el resumen no debe afirmar lo contrario.
            self.kill_failed = True
            self._append_line(
                "[cancelación] no hay pid del proceso; se termina QProcess "
                "directamente (puede quedar algún hijo vivo).")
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
        # `waitForFinished` False no implica «sigue vivo»: el proceso pudo
        # terminar justo antes del timeout. Se confirma con `state()`.
        if (not process.waitForFinished(self.KILL_WAIT_MS)
                and process.state() != QProcess.NotRunning):
            self._append_line(
                f"[cancelación] ALERTA: el proceso (pid {pid}) sigue vivo "
                f"tras el kill; se reintenta kill() y, si persiste, se "
                "reporta el pid huérfano.")
            process.kill()
            process.waitForFinished(1000)
        if process.state() != QProcess.NotRunning:
            self.kill_failed = True
            if pid > 0:
                self.orphan_pid = pid
            self._append_line(
                f"[cancelación] ALERTA: pid huérfano {pid or '(desconocido)'} "
                "sin confirmar; QProcess sigue en ejecución tras el segundo "
                "kill.")

    def _cleanup_process(self, process):
        """`finally`: nunca dejar un Java vivo al volver del hilo."""
        if process is None:
            return
        if process.state() == QProcess.NotRunning:
            return
        try:
            pid = int(process.processId() or 0)
        except (TypeError, ValueError):
            pid = 0
        if pid > 0:
            ok, detail = kill_process_tree(pid)
            if not ok:
                self.kill_failed = True
            if ok:
                label = ("árbol terminado" if os.name == "nt"
                         else "proceso directo terminado")
            else:
                label = "kill falló"
            self._append_line(f"[limpieza] {label}: {detail}")
        if (not process.waitForFinished(2000)
                and process.state() != QProcess.NotRunning):
            process.kill()
            process.waitForFinished(1000)
        if process.state() != QProcess.NotRunning:
            self.kill_failed = True
            if pid > 0:
                self.orphan_pid = pid
            self._append_line(
                f"[limpieza] ALERTA: pid huérfano {pid or '(desconocido)'} "
                "sigue vivo al salir del task.")
