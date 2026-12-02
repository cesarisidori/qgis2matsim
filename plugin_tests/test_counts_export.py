"""«Exportar Conteos»: capa de puntos de QGIS → ``counts.xml`` v1.

Cubre el esquema ANCHO del usuario (24 columnas ``medidas_1h_PROM_24-26_*``
con etiquetas 0..23), el LARGO de la capa «Conteos» (hora 0 = total diario),
las filas omitidas (todo NULL o sin link), el ``loc_id`` duplicado y el flujo
de la acción con ``QFileDialog``/``QgsSettings`` doblados.
"""

import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = REPO / "plugin"
for _path in (REPO / "src", PLUGIN_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

HOUR_FIELDS = tuple(f"medidas_1h_PROM_24-26_{hour}" for hour in range(24))
LAYER_NAME = "Puntos_medida_rosario — combinado"


class _Bar:
    def __init__(self):
        self.calls = []

    def _record(self, level, message):
        self.calls.append((level, message))

    def pushInfo(self, title, message, *args, **kwargs):
        self._record("info", message)

    def pushWarning(self, title, message, *args, **kwargs):
        self._record("warning", message)

    def pushCritical(self, title, message, *args, **kwargs):
        self._record("critical", message)

    def pushSuccess(self, title, message, *args, **kwargs):
        self._record("success", message)


class _Iface:
    def __init__(self, layer=None):
        self.layer = layer
        self.bar = _Bar()

    def mainWindow(self):
        return None

    def activeLayer(self):
        return self.layer

    def mapCanvas(self):
        return None

    def messageBar(self):
        return self.bar


class _Settings:
    def __init__(self, values=None):
        self.values = dict(values or {})

    def value(self, key, default=None, type=None):
        value = self.values.get(key, default)
        if type is str and not isinstance(value, str):
            return default if value is None else str(value)
        return value

    def setValue(self, key, value):
        self.values[key] = value


class _FileDialog:
    path = ""

    @classmethod
    def getSaveFileName(cls, *args, **kwargs):
        return cls.path, ""

    @classmethod
    def getOpenFileName(cls, *args, **kwargs):
        return cls.path, ""


@pytest.fixture
def project(qgis_app):
    from qgis.core import QgsProject

    project = QgsProject.instance()
    project.removeAllMapLayers()
    yield project
    project.removeAllMapLayers()


def _wide_row(link_id, n_inv, hours, point=(0.0, 0.0)):
    row = {"N_Inv": n_inv, "link_id": link_id, "dup": None,
           "_point": point}
    for hour in range(24):
        row[HOUR_FIELDS[hour]] = hours.get(hour)
    return row


def _wide_layer(rows, name=LAYER_NAME, include_link=True,
                crs="EPSG:32720"):
    from qgis.core import (QgsFeature, QgsGeometry, QgsPointXY,
                           QgsVectorLayer)

    uri = f"Point?crs={crs}&field=N_Inv:string(20)"
    if include_link:
        uri += "&field=link_id:string(20)"
    for field in HOUR_FIELDS:
        uri += f"&field={field}:integer"
    uri += "&field=dup:string(10)"
    layer = QgsVectorLayer(uri, name, "memory")
    assert layer.isValid()
    names = layer.fields().names()
    features = []
    for row in rows:
        feature = QgsFeature(layer.fields())
        feature.setAttributes([row.get(name) for name in names])
        feature.setGeometry(QgsGeometry.fromPointXY(
            QgsPointXY(*row.get("_point", (0.0, 0.0)))))
        features.append(feature)
    layer.dataProvider().addFeatures(features)
    layer.updateExtents()
    return layer


def _long_layer(rows):
    from qgis.core import (QgsFeature, QgsGeometry, QgsPointXY,
                           QgsVectorLayer)

    layer = QgsVectorLayer(
        "Point?crs=EPSG:32720&field=link_id:string(20)"
        "&field=volumen_observado:double&field=hora:integer",
        "Conteos", "memory")
    assert layer.isValid()
    names = layer.fields().names()
    features = []
    for index, row in enumerate(rows):
        feature = QgsFeature(layer.fields())
        feature.setAttributes([row.get(name) for name in names])
        feature.setGeometry(QgsGeometry.fromPointXY(
            QgsPointXY(float(index), float(index))))
        features.append(feature)
    layer.dataProvider().addFeatures(features)
    layer.updateExtents()
    return layer


def _plugin(monkeypatch, settings, iface, save_path=""):
    from qgis2matsim import mainPlugin

    monkeypatch.setattr(mainPlugin, "QgsSettings", lambda: settings)
    _FileDialog.path = str(save_path)
    monkeypatch.setattr(mainPlugin, "QFileDialog", _FileDialog)
    return mainPlugin.MatsimPlugin(iface)


# ------------------------------------------------------------- esquema ANCHO


def test_ancho_detecta_el_esquema_del_usuario(project, qgis_app):
    from qgis2matsim.counts_logic import detect_counts_schema

    schema = detect_counts_schema(HOUR_FIELDS)

    assert schema["kind"] == "wide"
    assert schema["prefix"] == "medidas_1h_PROM_24-26"
    assert sorted(schema["hours"]) == list(range(24))


def test_ancho_estaciones_horas_y_filas_omitidas(project, qgis_app):
    from qgis2matsim.counts_layers import counts_export_rows
    from qgis2matsim.counts_logic import (counts_export_from_rows,
                                          counts_export_summary)

    layer = _wide_layer([
        # link y N_Inv reales; la hora 0 (00:00–01:00) debe ir a la hora 1
        _wide_row("106083", "1113", {0: 1113, 7: 10}, (100.0, 200.0)),
        # todos los volúmenes NULL: se omite con aviso
        _wide_row("999", "60", {}),
        # volúmenes válidos pero sin link_id: se omite con aviso
        _wide_row(None, "61", {0: 5}),
        _wide_row("s90797", "1114", {23: 7}, (10.0, 20.0)),
    ])

    rows, warnings = counts_export_rows(layer)
    assert len(rows) == 4
    assert warnings == ()
    stations, warnings = counts_export_from_rows(rows)

    assert [station.link_id for station in stations] == ["106083", "s90797"]
    assert stations[0].station_id == "1113"
    assert stations[0].volumes[1] == pytest.approx(1113.0)
    assert stations[0].volumes[8] == pytest.approx(10.0)
    assert stations[0].total == pytest.approx(1123.0)
    assert stations[1].volumes[24] == pytest.approx(7.0)
    assert stations[0].x == pytest.approx(100.0)
    assert stations[0].y == pytest.approx(200.0)

    summary = counts_export_summary(rows)
    assert summary == {"stations": 2, "skipped_null": 1,
                       "without_link": 1, "partial": 2}
    assert any("sin link_id" in warning for warning in warnings)
    assert any("desglose parcial" in warning for warning in warnings)
    assert any("sin ningún volumen" in warning for warning in warnings)


def test_link_duplicado_es_error_accionable(project, qgis_app):
    from matsimkit.counts import CountsError
    from qgis2matsim.counts_layers import counts_export_rows
    from qgis2matsim.counts_logic import counts_export_from_rows

    layer = _wide_layer([
        _wide_row("106083", "1113", {0: 5}),
        _wide_row("106083", "1114", {0: 7}),
    ])
    rows, _warnings = counts_export_rows(layer)

    with pytest.raises(CountsError) as error:
        counts_export_from_rows(rows)

    message = str(error.value)
    assert "106083" in message
    assert "duplicad" in message


def test_ancho_etiquetas_1_24_no_se_desplazan():
    from qgis2matsim.counts_logic import counts_export_from_rows

    rows = [{"link_id": "l1",
             **{f"h_{hour}": 1.0 for hour in range(1, 25)}}]
    stations, warnings = counts_export_from_rows(rows)

    assert stations[0].volumes == {hour: 1.0 for hour in range(1, 25)}
    assert warnings == []


def test_ancho_mezclar_24_con_0_23_es_error():
    from matsimkit.counts import CountsError
    from qgis2matsim.counts_logic import counts_export_from_rows

    row = {"link_id": "l1", "h_24": 1.0}
    row.update({f"h_{hour}": 1.0 for hour in range(24)})

    with pytest.raises(CountsError, match="24"):
        counts_export_from_rows([row])


def test_capa_sin_horas_ni_par_da_error_claro(project, qgis_app):
    from matsimkit.counts import CountsError
    from qgis.core import QgsVectorLayer
    from qgis2matsim.counts_layers import counts_export_rows

    layer = QgsVectorLayer(
        "Point?crs=EPSG:32720&field=link_id:string(20)", "sin_horas",
        "memory")
    with pytest.raises(CountsError, match="horarios reconocibles"):
        counts_export_rows(layer)


def test_capa_que_no_es_de_puntos_da_error_claro(project, qgis_app):
    from matsimkit.counts import CountsError
    from qgis.core import QgsVectorLayer
    from qgis2matsim.counts_layers import counts_export_rows

    layer = QgsVectorLayer(
        "LineString?crs=EPSG:32720&field=id:string(20)", "red", "memory")
    with pytest.raises(CountsError, match="puntos"):
        counts_export_rows(layer)


# -------------------------------------------------------------- esquema LARGO


def test_largo_hora_cero_es_total_diario(project, qgis_app):
    from matsimkit.counts import CountsError
    from qgis2matsim.counts_layers import counts_export_rows
    from qgis2matsim.counts_logic import counts_export_from_rows

    layer = _long_layer([{"link_id": "106083", "volumen_observado": 1113,
                          "hora": 0}])
    rows, _warnings = counts_export_rows(layer)

    with pytest.raises(CountsError, match="total diario"):
        counts_export_from_rows(rows)


def test_largo_exporta_una_estacion_por_link(project, qgis_app):
    from qgis2matsim.counts_layers import counts_export_rows
    from qgis2matsim.counts_logic import counts_export_from_rows

    layer = _long_layer([
        {"link_id": "106083", "volumen_observado": 10.0, "hora": 1},
        {"link_id": "106083", "volumen_observado": 20.0, "hora": 2},
        {"link_id": "s90797", "volumen_observado": 7.0, "hora": 24},
    ])
    rows, _warnings = counts_export_rows(layer)
    stations, _warnings = counts_export_from_rows(rows)

    assert [station.link_id for station in stations] == ["106083", "s90797"]
    assert stations[0].volumes == {1: 10.0, 2: 20.0}
    assert stations[0].total == pytest.approx(30.0)


# ------------------------------------------------------------------- acción


def _grid_network(crs="EPSG:32720"):
    """Red pequeña en forma de U: l1 (0,0)-(100,0), l2 (100,0)-(100,100),
    l3 (100,100)-(0,100)."""
    from qgis.core import (QgsFeature, QgsGeometry, QgsPointXY,
                           QgsVectorLayer)

    layer = QgsVectorLayer(
        f"LineString?crs={crs}&field=id:string(20)&field=capacity:double"
        "&field=freespeed:double", "MATSim links", "memory")
    lines = {
        "l1": ((0.0, 0.0), (100.0, 0.0)),
        "l2": ((100.0, 0.0), (100.0, 100.0)),
        "l3": ((100.0, 100.0), (0.0, 100.0)),
    }
    features = []
    for link_id, (start, end) in lines.items():
        feature = QgsFeature(layer.fields())
        feature.setAttributes([link_id, 3600.0, 13.9])
        feature.setGeometry(QgsGeometry.fromPolylineXY(
            [QgsPointXY(*start), QgsPointXY(*end)]))
        features.append(feature)
    layer.dataProvider().addFeatures(features)
    layer.updateExtents()
    return layer


def counts_export_rows_for(layer):
    from qgis2matsim.counts_layers import counts_export_rows

    return counts_export_rows(layer)


def _snap(rows, network, layer):
    from qgis2matsim.counts_layers import snap_counts_to_network

    return snap_counts_to_network(rows, network, source_crs=layer.crs())


def test_snap_asigna_el_link_mas_cercano(project, qgis_app):
    from qgis2matsim.counts_layers import counts_export_rows
    from qgis2matsim.counts_logic import counts_export_from_rows

    network = _grid_network()
    layer = _wide_layer([
        _wide_row(None, "1113", {0: 5}, (50.0, 2.0)),
        _wide_row(None, "1114", {0: 7}, (102.0, 50.0)),
    ], include_link=False)
    rows, _ = counts_export_rows(layer)

    snapped, warnings = _snap(rows, network, layer)

    assert warnings == ()
    assert snapped[0]["link_id"] == "l1"
    assert snapped[0]["snap_dist"] == pytest.approx(2.0)
    assert snapped[1]["link_id"] == "l2"
    assert snapped[1]["snap_dist"] == pytest.approx(2.0)
    stations, _ = counts_export_from_rows(snapped)
    assert [station.link_id for station in stations] == ["l1", "l2"]


def test_snap_reproyecta_al_crs_de_la_red(project, qgis_app):
    from qgis.core import (QgsCoordinateReferenceSystem,
                           QgsCoordinateTransform, QgsPointXY)

    network = _grid_network("EPSG:32720")
    point_4326 = QgsCoordinateTransform(
        QgsCoordinateReferenceSystem("EPSG:32720"),
        QgsCoordinateReferenceSystem("EPSG:4326"), project).transform(
            QgsPointXY(50.0, 2.0))
    layer = _wide_layer([
        _wide_row(None, "1113", {0: 5}, (point_4326.x(), point_4326.y())),
    ], include_link=False, crs="EPSG:4326")
    rows, _ = counts_export_rows_for(layer)

    snapped, warnings = _snap(rows, network, layer)

    assert warnings == ()
    assert snapped[0]["link_id"] == "l1"
    assert snapped[0]["snap_dist"] == pytest.approx(2.0, abs=0.01)


def test_snap_fuera_de_tolerancia_avisa_y_omite(project, qgis_app):
    from qgis2matsim.counts_layers import counts_export_rows
    from qgis2matsim.counts_logic import counts_export_from_rows

    network = _grid_network()
    layer = _wide_layer([
        _wide_row(None, "1113", {0: 5}, (50.0, 2.0)),
        _wide_row(None, "1114", {0: 7}, (500.0, 500.0)),
    ], include_link=False)
    rows, _ = counts_export_rows(layer)

    snapped, snap_warnings = _snap(rows, network, layer)

    assert len(snap_warnings) == 1
    assert "sin link a ≤25 m" in snap_warnings[0]
    assert "1114" in snap_warnings[0]
    assert "link_id" not in snapped[1]
    stations, warnings = counts_export_from_rows(snapped)
    assert [station.link_id for station in stations] == ["l1"]
    assert any("sin link_id" in warning for warning in warnings)


def test_snap_dos_puntos_en_el_mismo_link_es_error(project, qgis_app):
    from matsimkit.counts import CountsError
    from qgis2matsim.counts_layers import counts_export_rows
    from qgis2matsim.counts_logic import counts_export_from_rows

    network = _grid_network()
    layer = _wide_layer([
        _wide_row(None, "1113", {0: 5}, (10.0, 1.0)),
        _wide_row(None, "1114", {0: 7}, (20.0, 1.0)),
    ], include_link=False)
    rows, _ = counts_export_rows(layer)
    snapped, _ = _snap(rows, network, layer)

    with pytest.raises(CountsError) as error:
        counts_export_from_rows(snapped)

    message = str(error.value)
    assert "'l1'" in message
    assert "1113" in message and "1114" in message
    assert "duplicad" in message


def test_snap_no_retoca_un_link_ya_asignado(project, qgis_app):
    from qgis2matsim.counts_layers import counts_export_rows

    network = _grid_network()
    layer = _wide_layer([
        _wide_row("106083", "1113", {0: 5}, (10.0, 1.0)),
        _wide_row("", "1114", {0: 7}, (20.0, 1.0)),
    ])
    rows, _ = counts_export_rows(layer)

    snapped, _ = _snap(rows, network, layer)

    assert snapped[0]["link_id"] == "106083"
    assert "snap_dist" not in snapped[0]
    assert snapped[1]["link_id"] == "l1"
    assert snapped[1]["snap_dist"] == pytest.approx(1.0)


def test_accion_snapea_la_capa_sin_link(project, qgis_app, tmp_path,
                                        monkeypatch):
    from qgis.core import QgsCoordinateReferenceSystem
    from matsimkit.counts import read_counts_xml
    from qgis2matsim import counts_logic

    project.setCrs(QgsCoordinateReferenceSystem("EPSG:32720"))
    network = _grid_network()
    project.addMapLayer(network)
    layer = _wide_layer([
        _wide_row(None, "1113", {0: 5}, (50.0, 2.0)),
        _wide_row(None, "1114", {0: 7}, (500.0, 500.0)),
    ], include_link=False)
    project.addMapLayer(layer)
    iface = _Iface(layer)
    settings = _Settings({counts_logic.KEY_COUNTS_DIR: str(tmp_path)})
    target = tmp_path / "counts.xml"
    plugin = _plugin(monkeypatch, settings, iface, target)

    plugin._export_counts()

    data = read_counts_xml(str(target))
    assert [station.link_id for station in data.stations] == ["l1"]
    assert data.stations[0].volumes[1] == pytest.approx(5.0)
    level, message = iface.bar.calls[-1]
    assert level == "warning"
    assert "sin link a ≤25 m" in message
    assert "1114" in message


def test_accion_sin_link_y_sin_red_pide_la_red(project, qgis_app,
                                               monkeypatch):
    layer = _wide_layer(
        [_wide_row(None, "1113", {0: 5}, (50.0, 2.0))], include_link=False)
    project.addMapLayer(layer)
    iface = _Iface(layer)
    settings = _Settings()
    plugin = _plugin(monkeypatch, settings, iface, "/no/se/escribe.xml")

    plugin._export_counts()

    level, message = iface.bar.calls[-1]
    assert level == "critical"
    assert "capa de red" in message


def _line_layer(crs="EPSG:25830"):
    from qgis.core import (QgsFeature, QgsGeometry, QgsPointXY,
                           QgsVectorLayer)

    layer = QgsVectorLayer(
        f"LineString?crs={crs}&field=id:string(20)&field=capacity:double"
        "&field=freespeed:double", "MATSim links", "memory")
    feature = QgsFeature(layer.fields())
    feature.setAttributes(["106083", 3600.0, 13.9])
    feature.setGeometry(QgsGeometry.fromPolylineXY(
        [QgsPointXY(0.0, 0.0), QgsPointXY(100.0, 0.0)]))
    layer.dataProvider().addFeatures([feature])
    layer.updateExtents()
    return layer


def test_accion_convierte_al_crs_de_la_red(project, qgis_app, tmp_path,
                                           monkeypatch):
    from qgis.core import (QgsCoordinateReferenceSystem,
                           QgsCoordinateTransform, QgsPointXY)
    from matsimkit.counts import read_counts_xml
    from qgis2matsim import counts_logic

    project.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
    network = _line_layer("EPSG:25830")
    project.addMapLayer(network)
    layer = _wide_layer([_wide_row("106083", "1113", {0: 5}, (100.0, 200.0))])
    project.addMapLayer(layer)
    iface = _Iface(layer)
    settings = _Settings({counts_logic.KEY_COUNTS_DIR: str(tmp_path)})
    target = tmp_path / "counts.xml"
    plugin = _plugin(monkeypatch, settings, iface, target)

    plugin._export_counts()

    station = read_counts_xml(str(target)).stations[0]
    expected = QgsCoordinateTransform(
        QgsCoordinateReferenceSystem("EPSG:32720"),
        QgsCoordinateReferenceSystem("EPSG:25830"), project).transform(
            QgsPointXY(100.0, 200.0))
    assert station.x == pytest.approx(expected.x())
    assert station.y == pytest.approx(expected.y())


def test_accion_exporta_xml_y_registra_la_ruta(project, qgis_app, tmp_path,
                                               monkeypatch):
    from qgis.core import QgsCoordinateReferenceSystem
    from qgis2matsim import counts_logic

    project.setCrs(QgsCoordinateReferenceSystem("EPSG:32720"))
    layer = _wide_layer([
        _wide_row("106083", "1113", {0: 1113, 7: 10}, (100.0, 200.0)),
        _wide_row("999", "60", {}),
    ])
    project.addMapLayer(layer)
    iface = _Iface(layer)
    settings = _Settings({counts_logic.KEY_COUNTS_DIR: str(tmp_path)})
    target = tmp_path / "counts.xml"
    plugin = _plugin(monkeypatch, settings, iface, target)

    plugin._export_counts()

    from matsimkit.counts import read_counts_xml

    data = read_counts_xml(str(target))
    assert len(data) == 1
    station = data.stations[0]
    assert station.link_id == "106083"
    assert station.station_id == "1113"
    assert station.volumes[1] == pytest.approx(1113.0)
    assert station.x == pytest.approx(100.0)
    assert station.y == pytest.approx(200.0)
    assert settings.values[counts_logic.KEY_COUNTS] == str(target)
    assert settings.values[counts_logic.KEY_COUNTS_DIR] == str(tmp_path)

    level, message = iface.bar.calls[-1]
    assert level == "warning"  # hubo una fila omitida
    assert "1 estación(es) horaria(s)" in message
    assert "1 fila(s) sin volúmenes" in message
    assert os.path.basename(str(target)) in message


def test_accion_escribe_un_volume_por_hora(project, qgis_app, tmp_path,
                                           monkeypatch):
    """Recargar el counts.xml exportado conserva 24 volúmenes, no el total."""
    from qgis.core import QgsCoordinateReferenceSystem
    from matsimkit.counts import read_counts_xml
    from qgis2matsim import counts_logic

    project.setCrs(QgsCoordinateReferenceSystem("EPSG:32720"))
    hourly = {label: float(label * 10 + 5) for label in range(24)}
    layer = _wide_layer([
        _wide_row("106083", "1113", hourly, (100.0, 200.0))])
    project.addMapLayer(layer)
    iface = _Iface(layer)
    settings = _Settings({counts_logic.KEY_COUNTS_DIR: str(tmp_path)})
    target = tmp_path / "counts.xml"
    plugin = _plugin(monkeypatch, settings, iface, target)

    plugin._export_counts()

    data = read_counts_xml(str(target))
    assert len(data) == 1
    station = data.stations[0]
    assert len(station.volumes) == 24
    assert station.volumes == {
        label + 1: value for label, value in hourly.items()}
    assert station.total == pytest.approx(sum(hourly.values()))
    assert target.read_text(encoding="utf-8").count("<volume") == 24


def test_accion_sin_capa_activa_avisa(project, qgis_app, monkeypatch):
    from qgis2matsim import counts_logic

    iface = _Iface(None)
    settings = _Settings({counts_logic.KEY_COUNTS_DIR: ""})
    plugin = _plugin(monkeypatch, settings, iface)

    plugin._export_counts()

    level, message = iface.bar.calls[-1]
    assert level == "critical"
    assert "capa de puntos" in message
