"""Tests de la UI de descarga directa de OSM en `osm_dialog.py`."""

from pathlib import Path

import pytest

pytest.importorskip("qgis.core", reason="requiere PyQGIS instalado")

from qgis.core import (QgsCoordinateReferenceSystem, QgsFeature,  # noqa: E402
                       QgsGeometry, QgsPointXY, QgsProject, QgsRectangle,
                       QgsSettings, QgsVectorLayer)
from qgis.PyQt.QtCore import QObject, QPoint, pyqtSignal  # noqa: E402
from qgis.PyQt.QtWidgets import QApplication, QScrollArea  # noqa: E402

from qgis2matsim import osm_dialog  # noqa: E402
from qgis2matsim.osm_dialog import OsmImportDialog  # noqa: E402

_KEYS = (osm_dialog.KEY_OSM_TOOL, osm_dialog.KEY_OSM_FILE,
         osm_dialog.KEY_OSM_OUT_DIR, osm_dialog.KEY_OSM_GTFS,
         osm_dialog.KEY_OSM_CRS, osm_dialog.KEY_OSM_JAR,
         osm_dialog.KEY_OSM_JAVA, osm_dialog.KEY_OSM_NETCONVERT,
         osm_dialog.KEY_OSM_AUTO_IMPORT)


@pytest.fixture
def clean_settings():
    """Aísla el perfil real: restaura las claves OSM al terminar."""
    settings = QgsSettings()
    previous = {key: settings.value(key, None) for key in _KEYS}
    settings.setValue(osm_dialog.KEY_OSM_TOOL, "pt2matsim")
    for key in (osm_dialog.KEY_OSM_FILE, osm_dialog.KEY_OSM_OUT_DIR,
                osm_dialog.KEY_OSM_GTFS, osm_dialog.KEY_OSM_CRS,
                osm_dialog.KEY_OSM_JAR, osm_dialog.KEY_OSM_JAVA,
                osm_dialog.KEY_OSM_NETCONVERT):
        settings.setValue(key, "")
    settings.remove(osm_dialog.KEY_OSM_AUTO_IMPORT)
    try:
        yield settings
    finally:
        for key, value in previous.items():
            if value is None:
                settings.remove(key)
            else:
                settings.setValue(key, value)


class _Bar:
    def __init__(self):
        self.calls = []

    def pushInfo(self, tag, message):
        self.calls.append(("info", message))

    def pushWarning(self, tag, message):
        self.calls.append(("warning", message))

    def pushCritical(self, tag, message):
        self.calls.append(("critical", message))

    def pushSuccess(self, tag, message):
        self.calls.append(("success", message))


class _Canvas:
    def __init__(self, extent, crs):
        self._extent = extent
        self._crs = crs

    def extent(self):
        return self._extent

    def mapSettings(self):
        return self

    def destinationCrs(self):
        return self._crs


class _Iface:
    def __init__(self, canvas=None):
        self._canvas = canvas
        self.bar = _Bar()

    def mapCanvas(self):
        return self._canvas

    def messageBar(self):
        return self.bar


def _polygon_layer(name="zona", features=True):
    layer = QgsVectorLayer("Polygon?crs=EPSG:4326", name, "memory")
    assert layer.isValid()
    if features:
        feats = []
        for x in (0.0, 2.0):
            feature = QgsFeature()
            feature.setGeometry(QgsGeometry.fromPolygonXY([[
                QgsPointXY(x, 0.0), QgsPointXY(x + 1.0, 0.0),
                QgsPointXY(x + 1.0, 1.0), QgsPointXY(x, 1.0),
                QgsPointXY(x, 0.0)]]))
            feats.append(feature)
        layer.dataProvider().addFeatures(feats)
        layer.updateExtents()
    return layer


def _add_layers(*layers):
    for layer in layers:
        QgsProject.instance().addMapLayer(layer)


def _remove_layers(*layers):
    for layer in layers:
        QgsProject.instance().removeMapLayer(layer.id())


def _set_source(dialog, source):
    dialog.downloadSourceCombo.setCurrentIndex(
        dialog.downloadSourceCombo.findData(source))


# ------------------------------------------------------ visibilidad


def test_combo_de_fuente_muestra_solo_los_campos_activos(
        qgis_app, clean_settings):
    dialog = OsmImportDialog(None)
    try:
        assert dialog.downloadSourceCombo.count() == 3
        assert dialog._download_source() == osm_dialog.SOURCE_PLACE
        assert dialog.placeEdit.isHidden() is False
        assert dialog.bboxRow.isHidden() is True
        assert dialog.polygonRow.isHidden() is True

        _set_source(dialog, osm_dialog.SOURCE_BBOX)
        assert dialog.placeEdit.isHidden() is True
        assert dialog.bboxRow.isHidden() is False
        assert dialog.polygonRow.isHidden() is True

        _set_source(dialog, osm_dialog.SOURCE_POLYGON)
        assert dialog.placeEdit.isHidden() is True
        assert dialog.bboxRow.isHidden() is True
        assert dialog.polygonRow.isHidden() is False
    finally:
        dialog.deleteLater()


def test_boton_descargar_tiene_object_name(qgis_app, clean_settings):
    dialog = OsmImportDialog(None)
    try:
        assert dialog.downloadConvertButton.text() == "Descargar y convertir"
        assert dialog.downloadConvertButton.objectName() == \
            "downloadConvertButton"
        assert dialog.canvasExtentButton.isEnabled() is False  # sin iface
    finally:
        dialog.deleteLater()


# ------------------------------------------------------ canvas


def test_captura_extent_del_canvas_en_4326(qgis_app, clean_settings):
    rect = QgsRectangle(10.0, 20.0, 11.0, 21.0)
    canvas = _Canvas(rect, QgsCoordinateReferenceSystem("EPSG:4326"))
    dialog = OsmImportDialog(_Iface(canvas))
    try:
        assert dialog._download_bbox is None
        dialog._capture_canvas_extent()
        assert dialog._download_bbox == (10.0, 20.0, 11.0, 21.0)
        assert "Extensión capturada" in dialog.downloadInfoLabel.text()
        assert "EPSG:4326" in dialog.downloadInfoLabel.text()
    finally:
        dialog.deleteLater()


def test_captura_sin_canvas_avisa(qgis_app, clean_settings):
    dialog = OsmImportDialog(None)
    reported = []
    dialog._report = lambda kind, message: reported.append((kind, message))
    try:
        dialog._capture_canvas_extent()
        assert dialog._download_bbox is None
        assert reported and reported[0][0] == "warning"
        assert "lienzo" in reported[0][1]
    finally:
        dialog.deleteLater()


# ------------------------------------------------------ polígonos


def test_combo_lista_solo_capas_poligono(qgis_app, clean_settings):
    poly = _polygon_layer("zona")
    line = QgsVectorLayer("LineString?crs=EPSG:4326", "via", "memory")
    _add_layers(poly, line)
    try:
        dialog = OsmImportDialog(None)
        try:
            _set_source(dialog, osm_dialog.SOURCE_POLYGON)
            names = [dialog.polygonLayerCombo.itemText(index)
                     for index in range(dialog.polygonLayerCombo.count())]
            assert "zona" in names
            assert "via" not in names
            ids = [dialog.polygonLayerCombo.itemData(index)
                   for index in range(dialog.polygonLayerCombo.count())]
            assert poly.id() in ids
        finally:
            dialog.deleteLater()
    finally:
        _remove_layers(poly, line)


def test_poligono_sin_seleccion_usa_toda_la_capa(qgis_app, clean_settings):
    layer = _polygon_layer()
    _add_layers(layer)
    dialog = OsmImportDialog(None)
    try:
        _set_source(dialog, osm_dialog.SOURCE_POLYGON)
        dialog.polygonLayerCombo.setCurrentIndex(
            dialog.polygonLayerCombo.findData(layer.id()))
        dialog._use_polygon_selection()
        assert dialog._download_polygon_wkt
        label = dialog.downloadInfoLabel.text()
        assert "sin selección" in label
        assert "2 feature" in label
        assert "Polígono capturado" in label
    finally:
        dialog.deleteLater()
        _remove_layers(layer)


def test_poligono_con_seleccion_usa_solo_los_elegidos(qgis_app,
                                                      clean_settings):
    layer = _polygon_layer()
    _add_layers(layer)
    dialog = OsmImportDialog(None)
    try:
        fids = [feature.id() for feature in layer.getFeatures()]
        layer.selectByIds([fids[0]])
        _set_source(dialog, osm_dialog.SOURCE_POLYGON)
        dialog.polygonLayerCombo.setCurrentIndex(
            dialog.polygonLayerCombo.findData(layer.id()))
        dialog._use_polygon_selection()
        label = dialog.downloadInfoLabel.text()
        assert "selección de 1" in label
        assert "sin selección" not in label
        assert "POLYGON" in dialog._download_polygon_wkt.upper()
    finally:
        dialog.deleteLater()
        _remove_layers(layer)


# ------------------------------------------------------ descarga


def _manager(monkeypatch):
    manager = _Manager()
    monkeypatch.setattr(osm_dialog, "QgsApplication", _AppFor(manager))
    return manager


class _Manager:
    def __init__(self):
        self.tasks = []

    def addTask(self, task):
        self.tasks.append(task)


class _AppFor:
    def __init__(self, manager):
        self._manager = manager

    def taskManager(self):
        return self._manager


class _FakeTask(QObject):
    log_line = pyqtSignal(str)
    progressChanged = pyqtSignal(int)
    taskCompleted = pyqtSignal()
    taskTerminated = pyqtSignal()

    def __init__(self, source, place="", bbox=None, polygon_wkt="",
                 target_path="", feedback=None):
        super().__init__()
        self.source = source
        self.place = place
        self.bbox = bbox
        self.polygon_wkt = polygon_wkt
        self.target_path = target_path
        self.feedback = feedback
        self.osm_path = ""
        self.error_msg = ""


def _install_fake_task(monkeypatch):
    monkeypatch.setattr(osm_dialog, "OsmDownloadTask", _FakeTask)


def test_descargar_sin_fuente_valida_y_no_lanza_tarea(qgis_app,
                                                     clean_settings,
                                                     monkeypatch):
    _install_fake_task(monkeypatch)
    manager = _manager(monkeypatch)
    dialog = OsmImportDialog(None)
    reported = []
    dialog._report = lambda kind, message: reported.append((kind, message))
    try:
        dialog.outWidget.setFilePath("")
        dialog._download_and_convert()
        assert manager.tasks == []
        assert dialog.osm_download_task is None
        assert reported and reported[0][0] == "warning"
        assert "carpeta de salida" in reported[0][1]
        assert "carpeta de salida" in dialog.downloadInfoLabel.text()
    finally:
        dialog.deleteLater()


def test_descargar_por_lugar_crea_tarea_y_destino_slug(qgis_app,
                                                       clean_settings,
                                                       monkeypatch, tmp_path):
    _install_fake_task(monkeypatch)
    manager = _manager(monkeypatch)
    dialog = OsmImportDialog(None)
    try:
        dialog.outWidget.setFilePath(str(tmp_path))
        dialog.placeEdit.setText("Rosario, Santa Fe")
        dialog._download_and_convert()

        assert len(manager.tasks) == 1
        task = manager.tasks[0]
        expected = str(tmp_path / "osm_descargado_Rosario_Santa_Fe.osm.xml")
        assert task.target_path == expected
        assert task.place == "Rosario, Santa Fe"
        assert task.bbox is None
        assert dialog.osm_download_task is task
        assert dialog.downloadGroup.isEnabled() is False
        assert "Descargando de OSM" in dialog.logEdit.toPlainText()

        # La descarga prefiere un nombre nuevo si el destino ya existe.
        Path(expected).write_text("<osm/>", encoding="utf-8")
        dialog.downloadGroup.setEnabled(True)
        dialog.osm_download_task = None
        dialog._download_and_convert()
        second = manager.tasks[1]
        assert second.target_path.endswith(
            "osm_descargado_Rosario_Santa_Fe-2.osm.xml")
    finally:
        dialog.deleteLater()


def test_descarga_completada_entrega_el_xml_y_arranca_conversion(
        qgis_app, clean_settings, monkeypatch, tmp_path):
    _install_fake_task(monkeypatch)
    manager = _manager(monkeypatch)
    dialog = OsmImportDialog(None)
    started = []
    dialog._start = lambda clear_log=True: started.append(clear_log)
    try:
        dialog.outWidget.setFilePath(str(tmp_path))
        dialog.placeEdit.setText("Rosario")
        dialog._download_and_convert()
        task = manager.tasks[0]
        target = Path(task.target_path)
        target.write_text('<osm version="0.6"/>', encoding="utf-8")
        task.osm_path = task.target_path
        task.log_line.emit("[fin] archivo descargado")
        task.taskCompleted.emit()

        assert dialog.osm_download_task is None
        assert started == [False]
        assert dialog.osmWidget.filePath() == task.target_path
        log = dialog.logEdit.toPlainText()
        assert "Archivo descargado" in log
        assert "[fin] archivo descargado" in log
        assert dialog.downloadGroup.isEnabled() is True
    finally:
        dialog.deleteLater()


def test_descarga_fallida_reporta_y_no_convierte(qgis_app, clean_settings,
                                                 monkeypatch, tmp_path):
    _install_fake_task(monkeypatch)
    manager = _manager(monkeypatch)
    dialog = OsmImportDialog(None)
    started = []
    reported = []
    dialog._start = lambda clear_log=True: started.append(clear_log)
    dialog._report = lambda kind, message: reported.append((kind, message))
    try:
        dialog.outWidget.setFilePath(str(tmp_path))
        dialog.placeEdit.setText("Rosario")
        dialog._download_and_convert()
        task = manager.tasks[0]
        task.error_msg = "El servidor de Overpass no respondió: reintenta."
        task.taskTerminated.emit()

        assert dialog.osm_download_task is None
        assert started == []
        assert reported == [("warning", task.error_msg)]
        assert task.error_msg in dialog.logEdit.toPlainText()
        assert dialog.downloadGroup.isEnabled() is True
    finally:
        dialog.deleteLater()


def test_shutdown_suelta_la_descarga_en_vuelo(qgis_app, clean_settings,
                                              monkeypatch):
    from qgis2matsim import dialogs

    _install_fake_task(monkeypatch)
    dialog = OsmImportDialog(None)
    task = _FakeTask(osm_dialog.SOURCE_PLACE, place="Rosario")
    task.cancel_called = False

    def cancel():
        task.cancel_called = True

    task.cancel = cancel
    dialog.osm_download_task = task
    # La descarga real siempre crea el receptor: mismo camino que shutdown().
    dialog._download_slots = osm_dialog._DownloadSlots(dialog)
    try:
        dialog.shutdown()
        assert dialog.osm_download_task is None
        assert task.cancel_called is True
        # `_detach_task` retiene la tarea hasta su fin real.
        assert task in dialogs._ORPHAN_TASKS
        task.taskCompleted.emit()
        assert task not in dialogs._ORPHAN_TASKS
    finally:
        dialog.deleteLater()


# --------------------------------------------- transformación y estados


def test_captura_extent_proyectado_transforma_a_4326(qgis_app, clean_settings):
    """Un canvas en EPSG:2154 (proyectado) produce un bbox en lat/lon."""
    rect = QgsRectangle(700000.0, 6600000.0, 710000.0, 6610000.0)
    canvas = _Canvas(rect, QgsCoordinateReferenceSystem("EPSG:2154"))
    dialog = OsmImportDialog(_Iface(canvas))
    try:
        dialog._capture_canvas_extent()
        west, south, east, north = dialog._download_bbox
        # Rosario ~ -60.7/-32.9; Lyon ~ 4.8/45.7: ambos con siglos válidos.
        # Lo fiable es que lat/lon están en rangos geográficos, no en metros.
        assert -180.0 <= west <= 180.0 and -90.0 <= south <= 90.0
        assert abs(east - west) < 1.0 and abs(north - south) < 1.0
    finally:
        dialog.deleteLater()


def test_poligono_capa_proyectada_transforma_a_4326(qgis_app, clean_settings):
    layer = QgsVectorLayer("Polygon?crs=EPSG:2154", "zona2154", "memory")
    assert layer.isValid()
    feature = QgsFeature()
    feature.setGeometry(QgsGeometry.fromPolygonXY([[
        QgsPointXY(700000.0, 6600000.0), QgsPointXY(710000.0, 6600000.0),
        QgsPointXY(710000.0, 6610000.0), QgsPointXY(700000.0, 6610000.0),
        QgsPointXY(700000.0, 6600000.0)]]))
    layer.dataProvider().addFeatures([feature])
    _add_layers(layer)
    dialog = OsmImportDialog(None)
    try:
        _set_source(dialog, osm_dialog.SOURCE_POLYGON)
        dialog.polygonLayerCombo.setCurrentIndex(
            dialog.polygonLayerCombo.findData(layer.id()))
        dialog._use_polygon_selection()
        wkt = dialog._download_polygon_wkt
        assert wkt
        # El WKT transformado debe vivir en rangos geográficos, no en metros.
        assert "700000" not in wkt and "6600000" not in wkt
        numbers = [float(token) for token in wkt.replace(",", " ").split()
                   if token.replace(".", "", 1).replace("-", "", 1).isdigit()]
        assert numbers and all(-180 <= n <= 180 or -90 <= n <= 90
                               for n in numbers)
    finally:
        dialog.deleteLater()
        _remove_layers(layer)


def test_cambio_de_capa_invalida_el_poligono_capturado(qgis_app,
                                                      clean_settings):
    layer_a = _polygon_layer("zona_a")
    layer_b = _polygon_layer("zona_b")
    _add_layers(layer_a, layer_b)
    dialog = OsmImportDialog(None)
    try:
        _set_source(dialog, osm_dialog.SOURCE_POLYGON)
        dialog.polygonLayerCombo.setCurrentIndex(
            dialog.polygonLayerCombo.findData(layer_a.id()))
        dialog._use_polygon_selection()
        assert dialog._download_polygon_wkt

        dialog.polygonLayerCombo.setCurrentIndex(
            dialog.polygonLayerCombo.findData(layer_b.id()))
        assert dialog._download_polygon_wkt == ""
        assert "Polígono capturado" not in dialog.downloadInfoLabel.text()
    finally:
        dialog.deleteLater()
        _remove_layers(layer_a, layer_b)


def test_cierre_pide_cancelar_y_reporta_cancelacion(qgis_app, clean_settings,
                                                    monkeypatch):
    _install_fake_task(monkeypatch)
    manager = _manager(monkeypatch)
    dialog = OsmImportDialog(None)
    reported = []
    dialog._report = lambda kind, message: reported.append((kind, message))
    try:
        dialog.outWidget.setFilePath(str(Path("/tmp")) or "C:/")
        dialog.placeEdit.setText("Rosario")
        dialog._download_and_convert()
        task = manager.tasks[0]
        task.cancelled = False
        task.cancel = lambda: None  # la tarea sigue en vuelo (en cola)
        dialog.reject()

        assert dialog._download_cancel_requested is True
        assert dialog.osm_download_task is not None

        # La tarea termina sin `osm_path`: era una cancelación del usuario.
        task.taskTerminated.emit()
        assert dialog.osm_download_task is None
        assert ("info", "Descarga cancelada por el usuario.") in reported
        assert not any(kind == "warning" for kind, _ in reported)
    finally:
        dialog.deleteLater()


def test_no_segunda_descarga_mientras_convierte(qgis_app, clean_settings,
                                                monkeypatch, tmp_path):
    _install_fake_task(monkeypatch)
    manager = _manager(monkeypatch)
    dialog = OsmImportDialog(None)
    try:
        dialog.outWidget.setFilePath(str(tmp_path))
        dialog.placeEdit.setText("Rosario")
        dialog._task = object()  # conversión en curso (cualquier objeto)
        dialog._download_and_convert()
        assert manager.tasks == []
    finally:
        dialog._task = None
        dialog.deleteLater()


# ------------------------------------------------------------- layout
# El diálogo debe caber en laptops: contenido en un QScrollArea y el
# buttonBox anclado abajo, fuera del scroll (nunca se desplaza ni se sale
# del rect visible).

def _content_scroll(dialog):
    return next(widget for widget in dialog.findChildren(QScrollArea)
                if widget.widget() is dialog.content)


def _visible_bottom(widget, dialog):
    return (widget.mapTo(dialog, QPoint(0, 0)).y()
            + widget.height())


def test_dialogo_osm_ancla_el_buttonbox_fuera_del_scroll(qgis_app,
                                                        clean_settings):
    dialog = OsmImportDialog(None)
    try:
        assert dialog.buttonBox.parent() is dialog
        scroll = _content_scroll(dialog)
        assert scroll.widgetResizable() is True
        assert scroll.widget() is dialog.content
        assert not scroll.isAncestorOf(dialog.buttonBox)
    finally:
        dialog.deleteLater()


def test_dialogo_osm_cabe_y_desplaza_el_contenido(qgis_app, clean_settings):
    dialog = OsmImportDialog(None)
    try:
        dialog.show()
        QApplication.instance().processEvents()
        scroll = _content_scroll(dialog)
        bar = scroll.verticalScrollBar()

        assert 0 < dialog.height() <= osm_dialog.MAX_DIALOG_HEIGHT
        assert scroll.isVisible()
        assert _visible_bottom(dialog.buttonBox, dialog) <= dialog.height()

        # El contenido es alcanzable desplazando: se fuerza el overflow
        # encogiendo el diálogo, para no depender de las métricas de fuente
        # de la máquina (con contenido que cabe, maximum() sería 0).
        dialog.resize(dialog.width(), 300)
        QApplication.instance().processEvents()
        assert bar.maximum() > 0
        assert scroll.widget().height() > scroll.viewport().height()

        # Redimensionable hasta el máximo de alto, sin tope de ancho.
        assert dialog.maximumHeight() == osm_dialog.MAX_DIALOG_HEIGHT
        assert dialog.maximumWidth() == 16777215  # QWIDGETSIZE_MAX
        assert dialog.minimumHeight() < osm_dialog.MAX_DIALOG_HEIGHT
    finally:
        dialog.close()
        dialog.deleteLater()


def test_dialogo_osm_en_pantalla_baja_mantiene_los_botones(qgis_app,
                                                          clean_settings):
    dialog = OsmImportDialog(None)
    try:
        dialog.resize(760, 480)
        dialog.show()
        QApplication.instance().processEvents()
        scroll = _content_scroll(dialog)

        assert dialog.height() <= 480
        assert _visible_bottom(dialog.buttonBox, dialog) <= dialog.height()
        # La scrollarea ocupa exactamente el espacio que deja el buttonBox.
        assert scroll.isVisible()
        button_top = dialog.buttonBox.mapTo(dialog, QPoint(0, 0)).y()
        assert _visible_bottom(scroll, dialog) <= button_top
    finally:
        dialog.close()
        dialog.deleteLater()
