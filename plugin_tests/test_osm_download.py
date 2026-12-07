"""Tests de `qgis2matsim/osm_download.py` con un OSMnx falso (sin red)."""

import sys
import types

import pytest

pytest.importorskip("qgis.core", reason="requiere PyQGIS instalado")

from qgis.core import QgsFeedback  # noqa: E402
from qgis2matsim import osm_download  # noqa: E402


class FakeOsmnx(types.ModuleType):
    """Doble de OSMnx: registra llamadas y escribe un XML mínimo."""

    def __init__(self, write_xml=True):
        super().__init__("osmnx")
        self.write_xml = write_xml
        self.calls = []
        self.graph_kwargs = []
        self.saved = []
        self.error = None
        self.io = None

    def _maybe_raise(self):
        if self.error is not None:
            raise self.error

    def graph_from_place(self, place, network_type=None, **kwargs):
        self.calls.append(("place", place, network_type))
        self.graph_kwargs.append(("place", kwargs))
        self._maybe_raise()
        return {"nodes": [], "edges": [], "source": place}

    def graph_from_polygon(self, polygon, network_type=None, **kwargs):
        self.calls.append(("polygon", polygon, network_type))
        self.graph_kwargs.append(("polygon", kwargs))
        self._maybe_raise()
        return {"nodes": [], "edges": [], "source": polygon}

    def graph_from_bbox(self, bbox=None, network_type=None, **kwargs):
        self.calls.append(("bbox", bbox, network_type))
        self.graph_kwargs.append(("bbox", kwargs))
        self._maybe_raise()
        return {"nodes": [], "edges": [], "source": bbox}

    def save_graph_xml(self, graph, filepath=None):
        self.saved.append((graph, filepath))
        if self.write_xml:
            with open(filepath, "w", encoding="utf-8") as handle:
                handle.write(
                    '<?xml version="1.0" encoding="UTF-8"?>\n'
                    '<osm version="0.6"><node id="1" lat="0" lon="0"/></osm>')
        return filepath


def _task(tmp_path, source, **kwargs):
    target = kwargs.pop("target_path", str(tmp_path / "out" / "descarga.osm.xml"))
    return osm_download.OsmDownloadTask(source, target_path=target, **kwargs)


def _install_fake(monkeypatch, fake):
    monkeypatch.setitem(sys.modules, "osmnx", fake)
    return fake


def _log(task):
    return "\n".join(task.log_lines)


def test_descarga_por_lugar_escribe_osm_path(qgis_app, tmp_path, monkeypatch):
    fake = _install_fake(monkeypatch, FakeOsmnx())
    target = str(tmp_path / "out" / "descarga.osm.xml")
    task = _task(tmp_path, osm_download.SOURCE_PLACE,
                 place="Rosario, Santa Fe", target_path=target)
    try:
        assert task.run() is True, task.error_msg
        assert task.osm_path == target
        assert task.error_msg == ""
        assert fake.calls == [("place", "Rosario, Santa Fe",
                               osm_download.NETWORK_TYPE)]
        assert fake.graph_kwargs == [("place", {"simplify": False})]
        assert fake.saved and fake.saved[0][1] == target
        import os

        assert os.path.isfile(target) and os.path.getsize(target) > 0
        log = _log(task)
        assert "importando OSMnx" in log
        assert "descargando grafo" in log
        assert "guardando XML" in log
        assert "[fin] archivo descargado" in log
    finally:
        task.deleteLater()


def test_descarga_por_poligono_usa_shapely_from_wkt(qgis_app, tmp_path,
                                                   monkeypatch):
    fake = _install_fake(monkeypatch, FakeOsmnx())

    class FakeShapely(types.ModuleType):
        def __init__(self):
            super().__init__("shapely")
            self.received = []

        def from_wkt(self, wkt):
            self.received.append(wkt)
            return ("GEOM", wkt)

    shapely = FakeShapely()
    monkeypatch.setitem(sys.modules, "shapely", shapely)
    wkt = "Polygon ((0 0, 1 0, 1 1, 0 0))"
    task = _task(tmp_path, osm_download.SOURCE_POLYGON, polygon_wkt=wkt)
    try:
        assert task.run() is True, task.error_msg
        assert shapely.received == [wkt]
        kind, polygon, network = fake.calls[0]
        assert (kind, polygon, network) == (
            "polygon", ("GEOM", wkt), osm_download.NETWORK_TYPE)
        assert fake.graph_kwargs == [("polygon", {"simplify": False})]
    finally:
        task.deleteLater()


def test_descarga_por_bbox_respeta_orden_osmnx(qgis_app, tmp_path, monkeypatch):
    fake = _install_fake(monkeypatch, FakeOsmnx())
    bbox = (-60.7, -33.0, -60.6, -32.9)  # (west, south, east, north)
    task = _task(tmp_path, osm_download.SOURCE_BBOX, bbox=bbox)
    try:
        assert task.run() is True, task.error_msg
        kind, received, network = fake.calls[0]
        assert kind == "bbox"
        assert received == bbox
        assert network == osm_download.NETWORK_TYPE
        assert fake.graph_kwargs == [("bbox", {"simplify": False})]
    finally:
        task.deleteLater()


def test_bbox_invertido_es_error_accionable(qgis_app, tmp_path, monkeypatch):
    fake = _install_fake(monkeypatch, FakeOsmnx())
    task = _task(tmp_path, osm_download.SOURCE_BBOX,
                 bbox=(10, 10, 5, 5))
    try:
        assert task.run() is False
        assert task.finished_ok is False
        assert "orden" in task.error_msg
        assert fake.calls == []
    finally:
        task.deleteLater()


def test_osmnx_ausente_mensaje_del_asistente(qgis_app, tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "osmnx", None)
    task = _task(tmp_path, osm_download.SOURCE_PLACE, place="Rosario")
    try:
        assert task.run() is False
        assert "OSMnx no está instalado" in task.error_msg
        assert "asistente" in task.error_msg
    finally:
        task.deleteLater()


def test_error_de_red_se_clasifica(qgis_app, tmp_path, monkeypatch):
    fake = FakeOsmnx()
    fake.error = ConnectionError(
        "Max retries exceeded with url: https://overpass-api.de/api/interpreter")
    _install_fake(monkeypatch, fake)
    task = _task(tmp_path, osm_download.SOURCE_PLACE, place="Rosario")
    try:
        assert task.run() is False
        assert "Sin conexión a internet" in task.error_msg
        assert "[error]" in _log(task)
    finally:
        task.deleteLater()


def test_cancelacion_con_feedback(qgis_app, tmp_path, monkeypatch):
    fake = _install_fake(monkeypatch, FakeOsmnx())
    feedback = QgsFeedback()
    feedback.cancel()
    task = _task(tmp_path, osm_download.SOURCE_PLACE, place="Rosario",
                 feedback=feedback)
    try:
        assert task.run() is False
        assert task.finished_ok is False
        assert "cancelada" in task.error_msg.lower()
        assert fake.calls == []
    finally:
        task.deleteLater()


def test_xml_no_escrito_es_error(qgis_app, tmp_path, monkeypatch):
    fake = _install_fake(monkeypatch, FakeOsmnx(write_xml=False))
    task = _task(tmp_path, osm_download.SOURCE_PLACE, place="Rosario")
    try:
        assert task.run() is False
        assert task.osm_path == ""
        assert "no escribió el .osm.xml" in task.error_msg
    finally:
        task.deleteLater()


def test_usa_ox_io_save_graph_xml_si_falta_el_principal(qgis_app, tmp_path,
                                                       monkeypatch):
    fake = _install_fake(monkeypatch, FakeOsmnx())
    target = str(tmp_path / "out" / "descarga.osm.xml")
    calls = []

    def io_save(graph, filepath=None):
        calls.append((graph, filepath))
        with open(filepath, "w", encoding="utf-8") as handle:
            handle.write('<osm version="0.6"/>')
        return filepath

    fake.save_graph_xml = None
    fake.io = types.SimpleNamespace(save_graph_xml=io_save)
    task = _task(tmp_path, osm_download.SOURCE_PLACE, place="Rosario",
                 target_path=target)
    try:
        assert task.run() is True, task.error_msg
        assert calls and calls[0][1] == target
    finally:
        task.deleteLater()


def test_sin_api_de_guardado_error_accionable(qgis_app, tmp_path, monkeypatch):
    fake = _install_fake(monkeypatch, FakeOsmnx())
    fake.save_graph_xml = None
    fake.io = None
    task = _task(tmp_path, osm_download.SOURCE_PLACE, place="Rosario")
    try:
        assert task.run() is False
        assert "save_graph_xml" in task.error_msg
        assert "OSMnx 2.x" in task.error_msg
    finally:
        task.deleteLater()
