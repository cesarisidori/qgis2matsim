"""Proveedor de Processing: las acciones principales como algoritmos.

Algoritmos ``qgis2matsim:import_scenario``, ``qgis2matsim:export_scenario``
y ``qgis2matsim:validate_scenario`` para la Caja de Herramientas de QGIS:
reusan EXACTAMENTE las mismas funciones puras que la GUI (`import_logic.
_do_import`, `export_logic.do_export`, `validate_logic.revalidate`), sin Qt
ni iface, así que corren headless y desde modelos/batch. La barra de
herramientas queda limpia y los usuarios avanzados encuentran el plugin en
el toolbox.
"""

from __future__ import annotations

import os

from qgis.core import (QgsProcessingAlgorithm, QgsProcessingException,
                       QgsProcessingOutputNumber, QgsProcessingOutputString,
                       QgsProcessingParameterBoolean, QgsProcessingParameterCrs,
                       QgsProcessingParameterFile,
                       QgsProcessingParameterFileDestination,
                       QgsProcessingProvider)
from qgis.PyQt.QtGui import QIcon


def _fail(feedback, message: str) -> None:
    """Reporta el error y lo lanza (Processing requiere la excepción)."""
    feedback.reportError(message, fatalError=False)
    raise QgsProcessingException(message)


class _ImportAlgorithm(QgsProcessingAlgorithm):
    """Importa un escenario MATSim a un GeoPackage de sesión."""

    INPUT_DIR = "SCENARIO_DIR"
    GPKG = "OUTPUT_GPKG"
    CRS = "CRS"
    OVERWRITE = "OVERWRITE"
    OUTPUT_MESSAGE = "STATUS"
    OUTPUT_LAYERS = "LAYERS"

    def name(self):
        return "import_scenario"

    def displayName(self):
        return "Importar escenario MATSim"

    def group(self):
        return "Datos"

    def groupId(self):
        return "datos"

    def shortHelpString(self):
        return ("Importa los XML de un escenario MATSim (network, population, "
                "config, transit...) a un GeoPackage de sesión de QGIS2MATSim "
                "con validación de reglas. Es la misma importación del "
                "formulario «Importar MATSim».")

    def tags(self):
        return "matsim,import,red,demanda".split(",")

    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterFile(
            self.INPUT_DIR, "Directorio del escenario MATSim",
            behavior=QgsProcessingParameterFile.Folder))
        self.addParameter(QgsProcessingParameterFileDestination(
            self.GPKG, "GeoPackage de sesión a crear",
            fileFilter="GeoPackage (*.gpkg)", defaultValue="escenario.gpkg"))
        self.addParameter(QgsProcessingParameterCrs(
            self.CRS, "CRS del escenario (obligatorio para capas espaciales)",
            defaultValue="EPSG:25832", optional=False))
        self.addParameter(QgsProcessingParameterBoolean(
            self.OVERWRITE, "Recrear el GeoPackage si ya existe",
            defaultValue=False))
        self.addOutput(QgsProcessingOutputString(
            self.OUTPUT_MESSAGE, "Mensaje de la importación"))
        self.addOutput(QgsProcessingOutputString(
            self.OUTPUT_LAYERS, "Tablas espaciales registradas"))

    def processAlgorithm(self, parameters, context, feedback):
        from .import_logic import _do_import

        scenario_dir = self.parameterAsString(parameters, self.INPUT_DIR, context)
        gpkg = self.parameterAsString(parameters, self.GPKG, context)
        overwrite = self.parameterAsBool(parameters, self.OVERWRITE, context)
        crs_value = self.parameterAsCrs(parameters, self.CRS, context)
        crs = crs_value.authid() if crs_value and crs_value.isValid() else ""

        progress = feedback.setProgress
        ok, message, capas = _do_import(scenario_dir, crs, gpkg,
                                        overwrite=overwrite, progress=progress)
        if not ok:
            _fail(feedback, message)
        feedback.setProgress(100)
        feedback.pushInfo(message)
        layers = ";".join(capas)
        if layers:
            feedback.pushInfo(f"Capas espaciales: {layers}")
        return {self.OUTPUT_MESSAGE: message, self.OUTPUT_LAYERS: layers}

    def createInstance(self):
        return _ImportAlgorithm()


class _ExportAlgorithm(QgsProcessingAlgorithm):
    """Exporta el escenario del GPKG de sesión (con journal) a XML."""

    GPKG = "SESSION_GPKG"
    OUT_DIR = "OUTPUT_DIR"
    OVERWRITE = "OVERWRITE"
    OUTPUT_MESSAGE = "STATUS"

    def name(self):
        return "export_scenario"

    def displayName(self):
        return "Exportar escenario MATSim"

    def group(self):
        return "Datos"

    def groupId(self):
        return "datos"

    def shortHelpString(self):
        return ("Exporta los XML del escenario desde un GeoPackage de sesión "
                "de QGIS2MATSim, aplicando el journal de ediciones (R2: solo "
                "los cambios). Es la misma exportación de «Exportar MATSim».")

    def tags(self):
        return "matsim,export,journal,ediciones".split(",")

    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterFile(
            self.GPKG, "GeoPackage de sesión (creado por «Importar»)",
            behavior=QgsProcessingParameterFile.File,
            fileFilter="GeoPackage (*.gpkg)"))
        self.addParameter(QgsProcessingParameterFile(
            self.OUT_DIR, "Directorio de salida (XML)",
            behavior=QgsProcessingParameterFile.Folder))
        self.addParameter(QgsProcessingParameterBoolean(
            self.OVERWRITE, "Permitir directorio de salida no vacío",
            defaultValue=False))
        self.addOutput(QgsProcessingOutputString(
            self.OUTPUT_MESSAGE, "Mensaje de la exportación"))

    def processAlgorithm(self, parameters, context, feedback):
        from .export_logic import do_export

        gpkg = self.parameterAsString(parameters, self.GPKG, context)
        out_dir = self.parameterAsString(parameters, self.OUT_DIR, context)
        overwrite = self.parameterAsBool(parameters, self.OVERWRITE, context)
        ok, message, summary = do_export(gpkg, out_dir, overwrite=overwrite,
                                         progress=feedback.setProgress)
        if not ok:
            _fail(feedback, message)
        feedback.setProgress(100)
        feedback.pushInfo(message)
        return {self.OUTPUT_MESSAGE: message}

    def createInstance(self):
        return _ExportAlgorithm()


class _ValidateAlgorithm(QgsProcessingAlgorithm):
    """Revalida el escenario de un GPKG de sesión con el motor de reglas."""

    GPKG = "SESSION_GPKG"
    OUTPUT_ERRORS = "ERRORS"
    OUTPUT_WARNS = "WARNS"
    OUTPUT_WAIVED = "WAIVED"
    OUTPUT_MESSAGE = "STATUS"

    def name(self):
        return "validate_scenario"

    def displayName(self):
        return "Validar escenario MATSim"

    def group(self):
        return "Análisis"

    def groupId(self):
        return "analisis"

    def shortHelpString(self):
        return ("Revalida el escenario del GeoPackage de sesión con el motor "
                "de reglas de matsimkit (NET/POP/PT/FAC/CFG/CRS), respetando "
                "waivers y overrides. Devuelve el conteo de findings por "
                "severidad; el detalle está en el panel de validación.")

    def tags(self):
        return "matsim,validación,reglas,calidad".split(",")

    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterFile(
            self.GPKG, "GeoPackage de sesión",
            behavior=QgsProcessingParameterFile.File,
            fileFilter="GeoPackage (*.gpkg)"))
        self.addOutput(QgsProcessingOutputNumber(
            self.OUTPUT_ERRORS, "Findings de severidad error"))
        self.addOutput(QgsProcessingOutputNumber(
            self.OUTPUT_WARNS, "Findings de severidad warn"))
        self.addOutput(QgsProcessingOutputNumber(
            self.OUTPUT_WAIVED, "Findings waived"))
        self.addOutput(QgsProcessingOutputString(
            self.OUTPUT_MESSAGE, "Mensaje de la validación"))

    def processAlgorithm(self, parameters, context, feedback):
        from .validate_logic import revalidate

        gpkg = self.parameterAsString(parameters, self.GPKG, context)
        ok, message, summary = revalidate(gpkg, progress=feedback.setProgress)
        if not ok:
            _fail(feedback, message)
        feedback.setProgress(100)
        feedback.pushInfo(message)
        counts = (summary or {}).get("counts", {})
        return {
            self.OUTPUT_ERRORS: int(counts.get("error", 0)),
            self.OUTPUT_WARNS: int(counts.get("warn", 0)),
            self.OUTPUT_WAIVED: int((summary or {}).get("waived", 0)),
            self.OUTPUT_MESSAGE: message,
        }

    def createInstance(self):
        return _ValidateAlgorithm()


class MatsimProvider(QgsProcessingProvider):
    """Proveedor «MATSim» del Processing Toolbox de QGIS."""

    ID = "qgis2matsim"

    def id(self):
        return self.ID

    def name(self):
        return "MATSim"

    def icon(self):
        return QIcon(os.path.join(os.path.dirname(__file__), "icon.png"))

    def loadAlgorithms(self):
        self.addAlgorithm(_ImportAlgorithm())
        self.addAlgorithm(_ExportAlgorithm())
        self.addAlgorithm(_ValidateAlgorithm())
