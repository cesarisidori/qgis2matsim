"""Pruebas del servidor local de SimWrapper y de los YAML del Hito 3.1.

Sin QGIS ni Qt: el servidor usa solo la biblioteca estándar y `outputs.py` no
importa PyQGIS. Todo el tráfico es local (``127.0.0.1``) y determinista.

Las pruebas del listado replican el parser real del cliente
(``HTTPFileSystem.buildListFromSimpleWebServer``) para que no queden
consagrados formatos que SimWrapper no sepa leer.
"""

import http.client
import importlib.util
import os
import re
import socket
import sys
import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO / "plugin" / "qgis2matsim"

if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, PLUGIN_DIR / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


outputs = _load("qgis2matsim_outputs_h31", "outputs.py")
simserver = _load("qgis2matsim_simwrapper_server_h31", "simwrapper_server.py")


@pytest.fixture(scope="module")
def yaml_module():
    """PyYAML solo lo necesitan las pruebas de estructura de los YAML."""
    return pytest.importorskip("yaml")


def _request(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        data = response.read()
        response_headers = {
            key.lower(): value for key, value in response.getheaders()}
        return response.status, response_headers, data
    finally:
        conn.close()


def _parse_simple_web_server(html_text):
    """Copia de ``buildListFromSimpleWebServer`` (HTTPFileSystem.ts).

    El cliente elige parser con ``data.indexOf('SimpleWebServer') > -1`` y
    luego, línea a línea, exige ``<li><a href="`` y captura con
    ``/">(.*?)<\\/a``; los directorios son los nombres que acaban en ``/``.
    """
    assert "SimpleWebServer" in html_text
    pattern = re.compile(r'">(.*?)</a')
    dirs, files = [], []
    for line in html_text.split("\n"):
        if "<li><a href=\"" not in line:
            continue
        match = pattern.search(line)
        if not match:
            continue
        name = match.group(1)
        if name.endswith("/"):
            dirs.append(name[:-1])
        else:
            files.append(name)
    return dirs, files


# --------------------------------------------------------------- YAML (Hito 3.1)


def test_viz_yaml_incluye_csv_y_solo_campos_documentados(yaml_module):
    text = outputs.simwrapper_viz_yaml(
        "ITERS/it.0/output_network.xml.gz",
        title="Red de o'donnell",
        description="descripción",
        csv_file="ITERS/it.0/output_links.csv")
    data = yaml_module.safe_load(text)

    assert data == {
        "title": "Red de o'donnell",
        "description": "descripción",
        "csvFile": "ITERS/it.0/output_links.csv",
        "network": "ITERS/it.0/output_network.xml.gz",
    }
    # La ruta usa '/' aunque el descubrimiento venga de Windows.
    assert "\\" not in text


def test_viz_yaml_sin_links_no_inventa_csv(yaml_module):
    data = yaml_module.safe_load(
        outputs.simwrapper_viz_yaml("output_network.xml.gz"))
    assert data == {"network": "output_network.xml.gz"}
    assert "csvFile" not in data


def test_dashboard_yaml_paneles_csv_documentados(yaml_module):
    text = outputs.simwrapper_dashboard_yaml(
        "modestats.csv", "base.scorestats.csv")
    data = yaml_module.safe_load(text)

    assert set(data) == {"header", "layout"}
    assert set(data["header"]) == {"tab", "title", "description"}
    assert data["header"]["tab"] == "Resultados"
    assert isinstance(data["header"]["title"], str)

    modestats = data["layout"]["stats_modestats"]
    scorestats = data["layout"]["stats_scorestats"]
    assert modestats == {
        "type": "csv",
        "title": "Estadísticas por modo",
        "dataset": "modestats.csv",
    }
    assert scorestats["type"] == "csv"
    assert scorestats["dataset"] == "base.scorestats.csv"
    # El formato real ('iteration;modo' y ';' como separador) queda anotado.
    assert "iteration;modo1;modo2" in text
    assert "avg_executed" in text


def test_dashboard_yaml_solo_con_una_tabla(yaml_module):
    data = yaml_module.safe_load(
        outputs.simwrapper_dashboard_yaml(scorestats="scorestats.csv"))
    assert set(data["layout"]) == {"stats_scorestats"}
    assert outputs.simwrapper_dashboard_yaml() == ""


def test_sufijos_prefieren_csv_y_descubren_runid(tmp_path):
    root = tmp_path / "out"
    root.mkdir()
    (root / "modestats.txt").write_text("iteration;car\n0;1\n",
                                        encoding="utf-8")
    assert outputs.find_output_modestats(root) == "modestats.txt"
    (root / "modestats.csv").write_text("iteration;car\n0;1\n",
                                        encoding="utf-8")
    (root / "run7.scorestats.csv").write_text("iteration;avg_executed\n",
                                              encoding="utf-8")
    assert outputs.find_output_modestats(root) == "modestats.csv"
    assert outputs.find_output_scorestats(root) == "run7.scorestats.csv"


def test_red_lz4_no_se_sirve_como_red_legible(tmp_path):
    """El plugin no descomprime lz4: la red .lz4 no es 'la red de salida'
    legible, pero se detecta para avisar en vez de un «no hay red» genérico."""
    root = tmp_path / "out"
    root.mkdir()
    (root / "output_network.xml.lz4").write_bytes(b"fake")
    assert outputs.find_output_network(root) == ""
    assert outputs.find_output_lz4_network(root) == "output_network.xml.lz4"
    (root / "output_network.xml.gz").write_bytes(b"")
    assert outputs.find_output_network(root) == "output_network.xml.gz"


def test_dashboard_usa_el_csv_real_del_controler(tmp_path, yaml_module):
    root = tmp_path / "out"
    root.mkdir()
    (root / "output_network.xml.gz").write_bytes(b"")
    (root / "modestats.csv").write_text(
        "iteration;car;walk\n0;0.8;0.2\n", encoding="utf-8")
    (root / "scorestats.csv").write_text(
        "iteration;avg_executed;avg_worst;avg_average;avg_best\n0;-1;-1;-1;-1\n",
        encoding="utf-8")

    ok, message, paths = outputs.ensure_simwrapper_outputs(str(root))
    assert ok is True, message
    data = yaml_module.safe_load(
        Path(paths["dashboard"]).read_text(encoding="utf-8"))
    assert data["layout"]["stats_modestats"]["dataset"] == "modestats.csv"
    assert data["layout"]["stats_scorestats"]["dataset"] == "scorestats.csv"


def test_ensure_genera_viz_y_dashboard_idempotentes(tmp_path, yaml_module):
    root = tmp_path / "out"
    root.mkdir()
    (root / "output_network.xml.gz").write_bytes(b"")
    (root / "output_links.csv").write_text("link;vol\n1;10\n", encoding="utf-8")
    (root / "modestats.csv").write_text(
        "iteration;car\n0;1\n", encoding="utf-8")
    (root / "scorestats.csv").write_text(
        "iteration;avg_executed\n0;-1\n", encoding="utf-8")

    ok, message, paths = outputs.ensure_simwrapper_outputs(str(root))
    assert ok is True, message
    assert set(paths) == {"viz", "dashboard"}
    viz = Path(paths["viz"])
    dashboard = Path(paths["dashboard"])
    assert viz.name == outputs.SIMWRAPPER_VIZ_FILENAME
    assert dashboard.name == outputs.SIMWRAPPER_DASHBOARD_FILENAME

    viz_data = yaml_module.safe_load(viz.read_text(encoding="utf-8"))
    dashboard_data = yaml_module.safe_load(
        dashboard.read_text(encoding="utf-8"))
    assert viz_data["network"] == "output_network.xml.gz"
    assert viz_data["csvFile"] == "output_links.csv"
    assert set(dashboard_data["layout"]) == {
        "stats_modestats", "stats_scorestats"}

    first = {path: path.read_bytes() for path in (viz, dashboard)}
    ok, message, paths2 = outputs.ensure_simwrapper_outputs(str(root))
    assert ok is True and paths2 == paths
    assert "ya estaba al día" in message
    assert {path: path.read_bytes() for path in (viz, dashboard)} == first


def test_viz_se_regenera_al_aparecer_output_links(tmp_path, yaml_module):
    root = tmp_path / "out"
    root.mkdir()
    (root / "output_network.xml.gz").write_bytes(b"")

    ok, message, path = outputs.ensure_simwrapper_viz(str(root))
    assert ok is True, message
    assert "csvFile" not in Path(path).read_text(encoding="utf-8")

    (root / "output_links.csv").write_text("link;vol\n1;10\n",
                                           encoding="utf-8")
    ok, message, path = outputs.ensure_simwrapper_viz(str(root))
    assert ok is True and "regenerado" in message
    data = yaml_module.safe_load(Path(path).read_text(encoding="utf-8"))
    assert data["csvFile"] == "output_links.csv"


def test_ensure_regenera_al_aparecer_y_desaparecer_tablas(tmp_path):
    root = tmp_path / "out"
    root.mkdir()
    (root / "output_network.xml.gz").write_bytes(b"")
    (root / "modestats.csv").write_text("iteration;car\n0;1\n",
                                        encoding="utf-8")

    ok, message, paths = outputs.ensure_simwrapper_outputs(str(root))
    assert ok is True, message
    dashboard = Path(paths["dashboard"])
    text = dashboard.read_text(encoding="utf-8")
    assert "stats_modestats" in text and "stats_scorestats" not in text

    (root / "scorestats.csv").write_text("iteration;avg_executed\n0;-1\n",
                                         encoding="utf-8")
    ok, message, _paths = outputs.ensure_simwrapper_outputs(str(root))
    assert ok is True and "regenerado" in message
    text = dashboard.read_text(encoding="utf-8")
    assert "stats_modestats" in text and "stats_scorestats" in text

    # Al desaparecer las dos tablas, se elimina el dashboard generado.
    (root / "modestats.csv").unlink()
    (root / "scorestats.csv").unlink()
    ok, message, paths = outputs.ensure_simwrapper_outputs(str(root))
    assert ok is True, message
    assert "eliminado" in message
    assert "dashboard" not in paths
    assert not dashboard.exists()
    assert Path(paths["viz"]).exists()


def test_ensure_elimina_yaml_que_ya_no_aplica(tmp_path):
    root = tmp_path / "out"
    root.mkdir()
    stale_viz = root / outputs.SIMWRAPPER_VIZ_FILENAME
    stale_dashboard = root / outputs.SIMWRAPPER_DASHBOARD_FILENAME
    stale_viz.write_text("network: 'x'\n", encoding="utf-8")
    stale_dashboard.write_text("header: {}\n", encoding="utf-8")

    ok, message, paths = outputs.ensure_simwrapper_outputs(str(root))
    assert ok is None
    assert "output_network" in message
    assert paths == {}
    assert not stale_viz.exists()
    assert not stale_dashboard.exists()


def test_dashboard_solo_sin_red(tmp_path):
    root = tmp_path / "out"
    root.mkdir()
    (root / "modestats.csv").write_text("iteration;car\n", encoding="utf-8")

    ok, message, path = outputs.ensure_simwrapper_dashboard(str(root))
    assert ok is True, message
    assert Path(path).name == outputs.SIMWRAPPER_DASHBOARD_FILENAME

    # El envoltorio compatible devuelve el dashboard cuando no hay red.
    ok, message, path = outputs.ensure_simwrapper_viz(str(root))
    assert ok is True, message
    assert Path(path).name == outputs.SIMWRAPPER_DASHBOARD_FILENAME


def test_ensure_usa_rutas_relativas_con_barras(tmp_path, yaml_module):
    root = tmp_path / "out"
    subfolder = root / "ITERS" / "it.0"
    subfolder.mkdir(parents=True)
    (subfolder / "output_network.xml.gz").write_bytes(b"")
    (subfolder / "output_links.csv").write_text("link;vol\n",
                                                encoding="utf-8")

    ok, message, paths = outputs.ensure_simwrapper_outputs(str(root))
    assert ok is True, message
    data = yaml_module.safe_load(
        Path(paths["viz"]).read_text(encoding="utf-8"))
    assert data["network"] == "ITERS/it.0/output_network.xml.gz"
    assert data["csvFile"] == "ITERS/it.0/output_links.csv"
    assert "\\" not in Path(paths["viz"]).read_text(encoding="utf-8")


def test_ensure_directorio_inexistente_y_vacio(tmp_path):
    assert outputs.ensure_simwrapper_outputs("")[0] is None
    assert outputs.ensure_simwrapper_outputs(
        str(tmp_path / "no-existe"))[0] is False
    assert outputs.ensure_simwrapper_dashboard("")[0] is None


# ------------------------------------------------------------- servidor HTTP


@pytest.fixture
def served_root(tmp_path):
    root = tmp_path / "out"
    root.mkdir()
    (root / "data.txt").write_text("hola SimWrapper", encoding="utf-8")
    (root / "dashboard-qgis2matsim.yaml").write_text(
        "header: {tab: Resultados}\n", encoding="utf-8")
    (root / "viz-links-qgis2matsim.yaml").write_text(
        "network: 'output_network.xml.gz'\n", encoding="utf-8")
    (root / "archivo con espacio.txt").write_text("x", encoding="utf-8")
    (root / "sub").mkdir()
    (root / "sub" / "nested.yaml").write_bytes(b"title: 'x'\n")
    (tmp_path / "secret.txt").write_text("NO DEBE SALIR", encoding="utf-8")
    server = simserver.SimWrapperServer(root)
    port = server.start()
    try:
        yield server, port, root, tmp_path
    finally:
        server.stop()


def test_puertos_candidatos_son_los_slugs_del_cliente():
    # fileSystemConfig.ts: `local` en 8000 y el bucle 8000..8048 con slug=puerto.
    assert simserver.SIMWRAPPER_PORT_FIRST == 8000
    assert simserver.SIMWRAPPER_PORT_LAST == 8048
    assert simserver.SIMWRAPPER_PORTS == tuple(range(8000, 8049))
    assert simserver.simwrapper_slug(8000) == "local"
    assert simserver.simwrapper_slug(8001) == "8001"
    assert simserver.simwrapper_slug(8048) == "8048"
    for bad in (0, 7999, 8049):
        with pytest.raises(ValueError):
            simserver.simwrapper_slug(bad)


def test_start_dos_servidores_en_puertos_libres(tmp_path):
    root = tmp_path / "out"
    root.mkdir()
    (root / "a.txt").write_text("a", encoding="utf-8")
    port1, stop1 = simserver.start_server(root)
    port2, stop2 = simserver.start_server(root)
    try:
        assert port1 != port2
        assert port1 in simserver.SIMWRAPPER_PORTS
        assert port2 in simserver.SIMWRAPPER_PORTS
        assert _request(port1, "GET", "/a.txt")[0] == 200
        assert _request(port2, "GET", "/a.txt")[0] == 200
    finally:
        stop1()
        stop2()


def test_start_salta_puerto_ocupado_y_usa_el_siguiente(tmp_path):
    root = tmp_path / "out"
    root.mkdir()
    (root / "a.txt").write_text("a", encoding="utf-8")
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(5)
    busy = blocker.getsockname()[1]
    server = simserver.SimWrapperServer(root, ports=(busy, 0))
    try:
        port = server.start()
        assert port != busy and port > 0
        assert _request(port, "GET", "/a.txt")[0] == 200
    finally:
        server.stop()
        blocker.close()


def test_start_sin_puertos_libres_falla_con_mensaje_accionable(tmp_path):
    root = tmp_path / "out"
    root.mkdir()
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(5)
    busy = blocker.getsockname()[1]
    server = simserver.SimWrapperServer(root, ports=(busy,))
    try:
        with pytest.raises(simserver.SimWrapperPortError) as info:
            server.start()
        message = str(info.value)
        assert str(busy) in message
        assert "8000-8048" in message
        assert "simwrapper serve" in message
        assert server.is_running is False
    finally:
        server.stop()
        blocker.close()


def test_raiz_lista_en_formato_simplewebserver(served_root):
    _server, port, _root, _tmp = served_root
    status, headers, body = _request(port, "GET", "/")
    assert status == 200
    assert headers["content-type"].startswith("text/html")
    assert headers["access-control-allow-origin"] == "*"
    text = body.decode("utf-8")
    dirs, files = _parse_simple_web_server(text)
    assert "sub" in dirs
    assert "data.txt" in files
    assert "dashboard-qgis2matsim.yaml" in files
    assert "viz-links-qgis2matsim.yaml" in files
    # El cliente toma el nombre visible, no el href: no se pierden espacios.
    assert "archivo con espacio.txt" in files
    # Sin listado de este directorio, findAllYamlConfigs no vería los YAML.


def test_listado_de_subcarpeta(served_root):
    _server, port, _root, _tmp = served_root
    status, _headers, body = _request(port, "GET", "/sub/")
    assert status == 200
    dirs, files = _parse_simple_web_server(body.decode("utf-8"))
    assert dirs == []
    assert files == ["nested.yaml"]


def test_directorio_sin_barra_redirige_a_listado(served_root):
    _server, port, _root, _tmp = served_root
    status, headers, body = _request(port, "GET", "/sub")
    assert status == 301
    assert headers["location"] == "/sub/"
    assert headers["access-control-allow-origin"] == "*"
    assert body == b""


def test_head_de_directorio_devuelve_cabeceras_sin_cuerpo(served_root):
    _server, port, _root, _tmp = served_root
    status, headers, body = _request(port, "HEAD", "/")
    assert status == 200
    assert body == b""
    assert headers["content-type"].startswith("text/html")
    assert int(headers["content-length"]) > 0


def test_get_sirve_archivo_con_cors(served_root):
    _server, port, _root, _tmp = served_root
    status, headers, body = _request(port, "GET", "/data.txt")
    assert status == 200
    assert body == b"hola SimWrapper"
    assert headers["access-control-allow-origin"] == "*"
    assert headers["content-type"].startswith("text/plain")
    assert headers["content-length"] == str(len(body))


def test_get_subcarpeta_y_query_string(served_root):
    _server, port, _root, _tmp = served_root
    status, _headers, body = _request(port, "GET", "/sub/nested.yaml?v=1")
    assert status == 200
    assert body == b"title: 'x'\n"


def test_head_devuelve_cabeceras_sin_cuerpo(served_root):
    _server, port, _root, _tmp = served_root
    status, headers, body = _request(port, "HEAD", "/data.txt")
    assert status == 200
    assert body == b""
    assert headers["content-length"] == str(len(b"hola SimWrapper"))


def test_archivo_inexistente_es_404_con_cors(served_root):
    _server, port, _root, _tmp = served_root
    status, headers, _body = _request(port, "GET", "/no-existe.txt")
    assert status == 404
    assert headers["access-control-allow-origin"] == "*"


def test_preflight_cors_y_pna(served_root):
    """OPTIONS ya no es 405: responde 204 con lo que pide el preflight."""
    _server, port, _root, _tmp = served_root
    status, headers, body = _request(
        port, "OPTIONS", "/",
        headers={
            "Origin": "https://simwrapper.app",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "range",
            "Access-Control-Request-Private-Network": "true",
        })
    assert status == 204
    assert body == b""
    assert headers["access-control-allow-origin"] == "*"
    assert "GET" in headers["access-control-allow-methods"]
    assert "OPTIONS" in headers["access-control-allow-methods"]
    assert headers["access-control-allow-headers"] == "range"
    assert headers["access-control-allow-private-network"] == "true"
    assert int(headers["access-control-max-age"]) > 0


def test_preflight_sin_pna_no_inventa_la_cabecera(served_root):
    _server, port, _root, _tmp = served_root
    status, headers, _body = _request(
        port, "OPTIONS", "/data.txt",
        headers={"Origin": "https://simwrapper.app",
                 "Access-Control-Request-Method": "GET"})
    assert status == 204
    assert headers["access-control-allow-headers"] == "*"
    assert "access-control-allow-private-network" not in headers


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "TRACE"])
def test_metodos_de_escritura_son_405(served_root, method):
    _server, port, _root, _tmp = served_root
    status, headers, _body = _request(port, method, "/data.txt", body=b"x")
    assert status == 405
    assert headers["access-control-allow-origin"] == "*"
    assert "GET" in headers["allow"]
    assert "OPTIONS" in headers["allow"]


TRAVERSAL_PATHS = [
    "/../secret.txt",
    "/%2e%2e/secret.txt",
    "/..%2fsecret.txt",
    "/..%5csecret.txt",
]
if sys.platform == "win32":
    # Escape drive-absolute: `os.path.splitdrive` solo lo detecta en Windows.
    TRAVERSAL_PATHS.append("/C:/Windows/win.ini")


@pytest.mark.parametrize("path", TRAVERSAL_PATHS)
def test_path_traversal_rechazado(served_root, path):
    _server, port, _root, _tmp = served_root
    status, headers, body = _request(port, "GET", path)
    assert status == 403
    assert headers["access-control-allow-origin"] == "*"
    assert b"NO DEBE SALIR" not in body


@pytest.mark.skipif(sys.platform == "win32",
                    reason="en Windows el escape absoluto lo cubre el caso "
                           "drive-absolute de test_path_traversal_rechazado")
def test_ruta_absoluta_del_sistema_no_escapa_del_root(served_root):
    """En POSIX el `/` inicial es el root servido: nunca se lee el sistema.

    ``/etc/passwd`` se resuelve como ``root/etc/passwd`` (inexistente) y da
    404; el fichero real del sistema no se sirve. En Windows, en cambio,
    ``C:`` es una unidad y el servidor la rechaza con 403.
    """
    _server, port, _root, _tmp = served_root
    status, headers, body = _request(port, "GET", "/etc/passwd")
    assert status == 404
    assert headers["access-control-allow-origin"] == "*"
    assert b"root:" not in body


def test_symlink_fuera_del_root_rechazado(served_root):
    _server, port, root, tmp = served_root
    link = root / "enlace.txt"
    try:
        os.symlink(tmp / "secret.txt", link)
    except (OSError, NotImplementedError):
        pytest.skip("el sistema no permite crear symlinks en el test")
    status, _headers, body = _request(port, "GET", "/enlace.txt")
    assert status == 403
    assert b"NO DEBE SALIR" not in body


def test_stop_de_start_server_cierra_el_socket(tmp_path):
    root = tmp_path / "out"
    root.mkdir()
    (root / "data.txt").write_text("x", encoding="utf-8")
    port, stop = simserver.start_server(root)
    assert _request(port, "GET", "/data.txt")[0] == 200
    stop()
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1)
    stop()  # idempotente


def test_stop_cierra_el_socket_y_es_idempotente(tmp_path):
    root = tmp_path / "out"
    root.mkdir()
    (root / "data.txt").write_text("x", encoding="utf-8")
    server = simserver.SimWrapperServer(root)
    port = server.start()
    assert server.is_running is True
    assert _request(port, "GET", "/data.txt")[0] == 200

    server.stop()
    assert server.is_running is False
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1)
    server.stop()  # segunda llamada: no lanza

    # Puede volver a arrancar tras stop() y sigue sirviendo.
    new_port = server.start()
    try:
        assert _request(new_port, "GET", "/data.txt")[0] == 200
    finally:
        server.stop()


def test_start_es_idempotente_y_url(served_root):
    server, port, _root, _tmp = served_root
    assert server.start() == port
    assert server.url == f"http://127.0.0.1:{port}/"


def test_localhost_ve_el_servidor(served_root):
    """Los slugs 8001-8048 usan `http://localhost:<puerto>`."""
    _server, port, _root, _tmp = served_root
    conn = http.client.HTTPConnection("localhost", port, timeout=5)
    try:
        conn.request("GET", "/data.txt")
        response = conn.getresponse()
        assert response.status == 200
        assert response.read() == b"hola SimWrapper"
    finally:
        conn.close()


def test_context_manager(tmp_path):
    root = tmp_path / "out"
    root.mkdir()
    (root / "data.txt").write_text("x", encoding="utf-8")
    with simserver.SimWrapperServer(root) as server:
        assert server.is_running is True
        assert _request(server.port, "GET", "/data.txt")[0] == 200
    assert server.is_running is False


def test_rechaza_directorio_inexistente_y_host_no_loopback(tmp_path):
    with pytest.raises(ValueError):
        simserver.start_server(tmp_path / "no-existe")
    with pytest.raises(ValueError):
        simserver.start_server("")
    with pytest.raises(ValueError):
        simserver.start_server(tmp_path, host="0.0.0.0")


def test_stop_concurrente_no_falla(tmp_path):
    root = tmp_path / "out"
    root.mkdir()
    (root / "data.txt").write_text("x", encoding="utf-8")
    server = simserver.SimWrapperServer(root)
    server.start()
    errors = []

    def stop():
        try:
            server.stop()
        except Exception as exc:  # pragma: no cover - solo diagnóstico
            errors.append(exc)

    threads = [threading.Thread(target=stop) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert errors == []
    assert server.is_running is False


def test_finder_ignora_modestats_por_segmento(tmp_path):
    """`ph_modestats.csv`/`pkm_modestats.csv` no son la tabla global."""
    root = tmp_path / "out"
    root.mkdir()
    (root / "ph_modestats.csv").write_text(
        "Iteration;car_travel\n0;95\n", encoding="utf-8")
    (root / "pkm_modestats.csv").write_text(
        "Iteration;car\n0;9000\n", encoding="utf-8")
    (root / "run3.ph_modestats.csv").write_text(
        "Iteration;car_travel\n0;95\n", encoding="utf-8")
    assert outputs.find_output_modestats(root) == ""

    # La global sigue ganando aunque conviva con las de segmento.
    (root / "modestats.csv").write_text(
        "iteration;car\n0;1\n", encoding="utf-8")
    assert outputs.find_output_modestats(root) == "modestats.csv"

    # Sin global pero con el .txt heredado, cae al .txt (nunca al ph_/pkm_).
    (root / "modestats.csv").unlink()
    (root / "modestats.txt").write_text(
        "iteration;car\n0;1\n", encoding="utf-8")
    assert outputs.find_output_modestats(root) == "modestats.txt"
