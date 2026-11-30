"""Tests para el Panel de Ajuste Rápido (F5.x).

Cubre:
- Apertura del panel con feature válido
- Cálculo correcto del GEH
- Modificación de capacity y freespeed
- Persistencia vía journal (integración con edit_logic)
"""

import sys
from pathlib import Path

import pytest

qgis = pytest.importorskip("qgis")
from qgis.core import QgsFeatureRequest

REPO = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = REPO / "plugin"

for _path in (REPO / "src", PLUGIN_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))


class _Bar:
    """Mock de QgsMessageBar."""

    def __init__(self):
        self.calls = []

    def pushMessage(self, title, message, level=0, duration=3):
        self.calls.append((level, f"{title}: {message}"))

    def pushInfo(self, title, message, duration=3):
        self.pushMessage(title, message, level=0, duration=duration)

    def pushSuccess(self, title, message, duration=3):
        self.pushMessage(title, message, level=1, duration=duration)

    def pushWarning(self, title, message, duration=3):
        self.pushMessage(title, message, level=2, duration=duration)

    def pushCritical(self, title, message, duration=3):
        self.pushMessage(title, message, level=3, duration=duration)


class _MockMainWindow:
    """Mock de QMainWindow para parent del dock."""
    pass


class _MockDock:
    """Mock del QuickAdjustmentPanel para tests headless."""
    def __init__(self):
        self.visible = False

    def setVisible(self, visible):
        self.visible = bool(visible)

    def isVisible(self):
        return self.visible

    def show_for_feature(self, layer, feature):
        self.setVisible(True)

    def raise_(self):
        pass


class _Canvas:
    """Mock de QgsMapCanvas."""

    def __init__(self):
        self._map_tool = None
        self._extent = None

    def mapTool(self):
        return self._map_tool

    def setMapTool(self, tool):
        self._map_tool = tool
        if hasattr(tool, 'activate'):
            tool.activate()

    def unsetMapTool(self, tool):
        if self._map_tool is tool:
            self._map_tool = None

    def setExtent(self, extent):
        self._extent = extent

    def refresh(self):
        pass


class _Iface:
    """Mock de iface."""

    def __init__(self, active_layer=None):
        self.active_layer = active_layer
        self.bar = _Bar()
        self.canvas = _Canvas()
        self.main_window = _MockMainWindow()

    def activeLayer(self):
        return self.active_layer

    def mapCanvas(self):
        return self.canvas

    def messageBar(self):
        return self.bar

    def mainWindow(self):
        return self.main_window

    def addDockWidget(self, area, dock):
        pass

    def removeDockWidget(self, dock):
        pass


def _memory_links_layer(name="Resultados"):
    """Crea una capa de memoria con links de prueba."""
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsVectorLayer

    layer = QgsVectorLayer(
        "LineString?crs=EPSG:25830"
        "&field=id:string(20)"
        "&field=capacity:double"
        "&field=freespeed:double"
        "&field=length:double"
        "&field=vol_car:double"
        "&field=v_c_ratio:double"
        "&field=LOS:string(1)",
        name, "memory")
    assert layer.isValid()

    features = []
    for link_id, start, end, capacity, freespeed, length, vol_car in (
        ("l1", (0.0, 0.0), (100.0, 0.0), 1800.0, 13.9, 100.0, 1500.0),
        ("l2", (100.0, 0.0), (100.0, 100.0), 3600.0, 27.8, 100.0, 3000.0),
        ("l3", (0.0, 100.0), (100.0, 100.0), 1200.0, 10.0, 100.0, 800.0),
    ):
        feature = QgsFeature(layer.fields())
        feature.setAttributes([link_id, capacity, freespeed, length, vol_car, 0.0, ''])
        feature.setGeometry(QgsGeometry.fromPolylineXY([
            QgsPointXY(*start), QgsPointXY(*end)]))
        features.append(feature)

    layer.dataProvider().addFeatures(features)
    layer.updateExtents()
    return layer


def _memory_calibration_layer():
    """Crea la tabla de calibración GEH en memoria."""
    from qgis.core import QgsFeature, QgsVectorLayer

    from qgis2matsim.counts_layers import create_geh_layer, GEH_LAYER_NAME
    from qgis.core import QgsProject

    project = QgsProject.instance()
    rows = [
        {"link_id": "l1", "observado": 1500.0, "modelado": 1500.0, "geh": 0.0, "geh_max_hora": None},
        {"link_id": "l2", "observado": 3000.0, "modelado": 3000.0, "geh": 0.0, "geh_max_hora": None},
        {"link_id": "l3", "observado": 1000.0, "modelado": 800.0, "geh": 6.8, "geh_max_hora": None},
    ]
    layer = create_geh_layer(project, rows)
    return layer


def _session_network_layer():
    """Crea una capa de red de sesión (mk_links) en memoria."""
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsVectorLayer

    layer = QgsVectorLayer(
        "LineString?crs=EPSG:25830"
        "&field=id:string(20)"
        "&field=capacity:double"
        "&field=freespeed:double"
        "&field=length:double"
        "&field=permlanes:integer"
        "&field=modes:string(50)"
        "&field=from_id:string(20)"
        "&field=to_id:string(20)",
        "MATSim links", "memory")
    assert layer.isValid()

    # Simular que es una capa de sesión mk_links
    layer.setCustomProperty("qgis2matsim/session_table", "mk_links")

    features = []
    for link_id, start, end, capacity, freespeed, length in (
        ("l1", (0.0, 0.0), (100.0, 0.0), 1800.0, 13.9, 100.0),
        ("l2", (100.0, 0.0), (100.0, 100.0), 3600.0, 27.8, 100.0),
        ("l3", (0.0, 100.0), (100.0, 100.0), 1200.0, 10.0, 100.0),
    ):
        feature = QgsFeature(layer.fields())
        feature.setAttributes([link_id, capacity, freespeed, length, 1, 'car', 'n1', 'n2'])
        feature.setGeometry(QgsGeometry.fromPolylineXY([
            QgsPointXY(*start), QgsPointXY(*end)]))
        features.append(feature)

    layer.dataProvider().addFeatures(features)
    layer.updateExtents()
    return layer


@pytest.fixture
def project(qgis_app):
    from qgis.core import QgsProject

    project = QgsProject.instance()
    project.removeAllMapLayers()
    yield project
    project.removeAllMapLayers()


def test_quick_adjust_panel_opens_for_resultados_layer(project, qgis_app):
    """Verifica que el panel se abre con un feature de la capa Resultados."""
    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel

    iface = _Iface()
    results_layer = _memory_links_layer("Resultados")
    project.addMapLayer(results_layer)

    cal_layer = _memory_calibration_layer()
    project.addMapLayer(cal_layer)

    network_layer = _session_network_layer()
    project.addMapLayer(network_layer)

    dock = QuickAdjustmentPanel(iface)
    feature = next(results_layer.getFeatures())
    dock.show_for_feature(results_layer, feature)

    assert dock.isVisible()
    assert dock.lblLinkId.text() == "Link: l1"
    assert "1500" in dock.lblVolumenObservado.text()
    assert "1500" in dock.lblVolumenSimulado.text()
    assert dock.spinCapacity.value() == 1800.0
    assert dock.spinFreespeed.value() == 13.9


def test_quick_adjust_panel_opens_for_calibration_layer(project, qgis_app):
    """Verifica que el panel se abre con un feature de la capa Calibración GEH."""
    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel
    from qgis2matsim.counts_layers import GEH_LAYER_NAME

    iface = _Iface()
    results_layer = _memory_links_layer("Resultados")
    project.addMapLayer(results_layer)

    cal_layer = _memory_calibration_layer()
    project.addMapLayer(cal_layer)

    network_layer = _session_network_layer()
    project.addMapLayer(network_layer)

    dock = QuickAdjustmentPanel(iface)
    feature = next(cal_layer.getFeatures())
    dock.show_for_feature(cal_layer, feature)

    assert dock.isVisible()
    assert dock.lblLinkId.text() == "Link: l1"


def test_geh_calculation_correct(project, qgis_app):
    """Verifica que el GEH se calcula correctamente."""
    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel

    iface = _Iface()
    results_layer = _memory_links_layer("Resultados")
    project.addMapLayer(results_layer)

    cal_layer = _memory_calibration_layer()
    project.addMapLayer(cal_layer)

    network_layer = _session_network_layer()
    project.addMapLayer(network_layer)

    dock = QuickAdjustmentPanel(iface)

    # l1: observado=1500, modelado=1500 -> GEH=0
    feature = next(results_layer.getFeatures(QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    dock.show_for_feature(results_layer, feature)
    assert "0.00" in dock.lblGEH.text()

    # l3: observado=1000, modelado=800 -> GEH=sqrt(2*(200)^2/1800) ≈ 6.8
    feature = next(results_layer.getFeatures(QgsFeatureRequest().setFilterExpression('"id" = \'l3\'')))
    dock.show_for_feature(results_layer, feature)
    geh_text = dock.lblGEH.text()
    assert geh_text != "—"
    geh_value = float(geh_text)
    assert 6.5 < geh_value < 7.2  # ~6.8


def test_geh_styling_green_yellow_red(project, qgis_app):
    """Verifica que el color del GEH cambia según umbrales."""
    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel
    from qgis2matsim.counts_layers import GEH_GOOD, GEH_ACCEPTABLE

    iface = _Iface()
    results_layer = _memory_links_layer("Resultados")
    project.addMapLayer(results_layer)

    cal_layer = _memory_calibration_layer()
    project.addMapLayer(cal_layer)

    network_layer = _session_network_layer()
    project.addMapLayer(network_layer)

    dock = QuickAdjustmentPanel(iface)

    # l1: GEH=0 -> verde (<5)
    feature = next(results_layer.getFeatures(QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    dock.show_for_feature(results_layer, feature)
    style = dock.lblGEH.styleSheet()
    assert "#2E7D32" in style  # verde oscuro

    # l3: GEH≈6.8 -> amarillo (5-10)
    feature = next(results_layer.getFeatures(QgsFeatureRequest().setFilterExpression('"id" = \'l3\'')))
    dock.show_for_feature(results_layer, feature)
    style = dock.lblGEH.styleSheet()
    assert "#F57F17" in style  # amarillo/naranja


def test_double_capacity_button(project, qgis_app):
    """Verifica que el botón 'Aumentar capacidad al doble' funciona."""
    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel

    iface = _Iface()
    results_layer = _memory_links_layer("Resultados")
    project.addMapLayer(results_layer)

    cal_layer = _memory_calibration_layer()
    project.addMapLayer(cal_layer)

    network_layer = _session_network_layer()
    project.addMapLayer(network_layer)

    dock = QuickAdjustmentPanel(iface)
    feature = next(results_layer.getFeatures(QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    dock.show_for_feature(results_layer, feature)

    initial_capacity = dock.spinCapacity.value()
    assert initial_capacity == 1800.0

    # Simular clic en botón
    dock._on_double_capacity()

    new_capacity = dock.spinCapacity.value()
    assert new_capacity == 3600.0  # 1800 * 2

    # Verificar que se escribió en la capa de red
    network_feat = next(network_layer.getFeatures(QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    assert network_feat["capacity"] == 3600.0


def test_halve_capacity_button(project, qgis_app):
    """Verifica que el botón 'Reducir capacidad a la mitad' funciona."""
    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel

    iface = _Iface()
    results_layer = _memory_links_layer("Resultados")
    project.addMapLayer(results_layer)

    cal_layer = _memory_calibration_layer()
    project.addMapLayer(cal_layer)

    network_layer = _session_network_layer()
    project.addMapLayer(network_layer)

    dock = QuickAdjustmentPanel(iface)
    feature = next(results_layer.getFeatures(QgsFeatureRequest().setFilterExpression('"id" = \'l2\'')))
    dock.show_for_feature(results_layer, feature)

    initial_capacity = dock.spinCapacity.value()
    assert initial_capacity == 3600.0

    # Simular clic en botón
    dock._on_halve_capacity()

    new_capacity = dock.spinCapacity.value()
    assert new_capacity == 1800.0  # 3600 / 2


def test_adjust_freespeed_button(project, qgis_app):
    """Verifica que el botón 'Ajustar velocidad' abre input y aplica cambio."""
    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel
    from qgis.PyQt.QtWidgets import QInputDialog

    iface = _Iface()
    results_layer = _memory_links_layer("Resultados")
    project.addMapLayer(results_layer)

    cal_layer = _memory_calibration_layer()
    project.addMapLayer(cal_layer)

    network_layer = _session_network_layer()
    project.addMapLayer(network_layer)

    dock = QuickAdjustmentPanel(iface)
    feature = next(results_layer.getFeatures(QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    dock.show_for_feature(results_layer, feature)

    initial_freespeed = dock.spinFreespeed.value()
    assert initial_freespeed == 13.9

    # Mockear QInputDialog.getDouble
    original_get_double = QInputDialog.getDouble
    QInputDialog.getDouble = lambda *args, **kwargs: (20.0, True)

    try:
        dock._on_adjust_freespeed()
        new_freespeed = dock.spinFreespeed.value()
        assert new_freespeed == 20.0

        # Verificar en capa de red
        network_feat = next(network_layer.getFeatures(QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
        assert network_feat["freespeed"] == 20.0
    finally:
        QInputDialog.getDouble = original_get_double


def test_spinbox_direct_edit_updates_network_layer(project, qgis_app):
    """Verifica que editar directamente el spinbox actualiza la capa de red."""
    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel

    iface = _Iface()
    results_layer = _memory_links_layer("Resultados")
    project.addMapLayer(results_layer)

    cal_layer = _memory_calibration_layer()
    project.addMapLayer(cal_layer)

    network_layer = _session_network_layer()
    project.addMapLayer(network_layer)

    dock = QuickAdjustmentPanel(iface)
    feature = next(results_layer.getFeatures(QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    dock.show_for_feature(results_layer, feature)

    # Cambiar capacidad directamente en el spinbox
    dock.spinCapacity.setValue(2500.0)

    # Verificar en capa de red
    network_feat = next(network_layer.getFeatures(QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    assert network_feat["capacity"] == 2500.0


def test_zoom_to_link_works(project, qgis_app):
    """Verifica que el botón 'Ver en el mapa' hace zoom al link."""
    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel

    iface = _Iface()
    results_layer = _memory_links_layer("Resultados")
    project.addMapLayer(results_layer)

    cal_layer = _memory_calibration_layer()
    project.addMapLayer(cal_layer)

    network_layer = _session_network_layer()
    project.addMapLayer(network_layer)

    dock = QuickAdjustmentPanel(iface)
    feature = next(results_layer.getFeatures(QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    dock.show_for_feature(results_layer, feature)

    dock._on_zoom_to_link()

    # Verificar que se llamó setExtent en el canvas
    assert iface.canvas._extent is not None


def test_panel_disabled_without_network_layer(project, qgis_app):
    """Verifica que el panel deshabilita acciones si no hay capa de red de sesión."""
    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel

    iface = _Iface()
    results_layer = _memory_links_layer("Resultados")
    project.addMapLayer(results_layer)

    cal_layer = _memory_calibration_layer()
    project.addMapLayer(cal_layer)

    # NO añadimos la capa de red de sesión

    dock = QuickAdjustmentPanel(iface)
    feature = next(results_layer.getFeatures())
    dock.show_for_feature(results_layer, feature)

    # Botones deben estar deshabilitados
    assert not dock.btnDoubleCapacity.isEnabled()
    assert not dock.btnHalveCapacity.isEnabled()


def test_quick_adjust_click_on_link(project, qgis_app):
    """Verifica que el panel muestra datos al recibir un feature."""
    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel

    iface = _Iface()
    results_layer = _memory_links_layer("Resultados")
    project.addMapLayer(results_layer)

    cal_layer = _memory_calibration_layer()
    project.addMapLayer(cal_layer)

    network_layer = _session_network_layer()
    project.addMapLayer(network_layer)

    dock = QuickAdjustmentPanel(iface)
    feature = next(results_layer.getFeatures(QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    dock.show_for_feature(results_layer, feature)

    assert dock.isVisible()
    assert dock.lblLinkId.text() == "Link: l1"
    assert "1500" in dock.lblVolumenObservado.text()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])