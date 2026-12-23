"""Acción «Asignación estática…» (F4.4) — cierre punta a punta de la UI.

Estructura igual que `tp_coverage_actions.py`: mixin de `mainPlugin`,
diálogo programático, cálculo fuera del hilo de GUI y capa de memoria al
terminar. La diferencia: el motor corre por SUBPROCESO (CLI `matsimkit
assign`, QgsTask + `subprocess.run` en el worker) porque aequilibrae exige
Python ≥ 3.11 y nunca se importa dentro del proceso de QGIS
(`matsimkit/static_assign.py`). El CSV de cargas `link,vol_car` se carga
como capa de memoria nueva «Cargas estáticas»; NO se une a la capa de
links (la transferencia de volúmenes queda para la pipeline de calibración).
"""

from __future__ import annotations

import os
import subprocess

from .qt_compat import ACCEPTED
from .static_assign_logic import (
    ALGORITHM_LABELS,
    ASSIGN_LAYER_NAME,
    classify_exit,
    format_assign_summary,
    gpkg_path_from_layer_source,
    parse_cli_output,
    read_loads_csv,
)

STATIC_ASSIGN_ACTION = "qgis2matsimStaticAssign"
STATIC_ASSIGN_TITLE = "Asignación estática…"

#: Ajuste persistido: intérprete con `matsimkit[assign]` (default: el de QGIS).
PYTHON_KEY = "QGIS2MATSim/assign/python"


class StaticAssignUiError(ValueError):
    """Entrada del diálogo inválida: mensaje accionable directo."""


def _resolve_source(dialog) -> tuple[str, bool]:
    """`(source, is_gpkg)` del diálogo, con validación accionable.

    Modo capa: extrae el GPKG del `source()` de la capa de línea elegida
    (capas de sesión). Modo archivo: GPKG de sesión o escenario XML.
    """
    if dialog.layerRadio.isChecked():
        layer = dialog.layersCombo.currentLayer()
        if layer is None:
            raise StaticAssignUiError(
                "Elegí la capa de red (mk_links) o pasá al modo Archivo.")
        source = gpkg_path_from_layer_source(layer.source() or "")
        if not source.lower().endswith(".gpkg"):
            raise StaticAssignUiError(
                "La capa elegida no proviene de un GPKG de sesión: "
                "usá el modo Archivo (GPKG de sesión o escenario XML).")
    else:
        source = (dialog.fileWidget.filePath() or "").strip()
        if not source:
            raise StaticAssignUiError(
                "Elegí el GPKG de sesión o el escenario XML (modo Archivo).")
    is_gpkg = source.lower().endswith(".gpkg")
    if not is_gpkg and not source.lower().endswith(".xml"):
        raise StaticAssignUiError(
            f"La fuente '{source}' no es ni un GPKG ni un escenario XML; "
            "asignable: GPKG de sesión (mk_links) o network/scenario XML.")
    if not os.path.isfile(source):
        raise StaticAssignUiError(f"no existe la fuente de red: {source}")
    return source, is_gpkg


def _resolve_od_and_out(dialog):
    od_csv = (dialog.odWidget.filePath() or "").strip()
    if not od_csv:
        raise StaticAssignUiError("Elegí el CSV de demanda (OD).")
    if not os.path.isfile(od_csv):
        raise StaticAssignUiError(f"no existe el CSV de OD: {od_csv}")
    out_csv = (dialog.outWidget.filePath() or "").strip()
    if not out_csv:
        raise StaticAssignUiError("Elegí el CSV de salida de cargas.")
    if os.path.realpath(out_csv) == os.path.realpath(od_csv):
        raise StaticAssignUiError(
            "El CSV de salida no puede pisar el CSV de OD.")
    return od_csv, out_csv


def run_assign_process(argv: list[str]) -> tuple[int | None, str, str]:
    """Subproceso de `matsimkit assign` (worker, sin GUI): exit code + salida.

    Limpia PYTHONHOME/PYTHONPATH del entorno de QGIS (PYTHON_ENV_KEYS_TO_STRIP,
    la misma fuente que `eqasim_actions`): heredarlos rompe el intérprete
    destino con «ImportError: SRE module mismatch». Sin timeout: la
    cancelación del task mata solo al `QProcess` y aquí el proceso es corto.
    """
    from .toolchain_logic import PYTHON_ENV_KEYS_TO_STRIP

    env = {key: value for key, value in os.environ.items()
           if key.upper() not in PYTHON_ENV_KEYS_TO_STRIP}
    try:
        completed = subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8",
            errors="replace", env=env, check=False)
    except OSError as exc:
        return (None, "", f"No se pudo lanzar '{argv[0]}': {exc}")
    return (completed.returncode, completed.stdout or "",
            completed.stderr or "")


def create_assign_layer(project, rows: list[tuple[str, float]]):
    """Capa de memoria «Cargas estáticas» (link, vol_car) y la registra."""
    from qgis.core import QgsFeature, QgsProject, QgsVectorLayer

    layer = QgsVectorLayer(
        "None?field=link:string(0)&field=vol_car:double",
        ASSIGN_LAYER_NAME, "memory")
    if not layer.isValid():
        return None
    fields = layer.fields()
    features = []
    for link, vol in rows:
        feature = QgsFeature(fields)
        feature.setAttributes([link, float(vol)])
        features.append(feature)
    layer.dataProvider().addFeatures(features)
    layer.updateExtents()
    (project if project is not None else QgsProject.instance()) \
        .addMapLayer(layer)
    return layer


class StaticAssignActions:
    """Mixin de `mainPlugin`: diálogo + subproceso + capa de cargas."""

    def _open_static_assign(self, _checked=False):
        """«Asignación estática…»: CLI `matsimkit assign` y capa de cargas."""
        iface = self.iface
        try:
            dialog = create_static_assign_dialog(iface)
            if dialog.exec() != ACCEPTED:
                return
            source, is_gpkg = _resolve_source(dialog)
            od_csv, out_csv = _resolve_od_and_out(dialog)
            purpose = dialog.purposeValue()
            algorithm = dialog.algorithmValue()
            iterations = int(dialog.iterationsSpinBox.value())
            cores = int(dialog.coresSpinBox.value())
            python_exe = (dialog.pythonEdit.text() or "").strip()
            from qgis.core import QgsSettings

            QgsSettings().setValue(PYTHON_KEY, python_exe)
            from .static_assign_logic import build_assign_command

            argv = build_assign_command(
                python_exe, source, is_gpkg=is_gpkg, od_csv=od_csv,
                out_csv=out_csv, purpose=purpose, algorithm=algorithm,
                iterations=iterations, cores=cores)

            def work():
                return run_assign_process(argv)

            def done(result):
                code, stdout, stderr = result
                state, message = classify_exit(code, stderr)
                if state == "ok":
                    summary, warnings = parse_cli_output(stdout, stderr)
                    summary.setdefault("out_csv", out_csv)
                    try:
                        rows = read_loads_csv(out_csv)
                    except ValueError as exc:
                        iface.messageBar().pushCritical(
                            "QGIS2MATSim", f"Asignación estática: {exc}")
                        return
                    from qgis.core import QgsProject

                    layer = create_assign_layer(
                        QgsProject.instance(), rows)
                    if layer is None:
                        iface.messageBar().pushCritical(
                            "QGIS2MATSim",
                            "No se pudo crear la capa «Cargas estáticas».")
                        return
                    iface.messageBar().pushSuccess(
                        "QGIS2MATSim",
                        format_assign_summary(summary, algorithm=algorithm,
                                              warnings=warnings))
                    return
                iface.messageBar().pushCritical(
                    "QGIS2MATSim", f"Asignación estática: {message}")
                from qgis.core import Qgis, QgsMessageLog

                QgsMessageLog.logMessage(
                    f"matsimkit assign exit {code} ({state})\n{stderr}",
                    "QGIS2MATSim", Qgis.Critical)

            def fail(error):
                iface.messageBar().pushCritical(
                    "QGIS2MATSim", f"Asignación estática falló: {error}")

            self._run_background("Asignación estática", work=work,
                                 done=done, fail=fail)
        except StaticAssignUiError as exc:
            iface.messageBar().pushCritical("QGIS2MATSim", str(exc))
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot
            try:
                from .action_errors import report_action_error

                report_action_error(iface, exc, "ejecutar la asignación "
                                                "estática")
            except ImportError:
                iface.messageBar().pushCritical(
                    "QGIS2MATSim", f"Error al ejecutar la asignación: {exc}")


def create_static_assign_dialog(iface):
    """Diálogo programático: fuente de red, OD, parámetros y salida."""
    from qgis.core import QgsMapLayerProxyModel, QgsSettings
    from qgis.gui import QgsFileWidget, QgsMapLayerComboBox
    from qgis.PyQt.QtWidgets import (
        QComboBox,
        QDialog,
        QDialogButtonBox,
        QFormLayout,
        QGroupBox,
        QLabel,
        QLineEdit,
        QRadioButton,
        QSpinBox,
        QVBoxLayout,
    )

    from .toolchain_logic import file_storage_mode, qgis_python_interpreter

    purpose_items = (("work", "Trabajo"), ("trabajo", "Trabajo"),
                     ("empleo", "Empleo"))

    class StaticAssignDialog(QDialog):
        def __init__(self, dialog_parent=None):
            super().__init__(dialog_parent)
            self.setWindowTitle(STATIC_ASSIGN_TITLE)
            layout = QVBoxLayout(self)
            layout.addWidget(QLabel(
                "Asignación estática de flujos (aequilibrae) sobre la red: "
                "corre por subproceso (`matsimkit assign`) y carga el CSV "
                "«link,vol_car» como capa «Cargas estáticas». v1: zonas = "
                "ids NUMÉRICOS de nodo, propósito de trabajo.", self))

            source_group = QGroupBox("Fuente de red", self)
            source_layout = QVBoxLayout(source_group)
            self.layerRadio = QRadioButton(
                "Capa de red del proyecto (GPKG de sesión)", source_group)
            self.fileRadio = QRadioButton(
                "Archivo: GPKG de sesión o escenario XML", source_group)
            self.layersCombo = QgsMapLayerComboBox(source_group)
            self.layersCombo.setFilters(
                QgsMapLayerProxyModel.Filter.LineLayer)
            self.fileWidget = QgsFileWidget(source_group)
            self.fileWidget.setStorageMode(
                file_storage_mode(QgsFileWidget))
            self.fileWidget.setFilter(
                "GeoPackage o escenario XML (*.gpkg *.xml)")
            source_layout.addWidget(self.layerRadio)
            source_layout.addWidget(self.layersCombo)
            source_layout.addWidget(self.fileRadio)
            source_layout.addWidget(self.fileWidget)
            layout.addWidget(source_group)

            form = QFormLayout()
            self.odWidget = QgsFileWidget(self)
            self.odWidget.setStorageMode(file_storage_mode(QgsFileWidget))
            self.odWidget.setFilter("CSV de OD (*.csv)")
            form.addRow("CSV de demanda (OD)", self.odWidget)
            self.outWidget = QgsFileWidget(self)
            self.outWidget.setStorageMode(
                file_storage_mode(QgsFileWidget, "SaveFile"))
            self.outWidget.setFilter("Cargas CSV (*.csv)")
            form.addRow("CSV de salida (link,vol_car)", self.outWidget)
            self.purposeCombo = QComboBox(self)
            for _value, label in purpose_items:
                self.purposeCombo.addItem(label)
            form.addRow("Propósito", self.purposeCombo)
            self.algorithmCombo = QComboBox(self)
            for value, label in ALGORITHM_LABELS.items():
                self.algorithmCombo.addItem(label, value)
            form.addRow("Algoritmo", self.algorithmCombo)
            self.iterationsSpinBox = QSpinBox(self)
            self.iterationsSpinBox.setRange(1, 500)
            self.iterationsSpinBox.setValue(20)
            form.addRow("Iteraciones (msa/fw/bfw)", self.iterationsSpinBox)
            self.coresSpinBox = QSpinBox(self)
            self.coresSpinBox.setRange(1, max(1, os.cpu_count() or 1))
            form.addRow("Cores", self.coresSpinBox)
            layout.addLayout(form)

            form2 = QFormLayout()
            self.pythonEdit = QLineEdit(self)
            self.pythonEdit.setText(
                QgsSettings().value(PYTHON_KEY, "")
                or qgis_python_interpreter())
            form2.addRow("Python con matsimkit[assign]", self.pythonEdit)
            form2.addRow(QLabel(
                "aequilibrae exige Python ≥ 3.11: si falta, error con "
                'pip install "matsimkit[assign]".', self))
            layout.addLayout(form2)

            buttons = QDialogButtonBox(
                QDialogButtonBox.StandardButton.Ok
                | QDialogButtonBox.StandardButton.Cancel, self)
            buttons.accepted.connect(self.accept)
            buttons.rejected.connect(self.reject)
            layout.addWidget(buttons)
            self.buttonBox = buttons
            self.layerRadio.setChecked(True)
            self.fileRadio.toggled.connect(self._update_mode)
            self.layerRadio.toggled.connect(self._update_mode)
            self._update_mode()

        def _update_mode(self):
            layer_mode = self.layerRadio.isChecked()
            self.layersCombo.setEnabled(layer_mode)
            self.fileWidget.setEnabled(not layer_mode)

        def accept(self):
            """Valida antes de cerrar: entrada mala deja el diálogo abierto."""
            try:
                _resolve_source(self)
                _resolve_od_and_out(self)
            except StaticAssignUiError as exc:
                QMessageBox_cannot(self, str(exc))
                return
            super().accept()

        def purposeValue(self) -> str:
            return purpose_items[self.purposeCombo.currentIndex()][0]

        def algorithmValue(self) -> str:
            return self.algorithmCombo.currentData() or "all-or-nothing"

    return StaticAssignDialog(iface.mainWindow() if iface is not None
                              else None)


def QMessageBox_cannot(dialog, message):
    """Aviso modal de validación del diálogo (sin cerrarlo con datos malos)."""
    from qgis.PyQt.QtWidgets import QMessageBox

    QMessageBox.warning(dialog, STATIC_ASSIGN_TITLE, message)
