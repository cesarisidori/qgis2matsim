"""Importación de una red MATSim desde OpenStreetMap (Hito 6.2).

Este módulo es lógica pura (stdlib) y no importa Qt ni QGIS. El motor de CRS
es opcional: usa el backend que registre el anfitrión (``osr`` dentro de QGIS,
sin cargar pyproj) y, en la CLI, pyproj si está instalado. El plugin lo usa
para:

* construir los comandos de las dos herramientas externas soportadas;
* detectar las salidas en el directorio de conversión;
* comprobar dependencias y redactar mensajes de instalación accionables.

Contrato real de las herramientas (verificado en el código fuente de
``matsim-org/pt2matsim`` y en la documentación de SUMO, ver notas al pie de cada
builder). **No existe** una clase ``org.matsim.pt2matsim.Run``: el proyecto
publica clases de ``main`` concretas en ``org.matsim.pt2matsim.run``. Por eso
un único argv no puede cubrir OSM+GTFS y se expone un *plan* de pasos:

* ``Osm2MultimodalNetwork <osmConfig.xml>`` — red OSM (config con el módulo
  ``OsmConverter``; ``CreateDefaultOsmConfig`` escribe exactamente ese XML).
* ``Gtfs2TransitSchedule <carpeta-gtfs> <día> <crs> <schedule.xml>`` — horario
  de transporte público. Solo acepta una **carpeta** GTFS, no un ZIP: el
  propio ``main`` lo documenta («a single zip file is not supported»). El ZIP
  se extrae antes con `prepare_gtfs_folder`.

``build_pt2matsim_command`` conserva la firma pedida y devuelve el primer paso
(OSM→red); ``build_pt2matsim_plan`` devuelve la secuencia completa. Con GTFS el
resultado incluye ``transitSchedule.xml`` (horario sin mapear: el mapeo a la
red es otra etapa de pt2matsim, fuera del alcance de este hito).

netconvert (SUMO) lee OSM **XML** (``--osm-files``); su importador no abre
PBF. pt2matsim tampoco: ``OsmFileReader`` es un ``MatsimXmlParser`` SAX que
espera ``<node lat=... lon=...>``. En ambos casos un ``.pbf`` se rechaza con
instrucciones para convertirlo con ``osmium`` (o JOSM).

Las credenciales no se manejan aquí: son rutas locales.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import stat
import sysconfig
import threading
import zipfile
from dataclasses import dataclass
from typing import Iterable, Mapping
from xml.sax.saxutils import quoteattr

from .model import parse_epsg

#: Herramientas soportadas (valores estables para `QgsSettings`).
TOOL_PT2MATSIM = "pt2matsim"
TOOL_NETCONVERT = "netconvert"
TOOLS = (TOOL_PT2MATSIM, TOOL_NETCONVERT)

#: CRS proyectado sugerido. Coincide con el default del plugin (escenarios
#: Île-de-France); el diálogo propone el CRS proyectado del proyecto si lo hay.
DEFAULT_OSM_CRS = "EPSG:2154"

#: Subcarpeta de trabajo dentro de `out_dir` para configs y GTFS extraído.
#: Deliberadamente separada de la raíz: el pipeline de importación parsea
#: TODOS los ``*.xml`` de primer nivel y un config de pt2matsim tiene raíz
#: ``<config>``, es decir, se colaría como config MATSim del escenario.
WORK_DIR_NAME = "_osm2matsim"

#: Nombres canónicos de salida que fijan los builders.
NETWORK_FILENAME = "network.xml"
TRANSIT_SCHEDULE_FILENAME = "transitSchedule.xml"

#: Salidas comprimidas que también entiende matsimkit (fallback de detección).
_NETWORK_CANDIDATES = (NETWORK_FILENAME, NETWORK_FILENAME + ".gz")
_TRANSIT_CANDIDATES = (TRANSIT_SCHEDULE_FILENAME,
                       TRANSIT_SCHEDULE_FILENAME + ".gz")

#: Clases main verificadas en pt2matsim (rama master, ``src/main/java/.../run``).
PT2MATSIM_NETWORK_MAIN = "org.matsim.pt2matsim.run.Osm2MultimodalNetwork"
PT2MATSIM_GTFS_MAIN = "org.matsim.pt2matsim.run.Gtfs2TransitSchedule"

#: Día de muestra de GTFS admitido por `Gtfs2TransitSchedule` (constante del
#: propio proyecto): toma el día con más viajes del feed.
GTFS_SAMPLE_DAY = "dayWithMostTrips"

#: Versión FIJA del -shaded.jar oficial que el asistente ofrece descargar.
#: Las releases de GitHub de matsim-org/pt2matsim NO publican assets: el JAR
#: vive en el repositorio maven oficial (junto a su .sha1 y .md5).
PT2MATSIM_RELEASE = "26.12.1"

#: URL del -shaded.jar oficial de la versión fijada (repositorio maven de
#: MATSim). Es la fuente que usa el asistente para descargarlo con un clic.
PT2MATSIM_JAR_URL = (
    "https://repo.matsim.org/repository/matsim/org/matsim/pt2matsim/"
    f"{PT2MATSIM_RELEASE}/pt2matsim-{PT2MATSIM_RELEASE}-shaded.jar")

#: Códigos EPSG geográficos habituales (lat/lon). Un CRS geográfico en MATSim
#: produce longitudes/velocidades sin sentido; se rechaza antes de lanzar.
_GEOGRAPHIC_EPSG = {4326, 4258, 4269, 4277, 4283, 4171, 4322, 4979}

#: EPSG proyectados conocidos → definición proj4 para ``netconvert --proj``.
_KNOWN_PROJ4 = {
    2154: ("+proj=lcc +lat_0=46.5 +lon_0=3 +lat_1=49 +lat_2=44 "
           "+x_0=700000 +y_0=6600000 +ellps=GRS80 "
           "+towgs84=0,0,0,0,0,0,0 +units=m +no_defs"),
    3035: ("+proj=laea +lat_0=52 +lon_0=10 +x_0=4321000 +y_0=3210000 "
           "+ellps=GRS80 +towgs84=0,0,0,0,0,0,0 +units=m +no_defs"),
    3857: ("+proj=merc +a=6378137 +b=6378137 +lat_ts=0 +lon_0=0 "
           "+x_0=0 +y_0=0 +k=1 +units=m +nadgrids=@null +wktext "
           "+no_defs"),
}


#: ``wayDefaultParams`` de ``OsmConverterConfigGroup.createDefaultConfig()``
#: (rama master de matsim-org/pt2matsim). SON OBLIGATORIOS: en
#: ``OsmMultimodalNetworkConverter.convertToNetwork`` se descarta toda way cuyo
#: ``getWayDefaultParams(way)`` sea ``null``, de modo que un config sin este
#: parameterset termina con exit code 0 y escribe una red sin links.
#: Formato: ``(osmKey, osmValue, lanes, freespeed_kmh, freespeedFactor,
#: laneCapacity, oneway, allowedTransportModes)``.
_DEFAULT_WAY_PARAMS = (
    ("highway", "motorway", 2, 120, 1.0, 2000, True, "car"),
    ("highway", "motorway_link", 1, 80, 1.0, 1500, True, "car"),
    ("highway", "trunk", 2, 80, 1.0, 2000, False, "car"),
    ("highway", "trunk_link", 1, 50, 1.0, 1500, False, "car"),
    ("highway", "primary", 1, 80, 1.0, 1500, False, "car"),
    ("highway", "primary_link", 1, 60, 1.0, 1500, False, "car"),
    ("highway", "secondary", 1, 30, 1.0, 1000, False, "car"),
    ("highway", "secondary_link", 1, 30, 1.0, 1000, False, "car"),
    ("highway", "tertiary", 1, 25, 1.0, 600, False, "car"),
    ("highway", "tertiary_link", 1, 25, 1.0, 600, False, "car"),
    ("highway", "unclassified", 1, 25, 1.0, 600, False, "car"),
    ("highway", "residential", 1, 15, 1.0, 600, False, "car"),
    ("highway", "living_street", 1, 10, 1.0, 300, False, "car"),
    ("railway", "rail", 1, 160, 1.0, 9999, False, "rail"),
    ("railway", "tram", 1, 40, 1.0, 9999, True, "rail"),
    ("railway", "light_rail", 1, 80, 1.0, 9999, False, "rail"),
)

#: Archivos mínimos de un feed GTFS para ``GtfsFeedImpl`` (pt2matsim).
_GTFS_REQUIRED_FILES = ("agency.txt", "stops.txt", "routes.txt",
                        "trips.txt", "stop_times.txt")
#: ``GtfsFeedImpl`` exige al menos uno de estos dos (días de servicio).
_GTFS_CALENDAR_FILES = ("calendar.txt", "calendar_dates.txt")


class OsmImportError(ValueError):
    """Error accionable de la importación OSM (mensaje listo para el usuario)."""


@dataclass(frozen=True)
class OsmOutputs:
    """Salidas encontradas en el directorio de conversión."""

    out_dir: str
    network: str | None = None
    transit_schedule: str | None = None

    @property
    def has_network(self) -> bool:
        return bool(self.network)


@dataclass(frozen=True)
class OsmConversionOptions:
    """Entradas de una conversión (las comparten el diálogo y el QgsTask)."""

    tool: str
    osm_path: str
    out_dir: str
    jar_path: str = ""
    java_exe: str = ""
    gtfs_path: str = ""
    crs: str = DEFAULT_OSM_CRS
    netconvert_exe: str = ""


# ------------------------------------------------------------------ helpers


def _norm_path(path) -> str:
    """Ruta absoluta normalizada; expande ``~`` y acepta ``/`` en Windows."""
    return os.path.normpath(os.path.abspath(os.path.expanduser(str(path))))


def _require_file(path, label: str) -> str:
    text = (str(path) if path is not None else "").strip()
    if not text:
        raise OsmImportError(f"Falta el archivo de {label}.")
    normalized = _norm_path(text)
    if not os.path.isfile(normalized):
        raise OsmImportError(f"El archivo de {label} no existe: {normalized}")
    return normalized


def _is_pbf(path) -> bool:
    low = str(path or "").lower()
    return low.endswith(".pbf") or low.endswith(".osm.pbf")


def _reject_pbf(path, tool: str) -> None:
    """PBF no lo lee ninguna de las dos herramientas (ambas esperan OSM XML)."""
    if not _is_pbf(path):
        return
    base = os.path.splitext(os.path.basename(path))[0]
    if base.lower().endswith(".osm"):
        base = base[:-4]
    suggested = os.path.join(os.path.dirname(path), base + ".osm")
    raise OsmImportError(
        f"{tool} no lee archivos PBF: su importador OSM espera XML "
        f"(<osm><node lat=.. lon=..>). Convierte '{os.path.basename(path)}' "
        f"antes con osmium: osmium cat \"{path}\" -o \"{suggested}\" "
        "(o ábrelo en JOSM y guarda como .osm).")


def check_osm_input(osm_path, tool: str = TOOL_PT2MATSIM) -> str | None:
    """Error de la entrada OSM (``None`` si es utilizable por ``tool``).

    Se usa en el diálogo para avisar al elegir el archivo, sin lanzar el
    proceso. Un PBF se rechaza con la orden ``osmium`` concreta.
    """
    text = (str(osm_path) if osm_path is not None else "").strip()
    if not text:
        return "Selecciona un archivo .osm (o .osm.gz) de OpenStreetMap."
    path = _norm_path(text)
    if not os.path.isfile(path):
        return f"El archivo OSM no existe: {path}"
    try:
        _reject_pbf(path, tool)
    except OsmImportError as exc:
        return str(exc)
    return None


def _looks_like_path(value: str) -> bool:
    return (os.sep in value or "/" in value or "\\" in value
            or os.path.splitext(value)[1] != "")


def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _which(name: str, env: Mapping[str, str] | None) -> str | None:
    """`shutil.which` restringido al PATH indicado (tests inyectan env)."""
    environment = _env(env)
    path = environment.get("PATH") or environment.get("Path") or ""
    return shutil.which(name, path=path)


def _windows_exe(name: str) -> str:
    return name + ".exe" if os.name == "nt" else name


# ------------------------------------------------------- dependencias


def find_java(java_exe: str | None = None,
              env: Mapping[str, str] | None = None) -> str | None:
    """Localiza el ejecutable de Java (explícito → JAVA_HOME → PATH).

    Un nombre explícito (p. ej. ``"java"``, el default del diálogo) se busca en
    el PATH y, si no está, en ``JAVA_HOME``: definir solo ``JAVA_HOME`` debe
    bastar. Una ruta explícita que no existe devuelve ``None`` (no cae en
    silencio a otra instalación).
    """
    candidate = (java_exe or "").strip()
    if candidate:
        if _looks_like_path(candidate):
            path = _norm_path(candidate)
            return path if os.path.isfile(path) else None
        found = _which(candidate, env)
        if found:
            return found
    environment = _env(env)
    home = (environment.get("JAVA_HOME") or "").strip()
    if home:
        for name in (_windows_exe("java"), "java"):
            path = os.path.join(home, "bin", name)
            if os.path.isfile(path):
                return path
    for name in (_windows_exe("java"), "java"):
        found = _which(name, env)
        if found:
            return found
    return None


def _pip_netconvert() -> str | None:
    """netconvert del paquete pip `eclipse-sumo` (wheels oficiales de DLR).

    Los wheels de SUMO traen los binarios bajo ``<paquete>/bin``. Primero se
    localiza el paquete con ``importlib.util.find_spec`` (invalidando antes
    las cachés: tras un ``pip install`` en caliente el intérprete puede seguir
    viendo el estado anterior) y, si eso falla, se comprueba directamente
    ``<sysconfig platlib|purelib>/sumo/bin`` (los wheels de plataforma van a
    ``platlib``; en Windows los dos suelen coincidir). Ambas rutas se
    verifican con ``os.path.isfile``.
    """
    name = _windows_exe("netconvert")
    try:
        importlib.invalidate_caches()
        spec = importlib.util.find_spec("sumo")
    except Exception:  # noqa: BLE001 - find_spec roto no oculta las demás vías
        spec = None
    for directory in getattr(spec, "submodule_search_locations", None) or ():
        path = os.path.join(str(directory), "bin", name)
        if os.path.isfile(path):
            return os.path.abspath(path)
    try:
        paths = sysconfig.get_paths()
    except Exception:  # noqa: BLE001 - sysconfig roto no oculta las demás vías
        paths = {}
    for key in ("platlib", "purelib"):
        root = str(paths.get(key) or "")
        if not root:
            continue
        path = os.path.join(root, "sumo", "bin", name)
        if os.path.isfile(path):
            return os.path.abspath(path)
    return None


def find_netconvert(netconvert_exe: str | None = None,
                    env: Mapping[str, str] | None = None) -> str | None:
    """Localiza netconvert (explícito → SUMO_HOME → PATH → típica → pip).

    El paquete pip ``eclipse-sumo`` es el ÚLTIMO recurso: solo se consulta
    cuando no hay candidato explícito y fallaron las fuentes de SUMO
    instalado. Una ruta explícita que no existe devuelve ``None`` (no cae en
    silencio a otra instalación).
    """
    candidate = (netconvert_exe or "").strip()
    if candidate:
        if _looks_like_path(candidate):
            path = _norm_path(candidate)
            return path if os.path.isfile(path) else None
        return _which(candidate, env)
    environment = _env(env)
    home = (environment.get("SUMO_HOME") or "").strip()
    if home:
        path = os.path.join(home, "bin", _windows_exe("netconvert"))
        if os.path.isfile(path):
            return path
    found = _which(_windows_exe("netconvert"), env) or _which("netconvert", env)
    if found:
        return found
    for variable in ("ProgramFiles(x86)", "ProgramFiles", "ProgramW6432"):
        base = (environment.get(variable) or "").strip()
        if not base:
            continue
        path = os.path.join(base, "Eclipse", "Sumo", "bin", "netconvert.exe")
        if os.path.isfile(path):
            return path
    return _pip_netconvert()


#: Cómo obtener el JAR de pt2matsim desde el código (Hito 7). Lo comparten el
#: mensaje de dependencias y el asistente de herramientas: una sola fuente.
PT2MATSIM_BUILD_INSTRUCTIONS = (
    "Clona https://github.com/matsim-org/pt2matsim.git y ejecuta "
    "`mvn clean package`. El .jar está en target/.")
#: Alternativa oficial (JAR ya compilado) que se conserva en el mensaje. Las
#: releases de GitHub no traen assets: el JAR se publica en maven.
PT2MATSIM_RELEASE_HINT = (
    "Descarga el -shaded.jar del repositorio oficial de MATSim: "
    "https://repo.matsim.org/repository/matsim/org/matsim/pt2matsim/ "
    "(el asistente puede descargarlo por ti).")


def tool_missing_message(tool: str) -> str:
    """Instrucciones de instalación para una dependencia ausente."""
    key = str(tool or "").strip().lower()
    if key in ("java", "jdk", "jre"):
        return (
            "No se encontró Java. Instala un JDK 17 o superior (por ejemplo "
            "Eclipse Temurin: https://adoptium.net) y añade su carpeta bin al "
            "PATH, o indica el ejecutable de java en este diálogo. Comprueba "
            "la instalación con: java -version")
    if key in ("pt2matsim", "pt2matsim.jar", "jar"):
        return (
            "Falta el .jar de pt2matsim. "
            + PT2MATSIM_BUILD_INSTRUCTIONS + " "
            + PT2MATSIM_RELEASE_HINT
            + " Configura su ruta en el asistente de herramientas "
              "(«Configurar herramientas…») o en «Importar red desde OSM…».")
    if key in ("netconvert", "sumo"):
        return (
            "No se encontró netconvert. Instala SUMO "
            "(https://sumo.dlr.de/docs/Downloads.php), añade "
            "<SUMO_HOME>/bin al PATH (o define la variable SUMO_HOME) y "
            "comprueba con: netconvert --version. En Windows suele estar en "
            "C:\\Program Files (x86)\\Eclipse\\Sumo\\bin\\netconvert.exe; "
            "también puedes indicar el ejecutable en este diálogo, o instala "
            "el paquete pip `eclipse-sumo` en el Python de QGIS (botón "
            "«Instalar SUMO (netconvert)» del asistente de herramientas).")
    return (
        "Elige pt2matsim (jar de Java) o netconvert (SUMO). Para pt2matsim "
        "necesitas Java y el -shaded.jar de "
        "https://repo.matsim.org/repository/matsim/org/matsim/pt2matsim/; "
        "para netconvert, instala "
        "SUMO y añade <SUMO_HOME>/bin al PATH "
        "(https://sumo.dlr.de/docs/Downloads.php).")


def check_pt2matsim(jar_path, java_exe=None,
                    env: Mapping[str, str] | None = None) -> str | None:
    """Error de disponibilidad de pt2matsim (``None`` si está listo)."""
    problems = []
    java = find_java(java_exe, env)
    if not java:
        problems.append(tool_missing_message("java"))
    jar = (str(jar_path) if jar_path is not None else "").strip()
    if not jar:
        problems.append(tool_missing_message("pt2matsim"))
    elif not os.path.isfile(_norm_path(jar)):
        problems.append(
            f"La ruta al .jar de pt2matsim no existe: {_norm_path(jar)}\n"
            + tool_missing_message("pt2matsim"))
    elif not zipfile.is_zipfile(_norm_path(jar)):
        problems.append(
            f"'{_norm_path(jar)}' no parece un .jar válido (no es un ZIP). "
            + PT2MATSIM_RELEASE_HINT)
    return "\n".join(problems) if problems else None


def check_netconvert(netconvert_exe=None,
                     env: Mapping[str, str] | None = None) -> str | None:
    """Error de disponibilidad de netconvert (``None`` si está listo)."""
    if find_netconvert(netconvert_exe, env):
        return None
    explicit = (str(netconvert_exe) if netconvert_exe is not None else "").strip()
    if explicit and _looks_like_path(explicit):
        return (f"El ejecutable de netconvert no existe: {_norm_path(explicit)}\n"
                + tool_missing_message("netconvert"))
    return tool_missing_message("netconvert")


# -------------------------------------------------------------------- CRS

#: Serializa las llamadas a osr hechas desde el núcleo (osr no es thread-safe;
#: el diálogo las lanza en la GUI y `build_conversion_plan` en el QgsTask).
_OSR_LOCK = threading.Lock()


def _host_osr():
    """``(osr, lock)`` del anfitrión (QGIS) si matsimkit recibió ese backend.

    Dentro de QGIS el plugin registra ``OsrCrsBackend`` con
    ``matsimkit.crs.set_backend``: es el PROJ del propio proceso. Usarlo aquí
    evita importar pyproj en el diálogo OSM (dos runtimes PROJ en el mismo
    proceso → ``access violation``). En la CLI el backend es pyproj y este
    helper devuelve ``None``; sin pyproj ni osr, también.

    El import de osgeo es perezoso y tolerante: matsimkit no depende de GDAL
    (igual que ``lxml`` en :mod:`matsimkit.compress`). Solo se usa si está.
    Devuelve además el lock del backend (``OsrCrsBackend.lock``) para
    serializar TODAS las llamadas osr del proceso con un único lock; el
    backend comparte ese objeto con el lock de sus propias transformaciones.
    Sin backend osr, ``(None, None)``.
    """
    try:
        from .crs import get_backend

        backend = get_backend()
    except Exception:  # noqa: BLE001 - sin backend se sigue con pyproj
        return None, None
    if backend is None or getattr(backend, "name", "") != "osr":
        return None, None
    try:
        from osgeo import osr
    except Exception:  # noqa: BLE001 - import roto no tumba el slot llamador
        return None, None
    return osr, getattr(backend, "lock", None)


def _osr_is_geographic(osr, text: str, lock) -> bool | None:
    """``is_geographic_crs`` con el osr del anfitrión (``None`` si duda)."""
    if lock is None:
        lock = _OSR_LOCK
    try:
        with lock:
            srs = osr.SpatialReference()
            if srs.SetFromUserInput(text) != 0:
                return None
            if srs.IsGeographic():
                return True
            if srs.IsProjected():
                return False
    except Exception:  # noqa: BLE001 - motor del anfitrión o CRS inválido
        return None
    return None


def _osr_proj4(osr, text: str, lock) -> str:
    """``proj4_for_crs`` con el osr del anfitrión; mensajes iguales a pyproj."""
    if lock is None:
        lock = _OSR_LOCK
    with lock:
        srs = osr.SpatialReference()
        if srs.SetFromUserInput(text) != 0:
            raise ValueError("CRS inválido")
        if srs.IsGeographic():
            raise OsmImportError(
                f"El CRS '{text}' es geográfico; usa uno proyectado.")
        if not srs.IsProjected():
            raise OsmImportError(
                f"El CRS '{text}' no es proyectado; netconvert necesita "
                "coordenadas en metros (p. ej. EPSG:2154 o EPSG:32631).")
        proj = srs.ExportToProj4()
    if not proj:
        raise ValueError("sin definición proj4")
    return proj


def is_geographic_crs(crs: str) -> bool | None:
    """True/False si se puede determinar; ``None`` si el CRS es desconocido."""
    text = str(crs or "").strip()
    if not text:
        return None
    if text.upper() in ("WGS84", "WGS 84", "EPSG:4326"):
        return True
    epsg = parse_epsg(text)
    if epsg is not None:
        if epsg in _GEOGRAPHIC_EPSG:
            return True
        if epsg in _KNOWN_PROJ4 or 32601 <= epsg <= 32660 \
                or 32701 <= epsg <= 32760 or 25828 <= epsg <= 25838:
            return False
    osr, lock = _host_osr()
    if osr is not None:
        return _osr_is_geographic(osr, text, lock)
    try:  # pyproj es opcional (extra "fast"); backend de la CLI.
        import pyproj

        obj = pyproj.CRS.from_user_input(text)
    except Exception:  # noqa: BLE001 - dependencia opcional o CRS inválido
        return None
    if obj.is_geographic:
        return True
    if obj.is_projected:
        return False
    return None


def _validate_projected(crs: str) -> str:
    text = str(crs or "").strip()
    if not text:
        raise OsmImportError(
            "Elige un CRS proyectado para la conversión (por ejemplo "
            "EPSG:2154 o un UTM EPSG:326xx/327xx).")
    geographic = is_geographic_crs(text)
    if geographic:
        raise OsmImportError(
            f"El CRS '{text}' es geográfico (lat/lon); MATSim necesita uno "
            "proyectado en metros (p. ej. EPSG:2154 para Francia o un UTM "
            "EPSG:326xx/327xx).")
    return text


def proj4_for_crs(crs: str) -> str:
    """Definición proj4 para ``netconvert --proj`` a partir de un EPSG/PROJ."""
    text = str(crs or "").strip()
    if not text:
        raise OsmImportError(
            "netconvert necesita un CRS proyectado; elige, por ejemplo, "
            "EPSG:2154 o un UTM EPSG:326xx/327xx.")
    if text.startswith("+"):
        return text
    epsg = parse_epsg(text)
    if epsg is not None:
        if epsg in _GEOGRAPHIC_EPSG:
            raise OsmImportError(
                f"El CRS '{text}' es geográfico; netconvert necesita un CRS "
                "proyectado en metros (p. ej. EPSG:2154 o EPSG:32631).")
        known = _KNOWN_PROJ4.get(epsg)
        if known:
            return known
        if 32601 <= epsg <= 32660:
            return (f"+proj=utm +zone={epsg - 32600} +datum=WGS84 "
                    "+units=m +no_defs")
        if 32701 <= epsg <= 32760:
            return (f"+proj=utm +zone={epsg - 32700} +south +datum=WGS84 "
                    "+units=m +no_defs")
        if 25828 <= epsg <= 25838:
            return (f"+proj=utm +zone={epsg - 25800} +ellps=GRS80 "
                    "+towgs84=0,0,0,0,0,0,0 +units=m +no_defs")
    osr, lock = _host_osr()
    if osr is not None:
        try:
            return _osr_proj4(osr, text, lock)
        except OsmImportError:
            raise
        except Exception as exc:  # noqa: BLE001 - mensaje accionable
            raise OsmImportError(
                f"No se pudo convertir el CRS '{text}' a una definición proj4 "
                f"({exc}). Usa un EPSG UTM (p. ej. EPSG:32631) o EPSG:2154."
            ) from exc
    try:  # fallback de la CLI: pyproj, opcional
        import pyproj

        obj = pyproj.CRS.from_user_input(text)
        if obj.is_geographic:
            raise OsmImportError(
                f"El CRS '{text}' es geográfico; usa uno proyectado.")
        if not obj.is_projected:
            raise OsmImportError(
                f"El CRS '{text}' no es proyectado; netconvert necesita "
                "coordenadas en metros (p. ej. EPSG:2154 o EPSG:32631).")
        proj = obj.to_proj4()
    except OsmImportError:
        raise
    except Exception as exc:  # noqa: BLE001 - mensaje accionable
        raise OsmImportError(
            f"No se pudo convertir el CRS '{text}' a una definición proj4 "
            f"({exc}). Usa un EPSG UTM (p. ej. EPSG:32631) o EPSG:2154, o "
            "instala pyproj (matsimkit[fast]).") from exc
    if not proj:
        raise OsmImportError(
            f"El CRS '{text}' no tiene definición proj4 utilizable.")
    return proj


# ------------------------------------------------ preparación de entrada


def _validate_gtfs_folder(folder: str) -> None:
    """Exige los archivos que ``GtfsFeedImpl`` (pt2matsim) abre de verdad.

    ``GtfsFeedImpl.loadFiles`` falla si falta agency/stops/routes/trips/
    stop_times y si no hay ni ``calendar.txt`` ni ``calendar_dates.txt``.
    Se valida aquí, antes de lanzar Java, con un mensaje accionable.
    """
    missing = [name for name in _GTFS_REQUIRED_FILES
               if not os.path.isfile(os.path.join(folder, name))]
    if missing:
        raise OsmImportError(
            f"La carpeta GTFS '{folder}' no contiene {', '.join(missing)}. "
            "Debe ser un feed GTFS completo: agency.txt, stops.txt, "
            "routes.txt, trips.txt y stop_times.txt.")
    if not any(os.path.isfile(os.path.join(folder, name))
               for name in _GTFS_CALENDAR_FILES):
        raise OsmImportError(
            f"La carpeta GTFS '{folder}' no contiene calendar.txt ni "
            "calendar_dates.txt. Gtfs2TransitSchedule necesita uno de los dos "
            "para conocer los días de servicio.")


def check_gtfs_input(gtfs_path) -> str | None:
    """Error del GTFS opcional (``None`` si no se indicó o es utilizable)."""
    text = (str(gtfs_path) if gtfs_path is not None else "").strip()
    if not text:
        return None
    path = _norm_path(text)
    if os.path.isdir(path):
        try:
            _validate_gtfs_folder(path)
        except OsmImportError as exc:
            return str(exc)
        return None
    if not os.path.isfile(path):
        return f"El GTFS no existe: {path}"
    if not path.lower().endswith(".zip"):
        return (f"El GTFS debe ser una carpeta descomprimida o un .zip: {path}. "
                "Gtfs2TransitSchedule no lee un archivo suelto.")
    try:
        with zipfile.ZipFile(path) as archive:
            names = {name.replace("\\", "/").split("/")[-1].lower()
                     for name in archive.namelist()}
    except zipfile.BadZipFile as exc:
        return f"El ZIP GTFS no es válido: {path} ({exc})"
    missing = [name for name in _GTFS_REQUIRED_FILES if name not in names]
    if missing:
        return (f"El ZIP GTFS no contiene {', '.join(missing)} en su raíz. "
                "Debe ser un feed GTFS completo (agency.txt, stops.txt, "
                "routes.txt, trips.txt y stop_times.txt).")
    if not any(name in names for name in _GTFS_CALENDAR_FILES):
        return (f"El ZIP GTFS no contiene calendar.txt ni calendar_dates.txt "
                "en su raíz. Gtfs2TransitSchedule necesita uno de los dos "
                "para conocer los días de servicio.")
    return None


def prepare_gtfs_folder(gtfs_path, work_dir) -> str:
    """Devuelve una carpeta GTFS; extrae el ZIP de forma segura si hace falta.

    ``Gtfs2TransitSchedule`` solo acepta una carpeta, así que un ``.zip`` se
    extrae en ``<work_dir>/gtfs``. La extracción se repite desde cero para no
    mezclar feeds de corridas anteriores. Se rechazan rutas con ``..`` o
    absolutas (zip-slip). La E/S ocurre en el hilo del `QgsTask`.
    """
    text = (str(gtfs_path) if gtfs_path is not None else "").strip()
    if not text:
        raise OsmImportError("No se indicó un archivo GTFS.")
    path = _norm_path(text)
    if os.path.isdir(path):
        _validate_gtfs_folder(path)
        return path
    if not os.path.isfile(path):
        raise OsmImportError(f"El GTFS no existe: {path}")
    if not path.lower().endswith(".zip"):
        raise OsmImportError(
            f"El GTFS debe ser una carpeta o un .zip: {path}. "
            "Gtfs2TransitSchedule no lee un archivo suelto.")
    target = os.path.join(_norm_path(work_dir), "gtfs")
    if os.path.isdir(target):
        shutil.rmtree(target, ignore_errors=True)
    os.makedirs(target, exist_ok=True)
    try:
        with zipfile.ZipFile(path) as archive:
            for info in archive.infolist():
                name = info.filename.replace("\\", "/")
                parts = [part for part in name.split("/") if part not in ("", ".")]
                if not parts or any(part == ".." or ":" in part
                                    for part in parts):
                    raise OsmImportError(
                        f"El ZIP GTFS contiene una ruta insegura: {info.filename!r}")
                destination = os.path.join(target, *parts)
                if info.is_dir():
                    os.makedirs(destination, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(destination), exist_ok=True)
                with archive.open(info) as source, open(destination, "wb") as out:
                    shutil.copyfileobj(source, out)
    except zipfile.BadZipFile as exc:
        raise OsmImportError(f"El ZIP GTFS no es válido: {path} ({exc})") from exc
    folder = _gtfs_root(target)
    _validate_gtfs_folder(folder)
    return folder


def _gtfs_root(folder: str) -> str:
    """Carpeta con los ``.txt`` GTFS directamente dentro.

    Muchos ZIP envuelven el feed en una única carpeta raíz; pt2matsim exige
    los archivos en la carpeta que se le pasa, así que se desciende cuando
    hay exactamente una subcarpeta válida.
    """
    if os.path.isfile(os.path.join(folder, "stops.txt")):
        return folder
    children = [os.path.join(folder, name) for name in sorted(os.listdir(folder))
                if os.path.isdir(os.path.join(folder, name))]
    valid = [child for child in children
             if os.path.isfile(os.path.join(child, "stops.txt"))]
    return valid[0] if len(valid) == 1 else folder


# ----------------------------------------------------------- comandos


def _require_jar(jar_path) -> str:
    text = str(jar_path or "").strip()
    if not text:
        raise OsmImportError(tool_missing_message("pt2matsim"))
    path = _norm_path(text)
    if not os.path.isfile(path):
        raise OsmImportError(
            f"El .jar de pt2matsim no existe: {path}\n"
            + tool_missing_message("pt2matsim"))
    return path


def _require_java(java_exe) -> str:
    candidate = str(java_exe or "").strip() or "java"
    java = find_java(candidate)
    if not java:
        raise OsmImportError(
            f"No se encontró el ejecutable de Java '{candidate}'.\n"
            + tool_missing_message("java"))
    return java


def _require_out_dir(out_dir) -> str:
    text = (str(out_dir) if out_dir is not None else "").strip()
    if not text:
        raise OsmImportError(
            "Elige la carpeta de salida de la conversión.")
    path = _norm_path(text)
    os.makedirs(path, exist_ok=True)
    return path


def _work_dir(out_dir) -> str:
    path = os.path.join(_require_out_dir(out_dir), WORK_DIR_NAME)
    os.makedirs(path, exist_ok=True)
    return path


def _way_default_params_xml() -> str:
    """``<parameterset type="wayDefaultParams">`` con los defaults upstream.

    MATSim serializa cada ``OsmWayParams`` como ``<parameterset>`` con sus
    getters/setters ``@String*`` convertidos en ``<param>``; los valores son los
    de ``OsmConverterConfigGroup.createDefaultConfig()`` (freespeed en m/s).
    """
    blocks = []
    for (osm_key, osm_value, lanes, speed_kmh, factor, capacity, oneway,
         modes) in _DEFAULT_WAY_PARAMS:
        rows = (
            ("osmKey", osm_key),
            ("osmValue", osm_value),
            ("lanes", repr(float(lanes))),
            ("freespeed", repr(speed_kmh / 3.6)),
            ("freespeedFactor", repr(float(factor))),
            ("laneCapacity", repr(float(capacity))),
            ("oneway", "true" if oneway else "false"),
            ("allowedTransportModes", modes),
        )
        blocks.append('        <parameterset type="wayDefaultParams">\n')
        blocks.extend(
            f"            <param name={quoteattr(name)} "
            f"value={quoteattr(text)} />\n"
            for name, text in rows)
        blocks.append("        </parameterset>\n")
    return "".join(blocks)


def _osm_config_xml(osm_path: str, network_path: str, crs: str) -> str:
    """Config de ``Osm2MultimodalNetwork`` (módulo ``OsmConverter``).

    Escribe los parámetros con ``@StringSetter`` verificados en
    ``OsmConverterConfigGroup`` (``writeCRS`` no tiene setter reflexivo y se
    omite a propósito) y el juego completo de ``wayDefaultParams`` de
    ``createDefaultConfig()``: sin él el convertidor descarta todas las ways y
    la conversión «triunfa» con una red vacía. ``keepWaysWithPublicTransit`` se
    deja activado: sin él las vías con transporte público desaparecen de la red
    y un ``transitSchedule.xml`` posterior no podría mapearse.
    """
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE config SYSTEM '
        '"http://www.matsim.org/files/dtd/config_v2.dtd">\n'
        "<config>\n"
        '    <module name="OsmConverter">\n'
        f'        <param name="osmFile" value={quoteattr(osm_path)} />\n'
        f'        <param name="outputNetworkFile" '
        f'value={quoteattr(network_path)} />\n'
        f'        <param name="outputCoordinateSystem" '
        f'value={quoteattr(crs)} />\n'
        '        <param name="keepWaysWithPublicTransit" value="true" />\n'
        + _way_default_params_xml()
        + "    </module>\n"
        "</config>\n")


def build_pt2matsim_command(osm_path, out_dir, jar_path, gtfs_path=None,
                            crs: str = DEFAULT_OSM_CRS,
                            java_exe: str = "java") -> list[str]:
    """argv del paso OSM→red de pt2matsim (``Osm2MultimodalNetwork``).

    Genera ``<out_dir>/_osm2matsim/osm_config.xml`` y apunta la salida a
    ``<out_dir>/network.xml``. ``gtfs_path`` se valida si se indica, pero el
    horario se construye en un SEGUNDO proceso
    (`build_pt2matsim_gtfs_command`): el jar no tiene un ``main`` que haga
    ambas cosas. Usa `build_pt2matsim_plan` para la secuencia completa.
    """
    osm = _require_file(osm_path, "OSM")
    _reject_pbf(osm, "pt2matsim")
    jar = _require_jar(jar_path)
    java = _require_java(java_exe)
    projected = _validate_projected(crs)
    if gtfs_path:
        gtfs = _norm_path(gtfs_path)
        if not os.path.exists(gtfs):
            raise OsmImportError(f"El GTFS no existe: {gtfs}")
    out = _require_out_dir(out_dir)
    config_path = os.path.join(_work_dir(out), "osm_config.xml")
    network_path = os.path.join(out, NETWORK_FILENAME)
    with open(config_path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(_osm_config_xml(osm, network_path, projected))
    return [java, "-cp", jar, PT2MATSIM_NETWORK_MAIN, config_path]


def build_pt2matsim_gtfs_command(gtfs_dir, out_dir, jar_path,
                                 crs: str = DEFAULT_OSM_CRS,
                                 java_exe: str = "java") -> list[str]:
    """argv del paso GTFS→horario (``Gtfs2TransitSchedule``).

    Escribe ``<out_dir>/transitSchedule.xml`` en el CRS proyectado indicado.
    El horario queda SIN mapear (las paradas no referencian links); mapearlo
    exige el ``PublicTransitMapper`` de pt2matsim con su propio config, que
    este hito no ejecuta.
    """
    folder = _norm_path(gtfs_dir)
    if not os.path.isdir(folder):
        raise OsmImportError(f"La carpeta GTFS no existe: {folder}")
    _validate_gtfs_folder(folder)
    jar = _require_jar(jar_path)
    java = _require_java(java_exe)
    projected = _validate_projected(crs)
    out = _require_out_dir(out_dir)
    schedule_path = os.path.join(out, TRANSIT_SCHEDULE_FILENAME)
    return [java, "-cp", jar, PT2MATSIM_GTFS_MAIN, folder, GTFS_SAMPLE_DAY,
            projected, schedule_path]


def build_pt2matsim_plan(osm_path, out_dir, jar_path, gtfs_dir=None,
                         crs: str = DEFAULT_OSM_CRS,
                         java_exe: str = "java") -> list[list[str]]:
    """Secuencia completa: red OSM y, si hay GTFS, horario de transporte."""
    steps = [build_pt2matsim_command(osm_path, out_dir, jar_path,
                                     gtfs_path=gtfs_dir, crs=crs,
                                     java_exe=java_exe)]
    if gtfs_dir:
        steps.append(build_pt2matsim_gtfs_command(
            gtfs_dir, out_dir, jar_path, crs=crs, java_exe=java_exe))
    return steps


def build_netconvert_command(osm_path, out_dir,
                             netconvert_exe=None,
                             crs: str = DEFAULT_OSM_CRS) -> list[str]:
    """argv de SUMO netconvert para producir ``<out_dir>/network.xml``.

    La salida usa ``--matsim-output`` (formato MATSim); ``--output-file``
    escribiría una red SUMO (``<net>``), ilegible para matsimkit. netconvert no
    lee PBF (``--osm-files`` es XML): un ``.pbf`` se rechaza con la orden
    ``osmium cat``. La proyección se pasa como definición proj4 (``--proj``), no
    con ``--proj.utm``: así el CRS de la red es el elegido y la importación
    posterior puede confirmarlo.

    ``--offset.disable-normalization`` conserva las coordenadas proyectadas
    COMPLETAS: netconvert por defecto desplaza la red al origen y ese offset
    viaja en ``<location netOffset>``, que el escritor MATSim de SUMO no escribe
    — sin el flag la importación recibe coordenadas locales (x≈2100) y las
    capas quedan fuera del mapa (bug real verificado en 3.40 + SUMO 1.28).
    """
    osm = _require_file(osm_path, "OSM")
    _reject_pbf(osm, "netconvert")
    explicit = str(netconvert_exe or "").strip()
    executable = find_netconvert(explicit or None)
    if not executable:
        raise OsmImportError(tool_missing_message("netconvert"))
    proj = proj4_for_crs(crs)
    out = _require_out_dir(out_dir)
    network_path = os.path.join(out, NETWORK_FILENAME)
    return [executable, "--osm-files", osm, "--matsim-output", network_path,
            "--offset.disable-normalization", "--proj", proj]


def build_conversion_plan(options: OsmConversionOptions) -> list[list[str]]:
    """Plan de ejecución para las opciones del diálogo (hilo del task).

    Para pt2matsim extrae el GTFS (ZIP) a la carpeta de trabajo antes de
    construir los comandos; es la única E/S relevante y ocurre dentro del
    ``QgsTask``, nunca en el hilo GUI.
    """
    if not isinstance(options, OsmConversionOptions):
        raise OsmImportError("Opciones de conversión no válidas.")
    tool = str(options.tool or "").strip().lower()
    if tool == TOOL_PT2MATSIM:
        # Validar la carpeta ANTES de extraer el ZIP: con out_dir vacío, el
        # ``_norm_path("")`` de antes creaba ``_osm2matsim/gtfs`` en el CWD y
        # solo después fallaba.
        out = _require_out_dir(options.out_dir)
        gtfs_dir = None
        if str(options.gtfs_path or "").strip():
            gtfs_dir = prepare_gtfs_folder(
                options.gtfs_path, os.path.join(out, WORK_DIR_NAME))
        return build_pt2matsim_plan(
            options.osm_path, out, options.jar_path,
            gtfs_dir=gtfs_dir, crs=options.crs,
            java_exe=options.java_exe)
    if tool == TOOL_NETCONVERT:
        return [build_netconvert_command(
            options.osm_path, options.out_dir, options.netconvert_exe,
            crs=options.crs)]
    raise OsmImportError(
        f"Herramienta de conversión no soportada: {options.tool!r}. "
        + tool_missing_message(options.tool))


# -------------------------------------------------------------- salidas


def _first_existing(directory: str, names: Iterable[str]) -> str | None:
    for name in names:
        path = os.path.join(directory, name)
        try:
            mode = os.stat(path).st_mode
        except OSError:
            continue
        if stat.S_ISREG(mode):
            return path
    return None


def detect_outputs(out_dir) -> OsmOutputs:
    """``network.xml`` (obligatorio) y ``transitSchedule.xml`` (opcional)."""
    base = _norm_path(out_dir)
    if not os.path.isdir(base):
        return OsmOutputs(out_dir=base)
    return OsmOutputs(
        out_dir=base,
        network=_first_existing(base, _NETWORK_CANDIDATES),
        transit_schedule=_first_existing(base, _TRANSIT_CANDIDATES))


def missing_output_message(outputs: OsmOutputs) -> str:
    """Mensaje accionable cuando el proceso terminó sin producir la red."""
    return (
        "La conversión terminó sin producir 'network.xml' en "
        f"'{outputs.out_dir}'. Revisa el log: un OSM sin vías transitables, "
        "un CRS/GTFS inválido o una herramienta que salió con error dejan el "
        "directorio vacío (o solo con transitSchedule.xml).")
