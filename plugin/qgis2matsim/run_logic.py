"""Lógica de ejecución del motor MATSim (F3.0/F3.1/F3.2), sin dependencias de Qt.

Este módulo concentra lo que se puede probar con pytest estándar: la
construcción y validación de la línea de comandos de Java, la persistencia de
la configuración del motor (settings con prefijo del plugin) y la estrategia
de terminación del árbol de procesos usada al cancelar.

Formato de argumentos del runner: el Controler de MATSim (`org.matsim.core.
controler.Controler`) toma el config como argumento POSICIONAL y no tiene
`--config` ni `--output` — verificado por el usuario con una ejecución real.
El directorio de salida se fija dentro del propio config
(`module name="controller"` / `param name="outputDirectory"`), así que el comando
resultante es::

    java -Xmx<mem>g -cp <jar> <mainclass> <config.xml>

`inject_output_dir` escribe ese `outputDirectory` en una COPIA temporal del
config; el original nunca se modifica. Antes de inyectar aplica
`compat_fix_config`: renombra el módulo legacy `controler` a `controller`
(ConfigAliases.java:28) y elimina de `networkModes` los modos que MATSim ya
enruta como teleportados (`RoutingConfigGroup.checkConsistency`), que es lo que
rechaza `checkConsistency` en MATSim ≥2025. Otros runners (el launcher de eqasim)
pueden usar otra convención: el mainclass es editable y, si difiere, solo se
ajusta aquí (el diálogo y el dock reutilizan esta función).

Contrato de cancelación (explícito y común a todo el plugin):

- **Windows: árbol completo.** Se usa ``taskkill /PID <pid> /T /F``, que
  termina al proceso y a todos sus descendientes (los workers que lance la
  JVM). El pid del árbol es el de `QProcess` (`processId()`), leído ANTES de
  matar.
- **POSIX: solo el proceso directo.** Se envía SIGKILL al pid (o a su grupo si
  `process_group=True`). `QProcess` no crea una sesión nueva en PyQt5, así que
  el task llama con `process_group=False`: matar el grupo del proceso sería
  matar el propio QGIS. Los hijos de la JVM en Linux/macOS pueden sobrevivir;
  el task lo avisa en el log al cancelar y la UI no afirma «árbol terminado»
  fuera de Windows.
- **Confirmación.** Tras el kill se comprueba que el pid ya no existe
  (`_pid_alive`). En POSIX un zombie no cuenta como vivo (Linux: estado ``Z``
  en ``/proc/<pid>/stat``), porque `kill(pid, 0)` no lanza para un proceso ya
  terminado que QProcess todavía no ha reapeado. Si el pid sobrevive se
  reporta como huérfano en el log y en la barra de mensajes; nunca hay
  silencio.

F3.2 añade aquí la lógica pura del cierre: el checkbox «Limpiar carpeta de
salida» (`inject_output_dir(..., clean_output=True)` escribe
`controller.overwriteFiles="deleteDirectoryIfExists"`) y el viz mínimo de
SimWrapper (`find_output_network`/`ensure_simwrapper_viz`), cuyos campos están
verificados contra simwrapper/simwrapper y no se inventan.

Memoria (diagnóstico y pre-chequeo): `classify_run_end` añade a un fallo
OOM-probable — POSIX con SIGKILL/9 y cierre ``crash``, o exit code 137 con ese
mismo cierre anómalo — un diagnóstico que es una HIPÓTESIS («probablemente»),
con sugerencias y la comprobación con `dmesg` solo en POSIX; una cancelación
nunca lo lleva, porque matar a mano también usa SIGKILL. Antes de lanzar,
`estimate_scenario_gb` cuenta agentes del ``plans`` del config en streaming
(tope de 256 MB descomprimidos, extrapolación si el plans es mayor y caché por
firma de los ficheros) y `available_ram_mb` lee la RAM libre con la stdlib (sin
psutil): `memory_warnings` convierte ambos datos en avisos. La estimación es una
heurística declarada (90 KB por agente + 1 GB base, cota inferior: solo mira
agentes del plans), no una medida; si no se puede calcular, el llamador lanza
igual.
"""

from __future__ import annotations

import bz2
import gzip
import math
import os
import re
import shlex
import signal
import subprocess
import time
import uuid
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass

try:  # dentro del paquete del plugin
    from .import_logic import (MISSING_DEPENDENCY_MSG, compression_kind,
                               estimated_xml_bytes)
except ImportError:  # pruebas: módulo suelto con el directorio del plugin en sys.path
    from import_logic import (MISSING_DEPENDENCY_MSG, compression_kind,
                              estimated_xml_bytes)

#: Clase runner por defecto. El Controler toma el config como argumento
#: posicional; eqasim distribuye su propio launcher y el campo es editable.
DEFAULT_MAIN_CLASS = "org.matsim.core.controler.Controler"

DEFAULT_MEMORY_GB = 8
MEMORY_MIN_GB = 1
MEMORY_MAX_GB = 64

#: Copia temporal del config (`config-<uuid8>.xml`). MATSim recibe la copia con
#: `outputDirectory` inyectado y el task la borra en su `finally`; el config del
#: usuario nunca se escribe.
TEMP_CONFIG_PREFIX = "config-"
TEMP_CONFIG_SUFFIX = ".xml"

# ------------------------------------------------- compatibilidad del config

#: Módulo del Controler en MATSim ≥2025. `controler` es un alias deprecado que
#: MATSim resuelve con un warning (ConfigAliases.java:28:
#: ``addAlias("controler", "controller")``); la copia temporal usa el nombre
#: moderno para no depender del alias.
CONTROLLER_MODULE = "controller"
LEGACY_CONTROLLER_MODULE = "controler"

#: Módulos que declaran `networkModes`. `planscalcroute` es alias de `routing`
#: (ConfigAliases.java:30): un config puede usar cualquiera de los dos nombres.
NETWORK_MODE_MODULES = ("routing", "planscalcroute")

#: Tipo de `<parameterset>` que declara un modo teleportado (RoutingConfigGroup).
TELEPORTED_PSET_TYPE = "teleportedModeParameters"

#: `[VERIFICADO 2026.0]` Modos teleportados por defecto de `RoutingConfigGroup`
#: (constructor): bike, walk, non_network_walk, ride y pt. Cualquier modo
#: teleportado EXPLÍCITO (parameterset o param legacy) sustituye los defaults en
#: bloque; `clearDefaultTeleportedModeParams=true` los borra. `checkConsistency`
#: rechaza cualquier modo que sea teleportado Y esté en `networkModes`
#: ("mode ... is defined both as teleportation (mode routing param) and for
#: network routing").
DEFAULT_TELEPORTED_MODES = ("bike", "walk", "non_network_walk", "ride", "pt")
CLEAR_TELEPORTED_PARAM = "clearDefaultTeleportedModeParams"

#: `[VERIFICADO 2026.0]` `networkModes` por defecto del grupo
#: (`Collections.singletonList(TransportMode.car)`): si el config no trae el
#: param, MATSim sigue comparando `car` contra los modos teleportados. Un param
#: presente con valor vacío es el conjunto VACÍO (no el default).
DEFAULT_NETWORK_MODES = ("car",)

#: `[VERIFICADO 2026.0]` Params legacy de `RoutingConfigGroup.addParam` que
#: REGISTRAN un modo teleportado (nombre del param → modo). `beelineDistanceFactor`
#: no está: solo ajusta distancias. Los `<parameterset>` y estos params comparten
#: la limpieza de defaults (`addParameterSet`).
LEGACY_TELEPORTED_PARAMS = {
    "walkSpeed": "walk",
    "bikeSpeed": "bike",
    "ptSpeed": "pt",
    "ptSpeedFactor": "pt",
    "undefinedModeSpeed": "undefined",
}

#: Prefijos de `addParam` que derivan el modo del sufijo del nombre.
TELEPORTED_SPEED_PREFIX = "teleportedModeSpeed_"
TELEPORTED_FREESPEED_FACTOR_PREFIX = "teleportedModeFreespeedFactor_"

#: Política de deduplicación. `teleportation` (default del plugin) conserva el
#: modo como teleportado y lo quita de `networkModes`, que es lo que el usuario
#: pidió. La alternativa (`network`) queda como opción futura de settings: no
#: hay UI y `_dedupe_teleported_modes` la rechaza con un mensaje accionable.
POLICY_TELEPORTATION = "teleportation"
POLICY_NETWORK = "network"

#: `[VERIFICADO 2026.0]` Param del módulo `controller` que decide qué hace el
#: Controler cuando el directorio de salida ya no está vacío. El nombre es
#: `ControllerConfigGroup.OVERWRITE_FILE` y su valor es
#: `OutputDirectoryHierarchy.OverwriteFileSetting`, con exactamente tres
#: constantes en matsim-libs master: ``failIfDirectoryExists`` (default),
#: ``overwriteExistingFiles`` y ``deleteDirectoryIfExists``.
#: `ControllerConfigGroup.checkConsistency` desaconseja `overwriteExistingFiles`
#: y recomienda `deleteDirectoryIfExists` o `failIfDirectoryExists`; solo
#: `deleteDirectoryIfExists` borra el árbol
#: (`OutputDirectoryHierarchy.createDirectories` →
#: `IOUtils.deleteDirectoryRecursively`). `failIfDirectoryExists` solo falla si
#: el directorio TIENE contenido.
#: Fuente: matsim-libs master,
#: `matsim/src/main/java/org/matsim/core/config/groups/ControllerConfigGroup.java`
#: (OVERWRITE_FILE = "overwriteFiles") y
#: `matsim/src/main/java/org/matsim/core/controler/OutputDirectoryHierarchy.java`
#: (enum OverwriteFileSetting).
OVERWRITE_PARAM = "overwriteFiles"
#: «Limpiar carpeta de salida»: el Controler borra el directorio antes de correr.
OVERWRITE_DELETE = "deleteDirectoryIfExists"
#: Default de MATSim: el Controler falla si el directorio ya tiene archivos.
OVERWRITE_FAIL = "failIfDirectoryExists"
#: Tercer valor del enum: reutiliza el directorio mezclando salidas (MATSim lo
#: desaconseja). Solo se nombra en los mensajes de error.
OVERWRITE_OVERWRITE = "overwriteExistingFiles"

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


def _remove_file_quietly(path):
    """Borra un temporal best-effort (un fallo aquí no debe ocultar el error real)."""
    try:
        os.remove(path)
    except OSError:
        pass


def _is_indent(value) -> bool:
    """True si `value` es solo whitespace (indentación de un nodo xmlmini)."""
    return bool(value) and not value.strip()


def _write_temp_config(target_dir: str, data: bytes) -> str:
    """Escribe `data` en un `config-<uuid8>.xml` nuevo y devuelve la ruta.

    Se usa `xb` para no pisar nunca un archivo existente; ante una colisión
    (improbable con uuid4) se reintenta con otro nombre. Si el directorio no es
    escribible, la `OSError` sube al llamador con el mensaje accionable.
    """
    for _attempt in range(100):
        path = os.path.join(
            target_dir,
            f"{TEMP_CONFIG_PREFIX}{uuid.uuid4().hex[:8]}{TEMP_CONFIG_SUFFIX}")
        try:
            with open(path, "xb") as handle:
                handle.write(data)
        except FileExistsError:
            continue
        except OSError:
            _remove_file_quietly(path)  # posible archivo parcial
            raise
        return path
    raise OSError(f"no se pudo crear un nombre temporal libre en {target_dir}")


def _append_last_child(parent, child, indent) -> None:
    """Añade `child` al final de `parent` conservando la indentación xmlmini.

    xmlmini guarda el whitespace en `text` (antes del primer hijo) y `tail`
    (después de cada nodo). Si el padre está formateado, el nuevo hijo hereda
    la indentación de sus hermanos y el antiguo último hijo pasa a usar la
    indentación interior; si el padre era inline (`<config><module/></config>`)
    no se inventa formato y el XML sigue siendo válido.
    """
    siblings = parent.children
    if siblings:
        last = siblings[-1]
        closing = last.tail if _is_indent(last.tail) else None
        if closing is not None and _is_indent(indent):
            child.tail = closing
            last.tail = indent
    elif _is_indent(parent.text) and _is_indent(indent):
        child.tail = parent.text
        parent.text = indent
    parent.children.append(child)


def _ensure_param(module, name: str, value: str):
    """Devuelve `<param name>` del módulo, sustituyendo o añadiendo su valor."""
    from matsimkit.io.xmlmini import MNode

    for param in module.find_all("param"):
        if param.get("name") == name:
            param.set_attr("value", value)
            return param

    param = MNode("param", {"name": name, "value": value})
    inner = module.text if _is_indent(module.text) else None
    closing = module.tail if _is_indent(module.tail) else None
    if module.children:
        last = module.children[-1]
        last_tail = last.tail if _is_indent(last.tail) else None
        if last_tail is not None:
            param.tail = last_tail
            last.tail = inner or last_tail
    elif inner is not None:
        param.tail = closing or inner
    elif closing is not None:
        # `<module name="controller"/>` → abre el módulo y cierra en su línea.
        module.text = closing + "  "
        param.tail = closing
    module.children.append(param)
    return param


def _split_modes(value) -> list[str]:
    """Modos de un param MATSim: coma-separados, sin espacios ni tokens vacíos.

    MATSim tokeniza con `CollectionUtils.stringToSet` (trim + descarta vacíos),
    así que `value=""` es el conjunto VACÍO, no un modo vacío.
    """
    return [part.strip() for part in (value or "").split(",") if part.strip()]


def _is_true(value) -> bool:
    """Bool de un param MATSim (`Boolean.parseBoolean`: solo "true")."""
    return (value or "").strip().lower() == "true"


def _module_nodes(tree, name: str):
    """Todos los `<module name=...>` de la raíz (en orden de documento)."""
    return [m for m in tree.root_elem.find_all("module") if m.get("name") == name]


def _param_node(module, name: str):
    """`<param name=...>` del módulo o ``None``."""
    for param in module.find_all("param"):
        if param.get("name") == name:
            return param
    return None


def _remove_child(parent, node) -> None:
    """Quita `node` de `parent` conservando el whitespace del round-trip.

    xmlmini guarda la indentación en el `tail` de cada hijo y en el `text` del
    padre: el hueco del nodo borrado se cubre con su propio `tail` para que el
    siguiente elemento (o la etiqueta de cierre) quede en su línea.
    """
    index = parent.children.index(node)
    if index > 0:
        parent.children[index - 1].tail = node.tail
    else:
        parent.text = node.tail
    parent.children.pop(index)


def _remove_param(module, name: str) -> bool:
    """Elimina `<param name>` del módulo; True si existía."""
    node = _param_node(module, name)
    if node is None:
        return False
    _remove_child(module, node)
    return True


def _teleported_modes(doc) -> set[str]:
    """Claves de `getModeRoutingParams()`: modos teleportados efectivos.

    MATSim compara en `RoutingConfigGroup.checkConsistency` esas claves contra
    `networkModes`. Fuentes, replicadas del tag 2026.0:

    - sin modos explícitos y sin `clearDefaultTeleportedModeParams`: defaults
      `bike, walk, non_network_walk, ride, pt` (`[VERIFICADO]`);
    - `<parameterset type="teleportedModeParameters">` con `<param
      name="mode">`: SOLO esos (el primero limpia los defaults);
    - params legacy de `addParam`: `walkSpeed`, `bikeSpeed`, `ptSpeed`,
      `ptSpeedFactor`, `undefinedModeSpeed`, `teleportedModeSpeed_<modo>` y
      `teleportedModeFreespeedFactor_<modo>` (el modo sale del nombre); el
      primer param legacy también limpia los defaults (`addParameterSet`);
    - `clearDefaultTeleportedModeParams=true`: defaults borrados.

    `value="null"` en un param legacy conserva los defaults (cortocircuito de
    `addParam`). MATSim aplica el XML en orden de documento (un clear posterior
    a un pset borra el pset); aquí «explícito gana»: el plugin puede
    sobre-corregir, nunca dejar pasar una violación.

    `teleportation.teleportedModes` NO se lee: MATSim core 2025/2026 no define
    ese módulo, lo ignora y no crea modos teleportados (leerlo eliminaba modos
    legítimos de `networkModes`).
    """
    explicit: list[str] = []
    cleared = False
    for module_name in NETWORK_MODE_MODULES:
        module = doc.modules.get(module_name)
        if module is None:
            continue
        cleared = cleared or _is_true(doc.param(module_name, CLEAR_TELEPORTED_PARAM))
        for pset in module.find_all("parameterset"):
            if pset.get("type") != TELEPORTED_PSET_TYPE:
                continue
            mode = ""
            for param in pset.find_all("param"):
                if param.get("name") == "mode":
                    mode = (param.get("value") or "").strip()
            if mode:
                explicit.append(mode)
        for param in module.find_all("param"):
            name = (param.get("name") or "").strip()
            if (param.get("value") or "").strip().lower() == "null":
                continue
            legacy = LEGACY_TELEPORTED_PARAMS.get(name)
            if legacy:
                explicit.append(legacy)
            elif name.startswith(TELEPORTED_SPEED_PREFIX):
                mode = name[len(TELEPORTED_SPEED_PREFIX):].strip()
                if mode:
                    explicit.append(mode)
            elif name.startswith(TELEPORTED_FREESPEED_FACTOR_PREFIX):
                mode = name[len(TELEPORTED_FREESPEED_FACTOR_PREFIX):].strip()
                if mode:
                    explicit.append(mode)
    if explicit:
        return set(explicit)
    return set() if cleared else set(DEFAULT_TELEPORTED_MODES)


def _dedupe_teleported_modes(doc, winner: str = POLICY_TELEPORTATION) -> list[str]:
    """Quita de `networkModes` los modos que ya son teleportados.

    Política `teleportation` (la del plugin): el modo se queda como teleportado
    y desaparece de `routing`/`planscalcroute.networkModes`. Si el param queda
    sin modos se ELIMINA: `value=""` parsea como conjunto vacío
    (`CollectionUtils.stringToSet` descarta tokens vacíos), pero dejar un
    `networkModes` vacío no aporta nada y pierde el default de MATSim (`car`).

    Ese default es una trampa: al borrar el param, `checkConsistency` vuelve a
    comparar `car` contra los modos teleportados. Por eso, si `car` es
    teleportado, se FALLA cerrado en lugar de borrar el param y devolver un
    config que MATSim rechazaría:

    - param ausente (MATSim usaría `{car}`) ⇒ error accionable sin escribir;
    - tras deduplicar no queda ningún modo de red ⇒ error accionable.

    Un param presente con valor vacío es el conjunto VACÍO y se respeta (no se
    confunde con el default). Política `network`: no implementada (opción
    futura de settings); se informa con un error accionable en lugar de
    deduplicar en la dirección contraria.
    """
    if winner != POLICY_TELEPORTATION:
        raise RunConfigError(
            f"Política de deduplicación '{winner}' no soportada. Usa "
            f"'{POLICY_TELEPORTATION}' (el modo se queda como teleportado y se "
            f"elimina de networkModes); la política '{POLICY_NETWORK}' queda "
            "como opción futura de configuración del plugin.")
    teleported = _teleported_modes(doc)
    if not teleported:
        return []
    car_teleported = "car" in teleported
    changes: list[str] = []
    for module_name in NETWORK_MODE_MODULES:
        module = doc.modules.get(module_name)
        if module is None:
            continue
        raw = doc.param(module_name, "networkModes")
        if raw is None:
            if car_teleported:
                raise RunConfigError(
                    f"{module_name} no declara networkModes y MATSim usaría su "
                    "default 'car', que el config define como teleportado "
                    "(parameterset o param teleportedModeSpeed_car/"
                    "teleportedModeFreespeedFactor_car). checkConsistency "
                    "fallaría: declara networkModes con un modo no teleportado "
                    "o quita 'car' de los modos teleportados.")
            continue
        modes = _split_modes(raw)
        duplicated = [m for m in dict.fromkeys(modes) if m in teleported]
        if not duplicated:
            continue
        kept = [m for m in modes if m not in teleported]
        if not kept and car_teleported:
            raise RunConfigError(
                f"quitar {', '.join(repr(m) for m in duplicated)} de "
                f"{module_name}.networkModes dejaría el param sin modos y "
                "MATSim aplicaría su default 'car', que el config define como "
                "teleportado. checkConsistency fallaría: quita 'car' de los "
                "modos teleportados o declara en networkModes un modo que no "
                "sea teleportado.")
        for mode in duplicated:
            changes.append(
                f"eliminado '{mode}' de {module_name}.networkModes "
                "(ya en teleportation)")
        if kept:
            _ensure_param(module, "networkModes", ",".join(kept))
        else:
            _remove_param(module, "networkModes")
            changes.append(
                f"eliminado {module_name}.networkModes (quedó sin modos; "
                "MATSim aplicará su default 'car')")
    return changes


def _rename_legacy_controller(tree) -> list[str]:
    """Renombra/fusiona el módulo legacy `controler` en `controller`.

    MATSim resuelve `controler` como alias de `controller`
    (ConfigAliases.java:28) pero emite un warning de deprecación; el config
    temporal usa el nombre moderno. Si coexisten ambos módulos se fusionan los
    `<param>` del legacy que falten en el moderno, SIN sobrescribir los valores
    del `controller` existente (el moderno es la fuente de verdad, política
    intencional del plugin: ver docs/notas-f3.md). Duplicados del mismo nombre
    no se pueden fusionar con garantías: error accionable, tanto en el módulo
    legacy como entre módulos homónimos.
    Devuelve la lista de cambios legibles aplicados.
    """
    legacy = _module_nodes(tree, LEGACY_CONTROLLER_MODULE)
    if not legacy:
        return []
    modern = _module_nodes(tree, CONTROLLER_MODULE)
    if len(legacy) > 1:
        raise RunConfigError(
            f"El config tiene {len(legacy)} módulos 'controler'; deja uno solo "
            "(MATSim usa 'controller' y un módulo duplicado no es válido).")
    if len(modern) > 1:
        raise RunConfigError(
            f"El config tiene {len(modern)} módulos 'controller'; deja uno solo "
            "(la salida y los parámetros serían ambiguos).")
    repeated = _duplicated_param_names(legacy[0])
    if repeated:
        raise RunConfigError(
            f"El módulo 'controler' repite el param "
            f"{', '.join(repr(n) for n in repeated)}; MATSim aplicaría el "
            "último valor y el resultado sería ambiguo: deja una sola "
            "definición por nombre.")
    if not modern:
        legacy[0].set_attr("name", CONTROLLER_MODULE)
        return ["módulo 'controler' renombrado a 'controller'"]
    target, source = modern[0], legacy[0]
    existing = {p.get("name") for p in target.find_all("param")}
    merged = 0
    for param in list(source.find_all("param")):
        name = param.get("name")
        if not name or name in existing:
            continue
        _ensure_param(target, name, param.get("value") or "")
        existing.add(name)
        merged += 1
    _remove_child(tree.root_elem, source)
    detail = f"{merged} params" if merged else "sin params nuevos"
    return [f"módulo 'controler' fusionado en 'controller' ({detail})"]


def _duplicated_param_names(module) -> list[str]:
    """Nombres de `<param>` repetidos dentro de un módulo, en orden."""
    seen: set[str] = set()
    repeated: list[str] = []
    for param in module.find_all("param"):
        name = param.get("name")
        if not name:
            continue
        if name in seen and name not in repeated:
            repeated.append(name)
        seen.add(name)
    return repeated


def _apply_compat_fixes(doc, winner: str = POLICY_TELEPORTATION) -> list[str]:
    """Aplica sobre el árbol los fixes de compatibilidad de MATSim ≥2025."""
    changes = _rename_legacy_controller(doc.tree)
    changes.extend(_dedupe_teleported_modes(doc, winner))
    return changes


def _compat_violations(doc, winner: str = POLICY_TELEPORTATION) -> str:
    """Post-verificación: primer problema de compatibilidad que queda, o ``""``.

    Repite la condición de `checkConsistency` sobre el config ya escrito,
    incluido el `networkModes` por defecto (`car`) cuando el módulo no trae el
    param: un param ausente NO equivale a conjunto vacío.
    """
    if _module_nodes(doc.tree, LEGACY_CONTROLLER_MODULE):
        return "queda un módulo 'controler' (MATSim ≥2025 usa 'controller')"
    if winner != POLICY_TELEPORTATION:
        return ""
    teleported = _teleported_modes(doc)
    for module_name in NETWORK_MODE_MODULES:
        if module_name not in doc.modules:
            continue
        raw = doc.param(module_name, "networkModes")
        modes = (_split_modes(raw) if raw is not None
                 else list(DEFAULT_NETWORK_MODES))
        duplicated = [m for m in modes if m in teleported]
        if duplicated:
            source = ("networkModes (default de MATSim)"
                      if raw is None else "networkModes")
            return (f"{module_name}.{source} conserva '{duplicated[0]}', "
                    "que ya es un modo teleportado")
    return ""


def _ensure_controller_module(tree, output: str, overwrite=None):
    """Garantiza `<module name="controller">` con `outputDirectory`.

    El módulo se CREA con el nombre moderno (`controller`): `controler` es un
    alias deprecado que MATSim sigue aceptando con un warning
    (ConfigAliases.java:28), pero `checkConsistency` ya avisa y el config
    temporal no debe reintroducirlo. `_apply_compat_fixes` renombra/fusiona
    cualquier `controler` del original ANTES de llegar aquí.

    `overwrite` es el valor de `overwriteFiles` que se fuerza en el módulo
    (``None``: no se toca, que es el default `failIfDirectoryExists` de MATSim).

    Devuelve ``(module, created)``. Si el config ya tiene el módulo se
    actualiza/añade el param; si no, se crea al final de la raíz. Con más de
    un módulo homónimo lanza `RunConfigError`: `ConfigDoc` se queda con el
    último, así que parchear el primero haría fallar la verificación posterior
    con un mensaje engañoso («verificación del config temporal falló»).

    `[SUPUESTO]` El DTD de MATSim (`config_v1/v2.dtd`) declara
    ``config (module*)`` y ``module (param*)``, sin orden entre módulos, así que
    añadir el módulo al final es válido; el DTD no está en este checkout. La
    verificación de `inject_output_dir` re-parsea el XML con matsimkit, que
    comprueba XML bien formado y el valor, no el DTD.
    """
    from matsimkit.io.xmlmini import MNode

    root = tree.root_elem
    modules = [m for m in root.find_all("module")
               if m.get("name") == CONTROLLER_MODULE]
    if len(modules) > 1:
        raise RunConfigError(
            f"El config tiene {len(modules)} módulos 'controller'; deja uno "
            "solo (con su outputDirectory) para que la salida no sea ambigua.")
    if modules:
        _ensure_param(modules[0], "outputDirectory", output)
        if overwrite:
            _ensure_param(modules[0], OVERWRITE_PARAM, overwrite)
        return modules[0], False

    module = MNode("module", {"name": CONTROLLER_MODULE})
    # `root.text` es la indentación de los hijos de `<config>` (xmlmini guarda
    # ahí el whitespace anterior al primer hijo). Se usa como hueco del nuevo
    # módulo en `_append_last_child` y como base de sus params, en lugar de
    # derivarla del primer módulo: si ese módulo es self-closing (`text`/`tail`
    # sin valor útil) los params quedarían al nivel de `</config>`.
    child_indent = root.text if _is_indent(root.text) else None
    if child_indent is None:
        module_indent = None                    # raíz inline: sin formato
    elif root.children:
        module_indent = child_indent            # indentación de los hijos
    else:
        module_indent = child_indent + "  "     # `<config>` vacío: un nivel
    param_indent = (module_indent + "  ") if module_indent is not None else None
    param = MNode("param", {"name": "outputDirectory", "value": output})
    if module_indent is not None:
        param.tail = module_indent
    if param_indent is not None:
        module.text = param_indent
    module.children.append(param)
    if overwrite:
        _ensure_param(module, OVERWRITE_PARAM, overwrite)
    _append_last_child(root, module, module_indent)
    return module, True


def _config_file_info(path: str, tree):
    """`FileInfo` real para `ConfigDoc` (metadatos del config temporal)."""
    from matsimkit.model import FileInfo, sha256_file

    return FileInfo(
        path=path,
        name=os.path.basename(path),
        format="config",
        kind=None,
        schema_version=tree.schema_version(),
        sha256=sha256_file(path),
        size=os.path.getsize(path),
    )


def _source_and_target(config_path, work_dir):
    """Valida el config y el directorio de la copia.

    Devuelve ``(config_abs, target_dir, error)``. No crea nada: un `work_dir`
    inexistente o un config ausente se reportan como error accionable.
    """
    config_path = (config_path or "").strip()
    if not config_path:
        return "", "", "Selecciona el config.xml del escenario."
    if not os.path.isfile(config_path):
        return "", "", f"El config.xml no existe: {config_path}"
    config_abs = _norm_path(config_path)
    target_dir = _norm_path(work_dir) if work_dir else os.path.dirname(config_abs)
    if not os.path.isdir(target_dir):
        return config_abs, target_dir, (f"El directorio de la copia temporal no "
                                        f"existe: {target_dir}")
    return config_abs, target_dir, ""


def _parse_config(config_abs: str):
    """Parsea un config de MATSim. Devuelve ``(tree, error)``.

    El error ya es accionable y distingue XML mal formado, error de E/S y un
    archivo que no es un config (la raíz debe ser `<config>`).
    """
    from matsimkit.io import xmlmini
    from matsimkit.io.xmlmini import ParseError

    try:
        tree = xmlmini.parse_file(config_abs)
    except ParseError as exc:
        return None, (f"El config.xml no es XML parseable ({config_abs}): "
                      f"{exc}. Corrige el archivo antes de ejecutar MATSim.")
    except OSError as exc:
        return None, f"No se pudo leer el config.xml ({config_abs}): {exc}"
    if tree.root_elem.tag != "config":
        return None, (f"El archivo no es un config de MATSim: la raíz es "
                      f"<{tree.root_elem.tag}> y se esperaba <config> "
                      f"({config_abs}).")
    return tree, ""


def compat_fix_config(config_path, work_dir=None, winner=POLICY_TELEPORTATION):
    """Copia temporal con los fixes de compatibilidad de MATSim ≥2025.

    Sobre una COPIA (`config-<uuid8>.xml`) del config del usuario —el original
    NUNCA se escribe— aplica, antes de inyectar `outputDirectory`:

    1. **`controler` → `controller`**: el alias está deprecado
       (ConfigAliases.java:28). Si solo existe el legacy se renombra; si
       coexisten, los `<param>` que falten en `controller` se copian desde
       `controler` SIN sobrescribir los del moderno y el módulo legacy se
       elimina. Duplicados del mismo nombre son un error accionable.
    2. **Modos teleportados vs `networkModes`**: `RoutingConfigGroup.
       checkConsistency` lanza «mode ... is defined both as teleportation (mode
       routing param) and for network routing». Se elimina el modo de
       `routing`/`planscalcroute.networkModes` (política `teleportation`; ver
       `_dedupe_teleported_modes`). Los modos teleportados son los defaults
       (bike/walk/non_network_walk/ride/pt), los `<parameterset
       type="teleportedModeParameters">` y los params legacy de `addParam`
       (`walkSpeed`, `bikeSpeed`, `ptSpeed`, `ptSpeedFactor`,
       `undefinedModeSpeed`, `teleportedModeSpeed_<modo>`,
       `teleportedModeFreespeedFactor_<modo>`). Si `networkModes` queda vacío se
       quita el param y MATSim aplica su default (`car`); si ese default fuera
       teleportado, se FALLA con un mensaje accionable en lugar de escribir un
       config que `checkConsistency` rechazaría.

    `winner` fija la política (default `"teleportation"`); `"network"` queda
    como opción futura de settings y hoy devuelve un error accionable.

    `teleportation.teleportedModes` no se interpreta: MATSim core 2025/2026 no
    define ese módulo y lo ignora, así que no puede justificar una corrección.

    Devuelve ``(ok, mensaje, changes, patched_path)``: `changes` es la lista
    legible de fixes aplicados (vacía si el config ya era compatible) y la ruta
    es ``None`` si algo falla. La copia se re-parsea y se verifica
    (`_compat_violations`); si la verificación falla se borra y no se devuelve
    ruta. El borrado del temporal es responsabilidad del llamador; aquí solo se
    borra cuando la propia verificación falla.

    Se escribe copia SIEMPRE (aunque no haya cambios) para que
    `inject_output_dir(..., source_is_temp=True)` pueda reescribirla sin tocar
    nunca el archivo del usuario.
    """
    config_abs, target_dir, error = _source_and_target(config_path, work_dir)
    if error:
        return False, error, [], None
    tree, error = _parse_config(config_abs)
    if error:
        return False, error, [], None
    try:
        from matsimkit.io import xmlmini
        from matsimkit.io.xmlmini import ParseError
        from matsimkit.model import ConfigDoc
    except ImportError as exc:
        return False, f"{MISSING_DEPENDENCY_MSG} ({exc})", [], None

    try:
        doc = ConfigDoc(tree, _config_file_info(config_abs, tree))
        changes = _apply_compat_fixes(doc, winner)
    except RunConfigError as exc:
        return False, str(exc), [], None
    try:
        patched = _write_temp_config(target_dir, xmlmini.serialize_doc(tree))
    except OSError as exc:
        return False, (f"No se pudo escribir la copia temporal en {target_dir} "
                       f"(¿directorio de solo lectura?): {exc}"), [], None

    try:
        check_tree = xmlmini.parse_file(patched)
        violation = _compat_violations(
            ConfigDoc(check_tree, _config_file_info(patched, check_tree)), winner)
    except (ParseError, OSError) as exc:
        _remove_file_quietly(patched)
        return False, (f"La copia temporal no se pudo re-parsear ({patched}): "
                       f"{exc}"), [], None
    if violation:
        _remove_file_quietly(patched)
        return False, (f"La verificación de compatibilidad del config temporal "
                       f"falló: {violation}. No se ejecuta MATSim con un config "
                       "que no pasaría las comprobaciones de compatibilidad "
                       "(controler y modos teleportados)."), [], None
    summary = ("sin cambios de compatibilidad" if not changes
               else f"{len(changes)} cambio(s) de compatibilidad")
    return True, f"{summary} en la copia temporal {patched}", changes, patched


def inject_output_dir(config_path, output_abs, work_dir=None,
                      winner=POLICY_TELEPORTATION, source_is_temp=False,
                      clean_output=False):
    """Copia temporal del config con `controller.outputDirectory` = salida.

    El Controler no acepta `--output`: el directorio de simulación se lee del
    config. Para no modificar el archivo del usuario se escribe una COPIA
    (`config-<uuid8>.xml`) en el directorio del config (o en `work_dir`) y se
    devuelve su ruta para pasarla como argumento posicional. ANTES de inyectar
    se aplican los fixes de compatibilidad (`_apply_compat_fixes`: renombrar
    `controler` y deduplicar modos teleportados), de modo que el módulo que se
    crea o actualiza ya se llama `controller`.

    - Si existe `<module name="controller">` con `<param name="outputDirectory">`
      se sustituye su `value`.
    - Si el módulo existe sin el param, se añade.
    - Si el módulo no existe, se crea con el param al final de la raíz.
    - Si hay MÁS de un módulo `controller`, falla con un mensaje accionable: es
      ambiguo y `ConfigDoc` se queda con el último.
    - Si `work_dir` no existe o no es escribible, falla con un mensaje
      accionable (no se toca el original).

    `clean_output=True` (checkbox «Limpiar carpeta de salida») es el ÚNICO caso
    en que este plugin escribe `overwriteFiles`: lo fuerza a
    `deleteDirectoryIfExists` en el módulo `controller`, porque el Controler
    borra el directorio de salida antes de correr
    (`OutputDirectoryHierarchy.createDirectories`). Si el config ya traía otro
    valor, se sustituye y el mensaje lo dice explícitamente («se sustituye
    overwriteFiles=<previo> del config»): nunca ocurre en silencio.
    Con `clean_output=False` el param NO se inyecta y NO se reescribe: vale el
    default de MATSim (`failIfDirectoryExists`, que solo falla si el directorio
    tiene contenido) o el valor que el usuario haya escrito a mano en su config.
    Un `overwriteFiles` presente con `value` vacío (o sin `value`) es un valor
    inválido para `OverwriteFileSetting`: se devuelve error accionable en lugar
    de colapsarlo a «no declarado».

    Se usa el round-trip de `matsimkit.io.xmlmini` (`parse_file`/
    `serialize_doc`), que conserva DOCTYPE, encoding, comentarios (también los
    del prólogo), orden y EOL, en lugar de ElementTree. Tras escribir la copia
    se REPARSEA con matsimkit y se comprueba con
    `ConfigDoc.param("controller", "outputDirectory")`, con `overwriteFiles`
    (valor esperado: `deleteDirectoryIfExists` con `clean_output`, o el que ya
    tuviera el config) y con `_compat_violations`; si algo no coincide, se borra
    el temporal y no se devuelve ruta (la simulación no llega a arrancar).

    `source_is_temp=True` indica que `config_path` YA es una copia nuestra de
    `compat_fix_config`: en ese caso se reescribe ESE archivo en lugar de crear
    otro, de modo que el task maneja un único temporal. Nunca debe recibir el
    archivo del usuario.

    El task no pasa `work_dir`: la copia va junto al config para que las rutas
    relativas del escenario (`network.xml`, `plans`…) sigan resolviéndose
    respecto al mismo directorio. `work_dir` existe para tests y usos que
    controlen ese detalle.

    Devuelve ``(ok, mensaje, ruta_temporal)``; la ruta es ``None`` si falla.
    El borrado del temporal es responsabilidad del llamador (`finally` del
    task); aquí solo se borra cuando la propia inyección falla.
    """
    output = (output_abs or "").strip()
    error = output_error(output)
    if error:
        return False, error, None
    config_abs, target_dir, error = _source_and_target(config_path, work_dir)
    if error:
        return False, error, None
    tree, error = _parse_config(config_abs)
    if error:
        return False, error, None

    try:
        from matsimkit.io import xmlmini
        from matsimkit.io.xmlmini import ParseError
        from matsimkit.model import ConfigDoc
    except ImportError as exc:
        return False, f"{MISSING_DEPENDENCY_MSG} ({exc})", None

    overwrite = OVERWRITE_DELETE if clean_output else None
    declared_overwrite = None
    try:
        doc = ConfigDoc(tree, _config_file_info(config_abs, tree))
        compat_changes = _apply_compat_fixes(doc, winner)
        # El valor declarado se lee del ÁRBOL ya corregido (no de
        # `doc.modules`, que es una foto previa al renombrado
        # `controler`→`controller`): si el módulo legacy traía
        # `overwriteFiles`, se tiene en cuenta en lugar de perderse.
        for module in _module_nodes(tree, CONTROLLER_MODULE):
            node = _param_node(module, OVERWRITE_PARAM)
            if node is not None:
                declared_overwrite = node.get("value")
                # Un `overwriteFiles` sin valor (o con `value=""`) no es «no
                # declarado»: MATSim no sabe interpretarlo. Se falla cerrado.
                if not declared_overwrite:
                    return False, (
                        f"El config declara {OVERWRITE_PARAM} sin valor en el "
                        f"módulo '{CONTROLLER_MODULE}'. Usa uno de los valores "
                        f"de OverwriteFileSetting: {OVERWRITE_FAIL}, "
                        f"{OVERWRITE_DELETE} o {OVERWRITE_OVERWRITE}."), None
                break
        _, created = _ensure_controller_module(tree, output, overwrite)
    except RunConfigError as exc:
        return False, str(exc), None
    expected_overwrite = overwrite or declared_overwrite
    try:
        data = xmlmini.serialize_doc(tree)
        if source_is_temp:
            with open(config_abs, "wb") as handle:
                handle.write(data)
            patched = config_abs
        else:
            patched = _write_temp_config(target_dir, data)
    except OSError as exc:
        return False, (f"No se pudo escribir la copia temporal en "
                       f"{target_dir} (¿directorio de solo lectura?): {exc}"), None

    try:
        check_tree = xmlmini.parse_file(patched)
        check_doc = ConfigDoc(check_tree, _config_file_info(patched, check_tree))
        found = check_doc.param(CONTROLLER_MODULE, "outputDirectory")
        found_overwrite = check_doc.param(CONTROLLER_MODULE, OVERWRITE_PARAM)
        violation = _compat_violations(check_doc, winner)
    except (ParseError, OSError) as exc:
        _remove_file_quietly(patched)
        return False, (f"La copia temporal no se pudo re-parsear ({patched}): "
                       f"{exc}"), None
    if found != output:
        _remove_file_quietly(patched)
        return False, (f"La verificación del config temporal falló: "
                       f"outputDirectory={found!r}, esperado {output!r}."), None
    if found_overwrite != expected_overwrite:
        _remove_file_quietly(patched)
        return False, (f"La verificación del config temporal falló: "
                       f"{OVERWRITE_PARAM}={found_overwrite!r}, esperado "
                       f"{expected_overwrite!r}."), None
    if violation:
        _remove_file_quietly(patched)
        return False, (f"La verificación de compatibilidad del config temporal "
                       f"falló: {violation}."), None
    action = (f"módulo '{CONTROLLER_MODULE}' creado" if created
              else "outputDirectory actualizado")
    if compat_changes:
        action += f" (+{len(compat_changes)} fixes de compatibilidad)"
    if clean_output:
        action += f"; {OVERWRITE_PARAM}={OVERWRITE_DELETE} (limpiar salida)"
        if declared_overwrite and declared_overwrite != OVERWRITE_DELETE:
            action += (f"; se sustituye {OVERWRITE_PARAM}="
                       f"{declared_overwrite} del config")
    elif declared_overwrite:
        action += (f"; se respeta el {OVERWRITE_PARAM}="
                   f"{declared_overwrite} del config")
    return True, f"{action} en la copia temporal {patched}", patched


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


# ------------------------------------------------ resultados (F3.2, SimWrapper)

#: `[VERIFICADO]` SimWrapper registra el visor de la red en
#: `src/plugins/pluginRegistry.ts` con los patrones ``**/viz-gl-link*.y?(a)ml``
#: y ``**/viz-link*.y?(a)ml``: el nombre `viz-links-<algo>.yaml` es el que abre
#: el visor de volúmenes con la red como única capa (sin CSV).
#: Fuente: simwrapper/simwrapper master, `src/plugins/pluginRegistry.ts`.
SIMWRAPPER_VIZ_FILENAME = "viz-links-qgis2matsim.yaml"

#: `[VERIFICADO]` Campos de un `viz-links-*.yaml`: `network` acepta el
#: `output_network.xml.gz` de MATSim tal cual (`NetworkLinks.loadNetwork` solo
#: exige `network` o `geojsonFile`; `YAMLrequirementsLinks` está vacío y, sin
#: `datasets`, `showSimpleNetworkWithNoDatasets` pinta la red sola). `title` y
#: `description` son opcionales y el `projection` se omite a propósito:
#: SimWrapper lo toma de `global.coordinateSystem` del config de salida
#: (`DashboardDataManager._getEPSGfromConfig`) o pregunta al usuario, así que
#: inventarlo sería peor que dejarlo fuera.
#: Fuente: simwrapper/simwrapper master, `src/plugins/links-gl/NetworkLinks.vue`,
#: `src/js/DashboardDataManager.ts` y `docs/docs/matsim-link-vols.md`.

#: `[VERIFICADO 2026.0]` Sufijos de red que escribe el Controler, en orden de
#: preferencia. `CompressionType` de `ControllerConfigGroup` es
#: ``none(""), gzip(".gz"), lz4(".lz4"), zst(".zst")``; con `runId` vacío el
#: `[VERIFICADO]` Sufijos de volúmenes de links que escribe el Controler,
#: en orden de preferencia. `output_links.csv` con compresión.
LINKS_OUTPUT_SUFFIXES = ("output_links.csv.gz", "output_links.csv.zst",
                         "output_links.csv")

#: `[VERIFICADO]` Sufijos de trips que escribe el Controler.
TRIPS_OUTPUT_SUFFIXES = ("output_trips.xml.gz", "output_trips.xml.zst",
                         "output_trips.xml")


def find_output_links(output_dir) -> str:
    """Nombre (sin ruta) del archivo de volúmenes de links, o ``""`` si no hay.

    Busca recursivamente en subdirectorios, ya que Creario a veces genera
    los archivos en subcarpetas (p.ej. output/ITERS/it.0/).
    """
    if not output_dir:
        return ""
    try:
        # Buscar recursivamente
        for root, _dirs, files in os.walk(output_dir):
            for suffix in LINKS_OUTPUT_SUFFIXES:
                matches = [name for name in files if name.endswith(suffix)]
                if not matches:
                    continue
                exact = [name for name in matches if name == suffix]
                if exact:
                    return os.path.relpath(os.path.join(root, exact[0]), output_dir)
                try:
                    matches.sort(
                        key=lambda name: os.path.getmtime(os.path.join(root, name)),
                        reverse=True)
                except OSError:
                    matches.sort()
                return os.path.relpath(os.path.join(root, matches[0]), output_dir)
    except OSError:
        return ""
    return ""


def find_output_trips(output_dir) -> str:
    """Nombre (sin ruta) del archivo de trips, o ``""`` si no hay.

    Busca recursivamente en subdirectorios, ya que Creario a veces genera
    los archivos en subcarpetas (p.ej. output/ITERS/it.0/).
    """
    if not output_dir:
        return ""
    try:
        # Buscar recursivamente
        for root, _dirs, files in os.walk(output_dir):
            for suffix in TRIPS_OUTPUT_SUFFIXES:
                matches = [name for name in files if name.endswith(suffix)]
                if not matches:
                    continue
                exact = [name for name in matches if name == suffix]
                if exact:
                    return os.path.relpath(os.path.join(root, exact[0]), output_dir)
                try:
                    matches.sort(
                        key=lambda name: os.path.getmtime(os.path.join(root, name)),
                        reverse=True)
                except OSError:
                    matches.sort()
                return os.path.relpath(os.path.join(root, matches[0]), output_dir)
    except OSError:
        return ""
    return ""
NETWORK_OUTPUT_SUFFIXES = ("output_network.xml.gz", "output_network.xml.lz4",
                           "output_network.xml.zst", "output_network.xml")


def find_output_network(output_dir) -> str:
    """Nombre (sin ruta) de la red de salida de MATSim, o ``""`` si no hay.

    Se prefiere el nombre exacto (`output_network.xml.gz`) sobre el prefijado
    con el `runId`, y dentro de cada sufijo el más reciente (`mtime`): dos
    corridas en el mismo directorio dejan varios `<runId>.output_network.*` y
    el viz debe apuntar a la última, no al orden alfabético.

    Busca recursivamente en subdirectorios, ya que Creario a veces genera
    los archivos en subcarpetas (p.ej. output/ITERS/it.0/).
    """
    if not output_dir:
        return ""
    try:
        # Buscar recursivamente
        for root, _dirs, files in os.walk(output_dir):
            for suffix in NETWORK_OUTPUT_SUFFIXES:
                matches = [name for name in files if name.endswith(suffix)]
                if not matches:
                    continue
                exact = [name for name in matches if name == suffix]
                if exact:
                    return os.path.relpath(os.path.join(root, exact[0]), output_dir)
                try:
                    matches.sort(
                        key=lambda name: os.path.getmtime(os.path.join(root, name)),
                        reverse=True)
                except OSError:
                    matches.sort()
                return os.path.relpath(os.path.join(root, matches[0]), output_dir)
    except OSError:
        return ""
    return ""


def _yaml_quote(text) -> str:
    """Escalar YAML entre comillas simples (solo hay que duplicar la comilla)."""
    return "'" + str(text).replace("'", "''") + "'"


def simwrapper_viz_yaml(network: str, title: str = "", description: str = "") -> str:
    """YAML de SimWrapper (`viz-links-*.yaml`) para una red de MATSim.

    Solo usa campos VERIFICADOS contra simwrapper/simwrapper (ver
    `SIMWRAPPER_VIZ_FILENAME`): `title`, `description` y `network`. No se
    inventan `projection`, `csvFile`, `zoom` ni `center`: sin `csvFile` el visor
    pinta la red sola y la proyección sale del config de salida.
    """
    if title:
        head = f"title: {_yaml_quote(title)}\n"
    else:
        head = ""
    if description:
        head += f"description: {_yaml_quote(description)}\n"
    return (
        "# Generado por QGIS2MATSim (F3.2). Ábrelo con SimWrapper\n"
        "# (https://simwrapper.app) apuntando a esta carpeta.\n"
        f"{head}network: {_yaml_quote(network)}\n")


def ensure_simwrapper_viz(output_dir) -> tuple[bool | None, str, str]:
    """Escribe el `viz-links-qgis2matsim.yaml` de la salida de una corrida.

    Devuelve ``(ok, mensaje, ruta)``:

    - ``True``: fichero escrito o ya al día.
    - ``None``: no aplica y no es un problema (sin directorio de salida o sin
      `*output_network.xml*`); el llamador lo registra como información.
    - ``False``: error real de escritura/lectura (se reporta como warning).

    El YAML es el mínimo verificado (`simwrapper_viz_yaml`) y se reescribe solo
    si su contenido cambió, para no tocar el `mtime` de una corrida a otra; si
    se pisa un `viz-links-qgis2matsim.yaml` previo con otro contenido, el
    mensaje lo dice («regenerado»). Un archivo ilegible (p. ej.
    `UnicodeDecodeError`) se trata como contenido distinto y se regenera; un
    directorio de solo lectura o un viz que es un directorio se reportan como
    ``ok=False`` sin propagar la excepción.
    """
    output_dir = (output_dir or "").strip()
    if not output_dir:
        return None, "No hay directorio de salida.", ""
    if not os.path.isdir(output_dir):
        return False, f"El directorio de salida no existe: {output_dir}", ""
    network = find_output_network(output_dir)
    if not network:
        return None, (f"No se encontró ningún *output_network.xml* en "
                      f"{output_dir}; no se genera el viz de SimWrapper."), ""
    text = simwrapper_viz_yaml(
        network,
        title="Red de MATSim",
        description=("Red de la simulación importada con QGIS2MATSim. El visor "
                     "de volúmenes de SimWrapper usa las coordenadas del "
                     "config de salida."))
    path = os.path.join(output_dir, SIMWRAPPER_VIZ_FILENAME)
    existed = False
    try:
        if os.path.isfile(path):
            existed = True
            with open(path, encoding="utf-8", errors="replace") as handle:
                if handle.read() == text:
                    return True, f"viz de SimWrapper ya estaba al día: {path}", path
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
    except (OSError, UnicodeDecodeError) as exc:
        return False, f"No se pudo escribir el viz de SimWrapper ({path}): {exc}", ""
    action = "regenerado" if existed else "generado"
    return True, f"viz de SimWrapper {action}: {path}", path


# ------------------------------------------------------------------ memoria
#
# Heurística DECLARADA, no exacta: sirve para avisar antes de lanzar, no para
# prometer nada. `available_ram_mb` evita psutil (no está en el Python de QGIS)
# y no lanza nunca: sin dato, el chequeo de RAM libre simplemente se omite.

#: Memoria por agente de la heurística (KB). Sale de la corrida real de
#: Hannover 1%: ~66k agentes con `-Xmx6g` agotaron el heap en el mobsim.
AGENT_MEMORY_KB = 90

#: Base fija del proceso MATSim (JVM, Controler, escritura de salida), en MB.
BASE_MEMORY_MB = 1024

#: Bytes de 1 MB y 1 GB (1024**2 y 1024**3 en un solo sitio).
MEGABYTE_BYTES = 1024 ** 2
GIGABYTE_BYTES = 1024 ** 3

#: Bloque de lectura al contar agentes (el plans se recorre en streaming).
COUNT_CHUNK_BYTES = 1 << 20

#: Tope de bytes DESCOMPRIMIDOS que se recorren contando agentes. Un plans de
#: varios GB recorrido entero en el hilo de UI congelaría QGIS decenas de
#: segundos; al llegar al tope los agentes se extrapolan por tamaño de archivo.
MAX_COUNT_BYTES = 256 * MEGABYTE_BYTES

#: Tag de persona del plans. El patrón exige el byte de frontera para no contar
#: `<personAttributes>` como si fuera un agente.
_PERSON_TAG = b"<person"
_PERSON_PATTERN = re.compile(rb"<person[\s/>]")

#: Bytes que se retienen entre bloques: el patrón mide 8 bytes (tag + frontera)
#: y 7 es su longitud menos uno, así ningún match cabe entero en el solape.
_PERSON_OVERLAP = len(_PERSON_TAG)

#: Caché de estimaciones por firma (ruta, tamaño, mtime) de config y plans:
#: relanzar el mismo escenario no vuelve a recorrer el plans.
_ESTIMATE_CACHE = {}
_ESTIMATE_CACHE_MAX = 8

#: Nombre legible de cada compresión en los mensajes de error.
_DECOMPRESSOR_NAMES = {
    "gz": "gzip", "bz2": "bz2", "zst": "zstandard", "lz4": "lz4"}


class PlansCompressionError(RuntimeError):
    """El plans está comprimido y esta instalación no tiene el descompresor."""

    def __init__(self, path, kind):
        self.path = str(path)
        self.kind = kind
        name = _DECOMPRESSOR_NAMES.get(kind, kind)
        super().__init__(f"{self.path} requiere el descompresor {name}")


def available_ram_mb() -> int | None:
    """RAM disponible del sistema en MB, o ``None`` si no se puede saber.

    Fuentes (sin psutil, que no está disponible en el Python de QGIS):

    - Linux: ``MemAvailable`` de ``/proc/meminfo``.
    - Windows: ``GlobalMemoryStatusEx`` (``ullAvailPhys``) vía ctypes.
    - Otra plataforma (o lectura fallida): ``None``; el llamador omite el
      chequeo en vez de fallar.

    Nunca lanza: cualquier error de lectura/ctypes se traduce a ``None``.
    """
    if os.name == "nt":
        try:
            import ctypes

            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = _MemoryStatusEx()
            status.dwLength = ctypes.sizeof(_MemoryStatusEx)
            kernel32 = ctypes.windll.kernel32
            kernel32.GlobalMemoryStatusEx.argtypes = [
                ctypes.POINTER(_MemoryStatusEx)]
            kernel32.GlobalMemoryStatusEx.restype = ctypes.c_int
            if not kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return None
            return int(status.ullAvailPhys // (1024 * 1024))
        except Exception:  # noqa: BLE001 - sin dato no hay aviso, no hay error
            return None
    try:
        with open("/proc/meminfo", "r", encoding="ascii",
                  errors="replace") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def _plans_compression(path) -> str | None:
    """Tipo de compresión del plans (``"gz"``/``"bz2"``/``"zst"``/``"lz4"``).

    Prefiere la MAGIA de `matsimkit.compress.detect_kind` (no depende de la
    extensión, así también detecta un XML comprimido sin sufijo); sin
    matsimkit cae al sufijo (`compression_kind`). `.lz4` (eventos de MATSim)
    se reconoce solo por sufijo: el plugin no tiene descompresor lz4.
    """
    try:
        from matsimkit.compress import detect_kind
    except ImportError:
        detect_kind = None
    if detect_kind is not None:
        try:
            kind = detect_kind(path)
        except Exception:  # noqa: BLE001 - la detección no puede bloquear
            kind = None
        if kind:
            return kind
    kind = compression_kind(path)
    if kind:
        return kind
    return "lz4" if str(path).lower().endswith(".lz4") else None


def _open_scenario_binary(path):
    """Abre un XML de escenario descomprimiendo si hace falta.

    Usa `matsimkit.compress.open_binary` (única fuente del plugin) cuando hay
    compresión; si no está disponible cae a gzip/bz2 de la stdlib. Una
    compresión sin descompresor (`.zst` sin zstandard, `.lz4`) lanza
    `PlansCompressionError`: abrirla en crudo contaría basura y reportaría un
    falso «el plans no contiene agentes».
    """
    kind = _plans_compression(path)
    if kind is None:
        return open(path, "rb")
    # `matsimkit.compress` abre en crudo lo que no sabe descomprimir: se corta
    # aquí para no contar basura de un `.lz4` (eventos de MATSim).
    if kind not in ("gz", "bz2", "zst"):
        raise PlansCompressionError(path, kind)
    try:
        from matsimkit.compress import open_binary
    except ImportError:
        open_binary = None
    if open_binary is not None:
        try:
            return open_binary(path)
        except Exception:  # noqa: BLE001 - p. ej. CompressUnavailable
            pass
    if kind == "gz":
        return gzip.open(path, "rb")
    if kind == "bz2":
        return bz2.open(path, "rb")
    raise PlansCompressionError(path, kind)


def _count_plans_agents(plans_path, max_bytes=None):
    """Cuenta agentes del plans en streaming.

    Devuelve ``(agentes, bytes_leídos, truncado)``. Se lee por bloques y se
    cuenta el patrón ``<person`` + byte de frontera (así `<personAttributes>`
    no cuenta como agente). `max_bytes` limita los bytes DESCOMPRIMIDOS
    leídos: al agotarse, `truncado` es True y el llamador extrapola. Puede
    lanzar `PlansCompressionError` u `OSError`.
    """
    limit = MAX_COUNT_BYTES if max_bytes is None else int(max_bytes)
    count = 0
    read_bytes = 0
    truncated = False
    tail = b""
    with _open_scenario_binary(plans_path) as handle:
        while True:
            block = handle.read(min(COUNT_CHUNK_BYTES, limit - read_bytes))
            if not block:
                break
            data = tail + block
            count += sum(1 for _ in _PERSON_PATTERN.finditer(data))
            read_bytes += len(block)
            tail = data[-_PERSON_OVERLAP:]
            if read_bytes >= limit:
                truncated = bool(handle.read(1))
                break
    return count, read_bytes, truncated


def _file_signature(path):
    """``(ruta normalizada, tamaño, mtime_ns)`` o ``None`` si no se puede leer."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (os.path.normcase(os.path.abspath(path)), stat.st_size,
            stat.st_mtime_ns)


def _expected_plans_bytes(path) -> int:
    """Tamaño DESCOMPRIMIDO estimado del plans (para extrapolar el conteo).

    Sin compresión es el tamaño real. Con compresión aplica el factor ×10 de
    `import_logic.estimated_xml_bytes` (misma convención que el aviso de
    importación: el XML de MATSim comprime ~8×, así que sobreestima algo).
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return 0
    return estimated_xml_bytes(os.path.basename(path), size)


def _config_input_path(config_path, module, param) -> str:
    """Valor de `<module name="module"><param name="param">` del config.

    Devuelve ``""`` si el módulo o el param no existen. Lanza `OSError` o
    `ElementTree.ParseError` si el config no se puede leer; el llamador lo
    traduce a un motivo.
    """
    tree = ElementTree.parse(config_path)
    for node in tree.iter("module"):
        if node.get("name") != module:
            continue
        for param_node in node.iter("param"):
            if param_node.get("name") == param:
                value = param_node.get("value")
                if value is None:
                    value = param_node.text or ""
                return value.strip()
    return ""


def _resolve_input(config_dir, value):
    """Ruta absoluta del input del config (relativas contra el dir del config)."""
    if not value:
        return ""
    if not os.path.isabs(value):
        value = os.path.join(config_dir, value)
    return os.path.abspath(value)


def estimate_scenario_gb(config_path):
    """Estima la memoria recomendada del escenario. Devuelve ``(gb, texto)``.

    Heurística declarada, NO una medida: cuenta agentes del ``plans`` en
    streaming y aplica ``agentes × AGENT_MEMORY_KB`` + 1 GB base; el tamaño
    comprimido de la red se suma por completitud, pero es despreciable. El
    texto lo declara cota inferior porque solo mira agentes del plans (ni
    facilities, ni eventos, ni rutas).

    MATSim resuelve los inputs del config contra el directorio del config
    (`ConfigReader`), no contra el cwd: las rutas relativas se resuelven ahí.
    Verificado en la corrida Hannover del 18/11 (en los logs la red relativa
    cargó desde el directorio del config).

    Se leen como máximo `MAX_COUNT_BYTES` DESCOMPRIMIDOS y, si el plans es
    mayor, los agentes se extrapolan por tamaño de archivo: el hilo de UI
    nunca se congela decenas de segundos. El resultado se cachea por firma
    (ruta, tamaño, mtime) de config y plans.

    Devuelve ``(gb_estimados, "N agentes, ~X GB recomendados (estimación; …)")``
    o ``(None, motivo)`` si no se puede estimar (config ilegible, sin
    ``inputPlansFile``, plans ausente, compresión sin descompresor o sin
    agentes). Nunca lanza.
    """
    try:
        config_path = str(config_path or "").strip()
        if not config_path:
            return None, "No hay config.xml del escenario."
        config_dir = os.path.dirname(os.path.abspath(config_path))
        plans_value = _config_input_path(config_path, "plans", "inputPlansFile")
        if not plans_value:
            return None, ("El config no declara "
                          "plans/inputPlansFile; no se puede estimar.")
        plans_path = _resolve_input(config_dir, plans_value)
        if not os.path.isfile(plans_path):
            return None, f"No se encontró el plans del config: {plans_path}"
        network_value = _config_input_path(
            config_path, "network", "inputNetworkFile")
        network_path = _resolve_input(config_dir, network_value)
        network_bytes = 0
        if network_path and os.path.isfile(network_path):
            try:
                network_bytes = os.path.getsize(network_path)
            except OSError:
                network_bytes = 0
        key = (_file_signature(config_path), _file_signature(plans_path),
               network_path, _file_signature(network_path))
        cached = _ESTIMATE_CACHE.get(key)
        if cached is not None:
            return cached
        agents, read_bytes, truncated = _count_plans_agents(plans_path)
        if agents <= 0:
            return None, f"El plans no contiene agentes: {plans_path}"
        if truncated:
            expected = _expected_plans_bytes(plans_path)
            if expected > read_bytes:
                agents = max(1, int(round(agents * expected / read_bytes)))
        total_bytes = (agents * AGENT_MEMORY_KB * 1024
                       + BASE_MEMORY_MB * MEGABYTE_BYTES + network_bytes)
        gb = round(total_bytes / GIGABYTE_BYTES, 2)
        agents_text = f"{agents} agentes"
        if truncated:
            agents_text += " (extrapolado)"
        result = (gb, f"{agents_text}, ~{gb:.1f} GB recomendados (estimación; "
                      "cota inferior: solo agentes del plans)")
        if len(_ESTIMATE_CACHE) >= _ESTIMATE_CACHE_MAX:
            _ESTIMATE_CACHE.pop(next(iter(_ESTIMATE_CACHE)), None)
        _ESTIMATE_CACHE[key] = result
        return result
    except PlansCompressionError as exc:
        return None, f"No se puede estimar la memoria: {exc}."
    except OSError as exc:
        return None, f"No se pudo leer el plans ({type(exc).__name__})."
    except Exception as exc:  # noqa: BLE001 - la estimación nunca bloquea
        return None, ("No se pudo estimar la memoria del escenario "
                      f"({type(exc).__name__}).")


def memory_warnings(memory_gb, estimated_gb=None, avail_mb=None) -> list[str]:
    """Avisos de memoria antes de lanzar; lista vacía si todo encaja.

    - ``memory_gb < estimated_gb``: la JVM podría quedarse corta (recomienda
      ``ceil(estimated_gb)``).
    - ``memory_gb * 1024 > avail_mb``: se asigna más RAM de la libre; conviene
      cerrar aplicaciones o bajar ``-Xmx``.

    ``estimated_gb``/``avail_mb`` en ``None`` desactivan su chequeo (dato no
    disponible: no se inventa un aviso).
    """
    try:
        memory = float(memory_gb)
    except (TypeError, ValueError):
        return []
    avisos = []
    if estimated_gb is not None:
        try:
            estimated = float(estimated_gb)
        except (TypeError, ValueError):
            estimated = None
        if estimated is not None and estimated > 0 and memory < estimated:
            recommended = math.ceil(estimated)
            avisos.append(
                f"La memoria configurada para la JVM ({memory:g} GB) es menor "
                f"que la estimada para el escenario (~{estimated:.1f} GB); se "
                f"recomiendan al menos {recommended} GB.")
    if avail_mb is not None:
        try:
            available = float(avail_mb)
        except (TypeError, ValueError):
            available = None
        if available is not None and memory * 1024 > available:
            avisos.append(
                f"Se asignan {memory:g} GB a la JVM pero la RAM libre del "
                f"sistema es de {available:.0f} MB: cierra otras aplicaciones "
                "o reduce la memoria del motor antes de lanzar.")
    return avisos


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
