"""Acción «Cobertura de TP…» (idea PTV Lines) — UI de cobertura.

Dada una capa de LÍNEAS de transporte del proyecto y una capa de POLÍGONOS
con población (p. ej. radios/AGEBs del censo), calcula la población servida
por línea y en agregado (lógica pura en `tp_coverage_logic` con shapely) y
la deja en una capa de memoria «Cobertura TP» (tabla) + resumen en la barra
de mensajes.

Reglas del plan aprobado:
- Buffer configurable 400/500 m (requiere CRS proyectado: un buffer de
  metros sobre grados sería inválido).
- Reparto proporcional al área de intersección.
- La capa de líneas NO se modifica: si ya trae un campo `pob_servida`
  (flujo manual de PTV Lines), no se sobreescribe; el resultado es una capa
  nueva.
- CRS mixto (líneas y población con CRS distintos) es error accionable: no
  se reproyecta en silencio.

El cálculo corre en un `QgsTask` (TaskHost._run_background): extraer los
WKT de 11.632 polígonos es I/O de features, y la intersección masiva con
shapely no debe congelar la GUI. La capa de memoria se crea en `done()`
(hilo GUI).
"""

from __future__ import annotations

from .qt_compat import ACCEPTED
from .tp_coverage_logic import (TP_COVERAGE_BUFFERS, TP_COVERAGE_LAYER_NAME,
                                TpCoverageError, compute_tp_coverage,
                                format_tp_summary)

TP_COVERAGE_ACTION = "qgis2matsimTpCoverage"
TP_COVERAGE_TITLE = "Cobertura de TP…"

#: Candidatos para el campo id/nombre de línea (el primero presente gana).
LINE_ID_FIELD_HINTS = ("id_linea", "line_id", "id", "nombre", "name", "route")

#: Candidatos para el campo de población de la zona.
POPULATION_FIELD_HINTS = ("pobtot", "pob", "poblacion", "población", "pop",
                          "habitantes", "personas", "hab")


def collect_lines_wkt(layer, field: str) -> list[dict]:
    """Filas planas de la capa de líneas: ``{'line_id', 'name', 'wkt'}``.

    El campo de nombre (si hay y difiere del id) viaja para el resultado;
    los features sin geometría aportan ``wkt`` vacío y la lógica los salta
    con aviso.
    """
    fields = [f.name() for f in layer.fields()]
    name_field = next(
        (n for n in fields
         if n.lower() in ("nombre", "name") and n != field), None)
    rows = []
    for feature in layer.getFeatures():
        value = feature[field]
        geometry = feature.geometry()
        rows.append({
            "line_id": "" if value is None else str(value),
            "name": "" if name_field is None else (
                "" if feature[name_field] is None
                else str(feature[name_field])),
            "wkt": "" if geometry.isNull() else geometry.asWkt() or "",
        })
    return rows


def collect_zones_wkt(layer, field: str) -> list[dict]:
    """Filas planas de la capa de población: ``{'population', 'wkt'}``.

    Población ``NULL``/no numérica va como ``None`` (la lógica la cuenta
    como 0 y avisa); las geometrías nulas viajan vacías.
    """
    rows = []
    for feature in layer.getFeatures():
        raw = feature[field]
        if raw is None:
            population = None
        else:
            try:
                population = float(raw)
            except (TypeError, ValueError):
                population = None
        geometry = feature.geometry()
        rows.append({
            "population": population,
            "wkt": "" if geometry.isNull() else geometry.asWkt() or "",
        })
    return rows


def validate_tp_crs(lines_crs, zones_crs) -> str:
    """Error accionable de CRS, o ``""`` si está todo bien.

    El buffer en metros exige CRS proyectado; CRS mixto (líneas y población
    en CRS distintos) también es error: reproyectar en silencio movería el
    buffer sin que el usuario lo note.
    """
    from matsimkit.crs import is_geographic_crs

    if not lines_crs.isValid():
        return ("La capa de líneas no tiene CRS válido: el buffer no puede "
                "calcularse en metros.")
    if not zones_crs.isValid():
        return ("La capa de población no tiene CRS válido: la intersección "
                "no puede calcularse.")
    if lines_crs.authid() != zones_crs.authid():
        return (f"CRS mixto: las líneas están en {lines_crs.authid()} y la "
                f"población en {zones_crs.authid()}. Reproyectá una de las "
                "dos capas antes de calcular la cobertura.")
    try:
        if is_geographic_crs(lines_crs):
            return ("El CRS de las capas es geográfico (grados): el buffer "
                    "de 400/500 m exige un CRS proyectado en metros "
                    f"({lines_crs.authid()} no sirve). Reproyectá las capas.")
    except Exception:  # noqa: BLE001 - sin pyproj: no adivinar, no bloquear
        pass
    return ""


def create_tp_coverage_layer(project, result: dict):
    """Capa de memoria «Cobertura TP» con una fila por línea + la TOTAL."""
    from qgis.core import QgsFeature, QgsProject, QgsVectorLayer

    layer = QgsVectorLayer(
        "None?field=line_id:string(60)&field=nombre:string(80)"
        "&field=buffer_m:double&field=poblacion_servida:double"
        "&field=zonas:integer", TP_COVERAGE_LAYER_NAME, "memory")
    if not layer.isValid():
        return None
    fields = layer.fields()
    features = []
    for row in result.get("lines", []):
        feature = QgsFeature(fields)
        feature.setAttributes([
            row["line_id"], row.get("name") or "",
            float(row["buffer_m"]), float(row["served"]), int(row["zones"])])
        features.append(feature)
    total_feature = QgsFeature(fields)
    total_feature.setAttributes([
        "TOTAL (agregado)", f"{result.get('zones_used', 0)} zonas evaluadas",
        float(result["buffer_m"]), float(result["total"]), 0])
    features.append(total_feature)
    layer.dataProvider().addFeatures(features)
    layer.updateExtents()
    (project if project is not None else QgsProject.instance()) \
        .addMapLayer(layer)
    return layer


def populate_line_id_combo(layer_combo, field_combo):
    """Autodetecta el campo id/nombre de la capa elegida en `field_combo`."""
    _populate_field_combo(layer_combo, field_combo, LINE_ID_FIELD_HINTS)


def populate_population_combo(layer_combo, field_combo):
    """Autodetecta el campo de población (POBTOT, pob, pop…) de la capa."""
    _populate_field_combo(layer_combo, field_combo, POPULATION_FIELD_HINTS)


def _populate_field_combo(layer_combo, field_combo, hints):
    field_combo.clear()
    layer = layer_combo.currentLayer()
    if layer is None:
        return
    names = [f.name() for f in layer.fields()]
    preferred = []
    for hint in hints:
        for name in names:
            if name.lower() == hint and name not in preferred:
                preferred.append(name)
    rest = [n for n in names if n not in preferred]
    for name in preferred + rest:
        field_combo.addItem(name)
    # default: el primero de los preferidos que exista; si no hay hints,
    # el primer campo no-fid de la capa.
    default = preferred[0] if preferred else next(
        (n for n in names if n.lower() != "fid"), names[0])
    field_combo.setCurrentText(default)


class TpCoverageActions:
    """Mixin de `mainPlugin`: diálogo + cálculo en QgsTask + capa resultado."""

    def _open_tp_coverage(self, _checked=False):
        """«Cobertura de TP…»: buffer + intersección con la población."""
        iface = self.iface
        try:
            dialog = create_tp_coverage_dialog(iface)
            if dialog.exec() != ACCEPTED:
                return
            lines_layer = dialog.linesCombo.currentLayer()
            zones_layer = dialog.zonesCombo.currentLayer()
            if lines_layer is None or zones_layer is None:
                iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    "Elegí la capa de líneas y la capa de población.")
                return
            line_field = dialog.lineFieldCombo.currentText()
            pop_field = dialog.popFieldCombo.currentText()
            buffer_m = dialog.bufferValue()

            error = validate_tp_crs(lines_layer.crs(), zones_layer.crs())
            if error:
                iface.messageBar().pushCritical("QGIS2MATSim", error)
                return
            if any(f.name() == "pob_servida" for f in lines_layer.fields()):
                iface.messageBar().pushInfo(
                    "QGIS2MATSim",
                    "La capa de líneas ya trae el campo «pob_servida»: no se "
                    "modifica; el resultado queda en la capa nueva «"
                    f"{TP_COVERAGE_LAYER_NAME}».")

            # I/O de features fuera del hilo de GUI: WKT planos para el
            # worker; la capa de memoria se crea en done() (GUI).
            def work():
                lines = collect_lines_wkt(lines_layer, line_field)
                zones = collect_zones_wkt(zones_layer, pop_field)
                return compute_tp_coverage(lines, zones, buffer_m)

            def done(result):
                warnings = result.get("warnings") or []
                for warning in warnings[:5]:
                    iface.messageBar().pushWarning(
                        "QGIS2MATSim", f"Cobertura TP: {warning}")
                if len(warnings) > 5:
                    iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        f"Cobertura TP: {len(warnings) - 5} aviso(s) más en "
                        "el registro.")
                from qgis.core import QgsProject

                layer = create_tp_coverage_layer(
                    QgsProject.instance(), result)
                if layer is None:
                    iface.messageBar().pushCritical(
                        "QGIS2MATSim",
                        "No se pudo crear la capa «Cobertura TP».")
                    return
                iface.messageBar().pushSuccess(
                    "QGIS2MATSim", format_tp_summary(result))

            def fail(error):
                iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    f"Cobertura TP falló: {error}")

            self._run_background("Cobertura de TP", work=work, done=done,
                                 fail=fail)
        except TpCoverageError as exc:
            iface.messageBar().pushCritical("QGIS2MATSim", str(exc))
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot
            try:
                from .action_errors import report_action_error

                report_action_error(iface, exc, "calcular la cobertura de TP")
            except ImportError:
                iface.messageBar().pushCritical(
                    "QGIS2MATSim", f"Error al calcular la cobertura: {exc}")


def create_tp_coverage_dialog(iface):
    """Diálogo programático con los 4 combos y el buffer."""
    from qgis.core import QgsMapLayerProxyModel
    from qgis.gui import QgsMapLayerComboBox
    from qgis.PyQt.QtWidgets import (QComboBox, QDialog, QDialogButtonBox,
                                     QFormLayout, QLabel, QVBoxLayout)

    class TpCoverageDialog(QDialog):
        def __init__(self, dialog_parent=None):
            super().__init__(dialog_parent)
            self.setWindowTitle(TP_COVERAGE_TITLE)
            layout = QVBoxLayout(self)
            layout.addWidget(QLabel(
                "Buffer (400/500 m) alrededor de las líneas de transporte "
                "intersectado con la capa de población (reparto proporcional "
                "al área). El resultado es una tabla nueva; no modifica la "
                "capa de líneas.", self))
            form = QFormLayout()
            self.linesCombo = QgsMapLayerComboBox(self)
            self.linesCombo.setFilters(
                QgsMapLayerProxyModel.Filter.LineLayer)
            form.addRow("Capa de líneas de TP", self.linesCombo)
            self.lineFieldCombo = QComboBox(self)
            form.addRow("Campo id de línea", self.lineFieldCombo)
            self.zonesCombo = QgsMapLayerComboBox(self)
            self.zonesCombo.setFilters(
                QgsMapLayerProxyModel.Filter.PolygonLayer)
            form.addRow("Capa de población (polígonos)", self.zonesCombo)
            self.popFieldCombo = QComboBox(self)
            form.addRow("Campo de población", self.popFieldCombo)
            self.bufferCombo = QComboBox(self)
            for buffer_m in TP_COVERAGE_BUFFERS:
                self.bufferCombo.addItem(f"{buffer_m:.0f} m", buffer_m)
            form.addRow("Buffer", self.bufferCombo)
            layout.addLayout(form)

            self.errorLabel = QLabel("", self)
            self.errorLabel.setWordWrap(True)
            layout.addWidget(self.errorLabel)

            # autodetección de campos al cambiar la capa elegida
            self.linesCombo.currentIndexChanged.connect(self._sync_fields)
            self.zonesCombo.currentIndexChanged.connect(self._sync_fields)

            buttons = QDialogButtonBox(
                QDialogButtonBox.StandardButton.Ok
                | QDialogButtonBox.StandardButton.Cancel, self)
            buttons.accepted.connect(self._accept)
            buttons.rejected.connect(self.reject)
            layout.addWidget(buttons)
            self._sync_fields()

        def bufferValue(self) -> float:
            return self.bufferCombo.currentData()

        def _sync_fields(self):
            populate_line_id_combo(self.linesCombo, self.lineFieldCombo)
            populate_population_combo(self.zonesCombo, self.popFieldCombo)

        def _accept(self):
            from qgis.core import QgsVectorLayer

            lines_layer = self.linesCombo.currentLayer()
            zones_layer = self.zonesCombo.currentLayer()
            if lines_layer is None or zones_layer is None:
                self.errorLabel.setText(
                    "Elegí la capa de líneas y la capa de población.")
                return
            if not isinstance(lines_layer, QgsVectorLayer) \
                    or lines_layer.featureCount() == 0:
                self.errorLabel.setText("La capa de líneas no tiene features.")
                return
            if not isinstance(zones_layer, QgsVectorLayer) \
                    or zones_layer.featureCount() == 0:
                self.errorLabel.setText(
                    "La capa de población no tiene features.")
                return
            error = validate_tp_crs(lines_layer.crs(), zones_layer.crs())
            if error:
                self.errorLabel.setText(error)
                return
            self.accept()

    return TpCoverageDialog(iface.mainWindow() if iface is not None else None)
