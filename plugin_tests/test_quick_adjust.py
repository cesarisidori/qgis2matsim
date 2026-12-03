"""Tests para el Panel de Ajuste Rápido (F5.x).

Cubre:
- Apertura del panel con feature válido
- Cálculo correcto del GEH
- Modificación de capacity, freespeed, permlanes y modes
- Persistencia vía journal (buffer y «Aplicar y Registrar»)
- Tabla horaria 24 h observado vs simulado desde linkstats.txt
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


def _memory_links_layer(name="Resultados", hourly_field=None,
                        hourly_value=None):
    """Crea una capa de memoria con links de prueba."""
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsVectorLayer

    uri = ("LineString?crs=EPSG:25830"
           "&field=id:string(20)"
           "&field=capacity:double"
           "&field=freespeed:double"
           "&field=length:double"
           "&field=vol_car:double"
           "&field=v_c_ratio:double"
           "&field=LOS:string(1)")
    if hourly_field:
        uri += f"&field={hourly_field}:double"
    layer = QgsVectorLayer(uri, name, "memory")
    assert layer.isValid()

    features = []
    for link_id, start, end, capacity, freespeed, length, vol_car in (
        ("l1", (0.0, 0.0), (100.0, 0.0), 1800.0, 13.9, 100.0, 1500.0),
        ("l2", (100.0, 0.0), (100.0, 100.0), 3600.0, 27.8, 100.0, 3000.0),
        ("l3", (0.0, 100.0), (100.0, 100.0), 1200.0, 10.0, 100.0, 800.0),
    ):
        feature = QgsFeature(layer.fields())
        attributes = [link_id, capacity, freespeed, length, vol_car, 0.0, '']
        if hourly_field:
            attributes.append(
                (hourly_value if link_id == "l1" else 0.0))
        feature.setAttributes(attributes)
        feature.setGeometry(QgsGeometry.fromPolylineXY([
            QgsPointXY(*start), QgsPointXY(*end)]))
        features.append(feature)

    layer.dataProvider().addFeatures(features)
    layer.updateExtents()
    return layer


def _memory_calibration_layer(geh_max_hora=None):
    """Crea la tabla de calibración GEH en memoria."""
    from qgis.core import QgsFeature, QgsVectorLayer

    from qgis2matsim.counts_layers import create_geh_layer, GEH_LAYER_NAME
    from qgis.core import QgsProject

    project = QgsProject.instance()
    rows = [
        {"link_id": "l1", "observado": 1500.0, "modelado": 1500.0, "geh": 0.0, "geh_max_hora": geh_max_hora},
        {"link_id": "l2", "observado": 3000.0, "modelado": 3000.0, "geh": 0.0, "geh_max_hora": None},
        {"link_id": "l3", "observado": 1000.0, "modelado": 800.0, "geh": 6.8, "geh_max_hora": None},
    ]
    layer = create_geh_layer(project, rows)
    return layer


def _counts_layer(hours, link_id="l1", daily=None):
    """Capa «Conteos» con filas horarias (``{hora: volumen}``) y diaria."""
    from qgis.core import QgsCoordinateReferenceSystem, QgsProject

    from qgis2matsim.counts_layers import create_counts_layer

    rows = [
        {"link_id": link_id, "volumen_observado": volume, "hora": hour,
         "x": 50.0, "y": 0.0}
        for hour, volume in sorted(hours.items())
    ]
    if daily is not None:
        rows.append({"link_id": link_id, "volumen_observado": daily,
                     "hora": 0, "x": 50.0, "y": 0.0})
    return create_counts_layer(
        QgsProject.instance(), rows, QgsCoordinateReferenceSystem("EPSG:25830"))


def _session_network_layer(include_context=True):
    """Crea una capa de red de sesión (mk_links) en memoria."""
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsVectorLayer

    uri = ("LineString?crs=EPSG:25830"
           "&field=id:string(20)"
           "&field=capacity:double"
           "&field=freespeed:double"
           "&field=length:double")
    if include_context:
        uri += "&field=permlanes:integer&field=type:string(20)"
    uri += "&field=modes:string(50)&field=from_id:string(20)"
    uri += "&field=to_id:string(20)"
    layer = QgsVectorLayer(uri, "MATSim links", "memory")
    assert layer.isValid()

    # Simular que es una capa de sesión mk_links
    layer.setCustomProperty("qgis2matsim/session_table", "mk_links")

    features = []
    for (link_id, start, end, capacity, freespeed, length,
         permlanes, link_type) in (
        ("l1", (0.0, 0.0), (100.0, 0.0), 1800.0, 13.9, 100.0, 2,
         "primary"),
        ("l2", (100.0, 0.0), (100.0, 100.0), 3600.0, 27.8, 100.0, 3,
         "motorway"),
        ("l3", (0.0, 100.0), (100.0, 100.0), 1200.0, 10.0, 100.0, 1,
         "residential"),
    ):
        attributes = [link_id, capacity, freespeed, length]
        if include_context:
            attributes += [permlanes, link_type]
        attributes += ['car', 'n1', 'n2']
        feature = QgsFeature(layer.fields())
        feature.setAttributes(attributes)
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
    # La velocidad se muestra en km/h por defecto (13.9 m/s × 3.6 = 50.04).
    assert dock.spinFreespeed.value() == pytest.approx(50.0, abs=0.1)
    assert "km/h" in dock.spinFreespeed.suffix()
    assert "13.9" in dock.lblFreespeedSecondary.text()
    assert dock.spinPermLanes.value() == 2.0
    assert dock.editModes.text() == "car"
    assert dock.lblLinkType.text() == "primary"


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


def test_spinboxes_no_escriben_hasta_aplicar(project, qgis_app):
    """Editar los spinboxes no toca la capa; «Aplicar» escribe en el buffer."""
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

    dock.spinCapacity.setValue(2500.0)
    network_feat = next(network_layer.getFeatures(QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    assert network_feat["capacity"] == 1800.0  # sin aplicar, intacto

    dock._on_apply()

    network_feat = next(network_layer.getFeatures(QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    assert network_feat["capacity"] == 2500.0
    # Se escribe en el buffer de edición, no se hace commit.
    assert network_layer.isEditable()


def test_aplicar_velocidad_en_kmh_convierte_a_ms(project, qgis_app):
    """La velocidad editada en km/h se guarda en m/s (72 km/h = 20 m/s)."""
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

    assert dock.spinFreespeed.suffix().strip() == "km/h"
    dock.spinFreespeed.setValue(72.0)
    dock._on_apply()

    network_feat = next(network_layer.getFeatures(QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    assert network_feat["freespeed"] == pytest.approx(20.0)


def test_aplicar_solo_capacidad_no_altera_freespeed(project, qgis_app):
    """Aplicar sin tocar la velocidad conserva el freespeed exacto de MATSim."""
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

    dock.spinCapacity.setValue(2400.0)
    dock._on_apply()

    network_feat = next(network_layer.getFeatures(QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    assert network_feat["capacity"] == 2400.0
    assert network_feat["freespeed"] == pytest.approx(13.9)


def test_toggle_ms_conserva_la_velocidad_y_aplica(project, qgis_app):
    """El toggle km/h ↔ m/s conserva la velocidad y aplica en m/s."""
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

    assert not dock.chkFreespeedMs.isChecked()
    dock.chkFreespeedMs.setChecked(True)

    assert dock.spinFreespeed.suffix().strip() == "m/s"
    assert dock.spinFreespeed.value() == pytest.approx(13.9, abs=0.01)
    assert "50.0" in dock.lblFreespeedSecondary.text()  # equivalente en km/h

    dock.spinFreespeed.setValue(20.0)
    dock._on_apply()

    network_feat = next(network_layer.getFeatures(QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    assert network_feat["freespeed"] == pytest.approx(20.0)
    assert "72.0 km/h" in dock.lblFreespeedSecondary.text()


def test_contexto_sin_campos_muestra_guion(project, qgis_app):
    """Sin permlanes/type en la capa, el contexto muestra «—»."""
    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel

    iface = _Iface()
    results_layer = _memory_links_layer("Resultados")
    project.addMapLayer(results_layer)

    cal_layer = _memory_calibration_layer()
    project.addMapLayer(cal_layer)

    network_layer = _session_network_layer(include_context=False)
    project.addMapLayer(network_layer)

    dock = QuickAdjustmentPanel(iface)
    feature = next(results_layer.getFeatures(
        QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    dock.show_for_feature(results_layer, feature)

    assert dock.spinPermLanes.value() == 0.0
    assert not dock.spinPermLanes.isEnabled()
    assert dock.lblLinkType.text() == "—"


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

    # Acciones y spinboxes deben estar deshabilitados
    assert not dock.btnApply.isEnabled()
    assert not dock.btnApplyAndRegister.isEnabled()
    assert not dock.spinCapacity.isEnabled()
    assert not dock.spinFreespeed.isEnabled()
    assert not dock.spinPermLanes.isEnabled()
    assert not dock.editModes.isEnabled()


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


def test_modo_diario_usa_veh_dia_y_registra_las_horas(project, qgis_app,
                                                      monkeypatch):
    """El modo diario muestra totales diarios y registra el conteo cargado."""
    from qgis2matsim import panel_quick_adjust as panel_module
    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel

    logged = []
    monkeypatch.setattr(
        panel_module.QgsMessageLog, "logMessage",
        lambda message, tag="", level=None: logged.append(message))

    iface = _Iface()
    results_layer = _memory_links_layer("Resultados")
    project.addMapLayer(results_layer)
    project.addMapLayer(_memory_calibration_layer())
    project.addMapLayer(_session_network_layer())

    hours = {hour: 100.0 * hour for hour in range(1, 25)}
    hours[1], hours[12] = 251.0, 999.0
    _counts_layer(hours)

    dock = QuickAdjustmentPanel(iface)
    feature = next(results_layer.getFeatures(
        QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    dock.show_for_feature(results_layer, feature)

    # Ambos totales son diarios, no «veh/h».
    assert dock.lblVolumenObservado.text() == "1500 veh/día"
    assert dock.lblVolumenSimulado.text() == "1500 veh/día"
    assert dock.lblGEH.text() == "0.00"
    assert not dock.chkModoHorario.isChecked()
    assert dock.chkModoHorario.isEnabled()

    assert "24 h" in dock.lblStatus.text()
    assert "hora 1 = 251" in dock.lblStatus.text()
    assert any(
        "Conteo de l1: 24 h; hora 1 = 251; total diario = 1500" in message
        for message in logged)


def test_modo_horario_actualiza_observado_y_muestra_peor_hora(
        project, qgis_app):
    """Cambiar la hora repinta el observado; el GEH hora-vs-día queda «—»."""
    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel

    iface = _Iface()
    results_layer = _memory_links_layer("Resultados")
    project.addMapLayer(results_layer)
    project.addMapLayer(_memory_calibration_layer(geh_max_hora=7.5))
    project.addMapLayer(_session_network_layer())

    hours = {hour: 100.0 * hour for hour in range(1, 25)}
    hours[1], hours[12] = 251.0, 999.0
    _counts_layer(hours)

    dock = QuickAdjustmentPanel(iface)
    feature = next(results_layer.getFeatures(
        QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    dock.show_for_feature(results_layer, feature)

    dock.chkModoHorario.setChecked(True)
    assert dock.spinHora.isEnabled()
    assert dock.lblVolumenObservado.text() == "251 veh/h"
    assert dock.lblGEH.text() == "—"
    assert "linkstats.txt" in dock.lblStatus.text()
    assert dock.lblGehMaxHora.text() == "7.50 (peor hora)"

    # La hora seleccionada manda: 999, nunca la suma de las 24 horas.
    dock.spinHora.setValue(12)
    assert dock.lblVolumenObservado.text() == "999 veh/h"
    assert "14736" not in dock.lblVolumenObservado.text()
    # El simulado sigue siendo el total diario, con su unidad honesta.
    assert "1500 veh/día" in dock.lblVolumenSimulado.text()
    assert dock.lblGEH.text() == "—"


def test_modo_horario_calcula_geh_si_hay_simulado_de_esa_hora(project,
                                                              qgis_app):
    """Con un campo ``vol_12`` explícito, el GEH de la hora 12 sí se calcula."""
    import math

    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel

    iface = _Iface()
    results_layer = _memory_links_layer(
        "Resultados", hourly_field="vol_12", hourly_value=888.0)
    project.addMapLayer(results_layer)
    project.addMapLayer(_memory_calibration_layer())
    project.addMapLayer(_session_network_layer())

    _counts_layer({hour: 100.0 * hour for hour in range(1, 25)})

    dock = QuickAdjustmentPanel(iface)
    feature = next(results_layer.getFeatures(
        QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    dock.show_for_feature(results_layer, feature)
    assert "1500 veh/día" in dock.lblVolumenSimulado.text()

    dock.chkModoHorario.setChecked(True)
    dock.spinHora.setValue(12)
    assert dock.lblVolumenObservado.text() == "1200 veh/h"
    assert dock.lblVolumenSimulado.text() == "888 veh/h"
    expected = math.sqrt(2.0 * (888.0 - 1200.0) ** 2 / (888.0 + 1200.0))
    assert float(dock.lblGEH.text()) == pytest.approx(expected, rel=1e-3)
    assert "GEH de la hora 12" in dock.lblStatus.text()


def test_link_solo_con_fila_diaria_no_activa_el_modo_horario(project, qgis_app,
                                                             monkeypatch):
    """Un link sin filas horarias queda en modo diario y lo registra así."""
    from qgis2matsim import panel_quick_adjust as panel_module
    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel

    logged = []
    monkeypatch.setattr(
        panel_module.QgsMessageLog, "logMessage",
        lambda message, tag="", level=None: logged.append(message))

    iface = _Iface()
    results_layer = _memory_links_layer("Resultados")
    project.addMapLayer(results_layer)
    project.addMapLayer(_memory_calibration_layer())
    project.addMapLayer(_session_network_layer())
    _counts_layer({}, link_id="l2", daily=3000.0)

    dock = QuickAdjustmentPanel(iface)
    feature = next(results_layer.getFeatures(
        QgsFeatureRequest().setFilterExpression('"id" = \'l2\'')))
    dock.show_for_feature(results_layer, feature)

    assert not dock.chkModoHorario.isEnabled()
    assert not dock.chkModoHorario.isChecked()
    assert dock.lblVolumenObservado.text() == "3000 veh/día"
    assert any(
        "Conteo de l2: total diario = 3000 (sin desglose horario)" in message
        for message in logged)


def test_sin_capa_conteos_el_panel_sigue_sin_excepciones(project, qgis_app):
    """Sin «Conteos» no hay modo horario y el panel conserva su comportamiento."""
    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel

    iface = _Iface()
    results_layer = _memory_links_layer("Resultados")
    project.addMapLayer(results_layer)
    project.addMapLayer(_session_network_layer())
    # Sin capa «Calibración GEH» ni «Conteos»: no hay observado disponible.

    dock = QuickAdjustmentPanel(iface)
    feature = next(results_layer.getFeatures(
        QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    dock.show_for_feature(results_layer, feature)

    assert dock.lblVolumenObservado.text() == "— (sin conteo)"
    assert dock.lblVolumenSimulado.text() == "1500 veh/día"
    assert dock.lblGEH.text() == "—"
    assert not dock.chkModoHorario.isEnabled()
    assert not dock.spinHora.isEnabled()


def test_counts_hours_for_link_separa_horas_y_total_diario(project, qgis_app):
    """El helper no suma horas: devuelve horas 1..24 y la fila hora=0 aparte."""
    from qgis.core import QgsCoordinateReferenceSystem, QgsProject

    from qgis2matsim.counts_layers import (counts_hours_for_link,
                                           create_counts_layer)

    rows = [
        {"link_id": "l1", "volumen_observado": 251.0, "hora": 1,
         "x": 0.0, "y": 0.0},
        {"link_id": "l1", "volumen_observado": 999.0, "hora": 12,
         "x": 0.0, "y": 0.0},
        {"link_id": "l1", "volumen_observado": 14736.0, "hora": 0,
         "x": 0.0, "y": 0.0},
        {"link_id": "l2", "volumen_observado": 5.0, "hora": 3,
         "x": 0.0, "y": 0.0},
    ]
    layer = create_counts_layer(
        QgsProject.instance(), rows, QgsCoordinateReferenceSystem("EPSG:25830"))

    assert counts_hours_for_link(layer, "l1") == ({1: 251.0, 12: 999.0},
                                                  14736.0)
    assert counts_hours_for_link(layer, "l2") == ({3: 5.0}, None)
    assert counts_hours_for_link(layer, "l3") == ({}, None)


def test_filtro_de_link_id_con_comilla_simple_es_valido(project, qgis_app):
    """Un link_id con ``'`` no rompe ni inyecta el filtro del panel.

    El panel interpola el id en expresiones QGIS; el literal debe escaparse
    duplicando la comilla (``BW-0''1``) para que el parser lo lea como un
    único valor y no como el cierre de cadena.
    """
    from qgis.core import (QgsExpression, QgsFeature, QgsFeatureRequest,
                           QgsVectorLayer)

    from qgis2matsim.panel_quick_adjust import _quoted

    link_id = "BW-0'1"
    assert _quoted(link_id) == "'BW-0''1'"

    layer = QgsVectorLayer("None?field=link_id:string(20)", "quoted", "memory")
    assert layer.isValid()
    features = []
    for value in (link_id, "BW-01"):
        feature = QgsFeature(layer.fields())
        feature.setAttribute("link_id", value)
        features.append(feature)
    layer.dataProvider().addFeatures(features)

    expression = f'"link_id" = {_quoted(link_id)}'
    assert not QgsExpression(expression).hasParserError()
    found = [feature["link_id"] for feature in layer.getFeatures(
        QgsFeatureRequest().setFilterExpression(expression))]
    assert found == [link_id]



def test_aplicar_permlanes_y_modes_escribe_en_el_buffer(project, qgis_app):
    """permlanes y modes se aplican con la misma mecánica que capacity."""
    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel

    iface = _Iface()
    results_layer = _memory_links_layer("Resultados")
    project.addMapLayer(results_layer)
    project.addMapLayer(_memory_calibration_layer())
    network_layer = _session_network_layer()
    project.addMapLayer(network_layer)

    dock = QuickAdjustmentPanel(iface)
    feature = next(results_layer.getFeatures(
        QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    dock.show_for_feature(results_layer, feature)

    dock.spinPermLanes.setValue(3.0)
    dock.editModes.setText("car, truck")
    dock._on_apply()

    network_feat = next(network_layer.getFeatures(
        QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    assert network_feat["permlanes"] == pytest.approx(3.0)
    # normalize_modes quita el espacio: MATSim separa con comas.
    assert network_feat["modes"] == "car,truck"
    assert network_layer.isEditable()  # sigue en el buffer, sin commit
    assert "carriles 3" in dock.lblStatus.text()
    assert "modos car,truck" in dock.lblStatus.text()


def test_validacion_es_aviso_y_no_bloquea(project, qgis_app):
    """Los valores dudosos se avisan pero se aplican igual (sin candado)."""
    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel

    iface = _Iface()
    results_layer = _memory_links_layer("Resultados")
    project.addMapLayer(results_layer)
    project.addMapLayer(_memory_calibration_layer())
    network_layer = _session_network_layer()
    project.addMapLayer(network_layer)

    dock = QuickAdjustmentPanel(iface)
    feature = next(results_layer.getFeatures(
        QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    dock.show_for_feature(results_layer, feature)

    dock.spinCapacity.setValue(0.0)
    dock.spinPermLanes.setValue(0.0)
    dock.editModes.setText("car truck")

    assert not dock.lblValidation.isHidden()
    assert "capacidad" in dock.lblValidation.text()
    assert "permlanes" in dock.lblValidation.text()
    assert "modes" in dock.lblValidation.text()
    assert dock.btnApply.isEnabled()  # el aviso NO bloquea

    dock._on_apply()
    network_feat = next(network_layer.getFeatures(
        QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    assert network_feat["capacity"] == 0.0
    assert network_feat["permlanes"] == 0.0
    assert network_feat["modes"] == "car truck"


def test_aplicar_y_registrar_sin_gpkg_aplica_el_buffer_y_avisa(project,
                                                               qgis_app):
    """Sin GeoPackage de sesión no se inventa journal: se avisa y se deja buffer."""
    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel

    iface = _Iface()
    results_layer = _memory_links_layer("Resultados")
    project.addMapLayer(results_layer)
    project.addMapLayer(_memory_calibration_layer())
    network_layer = _session_network_layer()
    project.addMapLayer(network_layer)

    dock = QuickAdjustmentPanel(iface)
    feature = next(results_layer.getFeatures(
        QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    dock.show_for_feature(results_layer, feature)

    dock.spinCapacity.setValue(2500.0)
    dock._on_apply_and_register()

    network_feat = next(network_layer.getFeatures(
        QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    assert network_feat["capacity"] == 2500.0
    assert network_layer.isEditable()
    assert "sin registrar" in dock.lblStatus.text()
    assert "Registrar ediciones de red" in dock.lblStatus.text()


def test_aplicar_y_registrar_journaliza_y_confirma_la_capa(project, tmp_path,
                                                           qgis_app):
    """«Aplicar y Registrar» escribe journal + mk_links en un solo clic."""
    import sqlite3

    from qgis.core import QgsVectorLayer
    from matsimkit import Scenario

    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel

    fixtures = REPO / "tests" / "fixtures" / "scenario_min"
    gpkg = tmp_path / "esc.gpkg"
    Scenario.load(str(fixtures), out_gpkg=str(gpkg),
                  crs="EPSG:2154").close()
    layer = QgsVectorLayer(f"{gpkg}|layername=mk_links", "MATSim links", "ogr")
    assert layer.isValid()
    project.addMapLayer(layer)

    iface = _Iface(active_layer=layer)
    dock = QuickAdjustmentPanel(iface)
    feature = next(layer.getFeatures(
        QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    dock.show_for_feature(layer, feature)

    dock.spinCapacity.setValue(4200.0)
    dock.spinPermLanes.setValue(2.0)
    dock.editModes.setText("car,truck")
    dock._on_apply_and_register()

    assert "Aplicado y registrado" in dock.lblStatus.text()
    assert not layer.isEditable()
    committed = {item["id"]: item for item in layer.getFeatures()}
    assert committed["l1"]["capacity"] == pytest.approx(4200.0)
    assert committed["l1"]["permlanes"] == pytest.approx(2.0)
    assert committed["l1"]["modes"] == "car,truck"

    conn = sqlite3.connect(str(gpkg))
    try:
        rows = conn.execute(
            "SELECT entity_id, after_json FROM mk_journal ORDER BY gid"
        ).fetchall()
    finally:
        conn.close()
    assert [row[0] for row in rows] == ["l1", "l1", "l1"]
    assert any('"capacity": "4200"' in row[1] for row in rows)
    assert any('"permlanes": "2"' in row[1] for row in rows)
    assert any('"modes": "car,truck"' in row[1] for row in rows)


def test_flujo_de_dos_pasos_y_luego_registrar(project, tmp_path, qgis_app):
    """«Aplicar» y después «Aplicar y Registrar» journaliza lo pendiente."""
    import sqlite3

    from qgis.core import QgsVectorLayer
    from matsimkit import Scenario

    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel

    fixtures = REPO / "tests" / "fixtures" / "scenario_min"
    gpkg = tmp_path / "esc.gpkg"
    Scenario.load(str(fixtures), out_gpkg=str(gpkg),
                  crs="EPSG:2154").close()
    layer = QgsVectorLayer(f"{gpkg}|layername=mk_links", "MATSim links", "ogr")
    assert layer.isValid()
    project.addMapLayer(layer)

    iface = _Iface(active_layer=layer)
    dock = QuickAdjustmentPanel(iface)
    feature = next(layer.getFeatures(
        QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    dock.show_for_feature(layer, feature)

    dock.spinCapacity.setValue(2500.0)
    dock._on_apply()
    assert layer.isEditable()  # el flujo de dos pasos conserva el buffer
    assert "Aplicado: capacidad 2500" in dock.lblStatus.text()

    dock._on_apply_and_register()
    assert "Registrado" in dock.lblStatus.text()
    assert not layer.isEditable()
    committed = {item["id"]: item for item in layer.getFeatures()}
    assert committed["l1"]["capacity"] == pytest.approx(2500.0)

    conn = sqlite3.connect(str(gpkg))
    try:
        rows = conn.execute(
            "SELECT entity_id, after_json FROM mk_journal").fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    assert rows[0][0] == "l1"
    assert '"capacity": "2500"' in rows[0][1]


def test_aplicar_y_registrar_no_confirma_cambios_de_otros_links(
        project, tmp_path, qgis_app):
    """El 1 paso no saca del buffer cambios ajenos sin pasar por el journal."""
    import sqlite3

    from qgis.core import QgsVectorLayer
    from matsimkit import Scenario

    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel

    fixtures = REPO / "tests" / "fixtures" / "scenario_min"
    gpkg = tmp_path / "esc.gpkg"
    Scenario.load(str(fixtures), out_gpkg=str(gpkg),
                  crs="EPSG:2154").close()
    layer = QgsVectorLayer(f"{gpkg}|layername=mk_links", "MATSim links", "ogr")
    assert layer.isValid()
    project.addMapLayer(layer)

    # Cambio pendiente de OTRO link en el mismo buffer.
    assert layer.startEditing()
    index = layer.fields().indexFromName("capacity")
    other_fid = next(item.id() for item in layer.getFeatures()
                     if item["id"] == "l2")
    assert layer.changeAttributeValue(other_fid, index, 999.0)

    iface = _Iface(active_layer=layer)
    dock = QuickAdjustmentPanel(iface)
    feature = next(layer.getFeatures(
        QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
    dock.show_for_feature(layer, feature)

    dock.spinCapacity.setValue(2500.0)
    dock._on_apply_and_register()

    assert "sin registrar" in dock.lblStatus.text()
    assert "1 link" in dock.lblStatus.text()
    assert layer.isEditable()
    pending = {item["id"]: item["capacity"] for item in layer.getFeatures()}
    assert pending["l1"] == pytest.approx(2500.0)
    assert pending["l2"] == pytest.approx(999.0)

    conn = sqlite3.connect(str(gpkg))
    try:
        count = conn.execute("SELECT COUNT(*) FROM mk_journal").fetchone()[0]
    finally:
        conn.close()
    assert count == 0


def _hourly_linkstats_text(link_id="l1", base=100.0):
    header = ["LINK"] + [f"HRS{hour}-{hour + 1}avg" for hour in range(24)]
    row = [link_id] + [str(base + hour) for hour in range(24)]
    return "\t".join(header) + "\n" + "\t".join(row) + "\n"


def test_perfil_horario_24h_lee_linkstats_del_directorio_de_salida(
        project, qgis_app, tmp_path):
    """Con linkstats.txt en la salida, la tabla muestra las 24 h."""
    from qgis.core import QgsSettings

    from qgis2matsim.panel_quick_adjust import QuickAdjustmentPanel
    from qgis2matsim.runner import KEY_RUN_OUTPUT

    folder = tmp_path / "ITERS" / "it.2"
    folder.mkdir(parents=True)
    linkstats = folder / "2.linkstats.txt"
    linkstats.write_text(_hourly_linkstats_text(), encoding="utf-8")

    settings = QgsSettings()
    settings.setValue(KEY_RUN_OUTPUT, str(tmp_path))
    try:
        iface = _Iface()
        results_layer = _memory_links_layer("Resultados")
        project.addMapLayer(results_layer)
        project.addMapLayer(_memory_calibration_layer())
        project.addMapLayer(_session_network_layer())
        _counts_layer({1: 251.0, 12: 999.0})

        dock = QuickAdjustmentPanel(iface)
        feature = next(results_layer.getFeatures(
            QgsFeatureRequest().setFilterExpression('"id" = \'l1\'')))
        dock.show_for_feature(results_layer, feature)

        assert not dock.grpHourly.isHidden()
        assert dock.tblHourly.rowCount() == 24
        # Hora 1: observado de «Conteos», simulado de linkstats.
        assert dock.tblHourly.item(0, 0).text() == "1"
        assert dock.tblHourly.item(0, 1).text() == "251"
        assert dock.tblHourly.item(0, 2).text() == "100"
        assert dock.tblHourly.item(0, 3).text() != "—"
        # Hora 12: fila 11 (índice 0 = hora 1).
        assert dock.tblHourly.item(11, 1).text() == "999"
        assert dock.tblHourly.item(11, 2).text() == "111"
        assert "2.linkstats.txt" in dock.lblHourlySource.text()
        assert "peor GEH" in dock.lblHourlySource.text()
    finally:
        settings.remove(KEY_RUN_OUTPUT)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])