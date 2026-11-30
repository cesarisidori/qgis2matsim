"""Panel de Ajuste Rápido de Link (F5.x).

Panel lateral (QDockWidget) que se abre al hacer clic en un link de la capa
"Resultados" o en la tabla de calibración. Muestra:
- Volumen Observado (del CSV de conteos)
- Volumen Simulado (del vol_car de la capa)
- GEH calculado
- Capacidad actual del link

Ofrece botones para:
- Aumentar capacidad al doble (×2)
- Reducir capacidad a la mitad (÷2)
- Ajustar velocidad (input personalizado)
- Ver en el mapa (zoom al link)

Los cambios de capacidad o velocidad se guardan en la capa de red (mk_links del
GPKG de sesión) y luego, al ejecutar "Registrar ediciones de red", en el journal.
"""

import os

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
from qgis.PyQt.QtWidgets import QDockWidget, QInputDialog, QMessageBox

from .counts_layers import GEH_LAYER_NAME, GEH_GOOD, GEH_ACCEPTABLE, is_network_layer, network_id_field
from .edit_logic import session_table
LOG_TAG = "QGIS2MATSim"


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

        # Conectar botones
        self.btnDoubleCapacity.clicked.connect(self._on_double_capacity)
        self.btnHalveCapacity.clicked.connect(self._on_halve_capacity)
        self.btnAdjustFreespeed.clicked.connect(self._on_adjust_freespeed)
        self.btnZoomToLink.clicked.connect(self._on_zoom_to_link)

        # Conectar spinboxes para edición directa
        self.spinCapacity.valueChanged.connect(self._on_capacity_changed)
        self.spinFreespeed.valueChanged.connect(self._on_freespeed_changed)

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
        self.spinCapacity.setValue(0)
        self.spinFreespeed.setValue(0)
        self.lblLength.setText("—")
        self._current_layer = None
        self._current_feature = None
        self._current_link_id = None
        self._network_layer = None
        self._network_id_field = None
        self._is_session_layer = False
        self._disable_actions()
        self._show_status("Selecciona un link en la capa \"Resultados\" o \"Calibración GEH\"")

    def _disable_actions(self):
        self.btnDoubleCapacity.setEnabled(False)
        self.btnHalveCapacity.setEnabled(False)
        self.btnAdjustFreespeed.setEnabled(False)
        self.btnZoomToLink.setEnabled(False)
        self.spinCapacity.setEnabled(False)
        self.spinFreespeed.setEnabled(False)

    def _enable_actions(self):
        self.btnDoubleCapacity.setEnabled(True)
        self.btnHalveCapacity.setEnabled(True)
        self.btnAdjustFreespeed.setEnabled(True)
        self.btnZoomToLink.setEnabled(True)
        self.spinCapacity.setEnabled(True)
        self.spinFreespeed.setEnabled(True)

    # -------------------------------------------------------------------- Carga de datos

    def _load_and_display_data(self, link_id: str):
        """Carga y muestra todos los datos del link."""
        # 1. Datos de la capa actual (Resultados o Calibración)
        current_data = self._get_current_layer_data(link_id)

        # 2. Datos de la capa de red (capacity, freespeed, length)
        network_data = self._get_network_layer_data(link_id)

        # 3. Volumen observado desde la capa de calibración (si existe)
        observed = self._get_observed_volume(link_id)

        # Actualizar UI
        self.lblLinkId.setText(f"Link: {link_id}")

        # Volumen observado
        if observed is not None:
            self.lblVolumenObservado.setText(f"{observed:.0f} veh/h")
        else:
            self.lblVolumenObservado.setText("— (sin conteo)")

        # Volumen simulado
        simulated = current_data.get('vol_car') or network_data.get('vol_car')
        if simulated is not None:
            self.lblVolumenSimulado.setText(f"{simulated:.0f} veh/h")
        else:
            self.lblVolumenSimulado.setText("—")

        # GEH
        geh = self._calculate_geh(simulated, observed)
        if geh is not None:
            self.lblGEH.setText(f"{geh:.2f}")
            self._style_geh_label(geh)
        else:
            self.lblGEH.setText("—")
            self.lblGEH.setStyleSheet("font-family: monospace; font-size: 14px; font-weight: bold; color: #000000;")

        # Capacidad
        capacity = network_data.get('capacity') or current_data.get('capacity')
        if capacity is not None:
            self.spinCapacity.blockSignals(True)
            self.spinCapacity.setValue(capacity)
            self.spinCapacity.blockSignals(False)

        # Freespeed
        freespeed = network_data.get('freespeed') or current_data.get('freespeed')
        if freespeed is not None:
            self.spinFreespeed.blockSignals(True)
            self.spinFreespeed.setValue(freespeed)
            self.spinFreespeed.blockSignals(False)

        # Longitud (solo lectura)
        length = network_data.get('length') or current_data.get('length')
        if length is not None:
            self.lblLength.setText(f"{length:.1f} m")
        else:
            self.lblLength.setText("—")

        self._show_status(f"Link {link_id} cargado")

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
        for fname in ('vol_car', 'capacity', 'freespeed', 'length', 'v_c_ratio', 'LOS'):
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
            for fname in ('capacity', 'freespeed', 'length', 'vol_car', 'v_c_ratio', 'LOS'):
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

    def _get_observed_volume(self, link_id: str) -> float | None:
        """Obtiene el volumen observado del link desde la capa de calibración GEH."""
        project = QgsProject.instance()

        # Buscar la capa de calibración
        cal_layers = project.mapLayersByName(CALIBRATION_LAYER_NAME)
        if not cal_layers:
            # Intentar buscar en la capa actual si es la de calibración
            if self._current_layer and self._current_layer.name() == CALIBRATION_LAYER_NAME:
                cal_layer = self._current_layer
            else:
                return None
        else:
            cal_layer = cal_layers[0]

        # La tabla de calibración tiene el campo 'observado'
        idx = cal_layer.fields().indexFromName('observado')
        if idx < 0:
            return None

        # Buscar por link_id en la tabla de calibración
        for fname in ('link_id', 'link', 'id'):
            join_idx = cal_layer.fields().indexFromName(fname)
            if join_idx >= 0:
                request = QgsFeatureRequest().setFilterExpression(
                    f'"{fname}" = \'{link_id}\''
                )
                for feat in cal_layer.getFeatures(request):
                    value = feat['observado']
                    if value is not None and str(value).strip() != '':
                        try:
                            return float(value)
                        except (ValueError, TypeError):
                            pass
                break
        return None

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

    def _on_double_capacity(self):
        """Duplica la capacidad del link actual."""
        self._modify_capacity(2.0, "Capacidad duplicada")

    def _on_halve_capacity(self):
        """Reduce la capacidad a la mitad."""
        self._modify_capacity(0.5, "Capacidad reducida a la mitad")

    def _modify_capacity(self, factor: float, action_name: str):
        """Modifica la capacidad multiplicando por factor."""
        if not self._network_layer or not self._current_link_id:
            return

        # Obtener valor actual
        current = self.spinCapacity.value()
        if current <= 0:
            QMessageBox.warning(self, "QGIS2MATSim", "La capacidad actual es 0 o inválida")
            return

        new_value = current * factor

        # Actualizar en la capa de red
        if self._apply_attribute_change('capacity', new_value):
            self.spinCapacity.blockSignals(True)
            self.spinCapacity.setValue(new_value)
            self.spinCapacity.blockSignals(False)

            # Recalcular GEH si hay vol_car
            self._refresh_geh()

            self._show_status(f"{action_name}: {current:.0f} → {new_value:.0f}")
            QgsMessageLog.logMessage(
                f"QuickAdjust: {action_name} para link {self._current_link_id} "
                f"({current:.0f} → {new_value:.0f})",
                LOG_TAG, Qgis.Info)

    def _on_adjust_freespeed(self):
        """Abre diálogo para ajustar la velocidad libre."""
        if not self._network_layer or not self._current_link_id:
            return

        current = self.spinFreespeed.value()
        value, ok = QInputDialog.getDouble(
            self, "Ajustar velocidad libre",
            f"Nueva velocidad libre (m/s) para link {self._current_link_id}:",
            current, 0.1, 130.0, 2)
        if ok:
            if self._apply_attribute_change('freespeed', value):
                self.spinFreespeed.blockSignals(True)
                self.spinFreespeed.setValue(value)
                self.spinFreespeed.blockSignals(False)
                self._show_status(f"Velocidad ajustada: {current:.2f} → {value:.2f} m/s")
                QgsMessageLog.logMessage(
                    f"QuickAdjust: Freespeed ajustado para link {self._current_link_id} "
                    f"({current:.2f} → {value:.2f} m/s)",
                    LOG_TAG, Qgis.Info)

    def _on_capacity_changed(self, value: float):
        """Cambio directo en el spinbox de capacidad."""
        if self._current_link_id and self._network_layer:
            self._apply_attribute_change('capacity', value)
            self._refresh_geh()

    def _on_freespeed_changed(self, value: float):
        """Cambio directo en el spinbox de freespeed."""
        if self._current_link_id and self._network_layer:
            self._apply_attribute_change('freespeed', value)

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
        """Recalcula y actualiza el GEH mostrado."""
        simulated = self._get_current_layer_data(self._current_link_id).get('vol_car')
        if simulated is None:
            # Intentar en la capa de red
            network_data = self._get_network_layer_data(self._current_link_id)
            simulated = network_data.get('vol_car')

        observed = self._get_observed_volume(self._current_link_id)
        geh = self._calculate_geh(simulated, observed)
        if geh is not None:
            self.lblGEH.setText(f"{geh:.2f}")
            self._style_geh_label(geh)
        else:
            self.lblGEH.setText("—")
            self.lblGEH.setStyleSheet("font-family: monospace; font-size: 14px; font-weight: bold; color: #000000;")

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