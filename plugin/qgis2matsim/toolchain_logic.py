"""Lógica pura del asistente de herramientas (Hitos 7 y 8).

Sin Qt ni PyQGIS a propósito: la verificación del JAR del motor, los textos de
instalación, los patrones de los widgets de ruta, la persistencia y la
detección/instalación del paquete pip `simwrapper` comparten sitio con
`run_logic`/`runner`, pero se pueden probar con pytest estándar.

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
import sys
import zipfile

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

#: Aclaración OBLIGATORIA de la sección: el paquete es para uso externo; el
#: plugin abre la salida con su propio servidor HTTP en loopback.
SIMWRAPPER_EXTERNAL_NOTE = (
    "El paquete es para uso externo (consola/scripts). El plugin usa su propio "
    "servidor HTTP para abrir la salida en SimWrapper; esta instalación no es "
    "necesaria para esa función.")

#: Estado cuando `find_spec` no encuentra el paquete.
SIMWRAPPER_NOT_INSTALLED = "No está instalado en el Python de QGIS."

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


def pip_install_command() -> list[str]:
    """argv de la instalación: el pip del MISMO Python que ejecuta QGIS."""
    return [qgis_python_interpreter(), "-m", "pip", "install",
            SIMWRAPPER_PACKAGE]


def simwrapper_available() -> bool:
    """True si el paquete `simwrapper` es importable en este Python.

    Invalida las cachés de importlib ANTES de buscar el módulo: tras un
    ``pip install`` en caliente (o un intento fallido), ``find_spec`` puede
    seguir viendo el estado anterior. Por eso la re-verificación posterior a
    la instalación pasa por esta misma función.
    """
    importlib.invalidate_caches()
    try:
        return importlib.util.find_spec(SIMWRAPPER_PACKAGE) is not None
    except (ImportError, ValueError):
        return False


def simwrapper_version() -> str:
    """Versión instalada de `simwrapper` (``""`` si falta o es ilegible).

    'Instalado a medias' (metadatos ausentes aunque `find_spec` lo vea) no es
    un error: la sección muestra «Instalado» sin versión. Cualquier otra
    excepción de la lectura de metadatos (``UnicodeDecodeError``/``OSError``
    por un ``METADATA`` corrupto, p. ej.) también devuelve ``""``: esta
    función corre al abrir el asistente y nunca debe abortar QGIS.
    """
    try:
        return str(importlib.metadata.version(SIMWRAPPER_PACKAGE))
    except Exception:  # noqa: BLE001 - metadatos corruptos no tumban QGIS
        return ""


def simwrapper_state(available: bool, version: str = "") -> str:
    """Texto de estado de la sección SimWrapper."""
    if not available:
        return SIMWRAPPER_NOT_INSTALLED
    return f"Instalado (versión {version})" if version else "Instalado"


def interpret_pip_result(exit_code, output,
                         exit_status) -> tuple[bool, str]:
    """Traduce el resultado de ``pip install simwrapper`` a (éxito, mensaje).

    Misma convención que `interpret_jar_check` (código, salida, estado).

    * timeout (``EXIT_TIMEOUT`` en cualquiera de los dos valores) → mensaje
      diferenciado: pip no falló, simplemente no terminó a tiempo.
    * ``exit_status`` anómalo (``QProcess.CrashExit``) → inválido.
    * ``exit_code != 0`` → inválido, con la causa típica que delate la salida
      (permisos o red). El ``--user`` SOLO se sugiere si parece un problema de
      permisos; el comando ejecutado no lo inyecta.
    * ``exit_code == 0`` → éxito.
    """
    text = str(output or "")
    if int(exit_status) == EXIT_TIMEOUT or int(exit_code) == EXIT_TIMEOUT:
        return False, (
            "Tiempo de espera agotado: pip no terminó en el plazo previsto "
            "(la red puede ir lenta o PyPI no responde). No es un fallo de "
            "instalación: vuelve a intentarlo o ejecuta a mano "
            "`python -m pip install simwrapper`.")
    if int(exit_status) != EXIT_NORMAL:
        return False, _with_tail(
            "La instalación no terminó: el proceso de pip se cerró de forma "
            "anómala (crash), así que no se puede confirmar que SimWrapper "
            "quedara instalado. Vuelve a intentarlo.", text)
    code = int(exit_code)
    if code == 0:
        return True, "pip terminó correctamente (código 0)."
    base = f"La instalación de SimWrapper falló (pip terminó con código {code})."
    lowered = text.lower()
    if any(marker in lowered for marker in _PIP_PERMISSION_MARKERS):
        return False, _with_tail(
            base + " pip no pudo escribir en el Python de QGIS (permisos): en "
            "Linux/macOS prueba `python -m pip install --user simwrapper`; en "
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
    "EXIT_CRASH",
    "EXIT_NORMAL",
    "EXIT_TIMEOUT",
    "JAR_FILTER",
    "MATSIM_EXAMPLE_JAR_NAME",
    "MATSIM_EXAMPLE_REPO",
    "MATSIM_JAR_INSTRUCTIONS",
    "KEY_OSM_JAR",
    "KEY_OSM_JAVA",
    "SIMWRAPPER_EXTERNAL_NOTE",
    "SIMWRAPPER_NOT_INSTALLED",
    "SIMWRAPPER_PACKAGE",
    "UNSET",
    "check_jar_static",
    "entries_contain",
    "file_storage_mode",
    "interpret_jar_check",
    "interpret_pip_result",
    "jar_check_command",
    "norm_path",
    "pip_install_command",
    "qgis_python_interpreter",
    "runner_class_entry",
    "save_pt2matsim_jar",
    "simwrapper_available",
    "simwrapper_state",
    "simwrapper_version",
    "stored_pt2matsim_jar",
    "stored_pt2matsim_java",
    "toolchain_summary",
]
