"""Panel de Ajuste Rápido de Link (F5.x, v2 del Hito 3.2).

El dock permite ajustar ``capacity``, ``freespeed``, ``permlanes`` y ``modes``
del link seleccionado en «Resultados»/«Calibración GEH» contra la red de
sesión (``mk_links``). Este módulo queda como orquestación y pintado tras el
split de la deuda de publicación:

- ``quick_adjust_logic`` — lógica pura: escape ``_quoted``, unidades, avisos y
  registro atómico del link en el journal con ``Scenario.edit_session``.
- ``quick_adjust_data`` — lectura de capas QGIS (link, red, calibración,
  conteos horarios, zoom).
- ``quick_adjust_edits`` — mixin de aplicación/registro (buffer + journal).
- ``quick_adjust_hourly`` — mixin de volúmenes/GEH diario-horario y perfil
  24 h de ``linkstats.txt`` (o eventos pequeños) con la lectura de matsimkit.
- ``quick_adjust_speed`` — mixin del control de freespeed km/h ↔ m/s.

Se conserva el flujo de dos pasos («Aplicar cambios» deja el buffer de QGIS
sin confirmar; «Registrar ediciones de red» del plugin journaliza) y se añade
«Aplicar y Registrar (1 paso)», que journaliza el link y confirma la capa solo
cuando no hay otros cambios pendientes. La validación es un AVISO visible, no
un candado: los valores se aplican igual y MATSim/la validación deciden.
"""

import os

from qgis.core import Qgis, QgsMessageLog, QgsProject, QgsSettings, QgsVectorLayer
from qgis.PyQt import uic
from qgis.PyQt.QtWidgets import QDockWidget

from . import quick_adjust_data as layer_data
from . import quick_adjust_logic as logic
from .counts_logic import load_sample_percentage, save_sample_percentage
from .edit_logic import layer_gpkg_path
from .quick_adjust_edits import QuickAdjustEdits
from .quick_adjust_hourly import QuickAdjustHourly
from .quick_adjust_logic import (
    DEFAULT_SAMPLE_PERCENTAGE,
    MAX_CAPACITY,
    MAX_PERMLANES,
    SAMPLE_PERCENTAGES,
    SPEED_UNIT_KMH,
    calculate_geh,
    nearest_sample_percentage,
)
from .quick_adjust_speed import QuickAdjustSpeed

LOG_TAG = "QGIS2MATSim"

#: Claves QgsSettings para el panel
KEY_QUICK_ADJUST_LAST_LINK = "QGIS2MATSim/quick_adjust/last_link_id"
KEY_QUICK_ADJUST_LAST_LAYER = "QGIS2MATSim/quick_adjust/last_layer_name"

FORM_CLASS, _ = uic.loadUiType(
    os.path.join(os.path.dirname(__file__), "panel_quick_adjust.ui"))

#: Columnas de la tabla horaria: (título, alineación).
HOURLY_HEADERS = ("Hora", "Observado", "Simulado", "GEH")


class QuickAdjustmentPanel(QuickAdjustEdits, QuickAdjustHourly,
                           QuickAdjustSpeed, QDockWidget, FORM_CLASS):
    """Panel de ajuste rápido para links de la red de resultados."""

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.setupUi(self)
        self.iface = iface
        self._settings = QgsSettings()

        # Estado actual
        self._current_layer = None
        self._current_feature = None
        self._current_link_id = None
        self._network_layer = None
        self._network_id_field = None
        self._network_fid = None
        self._is_session_layer = False

        # Estado del control de velocidad (la capa guarda m/s).
        self._speed_unit = SPEED_UNIT_KMH
        self._freespeed_ms = None
        self._freespeed_loaded = False
        #: Valor mostrado al cargar/convertir la unidad (detecta edición).
        self._speed_display = None

        # Volúmenes: diarios de la calibración/red y horarios de «Conteos».
        self._observed_daily = None
        self._simulated_daily = None
        self._simulated_hourly = {}
        self._counts_hourly = {}
        self._counts_daily = None
        self._geh_max_hora = None
        self._status_base = ""

        # Perfil horario de linkstats (tabla del dock).
        self._linkstats_hourly = {}
        self._linkstats_path = ""
        self._hourly_kind = ""
        self._hourly_note = ""
        self._hourly_cache = {}

        # Valores leídos de la red (para aplicar solo lo que cambió).
        self._stored_values = {}
        self._has_permlanes = False
        self._has_modes = False

        # Tabla horaria: QTableWidget (sin Qt Charts, que añadiría dependencia).
        self.tblHourly.setColumnCount(len(HOURLY_HEADERS))
        self.tblHourly.setHorizontalHeaderLabels(list(HOURLY_HEADERS))
        self.tblHourly.horizontalHeader().setStretchLastSection(True)
        self.tblHourly.verticalHeader().setVisible(False)
        self.tblHourly.setMaximumHeight(220)
        self.grpHourly.setVisible(False)

        # Conectar botones y controles
        self.btnApply.clicked.connect(self._on_apply)
        self.btnApplyAndRegister.clicked.connect(self._on_apply_and_register)
        self.btnZoomToLink.clicked.connect(self._on_zoom_to_link)
        self.chkFreespeedMs.toggled.connect(self._on_speed_unit_toggled)
        self.spinFreespeed.valueChanged.connect(self._update_speed_secondary)
        self.spinCapacity.setMaximum(MAX_CAPACITY)
        self.spinCapacity.valueChanged.connect(self._refresh_validation)
        self.spinPermLanes.setMaximum(MAX_PERMLANES)
        self.spinPermLanes.valueChanged.connect(self._refresh_validation)
        self.editModes.textChanged.connect(self._refresh_validation)
        self.chkModoHorario.toggled.connect(self._on_hourly_mode_toggled)
        self.spinHora.valueChanged.connect(self._on_hour_changed)
        self._populate_sample_percentage_combo()
        self._set_sample_percentage(load_sample_percentage(self._settings))
        self.samplePercentageCombo.currentIndexChanged.connect(
            self._on_sample_percentage_changed)

        # Inicializar UI
        self._clear_panel()

    # -------------------------------------------------------------------- API pública

    def show_for_feature(self, layer: QgsVectorLayer, feature):
        """Muestra el panel con los datos del feature indicado."""
        if not layer or not feature:
            self._clear_panel()
            return

        self._current_layer = layer
        self._current_feature = feature

        link_id = layer_data.link_id_from_feature(layer, feature)
        if not link_id:
            self._show_status("El feature no tiene un link_id válido")
            self._clear_panel()
            return

        self._current_link_id = link_id

        self._network_layer, self._network_id_field = \
            layer_data.find_network_layer(self.iface, QgsProject.instance())
        self._is_session_layer = (
            self._network_layer is not None and
            layer_gpkg_path(self._network_layer.source()) is not None)

        self._has_permlanes = False
        self._has_modes = False
        if not self._network_layer:
            self._show_status("No se encontró la capa de red de sesión (mk_links)")
            self._disable_actions()
        else:
            self._enable_actions()

        self._load_and_display_data(link_id)

        self._settings.setValue(KEY_QUICK_ADJUST_LAST_LINK, link_id)
        self._settings.setValue(KEY_QUICK_ADJUST_LAST_LAYER, layer.name())

        self.setVisible(True)
        self.raise_()

    def _clear_panel(self):
        """Limpia el panel y deshabilita acciones."""
        self.lblLinkId.setText("Link: —")
        self.lblVolumenObservado.setText("—")
        self.lblVolumenSimulado.setText("—")
        self.lblGEH.setText("—")
        self.lblGEH.setStyleSheet(
            "font-family: monospace; font-size: 14px; font-weight: bold; "
            "color: #000000;")
        self.lblGehMaxHora.setText("—")
        self._observed_daily = None
        self._simulated_daily = None
        self._simulated_hourly = {}
        self._counts_hourly = {}
        self._counts_daily = None
        self._geh_max_hora = None
        self._status_base = ""
        self.spinHora.blockSignals(True)
        self.spinHora.setValue(1)
        self.spinHora.blockSignals(False)
        self._set_hourly_controls(False)
        self.spinCapacity.setValue(0)
        self.spinPermLanes.blockSignals(True)
        self.spinPermLanes.setValue(0.0)
        self.spinPermLanes.blockSignals(False)
        self.editModes.blockSignals(True)
        self.editModes.setText("")
        self.editModes.blockSignals(False)
        self._freespeed_ms = None
        self._freespeed_loaded = False
        self._speed_display = None
        self._speed_unit = SPEED_UNIT_KMH
        self.chkFreespeedMs.blockSignals(True)
        self.chkFreespeedMs.setChecked(False)
        self.chkFreespeedMs.blockSignals(False)
        self._configure_speed_spin()
        self.spinFreespeed.setValue(0)
        self.lblFreespeedSecondary.setText("—")
        self.lblLength.setText("—")
        self.lblLinkType.setText("—")
        self._stored_values = {}
        self._linkstats_hourly = {}
        self._linkstats_path = ""
        self._hourly_kind = ""
        self._hourly_note = ""
        self.lblHourlySource.setText("—")
        self.tblHourly.setRowCount(0)
        self.grpHourly.setVisible(False)
        self.lblValidation.setText("")
        self.lblValidation.setVisible(False)
        self._has_permlanes = False
        self._has_modes = False
        self._current_layer = None
        self._current_feature = None
        self._current_link_id = None
        self._network_layer = None
        self._network_id_field = None
        self._network_fid = None
        self._is_session_layer = False
        self._disable_actions()
        self._show_status(
            "Selecciona un link en la capa \"Resultados\" o \"Calibración GEH\"")

    def _disable_actions(self):
        self.btnApply.setEnabled(False)
        self.btnApplyAndRegister.setEnabled(False)
        self.btnZoomToLink.setEnabled(False)
        self.chkFreespeedMs.setEnabled(False)
        self.spinCapacity.setEnabled(False)
        self.spinFreespeed.setEnabled(False)
        self.spinPermLanes.setEnabled(False)
        self.editModes.setEnabled(False)

    def _enable_actions(self):
        if self._network_layer is None:
            self._disable_actions()
            return
        self.btnApply.setEnabled(True)
        self.btnApplyAndRegister.setEnabled(True)
        self.btnZoomToLink.setEnabled(True)
        self.chkFreespeedMs.setEnabled(True)
        self.spinCapacity.setEnabled(True)
        self.spinFreespeed.setEnabled(True)
        self.spinPermLanes.setEnabled(bool(self._has_permlanes))
        self.editModes.setEnabled(bool(self._has_modes))

    # -------------------------------------------------------------------- Carga de datos

    def _load_and_display_data(self, link_id: str):
        """Carga y muestra todos los datos del link."""
        project = QgsProject.instance()
        current_data = layer_data.values_from_feature(
            self._current_layer, self._current_feature)
        network_feature = layer_data.feature_for_link(
            self._network_layer, self._network_id_field, link_id)
        self._network_fid = (network_feature.id()
                             if network_feature is not None else None)
        network_data = layer_data.values_from_feature(
            self._network_layer, network_feature)

        calibration = layer_data.calibration_data(
            project, self._current_layer, link_id)
        self._observed_daily = calibration.get('observado')
        self._geh_max_hora = calibration.get('geh_max_hora')
        self._simulated_daily = self._first_value(
            current_data, network_data, 'vol_car')
        self._simulated_hourly = layer_data.simulated_hourly(
            self._current_layer, self._current_feature, self._network_layer,
            self._network_id_field, link_id)
        self._counts_hourly, self._counts_daily = layer_data.counts_hours(
            project, self._current_layer, link_id)

        # Perfil 24 h de linkstats antes de pintar el GEH de la hora: si la
        # capa no trae campos vol_<h>, el linkstats completa el simulado.
        self._load_hourly_profile(link_id)

        # Cada link se abre en modo DIARIO: el simulado de las capas cargadas
        # (output_links.csv / mk_links) es un total diario.
        self.chkModoHorario.blockSignals(True)
        self.chkModoHorario.setChecked(False)
        self.chkModoHorario.blockSignals(False)
        self._set_hourly_controls(bool(self._counts_hourly))

        self.lblLinkId.setText(f"Link: {link_id}")

        self._status_base = self._counts_status(link_id)
        if self._status_base:
            QgsMessageLog.logMessage(self._status_base, LOG_TAG, Qgis.Info)
        else:
            self._status_base = f"Link {link_id} cargado"
        self._render_volumes()

        # Capacidad
        capacity = self._first_value(network_data, current_data, 'capacity')
        self.spinCapacity.blockSignals(True)
        self.spinCapacity.setValue(
            float(capacity) if capacity is not None else 0.0)
        self.spinCapacity.blockSignals(False)

        # Freespeed: se guarda en m/s y se muestra en la unidad activa.
        freespeed = self._first_value(network_data, current_data, 'freespeed')
        if freespeed is not None:
            self._freespeed_ms = float(freespeed)
            self._freespeed_loaded = True
        else:
            self._freespeed_ms = None
            self._freespeed_loaded = False
        self._render_freespeed()

        # Longitud (solo lectura)
        length = self._first_value(network_data, current_data, 'length')
        if length is not None:
            self.lblLength.setText(f"{float(length):.1f} m")
        else:
            self.lblLength.setText("—")

        # permlanes y modes: editables si la red de sesión tiene las columnas.
        fields = self._network_layer.fields() if self._network_layer else None
        self._has_permlanes = bool(
            fields is not None and fields.indexFromName('permlanes') >= 0)
        self._has_modes = bool(
            fields is not None and fields.indexFromName('modes') >= 0)
        permlanes = self._as_float(
            self._first_value(network_data, current_data, 'permlanes'))
        modes = self._first_value(network_data, current_data, 'modes')
        self.spinPermLanes.blockSignals(True)
        self.spinPermLanes.setValue(permlanes if permlanes is not None else 0.0)
        self.spinPermLanes.blockSignals(False)
        self.editModes.blockSignals(True)
        self.editModes.setText("" if modes is None else str(modes))
        self.editModes.blockSignals(False)
        self._stored_values = {
            'capacity': capacity,
            'freespeed': self._freespeed_ms,
            'permlanes': permlanes,
            'modes': None if modes is None else str(modes),
        }
        self._enable_actions()

        # Contexto (solo lectura): tipo del link.
        self.lblLinkType.setText(logic.format_link_type(
            self._first_value(network_data, current_data, 'type')))
        self._refresh_validation()

    @staticmethod
    def _first_value(network_data: dict, current_data: dict, name: str):
        """Valor del campo en la red y, si falta, en la capa que abrió el panel."""
        value = network_data.get(name)
        return value if value is not None else current_data.get(name)

    @staticmethod
    def _as_float(value):
        """Número o ``None`` (texto vacío/ilegible no rompe la carga)."""
        if value is None or str(value).strip() == "":
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    # ------------------------------------------------------- validación

    def _refresh_validation(self, *_args):
        """Avisos visibles de los valores editados (nunca bloquean)."""
        if self._network_layer is None:
            self.lblValidation.setText("")
            self.lblValidation.setVisible(False)
            return
        warnings = logic.validation_warnings(
            capacity=(self.spinCapacity.value()
                      if self._network_layer.fields().indexFromName(
                          'capacity') >= 0 else None),
            permlanes=(self.spinPermLanes.value()
                       if self._has_permlanes else None),
            modes=(self.editModes.text() if self._has_modes else None),
        )
        text = ("Aviso: " + "; ".join(warnings)) if warnings else ""
        self.lblValidation.setText(text)
        self.lblValidation.setVisible(bool(text))

    # ------------------------------------------------------- acciones

    def _on_zoom_to_link(self):
        """Hace zoom al link en el canvas."""
        if layer_data.zoom_to_link(
                self.iface, self._network_layer, self._network_id_field,
                self._current_link_id):
            self._show_status(f"Zoom al link {self._current_link_id}")
            return
        self._show_status("No se pudo hacer zoom: geometría inválida")

    # ------------------------------------------------------- utilidades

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

    def _on_sample_percentage_changed(self, *_args):
        """Persiste la muestra y repinta volúmenes/GEH ya escalados."""
        save_sample_percentage(self._settings,
                               self._current_sample_percentage())
        self._render_volumes()
        self._render_hourly_table()

    def _calculate_geh(self, simulated, observed):
        """GEH con el simulado escalado por la muestra elegida (×100/%)."""
        return calculate_geh(simulated, observed,
                             self._current_sample_percentage())

    def _style_geh_label(self, geh: float):
        """Aplica estilo al label del GEH según umbrales."""
        self.lblGEH.setStyleSheet(
            "font-family: monospace; font-size: 14px; font-weight: bold; "
            f"color: {self._geh_color(geh)};")

    def _show_status(self, text: str):
        self.lblStatus.setText(text)
        self.lblStatus.setVisible(bool(text))
