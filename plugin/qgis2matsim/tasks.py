"""Tareas en segundo plano del plugin QGIS2MATSim.

Regla dura: `run()` se ejecuta en un hilo de trabajo y NO puede tocar `iface`,
`QgsProject` ni widgets (provoca segfaults). Aquí solo se llama a la lógica pura
de `import_logic`/`export_logic` y se actualiza el progreso de la propia tarea;
la carga de capas, la tabla de resultados y los mensajes al usuario ocurren en
el hilo GUI al recibir las señales.
"""

from qgis.core import Qgis, QgsMessageLog, QgsTask

from .export_logic import do_export
from .import_logic import _do_import
from .validate_logic import revalidate

LOG_TAG = "QGIS2MATSim"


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
    """

    def __init__(self, scenario_dir, crs, gpkg_path, overwrite, feedback=None):
        super().__init__("Importar escenario MATSim", QgsTask.CanCancel)
        self.scenario_dir = scenario_dir
        self.crs = crs
        self.gpkg_path = gpkg_path
        self.overwrite = overwrite
        self.feedback = feedback  # QgsFeedback opcional del diálogo
        self.layers = ()
        self.result_msg = ""
        self.error_msg = ""
        self.finished_ok = None  # None: no llegó a ejecutarse (cancelada antes)

    def run(self):  # noqa: D401 - contrato de QgsTask
        """Trabajo de matsimkit; hilo de trabajo, sin GUI. Nunca lanza."""
        try:
            if _cancel_requested(self, self.feedback):
                return False
            self.setProgress(0)
            ok, msg, layers = _do_import(
                self.scenario_dir, self.crs, self.gpkg_path,
                overwrite=self.overwrite, progress=self.setProgress)
            self.finished_ok = bool(ok)
            if ok:
                self.layers = tuple(layers)
                self.result_msg = msg
                self.setProgress(100)
            else:
                self.error_msg = msg
            return bool(ok)
        except Exception as exc:  # noqa: BLE001 - QgsTask.run nunca propaga
            self.finished_ok = False
            self.error_msg = f"Error inesperado en la importación: {exc}"
            QgsMessageLog.logMessage(self.error_msg, LOG_TAG, Qgis.Critical)
            return False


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
    así que solo se atiende antes de arrancar; nunca se mata el hilo a mitad de
    la escritura de `mk_findings`.
    """

    def __init__(self, gpkg_path, overrides=None, feedback=None):
        super().__init__("Validar escenario MATSim", QgsTask.CanCancel)
        self.gpkg_path = gpkg_path
        self.overrides = overrides
        self.feedback = feedback  # QgsFeedback opcional del panel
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
            ok, msg, summary = revalidate(
                self.gpkg_path, overrides=self.overrides,
                progress=self.setProgress)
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
