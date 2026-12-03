"""Flujo F4 completo del plugin con PyQGIS real (sin diálogos ni GUI).

Ejercita los slots del plugin de punta a punta con dobles de
`QgsSettings`/`QFileDialog`: «Cargar Conteos» (capa persistida «Conteos»,
aviso de links sin red), «Ver Calibración» (GEH diario o máximo horario según
cobertura, tabla persistida, join verificado y renderer) y «Restaurar
simbología». También cubre el respaldo de red desde `network.xml`, los errores
accionables y el rechazo de conteos parciales contra volumen diario.
"""

import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = REPO / "plugin"
FIXTURES = REPO / "tests" / "fixtures"

for _path in (REPO / "src", PLUGIN_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

FULL_DAY = {hour: 10.0 for hour in range(1, 25)}  # 24 h, total 240


class _Bar:
    def __init__(self):
        self.calls = []

    def _record(self, level, title, message):
        self.calls.append((level, message))

    def pushInfo(self, title, message, *args, **kwargs):
        self._record("info", title, message)

    def pushWarning(self, title, message, *args, **kwargs):
        self._record("warning", title, message)

    def pushCritical(self, title, message, *args, **kwargs):
        self._record("critical", title, message)

    def pushSuccess(self, title, message, *args, **kwargs):
        self._record("success", title, message)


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
    """Doble de `QgsSettings` con las claves del plugin en un dict."""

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
    def getOpenFileName(cls, *args, **kwargs):
        return cls.path, ""


def _line_layer():
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsVectorLayer

    layer = QgsVectorLayer(
        "LineString?crs=EPSG:25830&field=id:string(20)"
        "&field=capacity:double&field=freespeed:double", "MATSim links", "memory")
    features = []
    for link_id, start, end in (
        ("l1", (0.0, 0.0), (100.0, 0.0)),
        ("l2", (100.0, 0.0), (100.0, 100.0)),
    ):
        feature = QgsFeature(layer.fields())
        feature.setAttributes([link_id, 3600.0, 13.9])
        feature.setGeometry(QgsGeometry.fromPolylineXY(
            [QgsPointXY(*start), QgsPointXY(*end)]))
        features.append(feature)
    layer.dataProvider().addFeatures(features)
    layer.updateExtents()
    return layer


def _write_counts(path, stations):
    """counts.xml v1: ``{link_id: {hora: valor}}``."""
    chunks = ['<?xml version="1.0" encoding="UTF-8"?>\n'
              '<counts name="prueba" desc="flujo" year="2026">\n']
    for link_id, hours in stations.items():
        chunks.append(f'  <count loc_id="{link_id}" cs_id="{link_id}">\n')
        for hour, value in sorted(hours.items()):
            chunks.append(f'    <volume h="{hour}" val="{value}"/>\n')
        chunks.append("  </count>\n")
    chunks.append("</counts>\n")
    path.write_text("".join(chunks), encoding="utf-8")
    return path


def _write_output_links(path, volumes):
    """``output_links.csv`` mínimo con ``vol_car`` diario."""
    rows = ["link,from_node,to_node,length,freespeed,capacity,lanes,modes,"
            "vol_car,geometry"]
    for link_id, value in volumes.items():
        rows.append(f'{link_id},n1,n2,100.0,13.9,3600,1,car,{value},'
                    '"LINESTRING ( 0 0, 100 0 )"')
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return path


def _write_linkstats(path, hours):
    """``linkstats.txt`` de CalcLinkStats con las horas indicadas (1..24)."""
    header = ["LINK", "ORIG_ID", "FROM", "TO", "LENGTH", "FREESPEED", "CAPACITY"]
    values = ["l1", "", "n1", "n2", "100.0", "13.9", "3600"]
    for hour in range(1, 25):
        header.extend([f"HRS{hour - 1}-{hour}min", f"HRS{hour - 1}-{hour}avg",
                       f"HRS{hour - 1}-{hour}max"])
        values.extend([str(hours.get(hour, 0.0))] * 3)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\t".join(header) + "\n" + "\t".join(values) + "\n",
                    encoding="utf-8")
    return path


@pytest.fixture
def project(qgis_app):
    from qgis.core import QgsProject

    project = QgsProject.instance()
    project.removeAllMapLayers()
    yield project
    project.removeAllMapLayers()


def _run_task_inline(task):
    """Ejecuta el `QgsTask` en el hilo del test (sin event loop headless)."""
    result = task.run()
    task.finished(result)


def _plugin(monkeypatch, settings, iface=None, counts_path=""):
    from qgis2matsim import calibration_actions, mainPlugin

    monkeypatch.setattr(calibration_actions, "QgsSettings", lambda: settings)
    _FileDialog.path = str(counts_path)
    monkeypatch.setattr(calibration_actions, "QFileDialog", _FileDialog)
    plugin = mainPlugin.MatsimPlugin(iface or _Iface())
    plugin._submit_task = _run_task_inline
    return plugin


def _settings(output_dir, **extra):
    from qgis2matsim import run_logic

    values = {
        run_logic.KEY_RUN_OUTPUT: str(output_dir),
        run_logic.KEY_RUN_CONFIG: "",
        run_logic.KEY_EXPORT_OUT_DIR: "",
    }
    values.update(extra)
    return _Settings(values)


def test_flujo_diario_completo(project, qgis_app, tmp_path, monkeypatch):
    from qgis.core import (NULL, QgsExpression, QgsExpressionContext,
                           QgsExpressionContextUtils, QgsRuleBasedRenderer)
    from qgis2matsim import counts_logic

    counts_path = _write_counts(
        tmp_path / "counts.xml", {"l1": FULL_DAY, "l9": {1: 10.0}})
    output = tmp_path / "out"
    output.mkdir()
    _write_output_links(output / "output_links.csv", {"l1": 240, "l2": 10})
    network = _line_layer()
    project.addMapLayer(network)
    settings = _settings(output)
    iface = _Iface(network)
    plugin = _plugin(monkeypatch, settings, iface, counts_path)

    plugin._load_counts()
    layer = project.mapLayersByName("Conteos")[0]
    # La fuente es horaria: 24 filas (una por hora), no una sola aplanada.
    assert layer.featureCount() == 24
    assert "qgis2matsim_conteos.gpkg" in layer.source()  # persistida
    features = list(layer.getFeatures())
    assert {feature["hora"] for feature in features} == set(range(1, 25))
    assert all(feature["link_id"] == "l1" for feature in features)
    assert all(feature["volumen_observado"] == pytest.approx(10.0)
               for feature in features)
    assert layer.crs().authid() == "EPSG:25830"
    level, message = iface.bar.calls[-1]
    assert level == "warning"
    assert "1 link(s)" in message and "'l9'" in message

    plugin._show_calibration()
    table = project.mapLayersByName("Calibración GEH")[0]
    assert "qgis2matsim_calibracion.gpkg" in table.source()  # persistida
    rows = {feature["link_id"]: feature for feature in table.getFeatures()}
    assert rows["l1"]["observado"] == pytest.approx(240.0)
    assert rows["l1"]["modelado"] == pytest.approx(240.0)
    assert rows["l1"]["geh"] == 0.0
    assert rows["l1"]["geh_max_hora"] in (None, NULL)  # fuente diaria
    assert rows["l9"]["geh"] in (None, NULL)

    assert "geh" in network.fields().names()
    context = QgsExpressionContext()
    context.appendScopes(
        QgsExpressionContextUtils.globalProjectLayerScopes(network))
    values = {}
    for feature in network.getFeatures():
        context.setFeature(feature)
        values[feature["id"]] = QgsExpression('"geh"').evaluate(context)
    assert values["l1"] == 0.0
    assert values["l2"] in (None, NULL)
    assert isinstance(network.renderer(), QgsRuleBasedRenderer)
    assert len(network.renderer().rootRule().children()) == 4

    success = [text for level, text in iface.bar.calls if level == "success"]
    assert any("GEH diario" in text and "cobertura 24/24 h" in text
               for text in success)
    assert any(level == "warning" and "sin GEH" in text
               for level, text in iface.bar.calls)
    assert settings.values[counts_logic.KEY_COUNTS] == str(counts_path)

    # restaurar simbología: vuelve el estilo previo, no las reglas del GEH
    plugin._restore_network_style()
    assert not isinstance(network.renderer(), QgsRuleBasedRenderer)
    assert iface.bar.calls[-1][0] == "success"


def test_puntos_medios_de_la_capa_se_calculan_en_el_hilo_gui(
        project, qgis_app, tmp_path, monkeypatch):
    """B3: el worker NO puede leer la `QgsVectorLayer` (no es thread-safe).

    `_load_counts` debe resolver `layer_midpoints` antes de crear la tarea y
    pasar solo el dict plano `link_id -> (x, y)`. Se instrumenta la función
    real para comprobar que ya se ejecutó al llegar al punto de envío y que
    `work()` no la vuelve a invocar.
    """
    from qgis2matsim import calibration_actions

    original = calibration_actions.layer_midpoints
    calls = []

    def counting(layer):
        calls.append(layer.name())
        return original(layer)

    monkeypatch.setattr(calibration_actions, "layer_midpoints", counting)

    counts_path = _write_counts(tmp_path / "counts.xml", {"l1": FULL_DAY})
    output = tmp_path / "out"
    output.mkdir()
    _write_output_links(output / "output_links.csv", {"l1": 240})
    network = _line_layer()
    project.addMapLayer(network)
    iface = _Iface(network)
    plugin = _plugin(monkeypatch, _settings(output), iface, counts_path)

    seen = {}

    def submit(task):
        # Con la tarea ya construida, la capa se leyó en el hilo del slot.
        seen["antes"] = list(calls)
        result = task.run()  # simula el worker
        seen["despues"] = list(calls)
        task.finished(result)

    plugin._submit_task = submit
    plugin._load_counts()

    assert seen["antes"] == [network.name()]
    assert seen["despues"] == seen["antes"]  # el worker no tocó la capa
    assert project.mapLayersByName("Conteos")  # el flujo sigue completo


def test_cargar_conteos_sin_capa_usa_red_xml(project, qgis_app, tmp_path,
                                             monkeypatch):
    """Sin capa de red se lee network.xml y se avisa del CRS del proyecto."""
    from qgis.core import QgsCoordinateReferenceSystem

    project.setCrs(QgsCoordinateReferenceSystem("EPSG:25830"))
    counts_path = _write_counts(tmp_path / "counts.xml", {"l1": FULL_DAY})
    output = tmp_path / "out"
    output.mkdir()
    (output / "network.xml").write_text(
        (FIXTURES / "network_v1.xml").read_text(encoding="utf-8"),
        encoding="utf-8")
    settings = _settings(output)
    iface = _Iface(None)
    plugin = _plugin(monkeypatch, settings, iface, counts_path)

    plugin._load_counts()
    layer = project.mapLayersByName("Conteos")[0]
    feature = next(layer.getFeatures())
    # n1 (100,200.5) - n2 (300,200.5) ⇒ (200, 200.5)
    assert feature.geometry().asPoint() == pytest.approx((200.0, 200.5))
    assert iface.bar.calls[-1][0] == "success"
    assert "CRS del proyecto" in iface.bar.calls[-1][1]


def test_parcial_contra_diario_da_error_accionable(project, qgis_app,
                                                   tmp_path, monkeypatch):
    counts_path = _write_counts(
        tmp_path / "counts.xml", {"l1": {1: 100.0, 2: 50.0}})
    output = tmp_path / "out"
    output.mkdir()
    _write_output_links(output / "output_links.csv", {"l1": 160})
    network = _line_layer()
    project.addMapLayer(network)
    settings = _settings(output)
    iface = _Iface(network)
    plugin = _plugin(monkeypatch, settings, iface, counts_path)

    plugin._load_counts()
    plugin._show_calibration()
    level, message = iface.bar.calls[-1]
    assert level == "critical"
    assert "cubre 2 de 24 h" in message and "linkstats.txt" in message
    # no se creó tabla ni se pisó el estilo
    assert project.mapLayersByName("Calibración GEH") == []
    assert not getattr(network, "customProperty")(
        "qgis2matsim_geh_style")


def test_parcial_con_linkstats_pinta_maximo_horario(project, qgis_app,
                                                    tmp_path, monkeypatch):
    from qgis.core import NULL

    counts_path = _write_counts(
        tmp_path / "counts.xml", {"l1": {1: 100.0, 2: 200.0}})
    output = tmp_path / "out"
    output.mkdir()
    _write_linkstats(output / "ITERS" / "it.1" / "1.linkstats.txt",
                     {1: 100.0, 2: 300.0})
    network = _line_layer()
    project.addMapLayer(network)
    iface = _Iface(network)
    plugin = _plugin(monkeypatch, _settings(output), iface, counts_path)

    plugin._load_counts()
    plugin._show_calibration()
    table = project.mapLayersByName("Calibración GEH")[0]
    row = next(iter(table.getFeatures()))
    assert row["geh"] in (None, NULL)  # no hay GEH diario
    assert row["geh_max_hora"] == pytest.approx(6.324555, rel=1e-5)
    success = [text for level, text in iface.bar.calls if level == "success"]
    assert any("GEH máximo horario" in text and "cobertura 2/24 h" in text
               for text in success)
    assert any(level == "warning" and "Conteo parcial" in text
               for level, text in iface.bar.calls)
    # Regresión: el link SÍ está en linkstats; no debe decir lo contrario.
    assert not any("no están en" in text for _level, text in iface.bar.calls)
    assert not any("sin volumen" in text for _level, text in iface.bar.calls)


def test_join_sin_coincidencias_es_error(project, qgis_app, tmp_path,
                                         monkeypatch):
    """Si el join no casa ningún valor, el plugin da error (no éxito gris).

    La verificación real del join se cubre en `test_counts_layers.py`; aquí se
    comprueba el mensaje accionable del slot con un join que falla.
    """
    from qgis2matsim import calibration_actions

    counts_path = _write_counts(tmp_path / "counts.xml", {"l1": FULL_DAY})
    output = tmp_path / "out"
    output.mkdir()
    _write_output_links(output / "output_links.csv", {"l1": 240})
    network = _line_layer()
    project.addMapLayer(network)
    iface = _Iface(network)
    plugin = _plugin(monkeypatch, _settings(output), iface, counts_path)
    monkeypatch.setattr(calibration_actions, "join_geh_layer",
                        lambda *args, **kwargs: False)

    plugin._load_counts()
    plugin._show_calibration()
    level, message = iface.bar.calls[-1]
    assert level == "critical"
    assert "No se pudo unir" in message and "link_id" in message
    assert network.vectorJoins() == []


def test_ver_calibracion_sin_red_avisa(project, qgis_app, monkeypatch):
    iface = _Iface(None)
    plugin = _plugin(monkeypatch, _Settings(), iface)
    plugin._show_calibration()
    assert iface.bar.calls[-1][0] == "critical"
    assert "capa de red" in iface.bar.calls[-1][1]


def test_ver_calibracion_sin_conteos_avisa(project, qgis_app, monkeypatch):
    network = _line_layer()
    project.addMapLayer(network)
    iface = _Iface(network)
    plugin = _plugin(monkeypatch, _Settings(), iface)
    plugin._show_calibration()
    assert iface.bar.calls[-1][0] == "critical"
    assert "Cargar Conteos" in iface.bar.calls[-1][1]


def test_ver_calibracion_sin_volumenes_avisa(project, qgis_app, tmp_path,
                                             monkeypatch):
    from qgis2matsim import counts_logic

    counts = _write_counts(tmp_path / "counts.xml", {"l1": FULL_DAY})
    output = tmp_path / "vacia"
    output.mkdir()
    network = _line_layer()
    project.addMapLayer(network)
    settings = _Settings({
        "QGIS2MATSim/run/output": str(output),
        counts_logic.KEY_COUNTS: str(counts),
    })
    iface = _Iface(network)
    plugin = _plugin(monkeypatch, settings, iface)
    plugin._show_calibration()
    assert iface.bar.calls[-1][0] == "critical"
    assert "output_links.csv" in iface.bar.calls[-1][1]


def test_restaurar_sin_estilo_avisa(project, qgis_app, monkeypatch):
    network = _line_layer()
    project.addMapLayer(network)
    iface = _Iface(network)
    plugin = _plugin(monkeypatch, _Settings(), iface)
    plugin._restore_network_style()
    assert iface.bar.calls[-1][0] == "warning"
    assert "no tiene una simbología guardada" in iface.bar.calls[-1][1]


def test_aviso_de_estilo_geh_sin_datos_al_reabrir(project, qgis_app,
                                                  monkeypatch):
    from qgis2matsim import counts_layers

    network = _line_layer()
    project.addMapLayer(network)
    network.setCustomProperty(counts_layers.GEH_STYLE_PROPERTY, True)
    iface = _Iface(network)
    plugin = _plugin(monkeypatch, _Settings(), iface)
    plugin._warn_stale_geh_style()
    level, message = iface.bar.calls[-1]
    assert level == "warning"
    assert "sin datos GEH" in message and network.name() in message


def test_mixto_diario_conserva_geh_de_los_links_completos(project, qgis_app,
                                                          tmp_path, monkeypatch):
    """Cobertura por link: un parcial no anula el GEH diario de los completos."""
    from qgis.core import NULL

    counts_path = _write_counts(
        tmp_path / "counts.xml",
        {"l1": FULL_DAY, "l2": {1: 100.0, 2: 50.0}})
    output = tmp_path / "out"
    output.mkdir()
    _write_output_links(output / "output_links.csv",
                        {"l1": 240, "l2": 160})
    network = _line_layer()
    project.addMapLayer(network)
    iface = _Iface(network)
    plugin = _plugin(monkeypatch, _settings(output), iface, counts_path)

    plugin._load_counts()
    plugin._show_calibration()
    table = project.mapLayersByName("Calibración GEH")[0]
    rows = {feature["link_id"]: feature for feature in table.getFeatures()}
    assert rows["l1"]["geh"] == 0.0          # completo: GEH diario
    assert rows["l2"]["geh"] in (None, NULL)  # parcial: sin GEH diario
    success = [text for level, text in iface.bar.calls if level == "success"]
    assert any("GEH diario" in text for text in success)
    assert any(level == "warning" and "conteo parcial" in text
               for level, text in iface.bar.calls)
    # No hay links sin volumen: los dos están en output_links.
    assert not any("sin volumen" in text for _level, text in iface.bar.calls)
