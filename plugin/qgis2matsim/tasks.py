"""Tareas en segundo plano del plugin QGIS2MATSim.

Regla dura: `run()` se ejecuta en un hilo de trabajo y NO puede tocar `iface`,
`QgsProject` ni widgets (provoca segfaults). Aquí solo se llama a la lógica pura
de `import_logic` y se actualiza el progreso de la propia tarea; la carga de
capas y los mensajes al usuario ocurren en el hilo GUI al recibir las señales.
"""

from qgis.core import Qgis, QgsMessageLog, QgsTask

from .import_logic import _do_import

LOG_TAG = "QGIS2MATSim"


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

    def _cancel_requested(self) -> bool:
        if self.isCanceled():
            return True
        return self.feedback is not None and self.feedback.isCanceled()

    def run(self):  # noqa: D401 - contrato de QgsTask
        """Trabajo de matsimkit; hilo de trabajo, sin GUI. Nunca lanza."""
        try:
            if self._cancel_requested():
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
