"""Servidor HTTP local y efímero para abrir una salida de MATSim en SimWrapper.

SimWrapper no abre rutas ``file://`` arbitrarias: la forma soportada de ver
una carpeta local en https://simwrapper.app es servirla por HTTP. Este módulo
expone un servidor de SOLO LECTURA sobre ``http.server`` (biblioteca estándar),
pensado para arrancarse desde el menú/dock y apagarse en ``unload()``.

Contrato con el cliente real (verificado en ``simwrapper/simwrapper`` master):

- **Puertos/slugs** (``src/fileSystemConfig.ts``): el filesystem visible
  ``local`` tiene ``baseURL: 'http://127.0.0.1:8000'`` (entrada
  "Localhost:8000", líneas 208-213 del master) y el bucle
  ``for (let port = 8000; port < 8049; port++)`` (líneas 226-234) registra
  un filesystem oculto por puerto cuyo slug es el propio puerto y cuya
  ``baseURL`` es ``http://localhost:<puerto>``. Es decir, SimWrapper solo
  puede leer nuestros datos en los puertos **8000-8048**; cualquier otro
  puerto es invisible para el cliente. El servidor intenta 8000 primero y
  después 8001..8048.
- **Listado de directorios** (``src/js/HTTPFileSystem.ts:739-744``): el
  cliente descarga el HTML del directorio y lo pasa a
  ``buildListFromHtml`` (``:804-810``); el formato se elige por marcas del
  cuerpo. Usamos el de ``buildListFromSimpleWebServer`` (``:849-869``): el
  HTML debe contener la cadena ``SimpleWebServer`` y una línea
  ``<li><a href="...">nombre</a>`` por entrada, con ``nombre`` terminando en
  ``/`` para directorios. ``findAllYamlConfigs`` (``:747-798``) usa esos
  nombres para descubrir ``dashboard*.y?(a)ml`` y ``viz*.y?(a)ml`` y para
  resolver el ``dataset`` de cada panel.
- **Rutas del visor**: ``src/router.ts`` monta el layout en ``/:pathMatch``;
  ``LayoutManager.vue`` (``buildLayoutFromURL``) parte la ruta en
  ``slug/subcarpeta`` y busca el slug en ``store.svnProjects`` (todos los
  filesystems, incluidos los ``hidden``). Por eso la URL correcta es
  ``https://simwrapper.app/local/`` para el puerto 8000 y
  ``https://simwrapper.app/<puerto>/`` para 8001..8048. El ``?port=`` que
  usaba la versión anterior NO existe en el cliente (0 ocurrencias de
  ``URLSearchParams``/``location.search``/``port=`` en el repo).

Contrato de seguridad:

- Escucha únicamente en loopback (``127.0.0.1`` y, cuando el sistema lo
  permite, su gemelo ``::1`` para que ``http://localhost:<puerto>`` —la
  ``baseURL`` de los slugs 8001-8048— funcione sin depender del *fallback*
  IPv4 del navegador).
- Sirve exclusivamente archivos cuyo ``realpath`` cae dentro de
  ``output_dir``; las rutas con ``..``, ``\\`` o una unidad distinta se
  rechazan con 403.
- Solo ``GET``/``HEAD``/``OPTIONS``; el resto de métodos responde 405.
- Todas las respuestas llevan ``Access-Control-Allow-Origin: *``.

Sobre PNA/LNA: Chrome puso Private Network Access "on hold" y lo sustituyó
por el permiso *Local Network Access* (prompt en Chrome 142;
https://developer.chrome.com/blog/local-network-access). Aun así se responde
el preflight ``OPTIONS`` con ``Access-Control-Allow-Private-Network: true``
cuando el navegador lo pide (WICG/private-network-access), de modo que las
versiones/flags que sí lo exigen —y cualquier proxy corporativo— no rompan
la carga del listado. El permiso LNA es del navegador: el servidor no puede
concederlo ni necesita cabeceras extra para ello.

API::

    from .simwrapper_server import start_server
    port, stop = start_server(output_dir)   # 8000..8048
    ...
    stop()                                  # también desde unload()

o, si se prefiere un objeto con ciclo de vida::

    server = SimWrapperServer(output_dir)
    server.start()          # server.url ya es válida
    server.stop()
"""

from __future__ import annotations

import errno
import html
import logging
import os
import shutil
import socket
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOGGER = logging.getLogger(__name__)

#: Tamaño del bloque con el que se copian los archivos al socket.
_CHUNK_SIZE = 64 * 1024

#: `[VERIFICADO]` `src/fileSystemConfig.ts` (master) registra el filesystem
#: visible ``local`` en ``http://127.0.0.1:8000`` y, en el bucle
#: ``for (let port = 8000; port < 8049; port++)``, un filesystem oculto por
#: puerto con slug = número de puerto y ``baseURL: 'http://localhost:'+port``.
#: Solo estos puertos son alcanzables desde https://simwrapper.app.
SIMWRAPPER_PORT_FIRST = 8000
SIMWRAPPER_PORT_LAST = 8048  # el bucle del cliente usa `port < 8049`
SIMWRAPPER_PORTS = tuple(range(SIMWRAPPER_PORT_FIRST, SIMWRAPPER_PORT_LAST + 1))

#: Slug visible del puerto 8000 (`fileSystemConfig.ts`, entrada "Localhost:8000").
SIMWRAPPER_LOCAL_SLUG = "local"

#: Tipos MIME mínimos para los archivos que produce una corrida MATSim.
_CONTENT_TYPES = {
    ".csv": "text/csv; charset=utf-8",
    ".gz": "application/gzip",
    ".html": "text/html; charset=utf-8",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json",
    ".geojson": "application/geo+json",
    ".lz4": "application/x-lz4",
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".txt": "text/plain; charset=utf-8",
    ".xml": "application/xml",
    ".yaml": "text/yaml; charset=utf-8",
    ".yml": "text/yaml; charset=utf-8",
    ".zst": "application/zstd",
}


class SimWrapperPortError(RuntimeError):
    """Ningún puerto del rango que SimWrapper puede leer está libre."""


def simwrapper_slug(port) -> str:
    """Slug de SimWrapper para un puerto local (``local`` o el número).

    Solo 8000..8048 existen en ``fileSystemConfig.ts``; pedir otro puerto es
    un error de programación (la URL abriría un visor que no puede leer el
    servidor), no un caso a degradar silenciosamente.
    """
    number = int(port)
    if number == SIMWRAPPER_PORT_FIRST:
        return SIMWRAPPER_LOCAL_SLUG
    if number in SIMWRAPPER_PORTS:
        return str(number)
    raise ValueError(
        f"SimWrapper solo lee los puertos {SIMWRAPPER_PORT_FIRST}-"
        f"{SIMWRAPPER_PORT_LAST} (fileSystemConfig.ts); recibido: {number}.")


def _content_type(path: str) -> str:
    """Tipo MIME por extensión (los ``.csv.gz`` salen como gzip, correcto)."""
    return _CONTENT_TYPES.get(
        os.path.splitext(path)[1].lower(), "application/octet-stream")


def _is_addr_in_use(exc: OSError) -> bool:
    """`True` si el error de bind significa que el puerto ya está ocupado."""
    if getattr(exc, "winerror", None) == 10048:  # WSAEADDRINUSE
        return True
    return exc.errno in (errno.EADDRINUSE,)


def _ipv6_unavailable(exc: OSError) -> bool:
    """`True` si el error significa que este equipo no tiene IPv6 loopback."""
    winerror = getattr(exc, "winerror", None)
    if winerror in (10047, 10049):  # WSAEAFNOSUPPORT, WSAEADDRNOTAVAIL
        return True
    return exc.errno in (errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT,
                         errno.EADDRNOTAVAIL)


class _SimWrapperRequestHandler(BaseHTTPRequestHandler):
    """Handler de solo lectura con CORS y protección de path traversal."""

    server_version = "QGIS2MATSim-SimWrapper"
    protocol_version = "HTTP/1.1"

    # ---------------------------------------------------------------- métodos

    def do_GET(self):  # noqa: N802 (nombre exigido por http.server)
        self._serve(head_only=False)

    def do_HEAD(self):  # noqa: N802
        self._serve(head_only=True)

    def do_OPTIONS(self):  # noqa: N802
        self._preflight()

    def do_POST(self):  # noqa: N802
        self._method_not_allowed()

    def do_PUT(self):  # noqa: N802
        self._method_not_allowed()

    def do_DELETE(self):  # noqa: N802
        self._method_not_allowed()

    def do_PATCH(self):  # noqa: N802
        self._method_not_allowed()

    def do_TRACE(self):  # noqa: N802
        self._method_not_allowed()

    # ------------------------------------------------------------------ rutas

    def _resolve_path(self):
        """Ruta absoluta dentro del root, o ``None`` si no es servible."""
        raw = urllib.parse.unquote(
            urllib.parse.urlsplit(self.path).path)
        if not raw or "\x00" in raw or "\\" in raw:
            return None
        # Rechazo explícito antes de normalizar: `/../x` no se colapsa a `/x`.
        if any(part == ".." for part in raw.split("/")):
            return None
        rel = raw.lstrip("/")
        if not rel:
            return self.server.root
        if os.path.splitdrive(rel)[0]:
            return None
        root = self.server.root
        target = os.path.realpath(os.path.join(root, rel))
        try:
            inside = os.path.commonpath(
                [os.path.normcase(root),
                 os.path.normcase(target)]) == os.path.normcase(root)
        except ValueError:
            # Windows: commonpath lanza si root y target quedan en unidades
            # distintas (p. ej. un junction `D:\salida` dentro de `C:\`).
            inside = False
        if not inside:
            return None
        return target

    # -------------------------------------------------------------- respuestas

    def _common_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods",
                         "GET, HEAD, OPTIONS")
        self.send_header("Cache-Control", "no-store")

    def _send_bytes(self, code, body, content_type, extra_headers=()):
        self.send_response(code)
        self._common_headers()
        for name, value in extra_headers:
            self.send_header(name, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if getattr(self, "command", "") != "HEAD" and body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _send_text(self, code, text):
        body = text.encode("utf-8")
        extra = (("Allow", "GET, HEAD, OPTIONS"),) if code == 405 else ()
        self._send_bytes(code, body, "text/plain; charset=utf-8", extra)

    def _method_not_allowed(self):
        self._send_text(405, "Método no permitido: solo GET, HEAD y OPTIONS.\n")

    def _preflight(self):
        """Preflight CORS/PNA: 204 sin cuerpo, con las cabeceras que pide."""
        requested_headers = self.headers.get("Access-Control-Request-Headers")
        private_network = (
            self.headers.get("Access-Control-Request-Private-Network", "")
            .strip().lower() == "true")
        self.send_response(204)
        self._common_headers()
        self.send_header("Access-Control-Allow-Headers",
                         requested_headers or "*")
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Vary", "Access-Control-Request-Headers, "
                                 "Access-Control-Request-Private-Network")
        if private_network:
            # WICG/private-network-access: el preflight debe autorizarlo.
            self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def send_error(self, code, message=None, explain=None):
        """Errores del parser con las mismas cabeceras CORS."""
        self._send_text(code, (message or explain or "Error HTTP") + "\n")

    # --------------------------------------------------------- GET/HEAD

    def _serve(self, head_only):
        target = self._resolve_path()
        if target is None:
            self._send_text(403, "Ruta fuera del directorio de salida.\n")
            return
        if os.path.isdir(target):
            self._serve_directory(target, head_only)
            return
        if not os.path.isfile(target):
            self._send_text(404, "Archivo no encontrado.\n")
            return
        self._serve_file(target, head_only)

    def _serve_directory(self, target, head_only):
        """Listado HTML en el formato de ``buildListFromSimpleWebServer``.

        El cliente exige la cadena ``SimpleWebServer`` en el cuerpo
        (``HTTPFileSystem.ts``, ``buildListFromHtml``) y luego lee una línea
        ``<li><a href="...">nombre</a>`` por entrada; los directorios se
        reconocen porque el *texto* termina en ``/``. Sin este listado el
        cliente no puede descubrir ``dashboard*.yaml`` ni resolver los
        ``dataset`` de los paneles.
        """
        parsed = urllib.parse.urlsplit(self.path)
        if not parsed.path.endswith("/"):
            location = parsed.path + "/"
            if parsed.query:
                location += "?" + parsed.query
            self.send_response(301)
            self._common_headers()
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        try:
            names = sorted(os.listdir(target), key=str.casefold)
        except OSError:
            # Error real, no una página de error con código 200.
            self._send_text(404, "Directorio no legible.\n")
            return
        body = self._directory_html(names, target, parsed.path).encode("utf-8")
        self._send_bytes(200, body, "text/html; charset=utf-8")

    def _directory_html(self, names, target, url_path):
        dirs, files = [], []
        for name in names:
            try:
                is_dir = os.path.isdir(os.path.join(target, name))
            except OSError:
                is_dir = False
            (dirs if is_dir else files).append(name)
        lines = [
            "<!DOCTYPE html>",
            "<html lang=\"en\">",
            "<head>",
            "<meta charset=\"utf-8\">",
            f"<title>SimpleWebServer: {html.escape(url_path)}</title>",
            "</head>",
            "<body>",
            f"<h1>SimpleWebServer: {html.escape(url_path)}</h1>",
            "<ul>",
        ]
        for name in dirs + files:
            suffix = "/" if name in dirs else ""
            display = html.escape(name + suffix)
            href = urllib.parse.quote(name + suffix)
            lines.append(f"<li><a href=\"{href}\">{display}</a></li>")
        lines.extend(["</ul>", "</body>", "</html>", ""])
        return "\n".join(lines)

    @staticmethod
    def _error_page(code, text):
        return (f"<!DOCTYPE html><html><head><title>SimpleWebServer: "
                f"{code}</title></head><body><h1>{code}</h1>"
                f"<p>{html.escape(text)}</p></body></html>\n")

    def _serve_file(self, target, head_only):
        try:
            size = os.path.getsize(target)
        except OSError:
            self._send_text(404, "Archivo no encontrado.\n")
            return
        if head_only:
            try:
                self.send_response(200)
                self._common_headers()
                self.send_header("Content-Type", _content_type(target))
                self.send_header("Content-Length", str(size))
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        try:
            handle = open(target, "rb")
        except OSError:
            self._send_text(404, "Archivo no encontrado.\n")
            return
        try:
            self.send_response(200)
            self._common_headers()
            self.send_header("Content-Type", _content_type(target))
            self.send_header("Content-Length", str(size))
            self.end_headers()
            shutil.copyfileobj(handle, self.wfile, _CHUNK_SIZE)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            handle.close()

    def log_message(self, format, *args):
        LOGGER.debug("%s - %s", self.address_string(), format % args)


class _SimWrapperHTTPServer(ThreadingHTTPServer):
    """Servidor enhebrado con el root de solo lectura en `server.root`."""

    daemon_threads = True
    # En Windows SO_REUSEADDR permite DOS binds al mismo puerto (comprobado),
    # lo que ocultaría que el 8000 ya está ocupado; se usa SO_EXCLUSIVEADDRUSE.
    allow_reuse_address = os.name != "nt"

    def __init__(self, server_address, handler_class, root):
        self.root = root
        super().__init__(server_address, handler_class)

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(
                socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class _SimWrapperHTTPServerV6(_SimWrapperHTTPServer):
    """Gemelo IPv6 de loopback para que ``localhost`` no dependa del fallback."""

    address_family = socket.AF_INET6


class SimWrapperServer:
    """Servidor local de solo lectura para una carpeta de salida de MATSim.

    ``start()`` es idempotente (devuelve el puerto ya asignado); ``stop()``
    también, y cierra el socket de escucha aunque nadie haya pedido nada.
    El objeto es seguro para usarse desde el hilo de la UI: el servidor corre
    en un hilo daemon y no toca Qt/QGIS.

    ``port=None`` (default) prueba ``SIMWRAPPER_PORTS`` en orden (8000, luego
    8001..8048) porque son los únicos que el cliente SimWrapper puede leer.
    ``port=0`` pide un puerto efímero (tests); ``port=<n>`` fuerza ese puerto.
    """

    def __init__(self, output_dir, host="127.0.0.1", port=None, ports=None):
        if output_dir is None or not str(output_dir).strip():
            raise ValueError("El directorio de salida está vacío.")
        root = os.path.realpath(os.fspath(output_dir))
        if not os.path.isdir(root):
            raise ValueError(
                f"El directorio de salida no existe: {output_dir}")
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError(
                "El servidor SimWrapper solo puede escuchar en loopback "
                f"(127.0.0.1/::1); recibido: {host!r}.")
        if port is not None and ports is not None:
            raise ValueError("Usa `port` o `ports`, no ambos.")
        self._root = root
        self._host = host
        self._requested_ports = (
            (int(port),) if port is not None
            else tuple(int(item) for item in (ports or SIMWRAPPER_PORTS)))
        if not self._requested_ports:
            raise ValueError("La lista de puertos candidatos está vacía.")
        self._port = 0
        self._servers = []
        self._threads = []
        self._lock = threading.RLock()

    @property
    def port(self) -> int:
        with self._lock:
            return self._port

    @property
    def url(self) -> str:
        host = "127.0.0.1" if self._host == "localhost" else self._host
        if ":" in host:
            host = f"[{host}]"
        return f"http://{host}:{self.port}/"

    @property
    def is_running(self) -> bool:
        with self._lock:
            return bool(self._servers)

    # ----------------------------------------------------------------- arranque

    def _bind(self, candidate):
        """Abre los sockets de un candidato; lanza ``OSError`` si está ocupado."""
        host = self._host
        primary_cls = (
            _SimWrapperHTTPServerV6 if host == "::1" else _SimWrapperHTTPServer)
        primary = primary_cls((host, candidate), _SimWrapperRequestHandler,
                              self._root)
        servers = [primary]
        actual = primary.server_address[1]
        # El slug `local` usa 127.0.0.1 y los slugs 8001-8048 usan localhost
        # (que en Windows resuelve ::1 primero). Se escucha en ambos para no
        # depender del fallback del navegador. Con puerto efímero (0) no se
        # añade gemelo: el puerto lo elige el SO y solo lo usan los tests.
        if candidate != 0:
            companion_cls = (
                _SimWrapperHTTPServer if primary_cls is _SimWrapperHTTPServerV6
                else _SimWrapperHTTPServerV6)
            companion_host = (
                "127.0.0.1" if companion_cls is _SimWrapperHTTPServer
                else "::1")
            try:
                servers.append(companion_cls(
                    (companion_host, actual), _SimWrapperRequestHandler,
                    self._root))
            except OSError as exc:
                if not _ipv6_unavailable(exc):
                    primary.server_close()
                    raise
                # IPv6 deshabilitado / sin loopback ::1: seguimos con IPv4.
                LOGGER.debug("Sin gemelo IPv6 en %s: %s", actual, exc)
        return servers, actual

    def start(self) -> int:
        """Arranca (si hace falta) y devuelve el puerto real."""
        with self._lock:
            if self._servers:
                return self._port
            last_error = None
            for candidate in self._requested_ports:
                try:
                    servers, actual = self._bind(candidate)
                except OSError as exc:
                    last_error = exc
                    LOGGER.debug("Puerto %s no disponible: %s", candidate, exc)
                    continue
                threads = []
                try:
                    for server in servers:
                        thread = threading.Thread(
                            target=server.serve_forever,
                            kwargs={"poll_interval": 0.05},
                            name="qgis2matsim-simwrapper",
                            daemon=True)
                        thread.start()
                        threads.append(thread)
                except Exception:
                    for server in servers[:len(threads)]:
                        server.shutdown()
                    for server in servers:
                        server.server_close()
                    for thread in threads:
                        thread.join(5.0)
                    raise
                self._servers = servers
                self._threads = threads
                self._port = actual
                return actual
            ports = self._requested_ports
            if len(ports) == 1:
                rango = f"el puerto {ports[0]}"
            else:
                rango = f"ningún puerto de {ports[0]}-{ports[-1]}"
            raise SimWrapperPortError(
                f"SimWrapper no puede usar {rango}: está ocupado. El visor "
                "solo lee los puertos 8000-8048 (fileSystemConfig.ts), así "
                "que no se abre una URL que no funcionaría. Cierra el "
                "programa que los usa (p. ej. otra instancia de 'simwrapper "
                "serve') y vuelve a intentarlo.") from last_error

    def stop(self, timeout=5.0):
        """Cierra los sockets y espera a los hilos; seguro de llamar dos veces."""
        with self._lock:
            servers, threads = self._servers, self._threads
            self._servers = []
            self._threads = []
        if not servers:
            return
        for server in servers:
            server.shutdown()
        for server in servers:
            server.server_close()
        current = threading.current_thread()
        for thread in threads:
            if thread is not current and thread.is_alive():
                thread.join(timeout)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.stop()
        return False


def start_server(output_dir, host="127.0.0.1", port=None, ports=None):
    """Arranca el servidor y devuelve ``(puerto, stop)``.

    ``stop`` no recibe argumentos, es idempotente y cierra el socket: la
    Oleada 3 puede guardarlo en el plugin y llamarlo desde ``unload()``.
    Por defecto prueba 8000 y luego 8001..8048 (los slugs de SimWrapper).
    Lanza ``ValueError`` si `output_dir` no existe o el host no es loopback,
    y ``SimWrapperPortError`` si todo el rango está ocupado.
    """
    server = SimWrapperServer(output_dir, host=host, port=port, ports=ports)
    actual_port = server.start()
    return actual_port, server.stop
