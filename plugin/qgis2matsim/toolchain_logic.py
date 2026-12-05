"""Lógica pura del asistente de herramientas (Hito 7).

Sin Qt ni PyQGIS a propósito: la verificación del JAR del motor, los textos de
instalación, los patrones de los widgets de ruta y la persistencia comparten
sitio con `run_logic`/`runner`, pero se pueden probar con pytest estándar.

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

import os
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


__all__ = [
    "EXIT_NORMAL",
    "JAR_FILTER",
    "MATSIM_EXAMPLE_JAR_NAME",
    "MATSIM_EXAMPLE_REPO",
    "MATSIM_JAR_INSTRUCTIONS",
    "KEY_OSM_JAR",
    "KEY_OSM_JAVA",
    "UNSET",
    "check_jar_static",
    "entries_contain",
    "file_storage_mode",
    "interpret_jar_check",
    "jar_check_command",
    "norm_path",
    "runner_class_entry",
    "save_pt2matsim_jar",
    "stored_pt2matsim_jar",
    "stored_pt2matsim_java",
    "toolchain_summary",
]
