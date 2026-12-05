"""Acción «Importar red desde OSM…» (Hito 6.2): tarea y mixin del plugin.

Flujo:

1. `OsmImportActions._open_osm_import` abre `osm_dialog.OsmImportDialog`, que
   valida dependencias (java+jar o netconvert) antes de habilitar la ejecución.
2. El diálogo lanza `OsmConvertTask` (este módulo). El `QProcess` se crea
   DENTRO de ``run()``, igual que `tasks.RunSimulationTask`: hilo de trabajo,
   API bloqueante (`waitForReadyRead`/`waitForFinished`) y cancelación por pid
   con `run_logic.kill_process_tree` (árbol completo solo en Windows).
3. Al terminar con `network.xml`, el diálogo expone `import_target` y el
   mixin precarga el `ImportDialog` existente (misma carpeta de escenario y
   CRS) llamando al slot `_open_import_dialog` del host. No se duplica el
   pipeline de importación: `ImportScenarioTask` → `Scenario.load` carga el
   GPKG y sus capas, y `transitSchedule.xml` queda disponible como en
   cualquier importación normal.

``run()`` solo hace E/S y parseo: nunca toca `iface`/`QgsProject` ni widgets.
Los logs viajan al diálogo por la señal `log_line` (conexión queued de Qt al
hilo GUI) y se conservan en `log_lines` para los tests y el resumen.

La UI no depende de este módulo para las prohibiciones del hito: aquí no se
tocan `mainPlugin.py`, `dialogs.py`, `runner.py` ni `tasks.py`.
"""

from __future__ import annotations

import collections
import os
import threading
import time
import traceback

from qgis.core import Qgis, QgsMessageLog, QgsSettings, QgsTask
from qgis.PyQt.QtCore import QProcess, pyqtSignal

from matsimkit.osm_import import OsmImportError

from .run_logic import format_command, kill_process_tree

LOG_TAG = "QGIS2MATSim"

#: ObjectName de la acción (contrato de integración con `mainPlugin.py`).
IMPORT_OSM_ACTION = "qgis2matsimImportOsm"

#: Título exacto de la acción y su submenú («Datos», tras «Importar MATSim»).
ACTION_TITLE = "Importar red desde OSM…"
ACTION_GROUP = "Datos"

#: Atributos de diálogo del plugin que `unload()` debe liberar. El diálogo
#: expone `shutdown()` y retiene la tarea en vuelo sin matar el hilo.
DIALOG_ATTRS = ("osm_import_dialog",)

#: Líneas que conserva el worker. El diálogo pinta como mucho 5000 bloques.
LOG_MAX_LINES = 10000

#: Aviso de cancelación fuera de Windows (mismo contrato que `tasks.py`).
POSIX_KILL_NOTE = (
    "[cancelación] POSIX: se mata solo el proceso directo (SIGKILL); el árbol "
    "completo (taskkill /T) es exclusivo de Windows.")


class OsmConvertTask(QgsTask):
    """Convierte OSM con pt2matsim o netconvert en un hilo de QGIS.

    `run()` no toca GUI: construye el plan con `matsimkit.osm_import` (incluida
    la extracción del ZIP GTFS), lanza cada paso con un `QProcess` propio del
    hilo y, al final, detecta `network.xml`/`transitSchedule.xml`.

    `plan_builder` es inyectable (tests): recibe `OsmConversionOptions` y
    devuelve la lista de argv. El default es
    `matsimkit.osm_import.build_conversion_plan`.
    """

    #: Señal con cada línea de salida (worker → GUI).
    log_line = pyqtSignal(str)

    POLL_MS = 200
    START_TIMEOUT_MS = 15000
    KILL_WAIT_MS = 5000

    def __init__(self, options, plan_builder=None, feedback=None):
        super().__init__(ACTION_TITLE, QgsTask.CanCancel)
        self.options = options
        self._plan_builder = plan_builder
        self.feedback = feedback  # QgsFeedback opcional del diálogo
        self.commands = []
        self.outputs = None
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
        """Construye y ejecuta el plan; hilo de trabajo, sin GUI. Nunca lanza."""
        started = time.monotonic()
        try:
            if self._cancel_requested():
                self.finished_ok = False
                self.error_msg = "Conversión cancelada antes de arrancar."
                self._append_line(f"[cancelación] {self.error_msg}")
                return False
            self.setProgress(0)
            builder = self._plan_builder
            if builder is None:
                from matsimkit.osm_import import build_conversion_plan

                builder = build_conversion_plan
            try:
                plan = [list(command) for command in builder(self.options)]
            except OsmImportError as exc:
                # Validación accionable ya redactada para el usuario.
                return self._fail_expected(exc, started)
            if not plan:
                raise ValueError("no hay comandos que ejecutar.")
            self.commands = plan
            try:
                self._clear_outputs()
            except RuntimeError as exc:
                # Salida previa bloqueada: mensaje claro, sin traceback.
                return self._fail_expected(exc, started)
            total = len(plan)
            for index, command in enumerate(plan):
                if self._cancel_requested():
                    self.killed = True
                    self.finished_ok = False
                    self.error_msg = "Conversión cancelada por el usuario."
                    self._append_line(f"[cancelación] {self.error_msg}")
                    return False
                self.setProgress(int(index * 90 / total))
                if not self._run_process(command):
                    return False
            self.setProgress(95)
            from matsimkit.osm_import import (detect_outputs,
                                              missing_output_message)

            self.outputs = detect_outputs(self.options.out_dir)
            if not self.outputs.has_network:
                self.finished_ok = False
                self.error_msg = missing_output_message(self.outputs)
                self._append_line(f"[error] {self.error_msg}")
                return False
            self.finished_ok = True
            self.setProgress(100)
            self.duration_s = round(time.monotonic() - started, 1)
            self._append_line(
                f"[fin] red en '{self.outputs.network}' "
                f"({self.duration_s} s).")
            if self.outputs.transit_schedule:
                self._append_line(
                    f"[fin] horario en '{self.outputs.transit_schedule}'.")
            return True
        except Exception as exc:  # noqa: BLE001 - QgsTask.run nunca propaga
            self.finished_ok = False
            self.duration_s = round(time.monotonic() - started, 1)
            self.error_msg = f"Error en la conversión OSM: {exc}"
            self._append_line(f"[error] {self.error_msg}")
            QgsMessageLog.logMessage(
                f"{self.error_msg}\n{traceback.format_exc()}", LOG_TAG,
                Qgis.Critical)
            return False
        finally:
            self._finalize(self._process)

    def _fail_expected(self, exc, started):
        """Fallo previsto y accionable: solo el mensaje, sin traceback.

        Lo usan la validación de `build_conversion_plan` (`OsmImportError`) y
        una salida anterior bloqueada en `_clear_outputs` (`RuntimeError`): en
        ambos casos el texto ya está redactado para el usuario.
        """
        self.finished_ok = False
        self.duration_s = round(time.monotonic() - started, 1)
        self.error_msg = str(exc)
        self._append_line(f"[error] {self.error_msg}")
        QgsMessageLog.logMessage(self.error_msg, LOG_TAG, Qgis.Critical)
        return False

    def _clear_outputs(self):
        """Borra salidas canónicas previas para no confundirlas con las nuevas.

        `detect_outputs` solo mira nombres canónicos: un ``network.xml`` de una
        corrida anterior haría pasar por buena una conversión que falló. Si el
        archivo está bloqueado se aborta ANTES de lanzar nada (mensaje claro)
        en vez de arriesgar un falso positivo.
        """
        from matsimkit.osm_import import detect_outputs

        outputs = detect_outputs(self.options.out_dir)
        for path in (outputs.network, outputs.transit_schedule):
            if not path:
                continue
            try:
                os.remove(path)
            except OSError as exc:
                raise RuntimeError(
                    f"No se pudo reemplazar la salida anterior '{path}': "
                    f"{exc}. Ciérrala o elige otra carpeta.") from exc
            self._append_line(f"[salida] se reemplaza '{path}'.")

    def _run_process(self, command):
        """Ejecuta un paso y vuelca su salida; False si falla o se cancela."""
        self._append_line(f"$ {format_command(command)}")
        process = QProcess()  # sin parent: pertenece a este hilo
        self._process = process
        process.setProcessChannelMode(QProcess.MergedChannels)
        process.start(command[0], command[1:])
        if not process.waitForStarted(self.START_TIMEOUT_MS):
            self.finished_ok = False
            self.error_msg = (f"No se pudo arrancar '{command[0]}': "
                              f"{process.errorString()}")
            self._append_line(f"[error] {self.error_msg}")
            return False
        try:
            self.pid = int(process.processId() or 0)
        except (TypeError, ValueError):
            self.pid = 0
        started = time.monotonic()
        while process.state() != QProcess.NotRunning:
            if self._cancel_requested():
                self._kill_tree(process)
                break
            process.waitForReadyRead(self.POLL_MS)
            self._drain(process)
            if process.state() == QProcess.NotRunning:
                break
            process.waitForFinished(self.POLL_MS)
        self._drain(process)
        self._flush_pending()
        duration = round(time.monotonic() - started, 1)
        self.exit_code = process.exitCode()
        self.exit_status = ("normal" if process.exitStatus() == QProcess.NormalExit
                            else "crash")
        if self.killed:
            self.finished_ok = False
            self.error_msg = f"Conversión cancelada tras {duration} s."
            self._append_line(f"[cancelación] {self.error_msg}")
            return False
        if self.exit_code != 0:
            self.finished_ok = False
            self.error_msg = (f"'{os.path.basename(command[0])}' terminó con "
                              f"exit code {self.exit_code} ({self.exit_status}) "
                              f"en {duration} s.")
            self._append_line(f"[error] {self.error_msg}")
            return False
        self._append_line(
            f"[paso] exit code 0 ({self.exit_status}) en {duration} s.")
        return True

    # -------------------------------------------------------- limpieza

    def _kill_tree(self, process):
        """Mata el proceso (árbol solo en Windows) y registra lo no confirmado.

        Réplica mínima de `tasks.RunSimulationTask._kill_tree` (mantener ambas
        en sincronía; la fuente única del contrato es
        `run_logic.kill_process_tree`). No se importa el método privado de otra
        tarea a propósito.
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
                and process.state() != QProcess.NotRunning):
            process.kill()
            process.waitForFinished(1000)
        if process.state() != QProcess.NotRunning:
            self.kill_failed = True
            if pid > 0:
                self.orphan_pid = pid
            self._append_line(
                f"[cancelación] ALERTA: pid huérfano {pid or '(desconocido)'} "
                "sin confirmar.")

    def _finalize(self, process):
        """`finally` de `run`: nunca deja un proceso vivo al volver del hilo.

        Réplica de `tasks.RunSimulationTask._finalize`/`_cleanup_process`
        (mantener ambos en sincronía); no se importa el método privado.
        """
        try:
            if process is None or process.state() == QProcess.NotRunning:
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
                    and process.state() != QProcess.NotRunning):
                process.kill()
                process.waitForFinished(1000)
            if process.state() != QProcess.NotRunning:
                self.kill_failed = True
                if pid > 0:
                    self.orphan_pid = pid
                self._append_line(
                    f"[limpieza] ALERTA: pid huérfano "
                    f"{pid or '(desconocido)'} sigue vivo al salir del task.")
        except Exception as exc:  # noqa: BLE001 - el finally nunca propaga
            self._append_line(f"[limpieza] no se pudo terminar el proceso: {exc}")
            QgsMessageLog.logMessage(
                f"No se pudo terminar el proceso de conversión OSM: {exc}",
                LOG_TAG, Qgis.Critical)
        finally:
            self._process = None


def preload_import_settings(settings, scenario_dir, crs=None):
    """Deja el `ImportDialog` existente apuntando a la carpeta convertida.

    Reutiliza las claves de `dialogs.py` (``QGIS2MATSim/import/*``) para que
    `ImportDialog._restore_settings` precargue escenario, GPKG sugerido y CRS.
    El GPKG sugerido es ``<carpeta>.gpkg`` junto al escenario; si ya existe se
    deja el campo vacío para que el usuario decida (el diálogo exige marcar
    «Reemplazar GPKG existente» de todos modos).

    Devuelve la ruta de GPKG sugerida (``""`` si no se propone).
    """
    from .dialogs import KEY_CRS, KEY_GPKG_PATH, KEY_SCENARIO_DIR

    scenario = os.path.normpath(os.path.abspath(str(scenario_dir)))
    settings.setValue(KEY_SCENARIO_DIR, scenario)
    if crs:
        settings.setValue(KEY_CRS, str(crs))
    suggestion = scenario.rstrip("\\/") + ".gpkg"
    if os.path.exists(suggestion):
        suggestion = ""
    settings.setValue(KEY_GPKG_PATH, suggestion)
    return suggestion


class OsmImportActions:
    """Mixin del plugin: abre el diálogo OSM y encadena la importación.

    Requiere que el host (``MatsimPlugin``) tenga ``iface`` y el slot
    ``_open_import_dialog`` (ya existe en `mainPlugin.py`). No guarda estado
    propio aparte de ``osm_import_dialog`` (declarado en `DIALOG_ATTRS` y como
    atributo de clase, para que `unload()` lo encuentre aunque nunca se abra).
    """

    #: Diálogo abierto (lo libera `unload()` vía `DIALOG_ATTRS`).
    osm_import_dialog = None

    def _open_osm_import(self, _checked=False):
        dialog = None
        target = None
        try:
            existing = getattr(self, "osm_import_dialog", None)
            if existing is not None:
                existing.show()
                existing.raise_()
                existing.activateWindow()
                return
            from .osm_dialog import OsmImportDialog

            iface = getattr(self, "iface", None)
            window = iface.mainWindow() if iface is not None else None
            dialog = OsmImportDialog(iface, window)
            self.osm_import_dialog = dialog
            dialog.exec()
            target = dialog.import_target
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            self._report_action_error(exc, "abrir la importación de red desde OSM")
        finally:
            if dialog is not None:
                if getattr(self, "osm_import_dialog", None) is dialog:
                    self.osm_import_dialog = None
                dialog.deleteLater()
        if target:
            try:
                self._open_import_prefilled(*target)
            except Exception as exc:  # noqa: BLE001 - nunca desde un slot Qt
                self._report_action_error(
                    exc, "abrir la importación con la red convertida")

    def _report_action_error(self, exc, action):
        """`action_errors.report_action_error` también sin `iface` (tests)."""
        iface = getattr(self, "iface", None)
        if iface is None:
            QgsMessageLog.logMessage(
                f"{type(exc).__name__}: {exc}", LOG_TAG, Qgis.Critical)
            return
        from .action_errors import report_action_error

        report_action_error(iface, exc, action)

    def _open_import_prefilled(self, scenario_dir, crs=None):
        """Precarga el diálogo de importación y lo abre (pipeline existente)."""
        preload_import_settings(QgsSettings(), scenario_dir, crs)
        opener = getattr(self, "_open_import_dialog", None)
        if opener is None:
            raise RuntimeError(
                "El plugin no expone _open_import_dialog: no se puede "
                "reutilizar el pipeline de importación.")
        opener()


def action_specs(plugin):
    """Specs para que `mainPlugin.py` cree la acción en el submenú «Datos»."""
    slot = getattr(plugin, "_open_osm_import", None)
    if slot is None:
        raise AttributeError(
            "El plugin debe componer OsmImportActions (slot _open_osm_import).")
    return [{
        "title": ACTION_TITLE,
        "object_name": IMPORT_OSM_ACTION,
        "slot": slot,
        "checkable": False,
    }]
