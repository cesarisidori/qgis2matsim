"""Panel de Ajuste Rápido de Link (F5.x).

Panel lateral (QDockWidget) que se abre al hacer clic en un link de la capa
"Resultados" o en la tabla de calibración. Muestra:
- Volumen Observado (del CSV de conteos)
- Volumen Simulado (del vol_car de la capa)
- GEH calculado
- Capacidad y velocidad actuales del link, editables con spinboxes
- Contexto de solo lectura: carriles (permlanes) y tipo (type)

La velocidad se edita en km/h por defecto (la unidad que usa el modelador) y
hay un toggle para editarla en m/s, la unidad de MATSim; al aplicar se guarda
SIEMPRE en m/s. Un botón «Aplicar cambios» escribe capacidad y velocidad en la
capa de red (mk_links del GPKG de sesión) y luego, al ejecutar "Registrar
ediciones de red", en el journal.
"""

import os
import re

from qgis.core import (
    Qgis,
    QgsExpression,
    QgsExpressionContext,
    QgsExpressionContextUtils,
    QgsFeature,
    QgsFeatureRequest,
    QgsGeometry,
    QgsMessageLog,
    QgsProject,
    QgsSettings,
    QgsVectorLayer,
)
from qgis.PyQt import uic
from qgis.PyQt.QtCore import Qt, QTimer
from qgis.PyQt.QtWidgets import QDockWidget

from .counts_layers import (COUNTS_LAYER_NAME, GEH_LAYER_NAME, GEH_GOOD,
                            GEH_ACCEPTABLE, counts_hours_for_link,
                            is_network_layer, network_id_field)
from .edit_logic import session_table
LOG_TAG = "QGIS2MATSim"

#: Factor de conversión entre km/h (UI) y m/s (freespeed de MATSim).
KMH_PER_MS = 3.6

#: Unidades del control de velocidad; la capa SIEMPRE guarda m/s.
SPEED_UNIT_KMH = "km/h"
SPEED_UNIT_MS = "m/s"

#: Rango de edición de la velocidad en km/h (la unidad por defecto).
MAX_SPEED_KMH = 200.0

#: Rango de edición de la capacidad.
MAX_CAPACITY = 100000.0

#: Unidades de los volúmenes: ambos totales son diarios en el modo diario;
#: una hora de la capa «Conteos» es un volumen por hora.
VOLUME_UNIT_DAILY = "veh/día"
VOLUME_UNIT_HOURLY = "veh/h"

#: Aviso del modo horario cuando el simulado disponible es diario.
HOURLY_GEH_HINT = (
    "comparación hora-vs-día no válida; usa «Ver Calibración» con "
    "linkstats.txt para GEH por hora")

#: Campos de volumen simulado POR HORA (p. ej. ``vol_12``, ``volumen_12``).
_HOURLY_VOLUME_FIELD = re.compile(
    r"^(?:vol|volumen|vol_car|volume)[_ ]?(\d{1,2})$", re.IGNORECASE)


def hourly_volume_fields(fields) -> dict[int, str]:
    """``{hora: campo}`` de los campos de volumen simulado horario de la capa.

    Reconoce ``vol_1``..``vol_24`` (también ``volumen_12``/``vol_car_12``).
    No adivina otros nombres: las capas del plugin traen ``vol_car`` DIARIO y
    solo estos campos explícitos cuentan como simulado por hora.
    """
    names = fields.names() if hasattr(fields, "names") else list(fields)
    found: dict[int, str] = {}
    for name in names:
        match = _HOURLY_VOLUME_FIELD.match(name)
        if not match:
            continue
        hour = int(match.group(1))
        if 1 <= hour <= 24:
            found.setdefault(hour, name)
    return found


def kmh_to_ms(value: float) -> float:
    """Velocidad de la UI (km/h) → m/s, la unidad de MATSim."""
    return float(value) / KMH_PER_MS


def ms_to_kmh(value: float) -> float:
    """Velocidad de MATSim (m/s) → km/h, la unidad por defecto de la UI."""
    return float(value) * KMH_PER_MS


def speed_to_layer(value: float, unit: str) -> float:
    """Valor del control en ``unit`` → m/s para la capa de red."""
    return kmh_to_ms(value) if unit == SPEED_UNIT_KMH else float(value)


def speed_in_unit(value_ms: float, unit: str) -> float:
    """Valor de la capa (m/s) → ``unit`` para mostrarlo en el control."""
    return ms_to_kmh(value_ms) if unit == SPEED_UNIT_KMH else float(value_ms)


FORM_CLASS, _ = uic.loadUiType(
    os.path.join(os.path.dirname(__file__), "panel_quick_adjust.ui"))

# Claves QgsSettings para el panel
KEY_QUICK_ADJUST_LAST_LINK = "QGIS2MATSim/quick_adjust/last_link_id"
KEY_QUICK_ADJUST_LAST_LAYER = "QGIS2MATSim/quick_adjust/last_layer_name"

# Nombres de capas que pueden activar el panel
RESULTS_LAYER_NAME = "Resultados"
CALIBRATION_LAYER_NAME = GEH_LAYER_NAME


class QuickAdjustmentPanel(QDockWidget, FORM_CLASS):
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

        # Conectar botones y controles
        self.btnApply.clicked.connect(self._on_apply)
        self.btnZoomToLink.clicked.connect(self._on_zoom_to_link)
        self.chkFreespeedMs.toggled.connect(self._on_speed_unit_toggled)
        self.spinFreespeed.valueChanged.connect(self._update_speed_secondary)
        self.spinCapacity.setMaximum(MAX_CAPACITY)
        self.chkModoHorario.toggled.connect(self._on_hourly_mode_toggled)
        self.spinHora.valueChanged.connect(self._on_hour_changed)

        # Inicializar UI
        self._clear_panel()

    # -------------------------------------------------------------------- API pública

    def show_for_feature(self, layer: QgsVectorLayer, feature: QgsFeature):
        """Muestra el panel con los datos del feature indicado."""
        if not layer or not feature:
            self._clear_panel()
            return

        self._current_layer = layer
        self._current_feature = feature

        # Identificar el link_id
        link_id = self._get_link_id_from_feature(layer, feature)
        if not link_id:
            self._show_status("El feature no tiene un link_id válido")
            self._clear_panel()
            return

        self._current_link_id = link_id

        # Buscar la capa de red (mk_links del GPKG de sesión)
        self._network_layer, self._network_id_field = self._find_network_layer()
        self._is_session_layer = (
            self._network_layer is not None and
            session_table(self._network_layer.source()) == "mk_links"
        )

        if not self._network_layer:
            self._show_status("No se encontró la capa de red de sesión (mk_links)")
            self._disable_actions()
        else:
            self._enable_actions()

        # Cargar datos y actualizar UI
        self._load_and_display_data(link_id)

        # Guardar último link visitado
        self._settings.setValue(KEY_QUICK_ADJUST_LAST_LINK, link_id)
        self._settings.setValue(KEY_QUICK_ADJUST_LAST_LAYER, layer.name())

        # Mostrar el dock si estaba oculto
        self.setVisible(True)
        self.raise_()

    def _clear_panel(self):
        """Limpia el panel y deshabilita acciones."""
        self.lblLinkId.setText("Link: —")
        self.lblVolumenObservado.setText("—")
        self.lblVolumenSimulado.setText("—")
        self.lblGEH.setText("—")
        self.lblGEH.setStyleSheet("font-family: monospace; font-size: 14px; font-weight: bold; color: #000000;")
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
        self.lblPermlanes.setText("—")
        self.lblLinkType.setText("—")
        self._current_layer = None
        self._current_feature = None
        self._current_link_id = None
        self._network_layer = None
        self._network_id_field = None
        self._is_session_layer = False
        self._disable_actions()
        self._show_status("Selecciona un link en la capa \"Resultados\" o \"Calibración GEH\"")

    def _disable_actions(self):
        self.btnApply.setEnabled(False)
        self.btnZoomToLink.setEnabled(False)
        self.chkFreespeedMs.setEnabled(False)
        self.spinCapacity.setEnabled(False)
        self.spinFreespeed.setEnabled(False)

    def _enable_actions(self):
        self.btnApply.setEnabled(True)
        self.btnZoomToLink.setEnabled(True)
        self.chkFreespeedMs.setEnabled(True)
        self.spinCapacity.setEnabled(True)
        self.spinFreespeed.setEnabled(True)

    # -------------------------------------------------------------------- Carga de datos

    def _load_and_display_data(self, link_id: str):
        """Carga y muestra todos los datos del link."""
        # 1. Datos de la capa actual (Resultados o Calibración)
        current_data = self._get_current_layer_data(link_id)

        # 2. Datos de la capa de red (capacity, freespeed, length)
        network_data = self._get_network_layer_data(link_id)

        # 3. Volúmenes: totales diarios y desglose horario de «Conteos».
        calibration = self._get_calibration_data(link_id)
        self._observed_daily = calibration.get('observado')
        self._geh_max_hora = calibration.get('geh_max_hora')
        self._simulated_daily = (
            current_data.get('vol_car')
            if current_data.get('vol_car') is not None
            else network_data.get('vol_car'))
        self._simulated_hourly = self._get_simulated_hourly(link_id)
        self._counts_hourly, self._counts_daily = self._get_counts_hours(
            link_id)

        # Cada link se abre en modo DIARIO: el simulado de las capas cargadas
        # (output_links.csv / mk_links) es un total diario.
        self.chkModoHorario.blockSignals(True)
        self.chkModoHorario.setChecked(False)
        self.chkModoHorario.blockSignals(False)
        self._set_hourly_controls(bool(self._counts_hourly))

        # Actualizar UI
        self.lblLinkId.setText(f"Link: {link_id}")

        self._status_base = self._counts_status(link_id)
        if self._status_base:
            QgsMessageLog.logMessage(self._status_base, LOG_TAG, Qgis.Info)
        else:
            self._status_base = f"Link {link_id} cargado"
        self._render_volumes()

        # Capacidad
        capacity = network_data.get('capacity')
        if capacity is None:
            capacity = current_data.get('capacity')
        self.spinCapacity.blockSignals(True)
        self.spinCapacity.setValue(
            float(capacity) if capacity is not None else 0.0)
        self.spinCapacity.blockSignals(False)

        # Freespeed: se guarda en m/s y se muestra en la unidad activa.
        freespeed = network_data.get('freespeed')
        if freespeed is None:
            freespeed = current_data.get('freespeed')
        if freespeed is not None:
            self._freespeed_ms = float(freespeed)
            self._freespeed_loaded = True
        else:
            self._freespeed_ms = None
            self._freespeed_loaded = False
        self._render_freespeed()

        # Longitud (solo lectura)
        length = network_data.get('length')
        if length is None:
            length = current_data.get('length')
        if length is not None:
            self.lblLength.setText(f"{float(length):.1f} m")
        else:
            self.lblLength.setText("—")

        # Contexto (solo lectura): carriles y tipo del link.
        self.lblPermlanes.setText(self._format_perm_lanes(
            self._first_value(network_data, current_data, 'permlanes')))
        self.lblLinkType.setText(self._format_link_type(
            self._first_value(network_data, current_data, 'type')))

    @staticmethod
    def _first_value(network_data: dict, current_data: dict, name: str):
        """Valor del campo en la red y, si falta, en la capa que abrió el panel."""
        value = network_data.get(name)
        return value if value is not None else current_data.get(name)

    @staticmethod
    def _format_perm_lanes(value) -> str:
        """Carriles como entero legible; ``—`` si falta el campo."""
        if value is None or str(value).strip() == "":
            return "—"
        try:
            number = float(value)
        except (TypeError, ValueError):
            return str(value)
        return str(int(number)) if number.is_integer() else f"{number:g}"

    @staticmethod
    def _format_link_type(value) -> str:
        """Tipo del link como texto; ``—`` si falta el campo."""
        if value is None or str(value).strip() == "":
            return "—"
        return str(value)

    # ------------------------------------------------------- volúmenes y horas

    def _get_counts_hours(self, link_id: str):
        """``(hourly, daily)`` del link en la capa «Conteos» del proyecto."""
        project = QgsProject.instance()
        layers = project.mapLayersByName(COUNTS_LAYER_NAME)
        layer = layers[0] if layers else None
        if (layer is None and self._current_layer is not None
                and self._current_layer.name() == COUNTS_LAYER_NAME):
            layer = self._current_layer
        if layer is None:
            return {}, None
        return counts_hours_for_link(layer, link_id)

    def _get_simulated_hourly(self, link_id: str) -> dict[int, float]:
        """Volúmenes simulados por hora si las capas traen campos ``vol_<h>``.

        ``vol_car`` es DIARIO y no se reparte por hora: sin campos horarios
        explícitos el GEH por hora no se puede calcular.
        """
        values = self._hourly_values(self._current_layer,
                                    self._current_feature)
        if (not self._network_layer or not self._network_id_field
                or not hourly_volume_fields(self._network_layer.fields())):
            return values
        request = QgsFeatureRequest().setFilterExpression(
            f'"{self._network_id_field}" = \'{link_id}\'').setLimit(1)
        for feature in self._network_layer.getFeatures(request):
            for hour, value in self._hourly_values(
                    self._network_layer, feature).items():
                values.setdefault(hour, value)
            break
        return values

    @staticmethod
    def _hourly_values(layer, feature) -> dict[int, float]:
        """``{hora: valor}`` de los campos horarios del feature (si existen)."""
        if layer is None or feature is None:
            return {}
        values: dict[int, float] = {}
        for hour, field_name in hourly_volume_fields(layer.fields()).items():
            value = feature[field_name]
            if value is None or str(value).strip() == "":
                continue
            try:
                values[hour] = float(value)
            except (TypeError, ValueError):
                continue
        return values

    def _daily_total(self):
        """Total diario disponible: fila ``hora=0`` de «Conteos» o calibración."""
        if self._counts_daily is not None:
            return self._counts_daily
        return self._observed_daily

    def _counts_status(self, link_id: str) -> str:
        """Resumen del conteo del link para el log y el status del panel."""
        if self._counts_hourly:
            hour_1 = self._counts_hourly.get(1)
            first = "—" if hour_1 is None else f"{hour_1:.0f}"
            text = (f"Conteo de {link_id}: {len(self._counts_hourly)} h; "
                    f"hora 1 = {first}")
            total = self._daily_total()
            if total is None:
                return f"{text}; sin total diario"
            return f"{text}; total diario = {total:.0f}"
        if self._counts_daily is not None:
            return (f"Conteo de {link_id}: total diario = "
                    f"{self._counts_daily:.0f} (sin desglose horario)")
        return ""

    def _render_volumes(self):
        """Pinta observado, simulado y GEH según el modo diario u horario."""
        hourly_mode = (self.chkModoHorario.isChecked()
                       and bool(self._counts_hourly))
        hour = int(self.spinHora.value())

        if hourly_mode:
            observed = self._counts_hourly.get(hour)
            simulated_hour = self._simulated_hourly.get(hour)
        else:
            observed = self._observed_daily
            simulated_hour = None

        if observed is None:
            self.lblVolumenObservado.setText(
                "— (sin conteo a esa hora)" if hourly_mode
                else "— (sin conteo)")
        else:
            unit = VOLUME_UNIT_HOURLY if hourly_mode else VOLUME_UNIT_DAILY
            self.lblVolumenObservado.setText(f"{observed:.0f} {unit}")

        if simulated_hour is not None:
            self.lblVolumenSimulado.setText(
                f"{simulated_hour:.0f} {VOLUME_UNIT_HOURLY}")
        elif self._simulated_daily is not None:
            self.lblVolumenSimulado.setText(
                f"{self._simulated_daily:.0f} {VOLUME_UNIT_DAILY}")
        else:
            self.lblVolumenSimulado.setText("—")

        if hourly_mode:
            geh = (self._calculate_geh(simulated_hour, observed)
                   if simulated_hour is not None else None)
        else:
            geh = self._calculate_geh(self._simulated_daily, observed)
        self._set_geh_display(geh)

        if hourly_mode and self._geh_max_hora is not None:
            self.lblGehMaxHora.setText(
                f"{self._geh_max_hora:.2f} (peor hora)")
        else:
            self.lblGehMaxHora.setText("—")

        status = self._status_base
        if hourly_mode:
            if simulated_hour is None:
                status = f"{status} · {HOURLY_GEH_HINT}" if status \
                    else HOURLY_GEH_HINT
            elif observed is None:
                status = (f"{status} · sin conteo observado de la hora "
                          f"{hour}") if status else \
                    f"Sin conteo observado de la hora {hour}"
            else:
                status = (f"{status} · GEH de la hora {hour}") if status \
                    else f"GEH de la hora {hour}"
        self._show_status(status)

    def _set_geh_display(self, geh):
        """Pinta el GEH (número coloreado o «—» sin estilo)."""
        if geh is not None:
            self.lblGEH.setText(f"{geh:.2f}")
            self._style_geh_label(geh)
        else:
            self.lblGEH.setText("—")
            self.lblGEH.setStyleSheet(
                "font-family: monospace; font-size: 14px; "
                "font-weight: bold; color: #000000;")

    def _set_hourly_controls(self, available: bool):
        """Habilita el modo horario solo si el link trae horas en «Conteos»."""
        self.chkModoHorario.blockSignals(True)
        if not available:
            self.chkModoHorario.setChecked(False)
        self.chkModoHorario.setEnabled(available)
        self.chkModoHorario.blockSignals(False)
        self.spinHora.setEnabled(available
                                 and self.chkModoHorario.isChecked())

    def _on_hourly_mode_toggled(self, checked: bool):
        """Alterna diario/horario y repinta volúmenes y GEH."""
        if checked and not self._counts_hourly:
            self.chkModoHorario.blockSignals(True)
            self.chkModoHorario.setChecked(False)
            self.chkModoHorario.blockSignals(False)
            checked = False
        self.spinHora.setEnabled(bool(self._counts_hourly) and checked)
        self._render_volumes()

    def _on_hour_changed(self, _value):
        """Al cambiar la hora, recalcula el observado y el GEH mostrados."""
        if self.chkModoHorario.isChecked():
            self._render_volumes()

    def _configure_speed_spin(self):
        """Rango, decimales y sufijo del control según la unidad activa."""
        kmh = self._speed_unit == SPEED_UNIT_KMH
        self.spinFreespeed.blockSignals(True)
        self.spinFreespeed.setDecimals(1 if kmh else 2)
        self.spinFreespeed.setMaximum(
            MAX_SPEED_KMH if kmh else kmh_to_ms(MAX_SPEED_KMH))
        self.spinFreespeed.setSingleStep(1.0 if kmh else 0.5)
        self.spinFreespeed.setSuffix(" km/h" if kmh else " m/s")
        self.spinFreespeed.blockSignals(False)

    def _render_freespeed(self):
        """Muestra ``_freespeed_ms`` en la unidad activa y el equivalente."""
        self._configure_speed_spin()
        self.spinFreespeed.blockSignals(True)
        if self._freespeed_ms is None:
            self.spinFreespeed.setValue(0.0)
        else:
            self.spinFreespeed.setValue(
                speed_in_unit(self._freespeed_ms, self._speed_unit))
        self.spinFreespeed.blockSignals(False)
        self._speed_display = self.spinFreespeed.value()
        self._update_speed_secondary()

    def _current_speed_ms(self) -> float | None:
        """Velocidad del control en m/s sin redondear si no se editó.

        El spinbox muestra km/h con 1 decimal: convertir siempre esa vista
        alteraría el freespeed original (13.9 m/s → 50.0 km/h → 13.888… m/s).
        """
        if not self._freespeed_loaded:
            return None
        displayed = self.spinFreespeed.value()
        if self._speed_display is not None and displayed == self._speed_display:
            return self._freespeed_ms
        return speed_to_layer(displayed, self._speed_unit)

    def _update_speed_secondary(self, *_args):
        """Etiqueta secundaria con el valor en la unidad NO activa."""
        value_ms = self._current_speed_ms()
        if value_ms is None:
            self.lblFreespeedSecondary.setText("—")
            return
        if self._speed_unit == SPEED_UNIT_KMH:
            self.lblFreespeedSecondary.setText(f"= {value_ms:.2f} m/s")
        else:
            self.lblFreespeedSecondary.setText(
                f"= {ms_to_kmh(value_ms):.1f} km/h")

    def _on_speed_unit_toggled(self, checked: bool):
        """Cambia km/h ↔ m/s conservando la velocidad física."""
        self._freespeed_ms = self._current_speed_ms()
        self._speed_unit = SPEED_UNIT_MS if checked else SPEED_UNIT_KMH
        self._render_freespeed()

    def _get_link_id_from_feature(self, layer: QgsVectorLayer, feature: QgsFeature) -> str | None:
        """Extrae el link_id canónico del feature."""
        # Buscar campo de ID en la capa
        for fname in ('id', 'link_id', 'link'):
            idx = layer.fields().indexFromName(fname)
            if idx >= 0:
                value = feature[fname]
                if value is not None:
                    from .counts_logic import canonical_link_id
                    return canonical_link_id(value)
        return None

    def _get_current_layer_data(self, link_id: str) -> dict:
        """Obtiene datos del link en la capa actual (Resultados o Calibración)."""
        if not self._current_layer or not self._current_feature:
            return {}

        feature = self._current_feature
        data = {}
        for fname in ('vol_car', 'capacity', 'freespeed', 'length',
                      'v_c_ratio', 'LOS', 'permlanes', 'type'):
            idx = self._current_layer.fields().indexFromName(fname)
            if idx >= 0:
                value = feature[fname]
                if value is not None and str(value).strip() != '':
                    try:
                        data[fname] = float(value)
                    except (ValueError, TypeError):
                        data[fname] = value
        return data

    def _get_network_layer_data(self, link_id: str) -> dict:
        """Obtiene datos del link en la capa de red (mk_links)."""
        if not self._network_layer or not self._network_id_field:
            return {}

        from .counts_logic import canonical_link_id

        request = QgsFeatureRequest().setFilterExpression(
            f'"{self._network_id_field}" = \'{link_id}\''
        )
        for feature in self._network_layer.getFeatures(request):
            data = {}
            for fname in ('capacity', 'freespeed', 'length', 'vol_car',
                          'v_c_ratio', 'LOS', 'permlanes', 'type'):
                idx = self._network_layer.fields().indexFromName(fname)
                if idx >= 0:
                    value = feature[fname]
                    if value is not None and str(value).strip() != '':
                        try:
                            data[fname] = float(value)
                        except (ValueError, TypeError):
                            data[fname] = value
            return data
        return {}

    def _get_calibration_data(self, link_id: str) -> dict:
        """``observado`` y ``geh_max_hora`` del link en la calibración GEH."""
        project = QgsProject.instance()

        # Buscar la capa de calibración
        cal_layers = project.mapLayersByName(CALIBRATION_LAYER_NAME)
        if not cal_layers:
            # Intentar buscar en la capa actual si es la de calibración
            if self._current_layer and self._current_layer.name() == CALIBRATION_LAYER_NAME:
                cal_layer = self._current_layer
            else:
                return {}
        else:
            cal_layer = cal_layers[0]

        wanted = tuple(
            name for name in ('observado', 'geh_max_hora')
            if cal_layer.fields().indexFromName(name) >= 0)
        if not wanted:
            return {}

        # Buscar por link_id en la tabla de calibración
        for fname in ('link_id', 'link', 'id'):
            join_idx = cal_layer.fields().indexFromName(fname)
            if join_idx >= 0:
                request = QgsFeatureRequest().setFilterExpression(
                    f'"{fname}" = \'{link_id}\''
                )
                for feat in cal_layer.getFeatures(request):
                    data = {}
                    for name in wanted:
                        value = feat[name]
                        if value is None or str(value).strip() == '':
                            continue
                        try:
                            data[name] = float(value)
                        except (ValueError, TypeError):
                            continue
                    return data
                break
        return {}

    def _get_observed_volume(self, link_id: str) -> float | None:
        """Volumen observado DIARIO del link en la tabla de calibración."""
        return self._get_calibration_data(link_id).get('observado')

    def _calculate_geh(self, simulated: float | None, observed: float | None) -> float | None:
        """Calcula el GEH entre simulado y observado."""
        if simulated is None or observed is None:
            return None
        if simulated <= 0 and observed <= 0:
            return 0.0
        import math
        return math.sqrt(2.0 * (simulated - observed) ** 2 / (simulated + observed))

    def _style_geh_label(self, geh: float):
        """Aplica estilo al label del GEH según umbrales."""
        if geh < GEH_GOOD:
            color = "#2E7D32"  # Verde oscuro
        elif geh < GEH_ACCEPTABLE:
            color = "#F57F17"  # Amarillo/naranja
        else:
            color = "#C62828"  # Rojo
        self.lblGEH.setStyleSheet(
            f"font-family: monospace; font-size: 14px; font-weight: bold; color: {color};"
        )

    def _find_network_layer(self) -> tuple[QgsVectorLayer | None, str | None]:
        """Busca la capa de red de sesión (mk_links)."""
        project = QgsProject.instance()

        def is_session_mk_links(layer):
            return session_table(layer.source()) == "mk_links" or \
                   layer.customProperty("qgis2matsim/session_table") == "mk_links"

        # Primero: capa de red activa con evidencia
        active = self.iface.activeLayer()
        if active and is_network_layer(active) and is_session_mk_links(active):
            id_field = network_id_field(active)
            if id_field:
                return active, id_field

        # Segundo: buscar cualquier capa mk_links en el proyecto
        for layer in project.mapLayers().values():
            if is_session_mk_links(layer) and is_network_layer(layer):
                id_field = network_id_field(layer)
                if id_field:
                    return layer, id_field

        return None, None

    # -------------------------------------------------------------------- Acciones

    def _on_apply(self):
        """Aplica capacidad y velocidad a la capa de red (buffer de edición)."""
        if not self._network_layer or not self._current_link_id:
            return

        applied = []
        capacity = float(self.spinCapacity.value())
        if self._apply_attribute_change('capacity', capacity):
            applied.append(f"capacidad {capacity:.0f} veh/h")
        freespeed_ms = self._current_speed_ms()
        if freespeed_ms is not None:
            if self._apply_attribute_change('freespeed', freespeed_ms):
                self._freespeed_ms = freespeed_ms
                applied.append(f"velocidad {freespeed_ms:.2f} m/s")

        self._refresh_geh()
        if not applied:
            self._show_status(
                "No se pudo aplicar: la capa de red no tiene los campos "
                "capacity/freespeed")
            return
        self._show_status("Aplicado: " + ", ".join(applied))
        QgsMessageLog.logMessage(
            f"QuickAdjust: link {self._current_link_id} → "
            + ", ".join(applied), LOG_TAG, Qgis.Info)

    def _apply_attribute_change(self, attr_name: str, value: float) -> bool:
        """Aplica un cambio de atributo en la capa de red (buffer de edición)."""
        if not self._network_layer or not self._network_id_field or not self._current_link_id:
            return False

        if not self._network_layer.isEditable():
            if not self._network_layer.startEditing():
                QgsMessageLog.logMessage(
                    f"No se pudo poner en edición la capa {self._network_layer.name()}",
                    LOG_TAG, Qgis.Warning)
                return False

        # Buscar feature por link_id
        request = QgsFeatureRequest().setFilterExpression(
            f'"{self._network_id_field}" = \'{self._current_link_id}\''
        )
        for feature in self._network_layer.getFeatures(request):
            idx = self._network_layer.fields().indexFromName(attr_name)
            if idx >= 0:
                success = self._network_layer.changeAttributeValue(feature.id(), idx, value)
                if success:
                    # No commit aquí: el usuario debe ejecutar "Registrar ediciones de red"
                    # para confirmar en el journal y el GPKG
                    return True
                else:
                    QgsMessageLog.logMessage(
                        f"Error cambiando {attr_name} en feature {feature.id()}",
                        LOG_TAG, Qgis.Warning)
                    return False
        return False

    def _refresh_geh(self):
        """Recalcula volúmenes y GEH tras aplicar, conservando el modo."""
        link_id = self._current_link_id
        current = self._get_current_layer_data(link_id)
        network = self._get_network_layer_data(link_id)
        self._simulated_daily = (
            current.get('vol_car') if current.get('vol_car') is not None
            else network.get('vol_car'))
        calibration = self._get_calibration_data(link_id)
        self._observed_daily = calibration.get('observado')
        self._geh_max_hora = calibration.get('geh_max_hora')
        self._simulated_hourly = self._get_simulated_hourly(link_id)
        self._counts_hourly, self._counts_daily = self._get_counts_hours(
            link_id)
        self._set_hourly_controls(bool(self._counts_hourly))
        self._status_base = (self._counts_status(link_id)
                             or f"Link {link_id} cargado")
        self._render_volumes()

    def _on_zoom_to_link(self):
        """Hace zoom al link en el canvas."""
        if not self._network_layer or not self._network_id_field or not self._current_link_id:
            return

        request = QgsFeatureRequest().setFilterExpression(
            f'"{self._network_id_field}" = \'{self._current_link_id}\''
        ).setLimit(1)

        for feature in self._network_layer.getFeatures(request):
            geom = feature.geometry()
            if geom and not geom.isNull():
                canvas = self.iface.mapCanvas()
                canvas.setExtent(geom.boundingBox())
                canvas.refresh()
                self._show_status(f"Zoom al link {self._current_link_id}")
                return

        self._show_status("No se pudo hacer zoom: geometría inválida")

    # -------------------------------------------------------------------- Utilidades

    def _show_status(self, text: str):
        self.lblStatus.setText(text)
        self.lblStatus.setVisible(bool(text))


# ------------------------------------------------------------------------ Helpers para integración

def open_quick_adjust_for_feature(iface, layer: QgsVectorLayer, feature: QgsFeature):
    """Función helper para abrir el panel desde otras partes del plugin."""
    # Importar aquí para evitar importación circular
    from .mainPlugin import MatsimPlugin

    # Buscar la instancia del plugin
    plugin_instance = None
    for attr in dir(iface):
        if 'qgis2matsim' in attr.lower():
            obj = getattr(iface, attr)
            if hasattr(obj, 'quick_adjust_dock'):
                plugin_instance = obj
                break

    if plugin_instance is None:
        # Buscar en los docks existentes
        from qgis.PyQt.QtWidgets import QDockWidget
        for dock in iface.mainWindow().findChildren(QDockWidget):
            if isinstance(dock, QuickAdjustmentPanel):
                dock.show_for_feature(layer, feature)
                return

    # Si no existe, crear uno nuevo (fallback)
    from .panel_quick_adjust import QuickAdjustmentPanel
    dock = QuickAdjustmentPanel(iface, iface.mainWindow())
    iface.addDockWidget(Qt.RightDockWidgetArea, dock)
    dock.show_for_feature(layer, feature)