"""Lógica de ejecución del motor MATSim (F3.0/F3.1/F3.2), sin dependencias de Qt.

La implementación concentra lo que se puede probar con pytest estándar: la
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

Hito 2.1b — este módulo es una FACHADA de re-export. La implementación
vive en cuatro módulos temáticos, sin cambios de comportamiento ni de
firmas:

- `runner.py`: validación del motor y de la ejecución, settings, argv
  (`build_command`), cierre de la corrida (`classify_run_end`) y
  `kill_process_tree`.
- `config_compat.py`: fixes de compatibilidad de MATSim ≥2025
  (`compat_fix_config`, modos teleportados, copia temporal del config).
- `memory_estimator.py`: estimación de memoria y avisos previos.
- `outputs.py`: declaración del directorio de salida
  (`inject_output_dir`), descubrimiento de `output_*` y viz de SimWrapper.

Se re-exportan todos los nombres, incluidos los privados que usan los
tests, para que `mainPlugin.py`, `run_panel.py`, `tasks.py`, `dialogs.py`,
`layers.py` y la suite sigan importando de aquí.
"""

from __future__ import annotations

try:  # dentro del paquete del plugin
    from .runner import (
        DEFAULT_MAIN_CLASS,
        DEFAULT_MEMORY_GB,
        JAVA_OUTPUT_FALLBACK,
        KEY_EXPORT_OUT_DIR,
        KEY_JAR,
        KEY_JAVA,
        KEY_MAIN_CLASS,
        KEY_MEMORY_GB,
        KEY_RUN_CONFIG,
        KEY_RUN_OUTPUT,
        MEMORY_MAX_GB,
        MEMORY_MIN_GB,
        OOM_DIAGNOSIS,
        POSIX_OOM_HINT,
        RunConfig,
        RunConfigError,
        RunOutcome,
        _is_within,
        _memory_error,
        _norm_path,
        _pid_alive,
        _posix_zombie,
        build_command,
        check_config_inputs,
        classify_run_end,
        format_command,
        java_version_summary,
        kill_process_tree,
        load_run_paths,
        load_toolchain,
        oom_diagnosis,
        oom_probable,
        output_error,
        save_run_paths,
        check_config_inputs,
        save_toolchain,
        validate_run_inputs,
        validate_toolchain
    )
    from .config_compat import (
        CLEAR_TELEPORTED_PARAM,
        CONTROLLER_MODULE,
        DEFAULT_NETWORK_MODES,
        DEFAULT_TELEPORTED_MODES,
        LEGACY_CONTROLLER_MODULE,
        LEGACY_TELEPORTED_PARAMS,
        NETWORK_MODE_MODULES,
        OVERWRITE_DELETE,
        OVERWRITE_FAIL,
        OVERWRITE_OVERWRITE,
        OVERWRITE_PARAM,
        POLICY_NETWORK,
        POLICY_TELEPORTATION,
        TELEPORTED_PSET_TYPE,
        TELEPORTED_SPEED_PREFIX,
        TELEPORTED_FREESPEED_FACTOR_PREFIX,
        TEMP_CONFIG_PREFIX,
        TEMP_CONFIG_SUFFIX,
        _append_last_child,
        _apply_compat_fixes,
        _compat_violations,
        _config_file_info,
        _dedupe_teleported_modes,
        _duplicated_param_names,
        _ensure_controller_module,
        _ensure_param,
        _is_indent,
        _is_true,
        _module_nodes,
        _param_node,
        _parse_config,
        _remove_child,
        _remove_file_quietly,
        _remove_param,
        _rename_legacy_controller,
        _source_and_target,
        _split_modes,
        _teleported_modes,
        _write_temp_config,
        compat_fix_config
    )
    from .memory_estimator import (
        AGENT_MEMORY_KB,
        BASE_MEMORY_MB,
        COUNT_CHUNK_BYTES,
        GIGABYTE_BYTES,
        MAX_COUNT_BYTES,
        MEGABYTE_BYTES,
        PlansCompressionError,
        _DECOMPRESSOR_NAMES,
        _ESTIMATE_CACHE,
        _ESTIMATE_CACHE_MAX,
        _PERSON_OVERLAP,
        _PERSON_PATTERN,
        _PERSON_TAG,
        _config_input_path,
        _count_plans_agents,
        _expected_plans_bytes,
        _file_signature,
        _open_scenario_binary,
        _plans_compression,
        _resolve_input,
        available_ram_mb,
        estimate_scenario_gb,
        memory_warnings
    )
    from .outputs import (
        LINKS_OUTPUT_SUFFIXES,
        NETWORK_OUTPUT_SUFFIXES,
        SIMWRAPPER_VIZ_FILENAME,
        TRIPS_OUTPUT_SUFFIXES,
        _yaml_quote,
        ensure_simwrapper_viz,
        find_output_links,
        find_output_lz4_network,
        find_output_network,
        find_output_trips,
        inject_output_dir,
        simwrapper_viz_yaml
    )
except ImportError:  # pruebas: módulo suelto con el directorio del plugin en sys.path
    from runner import (
        DEFAULT_MAIN_CLASS,
        DEFAULT_MEMORY_GB,
        JAVA_OUTPUT_FALLBACK,
        KEY_EXPORT_OUT_DIR,
        KEY_JAR,
        KEY_JAVA,
        KEY_MAIN_CLASS,
        KEY_MEMORY_GB,
        KEY_RUN_CONFIG,
        KEY_RUN_OUTPUT,
        MEMORY_MAX_GB,
        MEMORY_MIN_GB,
        OOM_DIAGNOSIS,
        POSIX_OOM_HINT,
        RunConfig,
        RunConfigError,
        RunOutcome,
        _is_within,
        _memory_error,
        _norm_path,
        _pid_alive,
        _posix_zombie,
        build_command,
        check_config_inputs,
        classify_run_end,
        format_command,
        java_version_summary,
        kill_process_tree,
        load_run_paths,
        load_toolchain,
        oom_diagnosis,
        oom_probable,
        output_error,
        save_run_paths,
        save_toolchain,
        validate_run_inputs,
        validate_toolchain
    )
    from config_compat import (
        CLEAR_TELEPORTED_PARAM,
        CONTROLLER_MODULE,
        DEFAULT_NETWORK_MODES,
        DEFAULT_TELEPORTED_MODES,
        LEGACY_CONTROLLER_MODULE,
        LEGACY_TELEPORTED_PARAMS,
        NETWORK_MODE_MODULES,
        OVERWRITE_DELETE,
        OVERWRITE_FAIL,
        OVERWRITE_OVERWRITE,
        OVERWRITE_PARAM,
        POLICY_NETWORK,
        POLICY_TELEPORTATION,
        TELEPORTED_PSET_TYPE,
        TELEPORTED_SPEED_PREFIX,
        TELEPORTED_FREESPEED_FACTOR_PREFIX,
        TEMP_CONFIG_PREFIX,
        TEMP_CONFIG_SUFFIX,
        _append_last_child,
        _apply_compat_fixes,
        _compat_violations,
        _config_file_info,
        _dedupe_teleported_modes,
        _duplicated_param_names,
        _ensure_controller_module,
        _ensure_param,
        _is_indent,
        _is_true,
        _module_nodes,
        _param_node,
        _parse_config,
        _remove_child,
        _remove_file_quietly,
        _remove_param,
        _rename_legacy_controller,
        _source_and_target,
        _split_modes,
        _teleported_modes,
        _write_temp_config,
        compat_fix_config
    )
    from memory_estimator import (
        AGENT_MEMORY_KB,
        BASE_MEMORY_MB,
        COUNT_CHUNK_BYTES,
        GIGABYTE_BYTES,
        MAX_COUNT_BYTES,
        MEGABYTE_BYTES,
        PlansCompressionError,
        _DECOMPRESSOR_NAMES,
        _ESTIMATE_CACHE,
        _ESTIMATE_CACHE_MAX,
        _PERSON_OVERLAP,
        _PERSON_PATTERN,
        _PERSON_TAG,
        _config_input_path,
        _count_plans_agents,
        _expected_plans_bytes,
        _file_signature,
        _open_scenario_binary,
        _plans_compression,
        _resolve_input,
        available_ram_mb,
        estimate_scenario_gb,
        memory_warnings
    )
    from outputs import (
        LINKS_OUTPUT_SUFFIXES,
        NETWORK_OUTPUT_SUFFIXES,
        SIMWRAPPER_VIZ_FILENAME,
        TRIPS_OUTPUT_SUFFIXES,
        _yaml_quote,
        ensure_simwrapper_viz,
        find_output_links,
        find_output_lz4_network,
        find_output_network,
        find_output_trips,
        inject_output_dir,
        simwrapper_viz_yaml
    )
