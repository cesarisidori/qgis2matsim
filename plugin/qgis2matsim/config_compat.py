"""Compatibilidad del config de MATSim ≥2025 y copia temporal.

`compat_fix_config` escribe SIEMPRE una copia temporal
(`config-<uuid8>.xml`) con los fixes de `ConfigAliases` /
`RoutingConfigGroup.checkConsistency` (`controler` → `controller` y modos
teleportados fuera de `networkModes`); el archivo del usuario nunca se escribe.
La declaración del directorio de salida (`inject_output_dir`) vive en
`outputs.py`, junto al descubrimiento de la salida de la corrida.

El módulo es parte de la división del Hito 2.1b; `run_logic` re-exporta estos
nombres. La justificación de cada regla (con las fuentes de matsim-libs) está
en los docstrings de las funciones, conservados de `run_logic`.
"""

from __future__ import annotations

import os
import uuid

try:  # dentro del paquete del plugin
    from .import_logic import MISSING_DEPENDENCY_MSG
    from .runner import RunConfigError, _norm_path
except ImportError:  # pruebas: módulo suelto con el directorio del plugin en sys.path
    from import_logic import MISSING_DEPENDENCY_MSG
    from runner import RunConfigError, _norm_path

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

