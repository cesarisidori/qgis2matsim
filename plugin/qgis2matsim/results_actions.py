"""Acciones de resultados de simulación del plugin.

`ResultsActions` expone el slot «Cargar resultados de simulación»: el diálogo
de carpeta y la lectura de los ``output_*`` (XML/CSV/linkstats) van en un
`QgsTask`; las capas, la simbología y el registro en el proyecto los crea
`results_layers.apply_simulation_outputs` al volver al hilo GUI.
"""

import os

from qgis.core import Qgis, QgsMessageLog, QgsSettings
from qgis.PyQt.QtWidgets import QFileDialog


class ResultsActions:
    """Slot de carga de resultados (mixin de `MatsimPlugin`)."""

    def _load_simulation_results(self, _checked=False):
        """«Cargar resultados de simulación»: selecciona carpeta y carga output_*.

        La lectura de los ``output_*`` (XML/CSV/linkstats) corre en un
        `QgsTask`; las capas, la simbología y el registro en el proyecto se
        crean al volver al hilo GUI.
        """
        try:
            from qgis2matsim.results_layers import (apply_simulation_outputs,
                                                    prepare_simulation_outputs,
                                                    _simulation_crs)
            from qgis2matsim.vc_logic import DEFAULT_K_FACTOR

            from qgis2matsim.counts_logic import load_sample_percentage

            settings = QgsSettings()
            last_dir = settings.value("QGIS2MATSim/lastLoadResultsDir", "",
                                      type=str)
            output_dir = QFileDialog.getExistingDirectory(
                self.iface.mainWindow(),
                "Seleccionar carpeta de salida de simulación MATSim",
                last_dir or "",
                QFileDialog.Option.ShowDirsOnly | QFileDialog.Option.DontResolveSymlinks)
            if not output_dir:
                return

            settings.setValue("QGIS2MATSim/lastLoadResultsDir", output_dir)
            k_factor = settings.value(
                "QGIS2MATSim/vcKFactor", DEFAULT_K_FACTOR, type=float)
            # La muestra se lee en el hilo GUI (QgsSettings no es de worker);
            # el config de la corrida manda sobre ella en `prepare_*`.
            sample_percentage = load_sample_percentage(settings)
            if not os.path.isdir(output_dir):
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    "No se encontraron archivos de salida MATSim en la carpeta")
                return
            crs = _simulation_crs(self.iface)

            def work():
                return prepare_simulation_outputs(
                    output_dir, crs.authid(), k_factor=k_factor,
                    sample_percentage=sample_percentage)

            def done(result):
                prepared, _prepare_warnings = result
                loaded, warnings = apply_simulation_outputs(
                    prepared, self.iface)
                if loaded:
                    msg = f"Resultados cargados: {len(loaded)} capa(s)"
                    self.iface.messageBar().pushSuccess("QGIS2MATSim", msg)
                    QgsMessageLog.logMessage(msg, "QGIS2MATSim", Qgis.Success)
                else:
                    msg = ("No se encontraron archivos de salida MATSim en "
                           "la carpeta")
                    self.iface.messageBar().pushWarning("QGIS2MATSim", msg)
                    QgsMessageLog.logMessage(msg, "QGIS2MATSim", Qgis.Warning)

                for w in warnings:
                    self.iface.messageBar().pushWarning("QGIS2MATSim", w)

            def fail(exc):
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim", f"Error cargando resultados: {exc}")
                QgsMessageLog.logMessage(
                    f"Error cargando resultados: {exc}", "QGIS2MATSim",
                    Qgis.Critical)

            self._run_background("Cargando resultados MATSim", work, done, fail)
        except Exception as exc:  # noqa: BLE001
            self.iface.messageBar().pushCritical(
                "QGIS2MATSim", f"Error cargando resultados: {exc}")
            QgsMessageLog.logMessage(
                f"Error cargando resultados: {exc}", "QGIS2MATSim", Qgis.Critical)
