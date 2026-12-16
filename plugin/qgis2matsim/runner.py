"""Ejecución del motor MATSim (F3.0/F3.2): validación, argv, fin y kill.

Aquí vive lo que no depende de Qt ni de QGIS y se prueba con pytest estándar:

- validación del motor (java/jar/mainclass/memoria) y de la ejecución
  (config.xml + salida ABSOLUTA), incluidas las claves `QgsSettings`;
- `build_command`: argv del Controler (config como argumento POSICIONAL);
- `classify_run_end`: traducción del final del task al mensaje de la UI, con
  el diagnóstico (hipótesis) de OOM;
- `kill_process_tree`: contrato de cancelación por plataforma.

El módulo es parte de la división del Hito 2.1b; `run_logic` re-exporta estos
nombres. El contrato de cancelación y el formato de argv están documentados en
el docstring de la fachada `run_logic`.
"""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import time
from dataclasses import dataclass

#: Clase runner por defecto. El Controler toma el config como argumento
#: posicional; eqasim distribuye su propio launcher y el campo es editable.
DEFAULT_MAIN_CLASS = "org.matsim.core.controler.Controler"

DEFAULT_MEMORY_GB = 8
MEMORY_MIN_GB = 1
MEMORY_MAX_GB = 64

#: Salida por consola de `java -version` (stderr) vacía o sin líneas útiles.
JAVA_OUTPUT_FALLBACK = "Java no devolvió ninguna línea de versión."

# Claves QgsSettings (prefijo del plugin). F3.0 guarda el motor y F3.1 la última
# entrada de la simulación; el directorio de export se usa como sugerencia.
KEY_JAVA = "QGIS2MATSim/matsim/java"
KEY_JAR = "QGIS2MATSim/matsim/jar"
KEY_MAIN_CLASS = "QGIS2MATSim/matsim/mainclass"
KEY_MEMORY_GB = "QGIS2MATSim/matsim/memory"
KEY_RUN_CONFIG = "QGIS2MATSim/run/config"
KEY_RUN_OUTPUT = "QGIS2MATSim/run/output"
KEY_EXPORT_OUT_DIR = "QGIS2MATSim/export/out_dir"


class RunConfigError(ValueError):
    """Configuración de ejecución inválida (mensaje accionable en español)."""


@dataclass(frozen=True)
class RunConfig:
    """Campos de la configuración del motor y de la simulación (F3.0/F3.1/F3.2).

    `clean_output` refleja el checkbox «Limpiar carpeta de salida» del dock: con
    ``True`` la copia temporal lleva `controller.overwriteFiles` =
    `deleteDirectoryIfExists` (MATSim borra el directorio antes de correr). El
    default es conservador (``False``): el borrado solo ocurre si la UI lo pide.
    """

    java: str = ""
    jar: str = ""
    mainclass: str = DEFAULT_MAIN_CLASS
    memory_gb: int = DEFAULT_MEMORY_GB
    config: str = ""
    output: str = ""
    clean_output: bool = False

    def toolchain_error(self) -> str:
        """Error de la configuración del motor (sin config.xml ni salida)."""
        return validate_toolchain(
            self.java, self.jar, self.mainclass, self.memory_gb)

    def validate(self) -> str:
        """Error de la ejecución completa; ``""`` si todo es válido."""
        return validate_run_inputs(
            self.java, self.jar, self.mainclass, self.memory_gb,
            self.config, self.output, clean_output=self.clean_output)

    def build_command(self) -> list[str]:
        """argv completo (programa incluido) de la simulación."""
        return build_command(
            self.java, self.jar, self.mainclass, self.memory_gb,
            self.config, self.output)


# ------------------------------------------------------------------ settings


def load_toolchain(settings) -> RunConfig:
    """Recupera el motor guardado en `QgsSettings` con los defaults de F3.0."""
    mainclass = settings.value(KEY_MAIN_CLASS, DEFAULT_MAIN_CLASS, type=str)
    try:
        memory = int(settings.value(KEY_MEMORY_GB, DEFAULT_MEMORY_GB, type=int))
    except (TypeError, ValueError):
        memory = DEFAULT_MEMORY_GB
    # Un valor corrupto del perfil (0, 100) no debe llegar al resumen ni a
    # `build_command`: se acota al mismo rango que el spinbox (1..64).
    memory = min(max(memory, MEMORY_MIN_GB), MEMORY_MAX_GB)
    return RunConfig(
        java=settings.value(KEY_JAVA, "", type=str),
        jar=settings.value(KEY_JAR, "", type=str),
        mainclass=mainclass or DEFAULT_MAIN_CLASS,
        memory_gb=memory,
    )


def save_toolchain(settings, config: RunConfig) -> None:
    """Persiste java/jar/mainclass/memoria bajo `QGIS2MATSim/matsim/*`."""
    settings.setValue(KEY_JAVA, config.java)
    settings.setValue(KEY_JAR, config.jar)
    settings.setValue(KEY_MAIN_CLASS, config.mainclass or DEFAULT_MAIN_CLASS)
    settings.setValue(KEY_MEMORY_GB, int(config.memory_gb))


def load_run_paths(settings) -> tuple[str, str]:
    """Último `config.xml`/salida usados; si faltan, sugiere el export F2.2.

    El export deja `config.xml` en `QGIS2MATSim/export/out_dir`; se propone ese
    archivo solo si existe y el usuario no guardó otros. La salida sugerida es
    `<export_dir>/output` (subcarpeta), NO el directorio del export: con
    «Limpiar carpeta de salida» usar el propio export como salida borraría el
    escenario exportado, y `validate_run_inputs` lo rechaza.
    """
    config = settings.value(KEY_RUN_CONFIG, "", type=str)
    output = settings.value(KEY_RUN_OUTPUT, "", type=str)
    export_dir = settings.value(KEY_EXPORT_OUT_DIR, "", type=str)
    if not config and export_dir:
        candidate = os.path.join(export_dir, "config.xml")
        if os.path.isfile(candidate):
            config = candidate
            if not output:
                output = os.path.join(export_dir, "output")
    return config, output


def save_run_paths(settings, config_path: str, output_dir: str) -> None:
    """Persiste el config.xml y el directorio de salida de la simulación."""
    settings.setValue(KEY_RUN_CONFIG, config_path)
    settings.setValue(KEY_RUN_OUTPUT, output_dir)


# --------------------------------------------------------------- validación


def _norm_path(path) -> str:
    """Ruta absoluta normalizada; expande `~` con `expanduser` antes de `abspath`."""
    return os.path.normpath(os.path.abspath(os.path.expanduser(str(path))))


def validate_toolchain(java, jar, mainclass, mem_gb) -> str:
    """Valida el motor (F3.0). Devuelve el primer error o ``""``."""
    java = (java or "").strip()
    jar = (jar or "").strip()
    mainclass = (mainclass or "").strip()
    if not java:
        return "Selecciona el ejecutable de Java (java.exe)."
    if not os.path.isfile(java):
        return f"El ejecutable de Java no existe: {java}"
    if not os.access(java, os.X_OK) and os.name != "nt":
        return f"El ejecutable de Java no es ejecutable: {java}"
    if not jar:
        return "Selecciona el JAR del motor MATSim."
    if not os.path.isfile(jar):
        return f"El JAR del motor no existe: {jar}"
    if not mainclass:
        return "La clase runner no puede estar vacía."
    error = _memory_error(mem_gb)
    if error:
        return error
    return ""


def _memory_error(mem_gb) -> str:
    """Memoria: entero de al menos 1 GB (el spinbox acota a 64)."""
    if isinstance(mem_gb, bool):
        return "La memoria debe ser un número entero de GB (mínimo 1)."
    try:
        memory = int(mem_gb)
    except (TypeError, ValueError):
        return "La memoria debe ser un número entero de GB (mínimo 1)."
    if isinstance(mem_gb, float) and not mem_gb.is_integer():
        return "La memoria debe ser un número entero de GB (mínimo 1)."
    if memory < MEMORY_MIN_GB:
        return f"La memoria debe ser de al menos {MEMORY_MIN_GB} GB."
    return ""


def _is_within(path, parent) -> bool:
    """True si `path` es `parent` o está dentro de él (case-insensitive en NT)."""
    path = os.path.normcase(os.path.normpath(os.path.abspath(str(path))))
    parent = os.path.normcase(os.path.normpath(os.path.abspath(str(parent))))
    if path == parent:
        return True
    # La raíz de unidad (`C:\`) y la raíz POSIX (`/`) ya terminan en separador:
    # `parent + os.sep` duplicaría el separador y no vería que RUTA está dentro
    # de esa raíz. `rstrip` + `os.sep` también cubre `\\servidor\share`.
    return path.startswith(parent.rstrip(os.sep) + os.sep)


def _looks_like_xml(path) -> bool:
    """True si el archivo empieza por ``<`` (tras BOM/espacios): es XML.

    El campo del dock apunta al config.xml del escenario; apuntarlo por error
    a ``export.json`` (o cualquier no-XML) hace que MATSim muera con un
    traceback poco accionable. Se mira el CONTENIDO, no la extensión: un
    ``config.xml`` es un XML raíz ``<config ...>``; no se exige ``<?xml``.
    """
    try:
        with open(path, "rb") as handle:
            head = handle.read(64)
    except OSError:
        return False
    return head.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"<")


def validate_run_inputs(java, jar, mainclass, mem_gb, config, output,
                        clean_output=False) -> str:
    """Valida la ejecución F3.1/F3.2 (motor + config.xml + salida ABSOLUTA).

    `clean_output=True` (checkbox «Limpiar carpeta de salida») añade una
    comprobación de seguridad: MATSim borra el directorio de salida completo
    (`overwriteFiles=deleteDirectoryIfExists`), así que la salida NO puede ser
    el directorio del config ni un ancestro suyo — el escenario (config, red,
    planes…) desaparecería antes de arrancar. Desmarcado no se comprueba:
    MATSim fallaría por sí solo con `failIfDirectoryExists` y ese es su
    comportamiento documentado.
    """
    error = validate_toolchain(java, jar, mainclass, mem_gb)
    if error:
        return error
    config = (config or "").strip()
    if not config:
        return "Selecciona el config.xml del escenario."
    if not os.path.isfile(config):
        return f"El config.xml no existe: {config}"
    if not _looks_like_xml(config):
        return (f"El config debe ser un XML de MATSim (config.xml del "
                f"escenario); {config} no parece XML (¿apuntaste a "
                "export.json?).")
    error = check_config_inputs(config)
    if error:
        return error
    error = output_error(output)
    if error:
        return error
    if clean_output:
        output = (output or "").strip()
        config_dir = os.path.dirname(_norm_path(config))
        if _is_within(config_dir, output):
            return (f"El directorio de salida ({_norm_path(output)}) es el "
                    f"directorio del config o lo contiene: con «Limpiar "
                    f"carpeta de salida» MATSim borraría el escenario "
                    f"({config_dir}). Elige una carpeta de salida que no "
                    "incluya el config.xml.")
    return ""


def output_error(output) -> str:
    """Valida el directorio de salida: obligatorio y ABSOLUTO, nunca relativo."""
    output = (output or "").strip()
    if not output:
        return "Selecciona el directorio de salida (ruta absoluta)."
    if not os.path.isabs(output):
        return (f"El directorio de salida debe ser una ruta ABSOLUTA "
                f"(recibido: {output!r}); el outputDirectory del config nunca "
                "se escribe relativo.")
    if os.name == "nt":
        drive, tail = os.path.splitdrive(output)
        if not drive and tail[:1] in ("\\", "/"):
            return (f"El directorio de salida debe ser una ruta ABSOLUTA con "
                    f"unidad (recibido: {output!r}); una ruta 'rooted' sin "
                    "unidad (\\out) depende del directorio actual y nunca se "
                    "usa como outputDirectory.")
    return ""


def check_config_inputs(config: str) -> str:
    """Valida los archivos de entrada que declara el config.xml (F3.1).

    Resuelve cada `<param name="input*File">` presente (con valor real, no
    ``null``) respecto al directorio del config y verifica que exista y no
    esté vacío. Para XML sin comprimir exige además contenido útil: una red
    sin `<node>` o una población sin `<person>` es el andamiaje de un
    proyecto nuevo que nunca se exportó — MATSim «correría» en segundos sin
    agentes y el usuario vería éxito sin resultados (caso rosario_test
    2026-12-16). Los archivos comprimidos solo se checan existencia/tamaño.

    Devuelve "" si todo bien, o el motivo accionable que bloquea la corrida.
    """
    import xml.etree.ElementTree as _ET

    config = (config or "").strip()
    try:
        root = _ET.parse(config).getroot()
    except _ET.ParseError as exc:
        return f"El config no es un XML bien formado: {config} ({exc})"
    config_dir = os.path.dirname(_norm_path(config))
    for module in root.findall("module"):
        for param in module.findall("param"):
            name = param.get("name") or ""
            if not (name.startswith("input") and name.endswith("File")):
                continue
            value = (param.get("value") or "").strip()
            if not value or value.lower() in ("null", "none"):
                continue
            if value.startswith(("http://", "https://")):
                continue
            path = value if os.path.isabs(value) else os.path.join(
                config_dir, value)
            hint = ("Exporta el escenario («Exportar escenario» escribe el "
                    "GPKG con el journal aplicado) o corrige la ruta en el "
                    "config.")
            if not os.path.isfile(path):
                return (f"El config declara {name}={value} pero el archivo "
                        f"no existe: {path}. {hint}")
            if os.path.getsize(path) == 0:
                return (f"El config declara {name}={value} pero el archivo "
                        f"está vacío (0 bytes): {path}. {hint}")
            if not path.lower().endswith(".xml"):
                continue
            try:
                input_root = _ET.parse(path).getroot()
            except _ET.ParseError as exc:
                return (f"El archivo {name}={value} no es un XML bien "
                        f"formado: {path} ({exc}). {hint}")
            if input_root.tag == "network":
                if input_root.find("nodes/node") is None:
                    return (f"El config declara {name}={value} pero esa red "
                            f"no tiene NINGÚN nodo: {path}. {hint}")
            elif input_root.tag in ("population", "plans"):
                if next(input_root.iter("person"), None) is None:
                    return (f"El config declara {name}={value} pero esa "
                            f"población no tiene NINGÚN agente: {path}. "
                            f"{hint}")
    return ""


def build_command(java, jar, mainclass, mem_gb, config, output) -> list[str]:
    """argv del Controler: java, -Xmx, -cp, jar, mainclass, config.xml.

    El Controler toma el config como argumento POSICIONAL: no existen
    `--config` ni `--output` (verificado con una ejecución real). La salida no
    viaja en argv; `inject_output_dir` la escribe como `outputDirectory` en una
    copia temporal del config que se pasa en `config`.

    `output` se sigue validando (ABSOLUTO) porque es el valor que se inyecta,
    pero no forma parte del comando. Lanza `RunConfigError` con el primer error
    de validación. Las rutas se normalizan a absolutas antes de entrar en la
    lista: el runner se ejecuta con un cwd distinto al de QGIS.
    """
    error = validate_run_inputs(java, jar, mainclass, mem_gb, config, output)
    if error:
        raise RunConfigError(error)
    memory = int(mem_gb)
    return [
        _norm_path(java),
        f"-Xmx{memory}g",
        "-cp",
        _norm_path(jar),
        (mainclass or "").strip(),
        _norm_path(config),
    ]


def format_command(argv) -> str:
    """Comando legible para el log (comillas correctas en cada plataforma)."""
    argv = [str(item) for item in argv]
    if os.name == "nt":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def java_version_summary(output) -> str:
    """Línea de versión de `java -version` (stderr) o texto de respaldo.

    `java -version` imprime la versión en stderr, con una primera línea tipo
    ``openjdk version "17.0.10" 2024-01-16``; se muestra esa línea tal cual.
    Primero se buscan líneas con ``version`` (la de versión, y también la de
    ``openjdk version``); solo si no hay ninguna se aceptan las heurísticas de
    ``openjdk``/``java``. Así una línea de ruido como
    ``Picked up JAVA_TOOL_OPTIONS: ...`` no eclipsa la versión real.
    """
    lines = [line.strip() for line in (output or "").splitlines()]
    lines = [line for line in lines if line]
    for line in lines:
        if "version" in line.lower():
            return line
    for line in lines:
        lowered = line.lower()
        if "openjdk" in lowered or "java" in lowered:
            return line
    text = (output or "").strip()
    return text or JAVA_OUTPUT_FALLBACK




# --------------------------------------------------------- final del task


#: Diagnóstico de OOM probable. `classify_run_end` lo añade al mensaje de
#: fallo y el task lo deja en el log del dock; nunca se aplica a una
#: cancelación (matar a mano también usa SIGKILL y no es un OOM). Es una
#: HIPÓTESIS: no se puede distinguir un SIGKILL del kernel de otro SIGKILL.
OOM_DIAGNOSIS = (
    "La simulación probablemente falló por falta de memoria RAM ({cause}). "
    "Sugerencias: aumenta la memoria JVM en la configuración del motor, "
    "reduce numberOfThreads en el config, o usa una muestra de población más "
    "pequeña.")

#: Pista de verificación en POSIX (dmesg no existe en Windows).
POSIX_OOM_HINT = " Confírmalo con: dmesg | grep -i -E 'oom|killed process'"


def oom_probable(exit_code, exit_status="", windows=True) -> bool:
    """True si el cierre es COMPATIBLE con un OOM (hipótesis, no un dato).

    Solo cuenta un cierre anómalo (``exit_status="crash"``): un ``exit(9)`` o
    ``exit(137)`` con cierre normal es una salida pedida por el programa, no
    un kill del sistema. POSIX: exit code 9 (SIGKILL del kernel). Cualquier
    plataforma: 137 (128 + 9). En Windows el OOM real de la JVM es un
    ``OutOfMemoryError`` con exit code 1, así que el 9 no se diagnostica.
    """
    if exit_status != "crash":
        return False
    try:
        code = int(exit_code)
    except (TypeError, ValueError):
        return False
    if code == 137:
        return True
    return bool(not windows and code == 9)


def oom_diagnosis(exit_code, exit_status="", windows=True) -> str:
    """Texto de diagnóstico de OOM, o ``""`` si no es OOM-probable."""
    if not oom_probable(exit_code, exit_status, windows=windows):
        return ""
    cause = "OOM" if windows else "SIGKILL/OOM"
    text = OOM_DIAGNOSIS.format(cause=cause)
    return text if windows else text + POSIX_OOM_HINT


@dataclass(frozen=True)
class RunOutcome:
    """Final de una ejecución clasificado para la UI (sin Qt).

    `kind`: ``"ok"``, ``"cancelled"`` o ``"failed"``. `level`: nivel de aviso
    (``"success"``/``"warning"``/``"critical"``) que el dock traduce a
    `pushSuccess`/`pushWarning`/`pushCritical` y a `Qgis.Success`/etc.
    """

    kind: str
    level: str
    message: str


def classify_run_end(*, killed, finished_ok, exit_code, error_msg="",
                     orphan_pid=0, kill_failed=False, duration_s=0.0,
                     windows=True, exit_status="") -> RunOutcome:
    """Traduce el estado del task al mensaje que ve el usuario.

    Reglas del cierre F3:

    - `finished_ok is None` ⇒ `run()` no llegó a ejecutarse (la tarea estaba en
      cola al cancelar): es una CANCELACIÓN, no un fallo.
    - `orphan_pid` (pid que sobrevivió) ⇒ crítico y con el pid en el mensaje.
    - `kill_failed` (kill no confirmado aunque el proceso ya no esté) ⇒ aviso.
    - «árbol terminado» solo se afirma en Windows (POSIX mata solo el proceso
      directo, contrato de `kill_process_tree`).
    - Fallo OOM-probable (`oom_diagnosis`): se añade el diagnóstico con
      sugerencias y, en POSIX, la comprobación con `dmesg`. La rama de
      cancelación NUNCA lo lleva: matar a mano también usa SIGKILL.
    """
    duration = f"{float(duration_s):.1f} s"
    cancelled = (bool(killed) or finished_ok is None
                 or (exit_code is None
                     and "cancelad" in (error_msg or "").lower()))
    if not cancelled:
        if finished_ok and exit_code == 0:
            return RunOutcome(
                "ok", "success",
                f"Simulación completada en {duration} (exit code 0).")
        message = (error_msg or "").strip() or "La simulación falló."
        diagnosis = oom_diagnosis(exit_code, exit_status, windows=windows)
        if diagnosis:
            message = f"{message} {diagnosis}"
        return RunOutcome("failed", "critical", message)
    if orphan_pid:
        return RunOutcome(
            "cancelled", "critical",
            f"Simulación cancelada ({duration}), pero NO se pudo confirmar la "
            f"muerte del proceso (pid {orphan_pid} podría seguir vivo). Revisa "
            "el log y termínalo a mano.")
    if kill_failed:
        return RunOutcome(
            "cancelled", "warning",
            f"Simulación cancelada ({duration}); el kill no confirmó que el "
            "proceso terminara. Revisa el log.")
    if killed:
        scope = ("árbol de procesos terminado" if windows else
                 "proceso directo terminado (POSIX: los hijos de la JVM "
                 "pueden sobrevivir)")
        return RunOutcome(
            "cancelled", "warning",
            f"Simulación cancelada ({duration}); {scope}.")
    return RunOutcome(
        "cancelled", "warning",
        f"Simulación cancelada ({duration}); no llegó a arrancar.")


# ---------------------------------------------------------------- kill tree


def _posix_zombie(pid) -> bool:
    """True si el pid es un zombie ya terminado (Linux: estado ``Z``).

    Un zombie ya terminó: `os.kill(pid, 0)` no lanza hasta que el padre lo
    reapea, así que sin esta comprobación `kill_process_tree` reportaría un
    falso huérfano tras un SIGKILL correcto. En plataformas sin `/proc`
    (macOS) se devuelve False y la confirmación queda en manos de
    `QProcess.waitForFinished`.
    """
    if os.name == "nt" or not os.path.isdir("/proc"):
        return False
    try:
        with open(f"/proc/{int(pid)}/stat", "r", encoding="ascii",
                  errors="replace") as handle:
            data = handle.read()
    except (OSError, ValueError):
        return False
    # Formato: "pid (comm) estado ..."; `comm` puede contener ')', por eso se
    # corta por el ÚLTIMO paréntesis.
    _, _, rest = data.rpartition(")")
    fields = rest.split()
    return bool(fields) and fields[0] == "Z"


def _pid_alive(pid) -> bool:
    """True si el pid sigue vivo (Windows: OpenProcess; POSIX: kill 0 − zombies)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        process_query_limited_information = 0x1000
        synchronize = 0x00100000
        wait_timeout = 0x102
        kernel32.OpenProcess.argtypes = [
            ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p,
                                                 ctypes.c_uint32]
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        # SYNCHRONIZE permite distinguir «vivo» de «terminado con handle
        # abierto» (un PID sigue existiendo mientras quede algún handle).
        handle = kernel32.OpenProcess(
            process_query_limited_information | synchronize, False, pid)
        if handle:
            try:
                return kernel32.WaitForSingleObject(handle, 0) == wait_timeout
            finally:
                kernel32.CloseHandle(handle)
        # ERROR_ACCESS_DENIED: existe, pero sin permisos para abrirlo.
        return kernel32.GetLastError() == 5
    try:
        os.kill(pid, 0)
    except ProcessLookupError:  # no existe: muerto
        return False
    except PermissionError:  # existe, pero es de otro usuario
        return True
    except OSError:  # p. ej. ESRCH en plataformas que no usan ProcessLookupError
        return False
    return not _posix_zombie(pid)


def kill_process_tree(pid, *, process_group: bool = False,
                      timeout: float = 10.0) -> tuple[bool, str]:
    """Mata el árbol de procesos del pid. Devuelve ``(ok, detalle)``.

    Contrato por plataforma:

    - **Windows**: ``taskkill /PID <pid> /T /F`` mata hijos y nietos (árbol
      completo). Si `taskkill` falla pero el pid ya no existe, es éxito; si el
      pid sigue vivo, es ``(False, ...)``.
    - **POSIX**: SIGKILL al pid, o al grupo si `process_group` (solo cuando el
      proceso se lanzó en una sesión propia). **Solo muere el proceso directo**:
      los hijos que haya lanzado la JVM no se tocan. La confirmación usa
      `_pid_alive`, que no cuenta un zombie como vivo.

    Lectura del pid: el task lo obtiene de `QProcess.processId()` ANTES de
    matar. Mientras `QProcess` mantiene el proceso en estado ``Running`` el pid
    no puede reutilizarse (en Windows el handle abierto impide reciclarlo; en
    POSIX el zombie no se recicla hasta el reapeo), así que la ventana de
    reutilización entre el kill y `waitForFinished` es teórica.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False, f"pid inválido: {pid!r}"
    if pid <= 0:
        return False, f"pid inválido: {pid}"
    if os.name == "nt":
        command = ["taskkill", "/PID", str(pid), "/T", "/F"]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            completed = subprocess.run(
                command, capture_output=True, text=True, errors="replace",
                timeout=timeout, creationflags=flags, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            if _pid_alive(pid):
                return False, f"taskkill no pudo ejecutarse: {exc}"
            return True, f"el pid {pid} ya no estaba vivo ({exc})."
        detail = (completed.stdout or completed.stderr or "").strip()
        if completed.returncode == 0:
            return True, detail or f"taskkill terminó el árbol del pid {pid}."
        if not _pid_alive(pid):
            return True, detail or f"el pid {pid} ya no estaba vivo."
        return False, detail or (f"taskkill devolvió {completed.returncode} "
                                 f"para el pid {pid}.")
    try:
        if process_group:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return True, f"el pid {pid} ya no estaba vivo."
    except OSError as exc:
        return False, f"no se pudo enviar SIGKILL al pid {pid}: {exc}"
    deadline = time.monotonic() + min(float(timeout), 5.0)
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True, f"SIGKILL terminó el pid {pid}."
        time.sleep(0.05)
    return False, f"el pid {pid} sigue vivo tras SIGKILL."
