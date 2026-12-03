"""Salidas de MATSim: declaración del directorio, descubrimiento y viz.

- `inject_output_dir`: copia temporal del config con
  `controller.outputDirectory` = salida (y, con `clean_output`,
  `overwriteFiles=deleteDirectoryIfExists`). Frontera del Hito 2.1b: la
  inyección del directorio de salida se agrupa aquí con su descubrimiento
  posterior; la compatibilidad pura del config vive en `config_compat`.
- `find_output_network`/`find_output_links`/`find_output_trips`: localizan el
  archivo de la última corrida (recursivo, nombre exacto y mtime).
- `ensure_simwrapper_outputs`: escribe el `viz-links-qgis2matsim.yaml` (red y,
  si existe, `output_links.csv`) y el `dashboard-qgis2matsim.yaml` (paneles
  con `modestats.csv`/`scorestats.csv`, o los `.txt` heredados), con los
  campos verificados en https://docs.simwrapper.app. `ensure_simwrapper_viz`
  es el envoltorio compatible que ya llama la tarea de corrida.

El módulo es parte de la división del Hito 2.1b; `run_logic` re-exporta estos
nombres.
"""

from __future__ import annotations

import os

try:  # dentro del paquete del plugin
    from .config_compat import (CONTROLLER_MODULE, OVERWRITE_DELETE,
                                OVERWRITE_FAIL, OVERWRITE_OVERWRITE,
                                OVERWRITE_PARAM, POLICY_TELEPORTATION,
                                _apply_compat_fixes, _compat_violations,
                                _config_file_info, _ensure_controller_module,
                                _module_nodes, _param_node, _parse_config,
                                _remove_file_quietly, _source_and_target,
                                _write_temp_config)
    from .import_logic import MISSING_DEPENDENCY_MSG
    from .runner import RunConfigError, output_error
except ImportError:  # pruebas: módulo suelto con el directorio del plugin en sys.path
    from config_compat import (CONTROLLER_MODULE, OVERWRITE_DELETE,
                               OVERWRITE_FAIL, OVERWRITE_OVERWRITE,
                               OVERWRITE_PARAM, POLICY_TELEPORTATION,
                               _apply_compat_fixes, _compat_violations,
                               _config_file_info, _ensure_controller_module,
                               _module_nodes, _param_node, _parse_config,
                               _remove_file_quietly, _source_and_target,
                               _write_temp_config)
    from import_logic import MISSING_DEPENDENCY_MSG
    from runner import RunConfigError, output_error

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
#: El `csvFile` opcional está documentado en
#: https://docs.simwrapper.app/docs/link-vols (primera columna = id de link).

#: `[VERIFICADO]` SimWrapper descubre dashboards con el glob
#: ``dashboard*.y?(a)ml`` sobre la carpeta actual y sus padres. Fuente:
#: simwrapper/simwrapper `src/js/HTTPFileSystem.ts` (``const dashboard =
#: 'dashboard*.y?(a)ml'``). El panel ``type: csv`` está registrado en
#: `src/dash-panels/_allPanels.ts` y documentado en
#: https://docs.simwrapper.app/docs/csv; el encabezado (`header.tab`,
#: `header.title`) y el mapa `layout` en
#: https://docs.simwrapper.app/docs/guide-dashboards.
SIMWRAPPER_DASHBOARD_FILENAME = "dashboard-qgis2matsim.yaml"

#: `[VERIFICADO 2026.0]` Tablas que escribe el Controler en la raíz de la
#: salida (con `runId` no vacío llevan el prefijo `<runId>.`):
#:
#: - `modestats.csv`: ``matsim-libs`` ``matsim/src/main/java/org/matsim/
#:   analysis/ModeStatsControllerListener.java`` (`writeCsv`, l.197-217)
#:   escribe ``iteration`` y **una columna por modo** (``iteration;car;walk``),
#:   una fila por iteración. No es una tabla métrica×modo.
#: - `scorestats.csv`: ``.../ScoreStatsControlerListener.java`` (l.88-103)
#:   escribe ``iteration;avg_executed;avg_worst;avg_average;avg_best``.
#:
#: El delimitador es ``GlobalConfigGroup.defaultDelimiter`` (``;`` por
#: defecto). SimWrapper lo autodetecta con PapaParse
#: (`src/workers/DataFetcher.worker.ts`: ``delimitersToGuess: ['\\t', ';',
#: ',', ' ']``), así que el panel ``type: csv`` lee el archivo real sin
#: conversión. Se mantienen los sufijos ``.txt`` como respaldo de versiones
#: antiguas/contribs y porque los ejemplos de SimWrapper usan
#: ``*modestats.txt`` (`docs/docs/guide-dashboards.md`); el ``.csv`` real del
#: Controler tiene prioridad.
MODESTATS_OUTPUT_SUFFIXES = ("modestats.csv", "modestats.txt")
SCORESTATS_OUTPUT_SUFFIXES = ("scorestats.csv", "scorestats.txt")

#: `[VERIFICADO]` Sufijos de volúmenes de links que escribe el Controler,
#: en orden de preferencia. `output_links.csv` con compresión.
LINKS_OUTPUT_SUFFIXES = ("output_links.csv.gz", "output_links.csv.zst",
                         "output_links.csv")

#: `[VERIFICADO]` Sufijos de trips que escribe el Controler. El CSV es
#: preferible al XML: se parsea directo a una capa OD con atributos
#: (person/dep_time/trav_time/main_mode/traveled_distance) sin pasar el XML
#: crudo a OGR. `ControllerConfigGroup.writeTripsInterval` escribe
#: ``output_trips.csv``; el XML se mantiene como respaldo.
TRIPS_OUTPUT_SUFFIXES = ("output_trips.csv.gz", "output_trips.csv.zst",
                         "output_trips.csv", "output_trips.xml.gz",
                         "output_trips.xml.zst", "output_trips.xml")


def _has_excluded_prefix(name: str, prefixes) -> bool:
    """¿Algún componente del nombre (separado por `.`) empieza por un prefijo?

    MATSim deja estadísticas por segmento junto a las globales
    (``ph_modestats.csv``, ``pkm_modestats.csv`` y sus variantes con
    ``<runId>.``). Nunca deben usarse como la tabla global: un archivo por
    modo no trae todos los modos y falsearía el dashboard/comparador.
    """
    if not prefixes:
        return False
    return any(part.startswith(prefix)
               for part in name.split(".")
               for prefix in prefixes)


def _find_output_name(output_dir, suffixes,
                      exclude_prefixes=()) -> str:
    """Nombre relativo del primer sufijo presente, preferentemente exacto.

    Recorre `output_dir` en profundidad (Creario deja archivos en subcarpetas,
    p. ej. `output/ITERS/it.0/`). Dentro de un sufijo, el nombre exacto gana
    al prefijado con `runId`; si solo hay prefijados, gana el más reciente por
    `mtime`. `exclude_prefixes` descarta nombres con un componente que empiece
    por ellos (estadísticas por segmento ``ph_``/``pkm_``).
    """
    if not output_dir:
        return ""
    try:
        for root, _dirs, files in os.walk(output_dir):
            for suffix in suffixes:
                matches = [name for name in files
                           if name.endswith(suffix)
                           and not _has_excluded_prefix(
                               name, exclude_prefixes)]
                if not matches:
                    continue
                exact = [name for name in matches if name == suffix]
                if exact:
                    return os.path.relpath(
                        os.path.join(root, exact[0]), output_dir)
                try:
                    matches.sort(
                        key=lambda name: os.path.getmtime(
                            os.path.join(root, name)),
                        reverse=True)
                except OSError:
                    matches.sort()
                return os.path.relpath(
                    os.path.join(root, matches[0]), output_dir)
    except OSError:
        return ""
    return ""


def find_output_links(output_dir) -> str:
    """Nombre (sin ruta) del archivo de volúmenes de links, o ``""`` si no hay.

    Busca recursivamente en subdirectorios, ya que Creario a veces genera
    los archivos en subcarpetas (p.ej. output/ITERS/it.0/).
    """
    return _find_output_name(output_dir, LINKS_OUTPUT_SUFFIXES)


def find_output_trips(output_dir) -> str:
    """Nombre (sin ruta) del archivo de trips, o ``""`` si no hay.

    Busca recursivamente en subdirectorios, ya que Creario a veces genera
    los archivos en subcarpetas (p.ej. output/ITERS/it.0/).
    """
    return _find_output_name(output_dir, TRIPS_OUTPUT_SUFFIXES)


#: `[VERIFICADO 2026.0]` Sufijos de red que escribe el Controler, en orden de
#: preferencia. `CompressionType` de `ControllerConfigGroup` es
#: ``none(""), gzip(".gz"), lz4(".lz4"), zst(".zst")``; con `runId` vacío el
#: archivo es exactamente `output_network.xml.<compresión>`.
#: El ``.lz4`` se EXCLUYE: matsimkit solo descomprime .gz/.bz2/.zst y nadie
#: lee lz4; `find_output_lz4_network` lo detecta para avisar en su lugar.
NETWORK_OUTPUT_SUFFIXES = ("output_network.xml.gz", "output_network.xml.zst",
                           "output_network.xml")

NETWORK_LZ4_SUFFIXES = ("output_network.xml.lz4",)


def find_output_network(output_dir) -> str:
    """Nombre (sin ruta) de la red de salida de MATSim, o ``""`` si no hay.

    Se prefiere el nombre exacto (`output_network.xml.gz`) sobre el prefijado
    con el `runId`, y dentro de cada sufijo el más reciente (`mtime`): dos
    corridas en el mismo directorio dejan varios `<runId>.output_network.*` y
    el viz debe apuntar a la última, no al orden alfabético.

    Busca recursivamente en subdirectorios, ya que Creario a veces genera
    los archivos en subcarpetas (p.ej. output/ITERS/it.0/).
    """
    return _find_output_name(output_dir, NETWORK_OUTPUT_SUFFIXES)


def find_output_lz4_network(output_dir) -> str:
    """Nombre de una red de salida comprimida en ``.lz4``, o ``""``.

    `find_output_network` excluye el ``.lz4`` porque el plugin no sabe
    descomprimirlo; este detección sirve para avisar al usuario en vez de
    reportar un genérico «no hay red de salida».
    """
    return _find_output_name(output_dir, NETWORK_LZ4_SUFFIXES)


def find_output_modestats(output_dir) -> str:
    """Ruta relativa de `modestats.csv` (o `modestats.txt`) del Controler.

    Ignora las estadísticas por segmento ``ph_modestats.*``/``pkm_modestats.*``:
    solo la tabla global sirve para el dashboard.
    """
    return _find_output_name(output_dir, MODESTATS_OUTPUT_SUFFIXES,
                             exclude_prefixes=("ph_", "pkm_"))


def find_output_scorestats(output_dir) -> str:
    """Ruta relativa de `scorestats.csv` (o `scorestats.txt`) del Controler."""
    return _find_output_name(output_dir, SCORESTATS_OUTPUT_SUFFIXES,
                             exclude_prefixes=("ph_", "pkm_"))


def _yaml_quote(text) -> str:
    """Escalar YAML entre comillas simples (solo hay que duplicar la comilla)."""
    return "'" + str(text).replace("'", "''") + "'"


def _yaml_path(path) -> str:
    """Ruta citada para YAML, con `/` (SimWrapper no interpreta `\\`)."""
    return _yaml_quote(str(path).replace("\\", "/"))


def simwrapper_viz_yaml(network: str, title: str = "",
                        description: str = "", csv_file: str = "") -> str:
    """YAML de SimWrapper (`viz-links-*.yaml`) para una red de MATSim.

    Emite los campos documentados en
    https://docs.simwrapper.app/docs/link-vols: `title`, `description`,
    `csvFile` (opcional; la primera columna del CSV debe ser el id de link) y
    `network`. No se inventan `projection`, `zoom`, `center`, `display` ni
    `csvBase`: la proyección sale del config de salida y, sin `display`, el
    visor pinta la red y permite elegir la columna del CSV desde la UI.

    Sin `csv_file` el YAML queda como el mínimo del Hito 2.1b (red sola).
    """
    head = ""
    if title:
        head += f"title: {_yaml_quote(title)}\n"
    if description:
        head += f"description: {_yaml_quote(description)}\n"
    if csv_file:
        head += f"csvFile: {_yaml_path(csv_file)}\n"
    return (
        "# Generado por QGIS2MATSim (F3.2). Ábrelo con SimWrapper\n"
        "# (https://simwrapper.app) apuntando a esta carpeta.\n"
        f"{head}network: {_yaml_path(network)}\n")


def simwrapper_dashboard_yaml(modestats: str = "",
                              scorestats: str = "") -> str:
    """YAML de `dashboard-qgis2matsim.yaml` con paneles ``type: csv``.

    El encabezado (`header.tab`, `header.title`, `header.description`) y el
    mapa `layout` siguen https://docs.simwrapper.app/docs/guide-dashboards;
    el panel `csv` y su campo `dataset` están documentados en
    https://docs.simwrapper.app/docs/csv y registrados en
    `src/dash-panels/_allPanels.ts`. No se inventan campos: sin
    `modestats`/`scorestats` devuelve ``""`` (el llamador no escribe nada).

    `modestats`/`scorestats` son los nombres reales descubiertos (hoy
    `modestats.csv`/`scorestats.csv`, con ``;`` y una columna por modo en el
    primero; ver `MODESTATS_OUTPUT_SUFFIXES`). El panel no necesita
    delimitador: PapaParse lo autodetecta.
    """
    if not modestats and not scorestats:
        return ""
    panels = []
    if modestats:
        panels.append(("stats_modestats", "Estadísticas por modo", modestats))
    if scorestats:
        panels.append(("stats_scorestats",
                       "Puntuaciones por iteración", scorestats))
    lines = [
        "# Generado por QGIS2MATSim (Hito 3.1). Esquema verificado en",
        "# https://docs.simwrapper.app/docs/guide-dashboards y",
        "# https://docs.simwrapper.app/docs/csv.",
        "# dataset = archivo real del Controler: modestats.csv es",
        "# 'iteration;modo1;modo2...' (una columna por modo) y",
        "# scorestats.csv es 'iteration;avg_executed;avg_worst;avg_average;avg_best'.",
        "# PapaParse del cliente autodetecta el ';'.",
        "header:",
        "  tab: 'Resultados'",
        "  title: 'Resultados de la simulación MATSim'",
        ("  description: 'Paneles generados por QGIS2MATSim a partir de los "
         "archivos de salida del Controler.'"),
        "layout:",
    ]
    for key, title, dataset in panels:
        lines.extend([
            f"  {key}:",
            "    type: csv",
            f"    title: {_yaml_quote(title)}",
            f"    dataset: {_yaml_path(dataset)}",
        ])
    return "\n".join(lines) + "\n"


def _write_if_changed(path, text, label) -> tuple[bool, str]:
    """Escribe `text` en `path` solo si cambió; devuelve ``(ok, mensaje)``."""
    existed = False
    try:
        if os.path.isfile(path):
            existed = True
            with open(path, encoding="utf-8", errors="replace") as handle:
                if handle.read() == text:
                    return True, f"{label} ya estaba al día: {path}"
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
    except (OSError, UnicodeDecodeError) as exc:
        return False, f"No se pudo escribir el {label} ({path}): {exc}"
    action = "regenerado" if existed else "generado"
    return True, f"{label} {action}: {path}"


def _remove_generated(path) -> bool:
    """Borra un YAML nuestro que ya no aplica; ``False`` si no había."""
    if not os.path.isfile(path):
        return False
    try:
        os.remove(path)
    except OSError:
        return False
    return True


def _ensure_viz(output_dir) -> tuple[bool | None, str, str]:
    """``(ok, mensaje, ruta)`` del viz; asume que `output_dir` ya existe."""
    network = find_output_network(output_dir)
    path = os.path.join(output_dir, SIMWRAPPER_VIZ_FILENAME)
    if not network:
        if _remove_generated(path):
            return None, (f"viz de SimWrapper eliminado (sin red): {path}; no "
                          f"se encontró ningún *output_network.xml* en "
                          f"{output_dir}."), ""
        return None, (f"No se encontró ningún *output_network.xml* en "
                      f"{output_dir}; no se genera el viz de SimWrapper."), ""
    text = simwrapper_viz_yaml(
        network,
        title="Red de MATSim",
        description=("Red de la simulación importada con QGIS2MATSim. El visor "
                     "de volúmenes de SimWrapper usa las coordenadas del "
                     "config de salida."),
        csv_file=find_output_links(output_dir))
    status, message = _write_if_changed(path, text, "viz de SimWrapper")
    return status, message, path if status else ""


def ensure_simwrapper_dashboard(output_dir) -> tuple[bool | None, str, str]:
    """Escribe el `dashboard-qgis2matsim.yaml` de la salida de una corrida.

    Devuelve ``(ok, mensaje, ruta)`` con la misma semántica que
    `ensure_simwrapper_viz`: ``True`` (escrito o al día), ``None`` (no hay
    `modestats.csv`/`scorestats.csv` ni sus `.txt`; no es un problema) o
    ``False`` (error de escritura). Si las tablas desaparecen de la salida, se
    borra el dashboard generado para no dejar paneles que apunten a archivos
    ausentes.
    """
    output_dir = (output_dir or "").strip()
    if not output_dir:
        return None, "No hay directorio de salida.", ""
    if not os.path.isdir(output_dir):
        return False, f"El directorio de salida no existe: {output_dir}", ""
    modestats = find_output_modestats(output_dir)
    scorestats = find_output_scorestats(output_dir)
    path = os.path.join(output_dir, SIMWRAPPER_DASHBOARD_FILENAME)
    if not modestats and not scorestats:
        if _remove_generated(path):
            return None, (f"dashboard de SimWrapper eliminado (sin "
                          f"modestats/scorestats): {path}"), ""
        return None, (f"No se encontraron modestats.csv/scorestats.csv (ni "
                      f"sus .txt) en {output_dir}; no se genera el dashboard "
                      f"de SimWrapper."), ""
    text = simwrapper_dashboard_yaml(modestats, scorestats)
    status, message = _write_if_changed(path, text, "dashboard de SimWrapper")
    return status, message, path if status else ""


def ensure_simwrapper_outputs(output_dir) -> tuple[
        bool | None, str, dict[str, str]]:
    """Genera el viz y el dashboard de SimWrapper de una salida de corrida.

    API para la UI (Hito 3.1): devuelve ``(ok, mensaje, rutas)`` donde
    ``rutas`` puede traer ``"viz"`` y/o ``"dashboard"``. Aplica a ambos la
    regla de tres estados de `ensure_simwrapper_viz`:

    - ``True``: al menos un YAML escrito/al día y ninguno falló.
    - ``None``: no aplica (sin red y sin tablas de estadísticas).
    - ``False``: algún error real de escritura/lectura.
    """
    output_dir = (output_dir or "").strip()
    if not output_dir:
        return None, "No hay directorio de salida.", {}
    if not os.path.isdir(output_dir):
        return False, f"El directorio de salida no existe: {output_dir}", {}
    viz_status, viz_message, viz_path = _ensure_viz(output_dir)
    dash_status, dash_message, dash_path = ensure_simwrapper_dashboard(
        output_dir)
    statuses = [status for status in (viz_status, dash_status)
                if status is not None]
    if any(status is False for status in statuses):
        ok = False
    elif any(status is True for status in statuses):
        ok = True
    else:
        ok = None
    paths = {}
    if viz_path:
        paths["viz"] = viz_path
    if dash_path:
        paths["dashboard"] = dash_path
    return ok, f"{viz_message}; {dash_message}", paths


def ensure_simwrapper_viz(output_dir) -> tuple[bool | None, str, str]:
    """Envoltorio compatible: genera viz + dashboard y devuelve el viz.

    La tarea de corrida ya llama a esta función, así que aquí viven ambos
    YAML. La Oleada 3 puede usar `ensure_simwrapper_outputs` si necesita las
    rutas de los dos archivos. El estado agregado es el de
    `ensure_simwrapper_outputs` y la ruta devuelta es la del viz (o la del
    dashboard si no había red).

    El YAML se reescribe solo si su contenido cambió, para no tocar el `mtime`
    de una corrida a otra; si se pisa un archivo previo con otro contenido, el
    mensaje lo dice («regenerado»). Un archivo ilegible (p. ej.
    `UnicodeDecodeError`) se trata como contenido distinto y se regenera; un
    directorio de solo lectura o un YAML que es un directorio se reportan como
    ``ok=False`` sin propagar la excepción.
    """
    ok, message, paths = ensure_simwrapper_outputs(output_dir)
    return ok, message, paths.get("viz") or paths.get("dashboard", "")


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

