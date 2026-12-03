"""Proveedor de Processing: las acciones principales como algoritmos.

Algoritmos ``qgis2matsim:import_scenario``, ``qgis2matsim:export_scenario``,
``qgis2matsim:validate_scenario`` y ``qgis2matsim:compare_scenarios`` para la
Caja de Herramientas de QGIS: reusan EXACTAMENTE las mismas funciones puras
que la GUI (`import_logic._do_import`, `export_logic.do_export`,
`validate_logic.revalidate`, `compare_logic.compare_outputs`), sin Qt ni
iface, así que corren headless y desde modelos/batch. La barra de
herramientas queda limpia y los usuarios avanzados encuentran el plugin en
el toolbox.
"""

from __future__ import annotations

import os
import xml.etree.ElementTree as ET

from qgis.core import (QgsCoordinateReferenceSystem, QgsFeature,
                       QgsField, QgsFields, QgsGeometry, QgsPointXY,
                       QgsProcessingAlgorithm, QgsProcessingException,
                       QgsProcessingOutputNumber, QgsProcessingOutputString,
                       QgsProcessingParameterBoolean, QgsProcessingParameterCrs,
                       QgsProcessingParameterFeatureSink,
                       QgsProcessingParameterFile,
                       QgsProcessingParameterFileDestination,
                       QgsProcessingParameterNumber,
                       QgsProcessingProvider, QgsWkbTypes)
from qgis.PyQt.QtCore import QVariant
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


def _network_geometries(path: str) -> dict:
    """``{link_id canónico: ((x1,y1),(x2,y2))}`` de una red MATSim.

    Solo se usa para dibujar la capa de diferencias; una red ausente/ilegible
    devuelve ``{}`` (la capa sale sin geometría, nunca se inventan puntos).
    """
    if not path or not os.path.isfile(path):
        return {}
    from matsimkit.compress import open_binary

    from .counts_logic import canonical_link_id

    try:
        with open_binary(path) as handle:
            root = ET.parse(handle).getroot()
    except Exception:  # noqa: BLE001 - la comparativa sigue sin geometría
        return {}

    def tag(element):
        return element.tag.rsplit("}", 1)[-1]

    nodes = {}
    for element in root.iter():
        if tag(element) != "node":
            continue
        try:
            nodes[element.get("id")] = (float(element.get("x")),
                                        float(element.get("y")))
        except (TypeError, ValueError):
            continue
    geometries = {}
    for element in root.iter():
        if tag(element) != "link":
            continue
        link_id = canonical_link_id(element.get("id") or "")
        start = nodes.get(element.get("from"))
        end = nodes.get(element.get("to"))
        if link_id and start and end:
            geometries[link_id] = (start, end)
    return geometries


def _diff_fields() -> QgsFields:
    fields = QgsFields()
    for name, kind, length in (
            ("link_id", QVariant.String, 40),
            ("vol_a", QVariant.Double, 0),
            ("vol_b", QVariant.Double, 0),
            ("delta_vol", QVariant.Double, 0),
            ("capacity_a", QVariant.Double, 0),
            ("capacity_b", QVariant.Double, 0),
            ("vc_a", QVariant.Double, 0),
            ("vc_b", QVariant.Double, 0),
            ("los_a", QVariant.String, 1),
            ("los_b", QVariant.String, 1),
            ("delta_los", QVariant.Int, 0),
            ("los_change", QVariant.String, 40),
            ("los_trend", QVariant.String, 20)):
        if length:
            fields.append(QgsField(name, kind, len=length))
        else:
            fields.append(QgsField(name, kind))
    return fields


def _stats_fields() -> QgsFields:
    fields = QgsFields()
    for name, kind, length in (
            ("table", QVariant.String, 20),
            ("metric", QVariant.String, 120),
            ("column", QVariant.String, 60),
            ("a", QVariant.Double, 0),
            ("b", QVariant.Double, 0),
            ("delta", QVariant.Double, 0),
            ("pct_delta", QVariant.Double, 0)):
        if length:
            fields.append(QgsField(name, kind, len=length))
        else:
            fields.append(QgsField(name, kind))
    return fields


def _stats_rows(result: dict):
    """Filas planas de modestats/scorestats (una por métrica × columna)."""
    rows = []
    for table, key_name in (("modestats", "metric"),
                            ("scorestats", "iteration")):
        block = result.get(table) or {}
        if not block.get("available"):
            continue
        for item in block.get("rows") or []:
            key = item.get(key_name)
            for column, values in (item.get("values") or {}).items():
                rows.append({
                    "table": table, "metric": str(key),
                    "column": str(column),
                    "a": values.get("a"), "b": values.get("b"),
                    "delta": values.get("delta"),
                    "pct_delta": values.get("pct_delta"),
                })
    return rows


class _CompareAlgorithm(QgsProcessingAlgorithm):
    """Compara dos carpetas de salida MATSim (A vs B) y emite diferencias."""

    DIR_A = "DIR_A"
    DIR_B = "DIR_B"
    K_FACTOR = "K_FACTOR"
    DIFFS = "OUTPUT_DIFFS"
    STATS = "OUTPUT_STATS"
    OUTPUT_MESSAGE = "STATUS"

    def name(self):
        return "compare_scenarios"

    def displayName(self):
        return "Comparar escenarios MATSim (A vs B)"

    def group(self):
        return "Análisis"

    def groupId(self):
        return "analisis"

    def shortHelpString(self):
        return ("Compara dos carpetas de salida de MATSim con "
                "`compare_logic.compare_outputs`: emite una capa de links con "
                "Δvol_car, ΔLOS y los_change, y una tabla con modestats/"
                "scorestats. La geometría sale de la red de A cuando está "
                "disponible; las diferencias sin red quedan sin geometría "
                "(nunca se inventan puntos). El CRS es el del proyecto.")

    def tags(self):
        return "matsim,comparar,escenarios,los,volumen".split(",")

    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterFile(
            self.DIR_A, "Carpeta de salida A (referencia)",
            behavior=QgsProcessingParameterFile.Folder))
        self.addParameter(QgsProcessingParameterFile(
            self.DIR_B, "Carpeta de salida B (alternativa)",
            behavior=QgsProcessingParameterFile.Folder))
        self.addParameter(QgsProcessingParameterNumber(
            self.K_FACTOR, "Factor k para V/C (fracción de hora pico)",
            type=QgsProcessingParameterNumber.Double,
            defaultValue=0.10, minValue=0.0, optional=True))
        self.addParameter(QgsProcessingParameterFeatureSink(
            self.DIFFS, "Diferencias por link (Δvol/ΔLOS)"))
        self.addParameter(QgsProcessingParameterFeatureSink(
            self.STATS, "Tabla comparativa modestats/scorestats"))
        self.addOutput(QgsProcessingOutputString(
            self.OUTPUT_MESSAGE, "Resumen de la comparación"))

    def processAlgorithm(self, parameters, context, feedback):
        from .compare_logic import compare_outputs

        dir_a = self.parameterAsString(parameters, self.DIR_A, context)
        dir_b = self.parameterAsString(parameters, self.DIR_B, context)
        k_factor = self.parameterAsDouble(
            parameters, self.K_FACTOR, context)
        if k_factor is None:
            k_factor = 0.10
        feedback.pushInfo(f"Comparando A={dir_a} con B={dir_b} (k={k_factor})")
        try:
            result = compare_outputs(dir_a, dir_b, k_factor=k_factor)
        except Exception as exc:  # noqa: BLE001 - se reporta como fallo Processing
            _fail(feedback, f"no se pudieron comparar las salidas: {exc}")
        for warning in result.get("warnings") or []:
            feedback.pushWarning(warning)

        project = context.project() if context is not None else None
        crs = (project.crs() if project is not None
               else QgsCoordinateReferenceSystem())
        geometries = _network_geometries(
            (result.get("network") or {}).get("a", {}).get("source", ""))

        diff_fields = _diff_fields()
        sink, dest_id = self.parameterAsSink(
            parameters, self.DIFFS, context, diff_fields,
            QgsWkbTypes.LineString, crs)
        if sink is None:
            _fail(feedback, "no se pudo crear la capa de diferencias.")
        links = result.get("links") or []
        for index, row in enumerate(links):
            feature = QgsFeature(diff_fields)
            feature.setAttributes([
                row.get("link_id"), row.get("vol_car_a"),
                row.get("vol_car_b"), row.get("delta_vol_car"),
                row.get("capacity_a"), row.get("capacity_b"),
                row.get("vc_a"), row.get("vc_b"), row.get("los_a"),
                row.get("los_b"), row.get("delta_los"),
                row.get("los_change"), row.get("los_trend")])
            coords = geometries.get(str(row.get("link_id")))
            if coords:
                feature.setGeometry(QgsGeometry.fromPolylineXY([
                    QgsPointXY(*coords[0]), QgsPointXY(*coords[1])]))
            sink.addFeature(feature)
            if links:
                feedback.setProgress(int((index + 1) / len(links) * 90))

        stats_fields = _stats_fields()
        stats_sink, stats_dest = self.parameterAsSink(
            parameters, self.STATS, context, stats_fields,
            QgsWkbTypes.NoGeometry, crs)
        if stats_sink is None:
            _fail(feedback, "no se pudo crear la tabla comparativa.")
        stats_rows = _stats_rows(result)
        for row in stats_rows:
            feature = QgsFeature(stats_fields)
            feature.setAttributes([row["table"], row["metric"], row["column"],
                                   row["a"], row["b"], row["delta"],
                                   row["pct_delta"]])
            stats_sink.addFeature(feature)

        feedback.setProgress(100)
        summary = (f"{len(links)} link(s) comparados; {len(stats_rows)} "
                   f"fila(s) de estadísticas; k={k_factor:g}")
        feedback.pushInfo(summary)
        return {self.DIFFS: dest_id, self.STATS: stats_dest,
                self.OUTPUT_MESSAGE: summary}

    def createInstance(self):
        return _CompareAlgorithm()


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
        self.addAlgorithm(_CompareAlgorithm())
