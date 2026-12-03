"""SimWrapper (Hito 3.1/Oleada 3): acción, URL por slug y cierre.

La parte pura se prueba sin PyQGIS (se inyectan `settings`, `open_url` y el
`start_server`); el apagado en `unload()` usa el `qgis_app` real.

La URL se deriva del puerto porque SimWrapper solo lee los slugs de
`src/fileSystemConfig.ts`: ``local`` (8000, baseURL 127.0.0.1:8000) y
``8000``-``8048`` (baseURL localhost:<puerto>). ``?port=`` no existe en el
cliente.
"""

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO / "plugin" / "qgis2matsim"
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))


class _Settings:
    def __init__(self, values=None):
        self.values = dict(values or {})

    def value(self, key, default=None, type=None):
        return self.values.get(key, default)


# ------------------------------------------------------------------ URL/slug


def test_simwrapper_url_usa_el_slug_del_puerto():
    from qgis2matsim import simwrapper_actions as actions

    assert actions.simwrapper_url(8000) == "https://simwrapper.app/local/"
    assert actions.simwrapper_url(8001) == "https://simwrapper.app/8001/"
    assert actions.simwrapper_url(8048) == "https://simwrapper.app/8048/"
    assert actions.simwrapper_url(8001, "https://mi.servidor/simwrapper/") == (
        "https://mi.servidor/simwrapper/8001/")


def test_simwrapper_url_rechaza_puertos_que_el_cliente_no_lee():
    from qgis2matsim import simwrapper_actions as actions

    for port in (0, 7999, 8049, 8123):
        with pytest.raises(ValueError):
            actions.simwrapper_url(port)


def test_simwrapper_base_url_configurable_y_normaliza_slug_pegado():
    from qgis2matsim import simwrapper_actions as actions

    settings = _Settings({actions.SIMWRAPPER_URL_SETTING:
                          " https://mi.servidor/simwrapper "})
    assert actions.simwrapper_base_url(settings) == (
        "https://mi.servidor/simwrapper")
    # Valores guardados por la versión con `?port=` (slug pegado) se aceptan.
    old = _Settings({actions.SIMWRAPPER_URL_SETTING:
                     "https://mi.servidor/local"})
    assert actions.simwrapper_base_url(old) == "https://mi.servidor"
    old_port = _Settings({actions.SIMWRAPPER_URL_SETTING:
                          "https://simwrapper.app/8001/"})
    assert actions.simwrapper_base_url(old_port) == (
        "https://simwrapper.app")
    assert actions.simwrapper_base_url(_Settings()) == (
        actions.DEFAULT_SIMWRAPPER_SITE)


def test_simwrapper_base_url_invalida_cae_al_default():
    from qgis2matsim import simwrapper_actions as actions

    for value in ("", "localhost:8000", "ftp://simwrapper.app"):
        settings = _Settings({actions.SIMWRAPPER_URL_SETTING: value})
        assert actions.simwrapper_base_url(settings) == (
            actions.DEFAULT_SIMWRAPPER_SITE)


# --------------------------------------------------------------- open_simwrapper


def test_open_simwrapper_genera_arranca_y_abre(tmp_path, monkeypatch):
    from qgis2matsim import simwrapper_actions as actions

    calls = []
    stops = []
    monkeypatch.setattr(actions, "ensure_simwrapper_outputs",
                        lambda directory: (True, "yaml al día", {}))
    monkeypatch.setattr(
        actions, "start_server",
        lambda directory: (8000, lambda: stops.append(directory)))

    ok, message, port, stop = actions.open_simwrapper(
        str(tmp_path), settings=_Settings(),
        open_url=lambda url: calls.append(url) or True)

    assert ok is True
    assert port == 8000
    assert calls == ["https://simwrapper.app/local/"]
    assert "SimWrapper" in message and "/local/" in message
    assert stop is not None
    stop()
    assert stops == [str(tmp_path)]


def test_open_simwrapper_usa_el_slug_si_8000_esta_ocupado(tmp_path,
                                                          monkeypatch):
    from qgis2matsim import simwrapper_actions as actions

    calls = []
    monkeypatch.setattr(actions, "ensure_simwrapper_outputs",
                        lambda directory: (True, "ok", {}))
    monkeypatch.setattr(actions, "start_server",
                        lambda directory: (8003, lambda: None))
    ok, message, port, stop = actions.open_simwrapper(
        str(tmp_path), settings=_Settings(),
        open_url=lambda url: calls.append(url) or True)
    assert ok is True and port == 8003
    assert calls == ["https://simwrapper.app/8003/"]
    assert "8003" in message and "ocupado" in message
    stop()


def test_open_simwrapper_sin_yaml_none_sigue_abriendo(tmp_path, monkeypatch):
    """`ok is None` (salida sin red ni stats) no es un error."""
    from qgis2matsim import simwrapper_actions as actions

    monkeypatch.setattr(actions, "ensure_simwrapper_outputs",
                        lambda directory: (None, "sin yaml", {}))
    monkeypatch.setattr(actions, "start_server",
                        lambda directory: (8000, lambda: None))
    ok, _message, port, stop = actions.open_simwrapper(
        str(tmp_path), settings=_Settings(), open_url=lambda url: True)
    assert ok is True and port == 8000 and stop is not None
    stop()


def test_open_simwrapper_error_de_yaml_no_arranca(tmp_path, monkeypatch):
    from qgis2matsim import simwrapper_actions as actions

    started = []
    monkeypatch.setattr(actions, "ensure_simwrapper_outputs",
                        lambda directory: (False, "no se pudo escribir", {}))
    monkeypatch.setattr(actions, "start_server",
                        lambda directory: started.append(1) or (8000, lambda: None))
    ok, message, port, stop = actions.open_simwrapper(
        str(tmp_path), settings=_Settings(), open_url=lambda url: True)
    assert ok is False and stop is None and port == 0
    assert "no se pudo escribir" in message
    assert started == []


def test_open_simwrapper_sin_navegador_apaga_el_servidor(tmp_path, monkeypatch):
    from qgis2matsim import simwrapper_actions as actions

    closed = []
    monkeypatch.setattr(actions, "ensure_simwrapper_outputs",
                        lambda directory: (True, "ok", {}))
    monkeypatch.setattr(
        actions, "start_server",
        lambda directory: (8002, lambda: closed.append(1)))
    ok, message, port, stop = actions.open_simwrapper(
        str(tmp_path), settings=_Settings(), open_url=lambda url: False)
    assert ok is False and stop is None and port == 8002
    assert closed == [1]
    assert "cerró" in message


def test_open_simwrapper_sin_puerto_libre_no_abre_url_rota(tmp_path,
                                                           monkeypatch):
    from qgis2matsim import simwrapper_actions as actions

    calls = []
    monkeypatch.setattr(actions, "ensure_simwrapper_outputs",
                        lambda directory: (True, "ok", {}))

    def _boom(directory):
        raise actions.SimWrapperPortError(
            "SimWrapper no puede usar ningún puerto de 8000-8048: está "
            "ocupado. Cierra 'simwrapper serve'.")

    monkeypatch.setattr(actions, "start_server", _boom)
    ok, message, port, stop = actions.open_simwrapper(
        str(tmp_path), settings=_Settings(),
        open_url=lambda url: calls.append(url) or True)
    assert ok is False and port == 0 and stop is None
    assert calls == []
    assert "8000-8048" in message and "simwrapper serve" in message


def test_open_simwrapper_error_de_bind_no_deja_excepcion(tmp_path, monkeypatch):
    from qgis2matsim import simwrapper_actions as actions

    monkeypatch.setattr(actions, "ensure_simwrapper_outputs",
                        lambda directory: (True, "ok", {}))

    def _boom(directory):
        raise OSError("sin permiso")

    monkeypatch.setattr(actions, "start_server", _boom)
    ok, message, port, stop = actions.open_simwrapper(
        str(tmp_path), settings=_Settings(), open_url=lambda url: True)
    assert ok is False and port == 0 and stop is None
    assert "sin permiso" in message


def test_open_simwrapper_rechaza_directorio_inexistente(tmp_path):
    from qgis2matsim import simwrapper_actions as actions

    missing = tmp_path / "no-existe"
    ok, _message, port, stop = actions.open_simwrapper(
        str(missing), settings=_Settings(), open_url=lambda url: True)
    assert ok is False and port == 0 and stop is None


def test_reabrir_apaga_el_servidor_anterior(tmp_path, monkeypatch):
    """Re-start de la acción: el `stop_fn` anterior corre antes de abrir otro."""
    from qgis2matsim import simwrapper_actions as actions

    stopped = []
    stops = [lambda: stopped.append("primero"),
             lambda: stopped.append("segundo")]
    monkeypatch.setattr(
        actions, "open_simwrapper",
        lambda output: (True, "SimWrapper: ok", 8001, stops.pop(0)))

    class _Dock:
        _last_output = str(tmp_path)

    class _Host(actions.SimWrapperActions):
        def __init__(self):
            self.iface = _Iface()
            self.run_dock = _Dock()
            self.simwrapper_stop = None

    host = _Host()
    host._open_simwrapper_output()
    assert host.simwrapper_port == 8001
    host._open_simwrapper_output()
    assert stopped == ["primero"]
    host._stop_simwrapper_server()
    assert stopped == ["primero", "segundo"]
    assert host.simwrapper_stop is None


# --------------------------------------------------------- unload del plugin

class _Bar:
    def __init__(self):
        self.calls = []

    def pushInfo(self, title, message):
        self.calls.append(("info", message))

    def pushWarning(self, title, message):
        self.calls.append(("warning", message))

    def pushCritical(self, title, message):
        self.calls.append(("critical", message))

    def pushSuccess(self, title, message):
        self.calls.append(("success", message))


class _Iface:
    def __init__(self):
        self.bar = _Bar()

    def mainWindow(self):
        return None

    def addPluginToMenu(self, *args):
        pass

    def removePluginMenu(self, *args):
        pass

    def addToolBarIcon(self, *args):
        pass

    def removeToolBarIcon(self, *args):
        pass

    def addDockWidget(self, *args):
        pass

    def removeDockWidget(self, *args):
        pass

    def messageBar(self):
        return self.bar

    def activeLayer(self):
        return None

    def mapCanvas(self):
        return None


def test_unload_apaga_el_servidor_de_simwrapper(qgis_app):
    """El stop_fn guardado por la acción se invoca (una vez) en `unload`."""
    from qgis2matsim.mainPlugin import MatsimPlugin

    plugin = MatsimPlugin(_Iface())
    plugin.initGui()
    stopped = []
    plugin.simwrapper_stop = lambda: stopped.append(1)
    plugin.simwrapper_port = 8001
    plugin.unload()
    assert stopped == [1]
    assert plugin.simwrapper_stop is None
    assert plugin.simwrapper_port == 0
    # Segunda pasada: idempotente, no vuelve a llamar al stop liberado.
    plugin.unload()
    assert stopped == [1]
