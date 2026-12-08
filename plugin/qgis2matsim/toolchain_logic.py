"""Lógica pura del asistente de herramientas (Hitos 7 y 8).

Sin Qt ni PyQGIS a propósito: la verificación del JAR del motor, los textos de
instalación, los patrones de los widgets de ruta, la persistencia y la
detección/instalación de los paquetes pip (`matsimkit`, que el plugin exige en
el arranque, y los opcionales `simwrapper`, `eclipse-sumo` y `osmnx`)
comparten sitio con `run_logic`/`runner`, pero se
pueden probar con pytest estándar.

Dos niveles de verificación del JAR:

1. **Estática** (`check_jar_static`): sin lanzar Java. Comprueba que la ruta
   existe, que el archivo es un ZIP y que contiene la clase runner configurada
   (``org.matsim...Controler`` → ``org/matsim/.../Controler.class``).
2. **En vivo** (`jar_check_command` + `interpret_jar_check`): el contrato es el
   MISMO que la ejecución real (`runner.build_command`): ``java -cp <jar>
   <mainclass> --help``. La clase runner ya se validó dentro del ZIP, así que
   basta con que la JVM la cargue: el Controler de MATSim trata ``--help`` como
   ruta de config y termina con error. Solo invalidan un fallo del launcher/JVM,
   un ``exit status`` anómalo (crash) o un mensaje de error del launcher.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import importlib.util
import os
import shutil
import sys
import sysconfig
import zipfile
from dataclasses import dataclass

from .run_logic import RunConfig

#: Repositorio del motor (matsim-example-project) y nombre típico del JAR.
MATSIM_EXAMPLE_REPO = "https://github.com/matsim-org/matsim-example-project.git"
MATSIM_EXAMPLE_JAR_NAME = "matsim-example-project-0.0.1-SNAPSHOT.jar"

#: Texto EXACTO de instalación del motor: única fuente para el formulario del
#: motor y para los errores de la verificación estática del JAR.
MATSIM_JAR_INSTRUCTIONS = (
    f"Clona el repositorio {MATSIM_EXAMPLE_REPO} "
    "y ejecuta `mvn clean package`. Usa el .jar generado en la raíz "
    f"(p. ej. {MATSIM_EXAMPLE_JAR_NAME}).")

#: Claves de los ajustes del dominio OSM, compartidas por `osm_dialog.py` y el
#: asistente: ambos leen y escriben el MISMO JAR y el MISMO Java de pt2matsim.
KEY_OSM_JAR = "QGIS2MATSim/osm/pt2matsim_jar"
KEY_OSM_JAVA = "QGIS2MATSim/osm/java"
#: Ejecutable de netconvert (SUMO) del diálogo «Importar red desde OSM…».
#: Este asistente guarda aquí la ruta detectada tras instalar `eclipse-sumo`.
KEY_OSM_NETCONVERT = "QGIS2MATSim/osm/netconvert"

#: Claves del dominio Eqasim. El plugin NO sabe generar población: solo lanza
#: el comando que configure el usuario en la carpeta de su repositorio y carga
#: el `config.xml`/`.jar` que su pipeline deje en la carpeta de salida.
KEY_EQASIM_DIR = "QGIS2MATSim/eqasim/dir"
KEY_EQASIM_COMMAND = "QGIS2MATSim/eqasim/command"
#: Ruta OPCIONAL del ejecutable `uv` (el comando por defecto lo necesita).
#: Se configura en el asistente y la usa el lanzador para arrancar el proceso
#: con una ruta absoluta; vacío = resolverlo por PATH y rutas típicas.
KEY_EQASIM_UV = "QGIS2MATSim/eqasim/uv"

#: Comando por defecto (EDITABLE): el pipeline de synpp habitual. El plugin lo
#: ejecuta tal cual, con `cwd` = carpeta de Eqasim; no inyecta nada.
DEFAULT_EQASIM_COMMAND = "uv run -m synpp config.yml"

#: Aclaración OBLIGATORIA de la sección: el plugin es un lanzador genérico.
EQASIM_NOTE = (
    "El plugin lanza el comando tal cual; no genera población ni toca tu "
    "pipeline. Si «uv» no está en el PATH, indica aquí su ejecutable: el "
    "lanzador lo busca en las rutas típicas y avisa con instrucciones si "
    "falta.")

#: Patrón de archivos para los selectores de JAR (Qt no interviene: es texto).
JAR_FILTER = "Java archive (*.jar);;Todos los archivos (*)"

#: Marcador para un valor de configuración vacío en el resumen.
UNSET = "(sin configurar)"

#: `QProcess.ExitStatus.NormalExit`, replicado para no importar Qt aquí.
EXIT_NORMAL = 0

#: `QProcess.ExitStatus.CrashExit`, replicado para no importar Qt aquí.
EXIT_CRASH = 1

#: Centinela propio del asistente para el timeout de pip (QProcess no lo tiene).
EXIT_TIMEOUT = -1

#: Paquete pip que la sección SimWrapper ofrece instalar.
SIMWRAPPER_PACKAGE = "simwrapper"

#: Núcleo Python del plugin: sin él `mainPlugin` no se puede importar.
MATSIMKIT_PACKAGE = "matsimkit"

#: Paquete pip de SUMO: los wheels oficiales de DLR incluyen los binarios
#: (``sumo/bin/netconvert``), así que basta con instalarlo en el Python de QGIS.
SUMO_PACKAGE = "eclipse-sumo"

#: Aclaración OBLIGATORIA de la sección: qué aporta y qué hace el plugin con
#: la ruta detectada (el diálogo de importación OSM la usa sin reiniciar).
SUMO_NOTE = (
    "Para redes viales de OSM. El wheel oficial de DLR incluye los binarios "
    "de SUMO (netconvert y sumo, ~100 MB): la ruta detectada se guarda y la "
    "usa «Importar red desde OSM…». No hace falta reiniciar QGIS.")

#: Estado cuando nada aporta un netconvert usable (ni SUMO ni el paquete pip).
NETCONVERT_NOT_FOUND = (
    "No se encontró netconvert: ni en SUMO_HOME/PATH/instalación típica de "
    "SUMO ni en el paquete pip `eclipse-sumo` del Python de QGIS.")

#: Estado cuando falta el núcleo que hace la detección (arranque reducido).
NETCONVERT_CORE_MISSING = (
    "No se puede detectar netconvert: falta el núcleo matsimkit (o es una "
    "versión anterior sin detección de netconvert). Instálalo arriba y "
    "vuelve a abrir el asistente.")

#: Paquetes que instala el botón «Instalar matsimkit». NO incluye pyproj:
#: QGIS ya trae PROJ (GDAL/osr) y un segundo PROJ en el proceso termina en
#: ``access violation``; el plugin usa ese PROJ vía ``crs_backend``.
MATSIMKIT_INSTALL_SPECS = ("matsimkit>=0.2.1", "lxml", "zstandard")

#: Texto de esos paquetes para los mensajes de «ejecuta a mano».
MATSIMKIT_INSTALL_TEXT = " ".join(MATSIMKIT_INSTALL_SPECS)

#: Aclaración OBLIGATORIA de la sección: es la dependencia crítica del plugin.
MATSIMKIT_NOTE = (
    "El plugin no puede cargarse sin este paquete: instálalo con el pip del "
    "Python de QGIS y REINICIA QGIS para que el plugin lo vea. Se instala "
    "«matsimkit lxml zstandard»; NO instales pyproj en el Python de QGIS: ya "
    "trae PROJ y un segundo PROJ provoca access violation.")

#: Estado cuando `find_spec` no encuentra el paquete.
MATSIMKIT_NOT_INSTALLED = (
    "No está instalado en el Python de QGIS: el plugin cargó en modo "
    "reducido.")

#: Aclaración OBLIGATORIA de la sección: el paquete es para uso externo; el
#: plugin abre la salida con su propio servidor HTTP en loopback.
SIMWRAPPER_EXTERNAL_NOTE = (
    "El paquete es para uso externo (consola/scripts). El plugin usa su propio "
    "servidor HTTP para abrir la salida en SimWrapper; esta instalación no es "
    "necesaria para esa función.")

#: Estado cuando `find_spec` no encuentra el paquete.
SIMWRAPPER_NOT_INSTALLED = "No está instalado en el Python de QGIS."

#: Paquete pip opcional para descargar redes directamente de OpenStreetMap.
OSMNX_PACKAGE = "osmnx"

#: Aclaración OBLIGATORIA de la sección: qué permite y qué arrastra.
OSMNX_NOTE = (
    "Descarga la red vial de OpenStreetMap por nombre de lugar, extensión "
    "del mapa o capa de polígono y la convierte con el flujo OSM existente. "
    "Se instala en el Python de QGIS y arrastra geopandas/shapely/networkx: "
    "es una descarga grande.")

#: Estado cuando `find_spec` no encuentra el paquete.
OSMNX_NOT_INSTALLED = (
    "No está instalado en el Python de QGIS: la descarga directa de OSM no "
    "está disponible hasta instalarlo.")

#: Señales de un fallo de permisos de pip (se buscan en minúsculas).
_PIP_PERMISSION_MARKERS = (
    "permission denied",
    "permissionerror",
    "errno 13",
    "winerror 5",
    "access is denied",
    "could not install packages due to an environmenterror",
    "consider using the '--user' option",
)

#: Señales de que PyPI no se alcanzó (red/proxy/TLS), en minúsculas.
_PIP_NETWORK_MARKERS = (
    "temporary failure in name resolution",
    "name or service not known",
    "connectionerror",
    "newconnectionerror",
    "max retries exceeded",
    "proxyerror",
    "sslerror",
    "certificate verify failed",
    "could not find a version that satisfies",
    "no matching distribution found",
    "connection refused",
    "connection reset by peer",
    "timed out",
)

#: Prefijo del launcher de Java para sus errores (``Error: ...``).
_LAUNCHER_ERROR_PREFIX = "Error:"

_VERSION_MESSAGE = (
    "El JAR se compiló con una versión de Java más nueva que el ejecutable "
    "elegido: usa un JDK 17 o superior.")

#: Fallos a nivel de JVM/carga del JAR. La clave se busca en minúsculas; el
#: valor es el mensaje accionable. Solo se consultan con exit != 0.
_JVM_FAILURES = (
    ("could not find or load main class",
     "La JVM no encontró la clase runner configurada en «Clase runner»: "
     "revisa ese campo y que el .jar sea el del motor (o el contenedor que "
     "contiene esa clase)."),
    ("unsupportedclassversionerror", _VERSION_MESSAGE),
    ("compiled by a more recent version", _VERSION_MESSAGE),
    ("unable to access jarfile",
     "Java no pudo abrir el JAR (la ruta no existe o no tiene permisos)."),
    ("invalid or corrupt jarfile",
     "El JAR está corrupto (ZIP no válido): vuelve a generarlo con "
     "`mvn clean package`."),
    ("could not reserve enough space",
     "La JVM no pudo reservar memoria al arrancar (no es un fallo del JAR): "
     "libera memoria o revisa los límites del sistema."),
    ("could not create the java virtual machine",
     "La JVM no pudo arrancar (no es un fallo del JAR): revisa la instalación "
     "de Java y la memoria disponible."),
    ("error occurred during initialization",
     "La JVM falló al inicializarse (no es un fallo del JAR): revisa la "
     "instalación de Java."),
    ("a jni error has occurred",
     "La JVM no pudo cargar la clase runner (error de JNI); suele indicar una "
     "versión de Java incompatible con el JAR."),
)


def norm_path(path) -> str:
    """Ruta absoluta normalizada; expande ``~`` antes de ``abspath``."""
    return os.path.normpath(os.path.abspath(os.path.expanduser(str(path))))


def file_storage_mode(file_widget_class, name="GetFile"):
    """Enum de `QgsFileWidget.StorageMode` para PyQt5 (plano) y PyQt6 (scoped).

    Recibe la clase (no la importa) para que este módulo siga sin depender de
    Qt. `file_widget_class` es `QgsFileWidget`; `name`, el miembro del enum.
    """
    holder = getattr(file_widget_class, "StorageMode", None)
    return (getattr(holder, name) if holder is not None
            else getattr(file_widget_class, name))


def runner_class_entry(mainclass) -> str:
    """Entrada del ZIP de una clase Java (``a.b.C`` → ``a/b/C.class``).

    Acepta también notación con ``/`` y no toca ``$`` (clases internas). Una
    clase vacía devuelve ``""``: no hay nada que buscar.
    """
    name = (str(mainclass) if mainclass is not None else "").strip()
    if not name:
        return ""
    name = name.replace("/", ".").strip(".")
    if not name:
        return ""
    return name.replace(".", "/") + ".class"


def check_jar_static(jar_path, mainclass) -> str:
    """Comprueba el JAR sin lanzar Java. Devuelve ``""`` si es utilizable.

    Los errores incluyen las instrucciones de `matsim-example-project` para
    que el usuario sepa cómo obtener un JAR válido sin salir del diálogo.
    """
    text = (str(jar_path) if jar_path is not None else "").strip()
    if not text:
        return ("Selecciona el JAR del motor MATSim.\n"
                + MATSIM_JAR_INSTRUCTIONS)
    path = norm_path(text)
    if not os.path.isfile(path):
        return (f"El JAR del motor no existe: {path}\n"
                + MATSIM_JAR_INSTRUCTIONS)
    if not zipfile.is_zipfile(path):
        return (f"'{path}' no es un JAR válido (no es un archivo ZIP).\n"
                + MATSIM_JAR_INSTRUCTIONS)
    entry = runner_class_entry(mainclass)
    if not entry:
        return "La clase runner no puede estar vacía para comprobar el JAR."
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
    except (OSError, zipfile.BadZipFile):
        return (f"'{path}' no se pudo leer como ZIP (JAR corrupto).\n"
                + MATSIM_JAR_INSTRUCTIONS)
    if entries_contain(names, entry):
        return ""
    return (f"El JAR no contiene la clase runner '{mainclass}' "
            f"(se buscó '{entry}'). Revisa «Clase runner» o genera el JAR "
            "con matsim-example-project.\n" + MATSIM_JAR_INSTRUCTIONS)


def entries_contain(names, entry: str) -> bool:
    """True si el listado del ZIP incluye la entrada (tolera ``./`` previo)."""
    target = str(entry).lstrip("./")
    return any(str(name).lstrip("./") == target for name in names)


def jar_check_command(java, jar, mainclass) -> list[str]:
    """argv de la verificación en vivo, igual que `runner.build_command`:
    ``java -cp <jar> <mainclass> --help``.

    Con ``-cp`` no importa el ``Main-Class`` del manifiesto: los JAR finos y
    los contenedores como eqasim se verifican por su clase runner, que ya se
    comprobó dentro del ZIP.
    """
    return [str(java or "").strip(), "-cp", str(jar or "").strip(),
            str(mainclass or "").strip(), "--help"]


def _tail(output, limit: int = 400) -> str:
    """Última línea útil de la salida, recortada para un QLabel."""
    lines = [line.strip() for line in str(output or "").splitlines()
             if line.strip()]
    text = " ".join(lines[-3:])
    return text if len(text) <= limit else text[-limit:]


def _with_tail(message, output) -> str:
    tail = _tail(output)
    return message + (f" Salida: {tail}" if tail else "")


def interpret_jar_check(exit_code, output,
                        exit_status: int = EXIT_NORMAL) -> tuple[bool, str]:
    """Traduce ``java -cp <jar> <mainclass> --help`` a (válido, mensaje).

    Decisión por señales positivas, nunca por ausencia de substrings:

    * ``exit_status`` anómalo (``QProcess.CrashExit``) → inválido: el proceso
      no terminó, así que no se demostró nada.
    * ``exit != 0`` con un error del launcher/JVM (marcador conocido o una
      línea que empiece por ``Error:``) → inválido con el motivo real.
    * ``exit != 0`` sin esas señales → válido: la JVM cargó la clase runner y
      MATSim abortó por tratar ``--help`` como ruta de config.
    * ``exit == 0`` → válido.
    """
    text = str(output or "")
    if int(exit_status) != EXIT_NORMAL:
        return False, _with_tail(
            "La comprobación no terminó: el proceso de Java se cerró de forma "
            "anómala (crash), así que el JAR no se verificó.", text)
    code = int(exit_code)
    if code != 0:
        lowered = text.lower()
        for marker, message in _JVM_FAILURES:
            if marker in lowered:
                return False, _with_tail(message, text)
        for line in text.splitlines():
            if line.strip().startswith(_LAUNCHER_ERROR_PREFIX):
                return False, _with_tail(
                    "El launcher de Java informó de un error; el JAR no se "
                    "pudo cargar.", text)
        return True, _with_tail(
            f"La JVM cargó la clase runner y terminó con código {code} al "
            "ejecutar --help (habitual en MATSim).", text)
    return True, ("JAR verificado: la JVM cargó la clase runner y terminó "
                  "sin error.")


def toolchain_summary(config: RunConfig) -> str:
    """Resumen legible del motor guardado (para el asistente)."""
    return "\n".join((
        f"Java: {config.java or UNSET}",
        f"JAR: {config.jar or UNSET}",
        f"Clase runner: {config.mainclass or UNSET}",
        f"Memoria: {int(config.memory_gb)} GB",
    ))


# ---------------------------------------------------------------- Eqasim


@dataclass(frozen=True)
class EqasimOutputs:
    """Resultado que el pipeline de Eqasim dejó en la carpeta de salida.

    ``config_xml`` y ``jar`` son rutas completas (``""`` si faltan). ``jars``
    conserva TODOS los .jar de primer nivel; con varios, ``jar`` es la
    preferencia (nombre con ``run``) y ``jar_ambiguous`` queda a ``True`` para
    que la UI avise con la lista. ``mainclass`` es el ``Main-Class`` del
    manifiesto del jar elegido (``""`` si no lo declara).
    """

    out_dir: str
    config_xml: str = ""
    jars: tuple[str, ...] = ()
    jar: str = ""
    mainclass: str = ""
    jar_ambiguous: bool = False

    @property
    def has_config(self) -> bool:
        return bool(self.config_xml)

    @property
    def has_jar(self) -> bool:
        return bool(self.jar)


def _scan_command(command, posix=None) -> tuple[list[str], str]:
    """Parte el comando en tokens y devuelve ``(argv, comilla_sin_cerrar)``.

    Las comillas son *toggles* también a mitad de token — ``--project="C:\\Mi
    Repo"`` es UN argumento — y no quedan en el token resultante. En Windows
    la barra invertida es literal (rutas ``C:\\ruta``); en POSIX se admite el
    escape básico de la propia comilla y de ``\\`` fuera de comillas simples
    (``posix`` se puede forzar para probar ambos modos en cualquier sistema).
    """
    text = str(command) if command is not None else ""
    use_posix = os.name != "nt" if posix is None else bool(posix)
    argv = []
    token = []
    started = False
    quote = ""
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if quote:
            if (use_posix and quote == '"' and char == "\\"
                    and index + 1 < length and text[index + 1] in '"\\'):
                token.append(text[index + 1])
                index += 2
                continue
            if char == quote:
                quote = ""
            else:
                token.append(char)
            index += 1
            continue
        if char in "\"'":
            quote = char
            started = True
        elif char.isspace():
            if started:
                argv.append("".join(token))
                token = []
                started = False
        elif (use_posix and char == "\\" and index + 1 < length
              and text[index + 1] in "\"'\\"):
            token.append(text[index + 1])
            started = True
            index += 1
        else:
            token.append(char)
            started = True
        index += 1
    if quote:
        return [], quote
    if started:
        argv.append("".join(token))
    return [item for item in argv if item.strip()], ""


def split_command(command, posix=None) -> list[str]:
    """argv de un comando libre, respetando comillas a mitad de token.

    ``shlex`` (POSIX) se come las barras de ``C:\\ruta`` y (no POSIX) deja las
    comillas puestas y no agrupa ``--project="C:\\Mi Repo"``: por eso el
    comando se parte con `_scan_command`. Devuelve ``[]`` si hay una comilla
    sin cerrar (`unclosed_quote` da la causa exacta).
    """
    return _scan_command(command, posix)[0]


def unclosed_quote(command, posix=None) -> str:
    """Comilla (``"`` o ``'``) que quedó abierta (``""`` si está bien).

    Permite que la validación distinga «no tiene programa» de «comillas sin
    cerrar», que hoy acabarían en el mismo error genérico.
    """
    return _scan_command(command, posix)[1]


def validate_eqasim_inputs(directory, command, out_dir) -> str:
    """Primer error accionable de la configuración del lanzador (``""`` = ok).

    El plugin es agnóstico: no exige ``config.yml`` ni un nombre de comando
    concreto. La carpeta de salida puede no existir todavía (el pipeline
    puede crearla), pero si existe debe ser una carpeta.
    """
    text = str(directory) if directory is not None else ""
    if not text.strip():
        return ("Elige la carpeta del repositorio de Eqasim (donde está "
                "config.yml).")
    path = norm_path(text)
    if not os.path.exists(path):
        return f"La carpeta de Eqasim no existe: {path}"
    if not os.path.isdir(path):
        return f"La ruta de Eqasim no es una carpeta: {path}"
    if not str(command).strip():
        return ("Escribe el comando de Eqasim (p. ej. "
                f"`{DEFAULT_EQASIM_COMMAND}`).")
    quote = unclosed_quote(command)
    if quote:
        return (f"El comando de Eqasim tiene una comilla sin cerrar ({quote}): "
                "ciérrala (p. ej. --project=\"C:\\Mi Repo\").")
    if not split_command(command):
        return "El comando de Eqasim no es válido: no tiene programa."
    out_text = str(out_dir) if out_dir is not None else ""
    if not out_text.strip():
        return ("Elige la carpeta de salida donde tu pipeline dejará "
                "config.xml y el .jar.")
    out_path = norm_path(out_text)
    if os.path.exists(out_path) and not os.path.isdir(out_path):
        return f"La carpeta de salida no es una carpeta: {out_path}"
    return ""


def stored_eqasim_dir(settings) -> str:
    """Carpeta del repositorio de Eqasim guardada (``""`` si falta)."""
    value = settings.value(KEY_EQASIM_DIR, "", type=str)
    return str(value).strip() if value else ""


def stored_eqasim_command(settings) -> str:
    """Comando de Eqasim guardado, o `DEFAULT_EQASIM_COMMAND` si está vacío."""
    value = settings.value(KEY_EQASIM_COMMAND, "", type=str)
    text = str(value).strip() if value else ""
    return text or DEFAULT_EQASIM_COMMAND


def save_eqasim_settings(settings, directory, command) -> tuple[str, str]:
    """Persiste carpeta y comando de Eqasim; devuelve ``(dir, comando)``.

    La carpeta se normaliza como el resto de rutas del plugin; el comando se
    guarda tal cual lo escribió el usuario (vacío = el default al releer).
    """
    text = str(directory) if directory is not None else ""
    saved_dir = norm_path(text.strip()) if text.strip() else ""
    saved_command = str(command).strip() if command is not None else ""
    settings.setValue(KEY_EQASIM_DIR, saved_dir)
    settings.setValue(KEY_EQASIM_COMMAND, saved_command)
    return saved_dir, saved_command


def stored_eqasim_uv(settings) -> str:
    """Ruta opcional del ejecutable de `uv` guardada (``""`` si falta).

    Expande ``~`` al leer (un valor editado a mano en el perfil puede venir
    con atajo de usuario).
    """
    value = settings.value(KEY_EQASIM_UV, "", type=str)
    text = str(value).strip() if value else ""
    return norm_path(text) if text else ""


def save_eqasim_uv(settings, path) -> str:
    """Persiste la ruta opcional de `uv` y devuelve lo guardado.

    Vacío es válido: significa «resuélvelo tú» (PATH y rutas típicas). Solo se
    toca `KEY_EQASIM_UV`, así el asistente y el diálogo de lanzamiento pueden
    persistir sus campos sin pisarse.
    """
    text = str(path) if path is not None else ""
    saved = norm_path(text.strip()) if text.strip() else ""
    settings.setValue(KEY_EQASIM_UV, saved)
    return saved


# ------------------------------------------------------ resolución de `uv`

#: Nombres con los que el comando puede arrancar `uv` (Windows añade `.exe`).
UV_EXECUTABLE_NAMES = ("uv", "uv.exe")

#: Variables que QGIS exporta de SU Python y que NO deben heredar los procesos
#: de Eqasim: `uv run` lanzaría el Python del venv con el PYTHONHOME de QGIS y
#: cargaría módulos de la instalación de QGIS → ``ImportError: SRE module
#: mismatch``. Solo estas dos: el resto del entorno se hereda como siempre.
PYTHON_ENV_KEYS_TO_STRIP = ("PYTHONHOME", "PYTHONPATH")


def _env(env) -> dict:
    """Entorno inyectable desde los tests (por defecto el del proceso)."""
    return os.environ if env is None else env


def _path_value(environment) -> str:
    """PATH del entorno, tolerando la capitalización de Windows."""
    return environment.get("PATH") or environment.get("Path") or ""


def _uv_exe_name() -> str:
    """Nombre del ejecutable de `uv` según la plataforma."""
    return "uv.exe" if os.name == "nt" else "uv"


def uv_search_dirs(env=None) -> list[str]:
    """Carpetas típicas del ejecutable `uv`, en orden de prioridad, sin duplicar.

    ``%USERPROFILE%\\.local\\bin`` (o ``~/.local/bin``) es donde instala el
    instalador oficial de astral; ``%APPDATA%\\uv\\bin`` otros instaladores;
    el ``Scripts`` del Python activo (base y de usuario) es donde deja el
    binario ``pip install uv``; y ``~/.cargo/bin`` la instalación desde Rust.

    Los ``Scripts`` viajan por `sysconfig` (el del intérprete REAL) y solo se
    consultan con ``env=None``: con env inyectado (tests) no se resuelven
    rutas de la máquina — hermetismo.
    """
    environment = _env(env)
    directories = []
    home = (environment.get("USERPROFILE")
            or environment.get("HOME") or "").strip()
    if home:
        directories.append(os.path.join(home, ".local", "bin"))
    if os.name == "nt":
        appdata = (environment.get("APPDATA") or "").strip()
        if appdata:
            directories.append(os.path.join(appdata, "uv", "bin"))
    if env is None:
        for scheme in (None, f"{os.name}_user"):
            try:
                scripts = (sysconfig.get_path("scripts") if scheme is None
                           else sysconfig.get_path("scripts", scheme))
            except (KeyError, ValueError):
                continue  # esquema ausente: se sigue con los demás
            if scripts:
                directories.append(scripts)
    if home:
        directories.append(os.path.join(home, ".cargo", "bin"))
    seen = set()
    unique = []
    for directory in directories:
        norm = os.path.normcase(os.path.normpath(directory))
        if norm not in seen:
            seen.add(norm)
            unique.append(directory)
    return unique


def _uv_searchable(path: str) -> bool:
    """El candidato existe y (en POSIX) tiene permiso de ejecución."""
    return os.path.isfile(path) and os.access(path, os.X_OK)


def find_uv(explicit=None, env=None) -> str | None:
    """Localiza el ejecutable de `uv` (explícito → PATH → rutas típicas).

    Una ruta explícita es del usuario: si no apunta a un archivo devuelve
    ``None`` y NO cae en silencio a otra instalación (mismo contrato que
    ``matsimkit.osm_import.find_netconvert``), para que el error diga qué ruta
    configuró y ya no existe. Sin ruta explícita se busca ``uv``/``uv.exe`` en
    el PATH y después en `uv_search_dirs` (que cubre también el ``Scripts``
    de ``pip install uv``).
    """
    candidate = str(explicit).strip() if explicit is not None else ""
    if candidate:
        path = norm_path(candidate)
        return path if os.path.isfile(path) else None
    environment = _env(env)
    path_value = _path_value(environment)
    for name in UV_EXECUTABLE_NAMES:
        found = shutil.which(name, path=path_value)
        if found:
            return norm_path(found)
    name = _uv_exe_name()
    for directory in uv_search_dirs(environment):
        path = os.path.join(directory, name)
        if _uv_searchable(path):
            return norm_path(path)
    return None


def uv_missing_message(program: str) -> str:
    """Error accionable cuando el comando necesita `uv` y no se encontró.

    Fuente única del texto: lo usa `resolve_eqasim_argv` y lo muestra el
    lanzador de Eqasim, con las tres salidas posibles (instalarlo, ponerlo en
    el PATH o indicar la ruta en el asistente).
    """
    name = str(program or "").strip()
    hint = ""
    if name and name.lower() not in UV_EXECUTABLE_NAMES:
        hint = f" (el comando arranca con «{name}»)"
    return (
        "No se encontró el ejecutable 'uv'" + hint + ". Instálalo con el "
        "instalador oficial de astral "
        "(https://docs.astral.sh/uv/getting-started/installation/) o "
        "`pip install uv`, añádelo al PATH, o configura su ruta en "
        "«Configurar herramientas…» (sección Eqasim).")


def resolve_eqasim_argv(argv, uv_exe=None, env=None) -> tuple[list[str], str]:
    """Sustituye el `uv` del comando por su ruta absoluta resuelta.

    Devuelve ``(argv, error)``. Si el comando no arranca con `uv`/`uv.exe` no
    se toca (el plugin es un lanzador genérico y no impone programa). Cuando
    sí lo necesita y no se encuentra, ``argv`` vuelve intacto y ``error``
    explica qué hacer; una ruta explícita configurada que ya no existe se
    nombra en el error, que es más útil que el genérico.
    """
    items = [str(item) for item in (argv or [])]
    if not items:
        return items, ""
    program = items[0]
    if os.path.basename(program).lower() not in UV_EXECUTABLE_NAMES:
        return items, ""
    if os.path.isabs(program):
        # Ruta del usuario DENTRO del comando: se respeta si existe (Windows
        # añade .exe al lanzar) y si no, error nombrándola — nunca se sustituye
        # por otra instalación sin avisar.
        if os.path.isfile(program) or (
                os.name == "nt" and os.path.isfile(program + ".exe")):
            return items, ""
        return items, (f"El comando usa una ruta de uv que no existe: "
                       f"{program}.")
    resolved = find_uv(uv_exe or None, env)
    if resolved:
        return [resolved] + items[1:], ""
    explicit = str(uv_exe).strip() if uv_exe is not None else ""
    if explicit:
        return items, (
            f"La ruta de uv configurada no existe: {norm_path(explicit)}. "
            "Corrígela o bórrala en «Configurar herramientas…» (sección "
            "Eqasim) para que se busque en el PATH.")
    return items, uv_missing_message(program)


def _manifest_attributes(text) -> dict[str, str]:
    """Atributos del manifiesto JAR (nombre en minúsculas; une continuaciones).

    El formato Java permite líneas de continuación que empiezan por un espacio;
    ``Main-Class`` puede venir partido. La primera sección (atributos
    principales) es la que interesa: tras una línea en blanco se ignora.
    """
    attributes = {}
    current = None
    for line in str(text or "").splitlines():
        if line.startswith(" "):
            if current is not None:
                attributes[current] += line[1:]
            continue
        if not line.strip():
            current = None
            continue
        name, separator, value = line.partition(":")
        if not separator:
            continue
        current = name.strip().lower()
        attributes[current] = value.strip()
    return attributes


def jar_main_class(jar_path) -> str:
    """``Main-Class`` declarada en el manifiesto del JAR (``""`` si no hay).

    Los .jar que genera synpp/eqasim suelen declarar su runner; el plugin la
    usa para `KEY_MAIN_CLASS`. Un JAR ilegible o sin manifiesto no es un error
    aquí: la UI avisa de que la clase runner puede necesitar ajuste.
    """
    text = str(jar_path) if jar_path is not None else ""
    if not text.strip():
        return ""
    try:
        with zipfile.ZipFile(norm_path(text)) as archive:
            raw = archive.read("META-INF/MANIFEST.MF")
    except (OSError, KeyError, EOFError, RuntimeError, NotImplementedError,
            ValueError, zipfile.BadZipFile, zipfile.LargeZipFile):
        # RuntimeError: ZIP cifrado (pide contraseña); NotImplementedError:
        # compresión no soportada por la stdlib; LargeZipFile: ZIP64. Un jar
        # ilegible no es fatal aquí: la UI avisa de la clase runner.
        return ""
    try:
        decoded = raw.decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - manifiesto corrupto no es fatal
        return ""
    return _manifest_attributes(decoded).get("main-class", "").strip()


def _choose_jar(jars) -> tuple[str, bool]:
    """Elige el .jar del escenario: ``(ruta, ¿ambiguo?)``.

    Con varios, la preferencia es un nombre que contenga ``run`` (los
    ``*_run.jar`` de synpp); si ninguno lo contiene, el primero ordenado.
    """
    ordered = tuple(sorted(jars, key=lambda path: os.path.basename(path).lower()))
    if not ordered:
        return "", False
    if len(ordered) == 1:
        return ordered[0], False
    preferred = [path for path in ordered
                 if "run" in os.path.basename(path).lower()]
    return (preferred[0] if preferred else ordered[0]), True


def detect_eqasim_outputs(folder) -> EqasimOutputs:
    """Detecta ``config.xml`` y los ``.jar`` de primer nivel de ``folder``.

    Es agnóstico al pipeline: solo busca esos dos artefactos donde el usuario
    dijo que su comando los deja. No toca Qt ni QgsProject (se puede probar
    con pytest estándar).
    """
    text = str(folder) if folder is not None else ""
    base = norm_path(text) if text.strip() else ""
    if not base or not os.path.isdir(base):
        return EqasimOutputs(out_dir=base)
    config = os.path.join(base, "config.xml")
    config_xml = config if os.path.isfile(config) else ""
    jars = tuple(
        os.path.join(base, name) for name in os.listdir(base)
        if name.lower().endswith(".jar")
        and os.path.isfile(os.path.join(base, name)))
    jar, ambiguous = _choose_jar(jars)
    return EqasimOutputs(
        out_dir=base,
        config_xml=config_xml,
        jars=tuple(sorted(jars, key=lambda path: os.path.basename(path).lower())),
        jar=jar,
        mainclass=jar_main_class(jar) if jar else "",
        jar_ambiguous=ambiguous)


def missing_eqasim_config_message(outputs: EqasimOutputs) -> str:
    """Fallo previsto cuando el comando terminó pero no hay ``config.xml``."""
    return (
        f"El comando terminó, pero no se encontró 'config.xml' en "
        f"'{outputs.out_dir}'. El plugin solo busca el resultado en esa "
        "carpeta: revisa el log y haz que tu pipeline deje allí config.xml "
        "(y el .jar del escenario).")


def stored_pt2matsim_jar(settings) -> str:
    """JAR de pt2matsim guardado en el perfil (o ``""``)."""
    value = settings.value(KEY_OSM_JAR, "", type=str)
    return str(value).strip() if value else ""


def stored_pt2matsim_java(settings) -> str:
    """Java de pt2matsim guardado en el perfil (o ``""``)."""
    value = settings.value(KEY_OSM_JAVA, "", type=str)
    return str(value).strip() if value else ""


def save_pt2matsim_jar(settings, jar) -> str:
    """Persiste el JAR de pt2matsim bajo `KEY_OSM_JAR` y devuelve lo guardado.

    Expande ``~`` y normaliza la ruta al guardar: la comprobación estática, el
    ajuste y la ejecución ven así exactamente la misma ruta.
    """
    text = (str(jar) if jar is not None else "").strip()
    saved = norm_path(text) if text else ""
    settings.setValue(KEY_OSM_JAR, saved)
    return saved


def qgis_python_interpreter() -> str:
    """Ruta del intérprete Python que ejecuta QGIS.

    En Windows ``sys.executable`` es el lanzador de QGIS
    (``...\\bin\\qgis-ltr-bin.exe``), no un Python: usarlo volvería a abrir
    QGIS en vez de ejecutar pip. El intérprete real vive bajo ``sys.prefix``
    (``...\\apps\\Python3x``) como ``python.exe``. En POSIX ``sys.executable``
    ya es el intérprete. Si en Windows no existe ``python.exe`` en
    ``sys.prefix``, se cae a ``sys.executable`` (comportamiento documentado).
    """
    if os.name == "nt":
        candidate = os.path.join(str(sys.prefix), "python.exe")
        if os.path.isfile(candidate):
            return candidate
    return sys.executable


def pip_install_command(spec=SIMWRAPPER_PACKAGE) -> list[str]:
    """argv de la instalación: el pip del MISMO Python que ejecuta QGIS.

    ``spec`` es el argumento de ``pip install``: una cadena
    (``simwrapper``/``osmnx``/``eclipse-sumo``) o una secuencia de paquetes
    (``MATSIMKIT_INSTALL_SPECS``), que se pasan tal cual, uno por argumento.
    """
    items = [str(spec)] if isinstance(spec, str) else [str(item) for item in spec]
    return [qgis_python_interpreter(), "-m", "pip", "install", *items]


def package_available(name) -> bool:
    """True si el paquete `name` es importable en este Python.

    Invalida las cachés de importlib ANTES de buscar el módulo: tras un
    ``pip install`` en caliente (o un intento fallido), ``find_spec`` puede
    seguir viendo el estado anterior. Por eso la re-verificación posterior a
    la instalación pasa por esta misma función.
    """
    importlib.invalidate_caches()
    try:
        return importlib.util.find_spec(str(name)) is not None
    except (ImportError, ValueError):
        return False


def package_version(name) -> str:
    """Versión instalada de `name` (``""`` si falta o es ilegible).

    'Instalado a medias' (metadatos ausentes aunque `find_spec` lo vea) no es
    un error: la sección muestra «Instalado» sin versión. Cualquier otra
    excepción de la lectura de metadatos (``UnicodeDecodeError``/``OSError``
    por un ``METADATA`` corrupto, p. ej.) también devuelve ``""``: esta
    función corre al abrir el asistente y nunca debe abortar QGIS.
    """
    try:
        return str(importlib.metadata.version(str(name)))
    except Exception:  # noqa: BLE001 - metadatos corruptos no tumban QGIS
        return ""


def package_state(available, version="",
                  not_installed_text=SIMWRAPPER_NOT_INSTALLED) -> str:
    """Texto de estado de una sección pip (``not_installed_text`` si falta)."""
    if not available:
        return not_installed_text
    return f"Instalado (versión {version})" if version else "Instalado"


def simwrapper_available() -> bool:
    """True si el paquete `simwrapper` es importable en este Python."""
    return package_available(SIMWRAPPER_PACKAGE)


def simwrapper_version() -> str:
    """Versión instalada de `simwrapper` (``""`` si falta o es ilegible)."""
    return package_version(SIMWRAPPER_PACKAGE)


def simwrapper_state(available: bool, version: str = "") -> str:
    """Texto de estado de la sección SimWrapper."""
    return package_state(available, version, SIMWRAPPER_NOT_INSTALLED)


def osmnx_available() -> bool:
    """True si el paquete `osmnx` es importable en este Python."""
    return package_available(OSMNX_PACKAGE)


def osmnx_version() -> str:
    """Versión instalada de `osmnx` (``""`` si falta o es ilegible)."""
    return package_version(OSMNX_PACKAGE)


def osmnx_state(available: bool, version: str = "") -> str:
    """Texto de estado de la sección OSMnx."""
    return package_state(available, version, OSMNX_NOT_INSTALLED)


def matsimkit_available() -> bool:
    """True si el núcleo `matsimkit` es importable en este Python."""
    return package_available(MATSIMKIT_PACKAGE)


def matsimkit_version() -> str:
    """Versión instalada de `matsimkit` (``""`` si falta o es ilegible)."""
    return package_version(MATSIMKIT_PACKAGE)


def matsimkit_state(available: bool, version: str = "") -> str:
    """Texto de estado de la sección matsimkit."""
    return package_state(available, version, MATSIMKIT_NOT_INSTALLED)


def interpret_pip_result(exit_code, output, exit_status,
                         package_label: str = "SimWrapper",
                         manual_spec: str = "") -> tuple[bool, str]:
    """Traduce el resultado de ``pip install <paquete>`` a (éxito, mensaje).

    Misma convención que `interpret_jar_check` (código, salida, estado).
    ``package_label`` es el nombre que aparece en los textos de fallo; el
    mensaje de éxito es genérico (quien lo llama decide el post-instalación).
    ``manual_spec`` es el spec pip que sugieren los mensajes «ejecuta a mano»
    (timeout y permisos): por defecto ``package_label`` en minúsculas; el
    asistente pasa el texto real (``matsimkit lxml zstandard``) para que el
    comando copiado instale lo mismo que el botón.

    * timeout (``EXIT_TIMEOUT`` en cualquiera de los dos valores) → mensaje
      diferenciado: pip no falló, simplemente no terminó a tiempo.
    * ``exit_status`` anómalo (``QProcess.CrashExit``) → inválido.
    * ``exit_code != 0`` → inválido, con la causa típica que delate la salida
      (permisos o red). El ``--user`` SOLO se sugiere si parece un problema de
      permisos; el comando ejecutado no lo inyecta.
    * ``exit_code == 0`` → éxito.
    """
    text = str(output or "")
    label = str(package_label or "SimWrapper")
    spec = str(manual_spec or "").strip() or label.lower()
    if int(exit_status) == EXIT_TIMEOUT or int(exit_code) == EXIT_TIMEOUT:
        return False, (
            "Tiempo de espera agotado: pip no terminó en el plazo previsto "
            "(la red puede ir lenta o PyPI no responde). No es un fallo de "
            "instalación: vuelve a intentarlo o ejecuta a mano "
            f"`python -m pip install {spec}`.")
    if int(exit_status) != EXIT_NORMAL:
        return False, _with_tail(
            "La instalación no terminó: el proceso de pip se cerró de forma "
            "anómala (crash), así que no se puede confirmar que "
            f"{label} quedara instalado. Vuelve a intentarlo.", text)
    code = int(exit_code)
    if code == 0:
        return True, "pip terminó correctamente (código 0)."
    base = f"La instalación de {label} falló (pip terminó con código {code})."
    lowered = text.lower()
    if any(marker in lowered for marker in _PIP_PERMISSION_MARKERS):
        return False, _with_tail(
            base + " pip no pudo escribir en el Python de QGIS (permisos): en "
            f"Linux/macOS prueba `python -m pip install --user {spec}`; en "
            "Windows, abre QGIS con una cuenta que pueda escribir en su "
            "carpeta de Python.", text)
    if any(marker in lowered for marker in _PIP_NETWORK_MARKERS):
        return False, _with_tail(
            base + " parece que PyPI no es accesible: revisa la conexión a "
            "internet (o el proxy) y vuelve a intentarlo.", text)
    return False, _with_tail(
        base + " Causas típicas: sin conexión a internet o el Python de QGIS "
        "no permite instalar paquetes. Revisa la salida del registro.", text)


__all__ = [
    "DEFAULT_EQASIM_COMMAND",
    "EQASIM_NOTE",
    "EXIT_CRASH",
    "EXIT_NORMAL",
    "EXIT_TIMEOUT",
    "EqasimOutputs",
    "JAR_FILTER",
    "MATSIM_EXAMPLE_JAR_NAME",
    "MATSIM_EXAMPLE_REPO",
    "MATSIM_JAR_INSTRUCTIONS",
    "KEY_EQASIM_COMMAND",
    "KEY_EQASIM_DIR",
    "KEY_EQASIM_UV",
    "KEY_OSM_JAR",
    "KEY_OSM_JAVA",
    "KEY_OSM_NETCONVERT",
    "MATSIMKIT_INSTALL_SPECS",
    "MATSIMKIT_INSTALL_TEXT",
    "MATSIMKIT_NOTE",
    "MATSIMKIT_NOT_INSTALLED",
    "MATSIMKIT_PACKAGE",
    "NETCONVERT_CORE_MISSING",
    "NETCONVERT_NOT_FOUND",
    "OSMNX_NOTE",
    "OSMNX_NOT_INSTALLED",
    "OSMNX_PACKAGE",
    "PYTHON_ENV_KEYS_TO_STRIP",
    "SIMWRAPPER_EXTERNAL_NOTE",
    "SIMWRAPPER_NOT_INSTALLED",
    "SIMWRAPPER_PACKAGE",
    "SUMO_NOTE",
    "SUMO_PACKAGE",
    "UNSET",
    "UV_EXECUTABLE_NAMES",
    "uv_search_dirs",
    "check_jar_static",
    "detect_eqasim_outputs",
    "entries_contain",
    "file_storage_mode",
    "find_uv",
    "interpret_jar_check",
    "interpret_pip_result",
    "jar_check_command",
    "jar_main_class",
    "matsimkit_available",
    "matsimkit_state",
    "matsimkit_version",
    "missing_eqasim_config_message",
    "norm_path",
    "osmnx_available",
    "osmnx_state",
    "osmnx_version",
    "package_available",
    "package_state",
    "package_version",
    "pip_install_command",
    "qgis_python_interpreter",
    "resolve_eqasim_argv",
    "runner_class_entry",
    "save_eqasim_settings",
    "save_eqasim_uv",
    "save_pt2matsim_jar",
    "simwrapper_available",
    "simwrapper_state",
    "simwrapper_version",
    "split_command",
    "stored_eqasim_command",
    "stored_eqasim_dir",
    "stored_eqasim_uv",
    "stored_pt2matsim_jar",
    "stored_pt2matsim_java",
    "toolchain_summary",
    "unclosed_quote",
    "uv_missing_message",
    "validate_eqasim_inputs",
]
