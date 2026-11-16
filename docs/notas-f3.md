# Notas F3 — configuración del motor, ejecución MATSim y fix de pyproj (0.5.1)

F3.0 añade la configuración del motor (`ConfigDialog`) y F3.1 la ejecución de
la simulación (`RunPanel` + `RunSimulationTask`). F3.2 (fix de crash) añade el
lock de pyproj en `src/matsimkit/crs.py` y el warm-up en `initGui`; el núcleo
queda en 88 passed (85 + concurrencia y warm-up + comentarios de prólogo).

## F3.0 — configuración del motor

- **UI**: `dialog_config.ui` (Qt Designer) cargado con `uic.loadUiType` en
  `dialogs.py`. objectNames estables: `javaWidget`, `jarWidget`,
  `mainClassEdit`, `memorySpin`, `checkButton`, `checkLabel`, `errorLabel`,
  `buttonBox`. `QgsFileWidget` con `storageMode=GetFile`; filtro
  `Java (java.exe java)` en Windows/Linux y `MATSim (*.jar)`.
- **Campos**: Java (`java.exe`/`java`), JAR (matsim.jar o el contenedor de
  eqasim), clase runner editable y memoria de la JVM (`QSpinBox` 1–64 GB,
  sufijo ` GB`, por defecto 8). La memoria se pasa como `-Xmx<n>g`.
- **Default del runner**: `org.matsim.core.controler.Controler`. El repro real
  del usuario confirmó que ese Controler toma el config posicional (F3.3);
  eqasim distribuye su propio launcher, que puede usar otra convención, y el
  campo es editable precisamente por eso.
- **Comprobar**: `QProcess` asíncrono con `MergedChannels` (`java -version`
  escribe en stderr), señales `readyRead`/`finished`/`errorOccurred` y un
  `QTimer` de 5 s. No hay `waitFor*` en el hilo GUI: al cerrar o agotar el
  timeout se hace `kill()` y se comprueba `state()` tras un margen de 1 s
  (`CHECK_KILL_GRACE_MS`); si el proceso siguiera vivo, se reporta su pid en el
  log de QGIS sin congelar el diálogo. Se muestra la primera línea útil
  (`java_version_summary` prioriza las líneas con `version` y probada con
  pytest) o el error con `errorString()`.
- **Persistencia**: `QGIS2MATSim/matsim/{java,jar,mainclass,memory}` vía
  `run_logic.load_toolchain`/`save_toolchain` (doble de settings en los tests).
- **Validación al aceptar**: `validate_toolchain` exige Java existente (y
  ejecutable en POSIX), JAR existente, clase no vacía y memoria entera ≥ 1.
  `load_toolchain` acota la memoria del perfil a `1..64` GB (un 0/100 corrupto
  no llega al resumen ni a `build_command`). El error se pinta en `errorLabel`
  y el diálogo no se cierra.

## F3.1 — ejecutar simulación

- **Línea de comandos** (`run_logic.build_command`)::

      [java, -Xmx<mem>g, -cp, <jar>, <mainclass>, <config.xml>]

  El Controler de MATSim toma el config como argumento POSICIONAL y no admite
  `--config` ni `--output` (corregido en F3.3 tras una ejecución real fallida).
  Orden fijo y rutas normalizadas a absolutas. La salida sigue siendo
  OBLIGATORIA y absoluta (`validate_run_inputs` no cambió): se escribe como
  `outputDirectory` dentro de una COPIA temporal del config
  (`inject_output_dir`), que es el config que viaja en el último argumento.
  `os.path.isabs` se comprueba antes de inyectar y una ruta relativa lanza
  `RunConfigError` (el diálogo la muestra inline y no arranca nada). Nunca se
  convierte una salida relativa en absoluta en silencio. En Windows se rechaza
  además una ruta «rooted» sin unidad (`\out`, `/out`, `os.path.splitdrive`
  sin unidad): `isabs` la acepta pero depende del directorio actual de QGIS.
- **Runner**: el Controler usa el config posicional; eqasim distribuye su
  propio launcher y puede usar otra convención. El mainclass es editable y, si
  difiere, solo se ajusta `build_command` (el diálogo y el dock reutilizan esa
  función).
- **UI**: `run_dock.ui` (`RunPanel`, `QDockWidget`) con objectName
  `qgis2matsimRunDock`, retirado en `unload()`. `config.xml` (`QgsFileWidget`
  GetFile) y salida (`GetDirectory`, validada absoluta). Sin ellos se sugiere
  `QGIS2MATSim/export/out_dir/config.xml` y ese mismo directorio (settings del
  export de F2.2). Entradas persistidas en `QGIS2MATSim/run/{config,output}`.
- **Threading**: `RunSimulationTask.run()` crea el `QProcess` dentro del hilo
  del task y sin parent. Como el hilo de trabajo no tiene event loop, usa
  `waitForReadyRead(200)`/`waitForFinished(200)`, vuelca `readAll()` a
  `log_lines` (deque acotado, escrito solo por el worker) y nunca toca
  `iface`, `QgsProject` ni widgets.
  Se combinan stdout y stderr (`MergedChannels`); las líneas incompletas se
  retienen hasta el siguiente chunk.
- **Log**: el worker escribe en un `deque(maxlen=10000)` (`LOG_MAX_LINES`)
  con dos contadores absolutos: `log_total` (líneas producidas) y
  `log_dropped` (descartadas al llenarse). El dock pide el delta con
  `task.log_since(indice_absoluto)` cada 250 ms (`LOG_POLL_MS`) bajo un lock
  del worker (iterar el deque mientras se escribe lanzaría `RuntimeError:
  deque mutated`). Si el deque ya descartó líneas que el GUI no leyó, el poll
  avanza el índice y deja en el widget una línea `[log] N líneas
  descartadas…`; el índice no depende de `len(deque)`, por eso no se
  desincroniza al recortar. El timer se para al terminar y también en
  `hideEvent` (cerrar el dock con la X), y se reanuda con su delta en
  `showEvent`. `QPlainTextEdit` read-only con `maximumBlockCount=5000`. La
  primera línea del log es el comando exacto (`format_command`, quoting por
  plataforma) y la última resume exit code/duración.
- **Cancelación**: `Cancelar` llama a `feedback.cancel()` y `task.cancel()`; el
  bucle lo detecta en ≤ ~400 ms y llama a `kill_process_tree(pid)`. Contrato
  explícito (docstring de `run_logic` y `kill_process_tree`):
  - **Windows: árbol completo** con `taskkill /PID <pid> /T /F` (hijos y
    nietos), sin ventana (`CREATE_NO_WINDOW`). Si `taskkill` devuelve error
    pero el pid ya no existe, se considera éxito.
  - **POSIX: solo el proceso directo** con `SIGKILL`; `killpg` solo si
    `process_group=True`. `QProcess` no crea sesión propia en PyQt5, así que
    el task usa `process_group=False` (matar el grupo sería matar QGIS) y los
    hijos de la JVM pueden sobrevivir. El task escribe un aviso explícito en
    el log al cancelar en POSIX y la UI no afirma «árbol terminado» fuera de
    Windows.
  - Confirmación sin falsos positivos: `waitForFinished` False no implica
    «sigue vivo» (se comprueba `state()` después) y en POSIX un zombie no
    cuenta como vivo (`_posix_zombie`: estado `Z` en `/proc/<pid>/stat`;
    `ProcessLookupError` ≠ `PermissionError`).
  - Reporte veraz: `RunSimulationTask` expone `orphan_pid` (pid que sobrevivió)
    y `kill_failed` (kill no confirmado). `run_logic.classify_run_end` traduce
    el final a un mensaje y un nivel: pid huérfano ⇒ `pushCritical` con el pid;
    kill no confirmado ⇒ `pushWarning`; «árbol de procesos terminado» solo si
    el kill se confirmó. Todo sale en la barra de mensajes (no solo en el log,
    que puede estar cerrado o descargado) y en `QgsMessageLog`.
  - `finally` repite la limpieza si el `QProcess` sigue en ejecución y
    actualiza los mismos flags.
- **Ciclo de vida**: al descargar el plugin, `RunPanel.shutdown()` cancela el
  feedback (el task mata el proceso), desconecta señales y retiene el
  `QgsTask` hasta su fin real; el dock se retira y se libera.
  - **`aboutToQuit`**: `initGui` conecta `QgsApplication.aboutToQuit` a
    `MatsimPlugin._on_about_to_quit`, que descarga el dock y cancela la
    ejecución registrada; `unload` desconecta el hook. Sin él, cerrar QGIS
    dejaba el JVM vivo.
  - **Guard `_ACTIVE_RUN`**: el dock registra la tarea y su pid en un
    diccionario anclado al `QgsApplication` (QGIS borra los módulos del plugin
    al descargarlo, así que el diccionario debe sobrevivir al reciclado). Un
    `_start_run` con una ejecución detached viva se rechaza con un aviso
    accionable en vez de lanzar un segundo JVM sobre la misma salida.
  - **Limitación**: un cierre forzado de QGIS (matar el proceso, cuelgue o
    `kill -9`) o un `unload` seguido de cierre inmediato no espera a que el
    task termine su kill: el JVM puede quedar vivo y hay que terminarlo a
    mano. No se usa un *Job Object* de Windows (`KILL_ON_JOB_CLOSE`).
  - Al terminar con éxito se hace `pushSuccess` y «Abrir salida» abre el
    directorio con `QDesktopServices`. La integración con el panel de
    validación queda para F3.2.
- **Decisiones**: dock (no sección del panel de validación) para que la
  simulación siga visible mientras se trabaja con el mapa; `ConfigDialog`
  modal (configuración puntual) frente al dock no modal de ejecución.

## F3.2 — pyproj thread-safety (fix del access violation)

**Síntoma**: QGIS abortaba con `Windows fatal exception: access violation`
dentro de pyproj al validar un escenario con un `QgsTask` en segundo plano (la
regla CRS-002 transforma coordenadas con `pyproj.Transformer`).

**Causa raíz**: PROJ no es thread-safe en el entorno de QGIS. El contexto de
PROJ y la carga perezosa de `proj.db` se inicializan en la primera llamada a
pyproj; si esa primera llamada ocurre en el hilo del `QgsTask` mientras la GUI
(o otro task) usa pyproj a la vez, la inicialización concurrente corrompe el
estado nativo y QGIS muere con una violación de acceso. No es una excepción
Python: no hay `try/except` que la capture.

**Lock global en el núcleo** (`src/matsimkit/crs.py`):

- `_PYPROJ_LOCK = threading.Lock()` a nivel de módulo serializa **todas** las
  llamadas a pyproj del backend: el `import pyproj` de `PyprojBackend.__init__`,
  `CRS(...).to_epsg()`, `CRS(...).to_wkt()` y
  `Transformer.from_crs(...).transform(...)`.
- El lock cubre solo el bloque pyproj: nunca I/O ni trabajo largo. Un hilo que
  espera solo aguanta una llamada corta de CRS, no una importación completa.
- Vive en `crs.py` (núcleo) y **no** en el plugin porque CRS-002 corre en
  `matsimkit.validation` y puede ejecutarse también desde la CLI, sin QGIS. Un
  lock en el plugin dejaría desprotegidas esas rutas y cualquier otro consumidor
  del core.
- `epsg_of` resuelve primero los códigos EPSG directos con `parse_epsg` (sin
  pyproj); solo el camino que construye un `CRS` toma el lock. Sin pyproj
  instalado el backend no se usa y el lock no interviene: `get_backend()`
  devuelve `None` y las reglas degradan como antes.

**Warm-up en el hilo principal** (`plugin/qgis2matsim/import_logic.py`):

- `warmup_pyproj()` hace una llamada real (`to_wkt("EPSG:2154")`, Lambert-93)
  para que PROJ quede inicializado en el hilo que llama. Devuelve `None` si
  pyproj está listo o no está instalado, y un mensaje de aviso si falló.
- `MatsimPlugin.initGui()` (hilo GUI) la llama **antes** de registrar acciones:
  cualquier `QgsTask` posterior (import, export, validación, ejecución) ya
  encuentra el contexto inicializado, y el lock serializa el resto.
- `epsg_of("EPSG:2154")` **no** sirve para el warm-up: `parse_epsg` resuelve el
  código directo y no toca pyproj; por eso se usa `to_wkt`.
- El fallo se registra en `QgsMessageLog` como aviso y **nunca** impide cargar
  el plugin; la validación seguirá reportando «sin backend pyproj» o el error
  de transformación como hasta ahora.

**Por qué no `pyproj.datadir.set_data_dir()`**: el PROJ de QGIS ya tiene su
propio data dir y `set_data_dir` cambia el estado global del proceso; hacerlo
puede romper las transformaciones del resto de QGIS y de otros plugins. No hay
evidencia de que `proj.db` no sea localizable en el Python de QGIS: el crash era
de concurrencia, no de datos. Se deja sin tocar; si en campo aparece un
`proj.db` no localizable, se documentará y se valorará entonces.

**Tests**:

- `tests/test_crs.py::test_epsg_of_concurrente_bajo_lock`: 8 hilos × 25
  iteraciones de `epsg_of` (código directo, `EPSG:` y WKT), `to_wkt` y
  `transform`; todos los resultados correctos y ninguna excepción (se salta sin
  pyproj, p.ej. CI `core`).
- `tests/test_crs.py::test_warmup_pyproj_inicializa_proj_en_el_hilo_caller`:
  el warm-up no lanza, la segunda llamada funciona y PROJ responde con el WKT
  de Lambert-93.
- `plugin_tests/test_pyproj_concurrency.py` (QGIS headless, `offscreen`): 30
  iteraciones de `epsg_of("2154")` + CRS-002 sobre un mini-escenario en un
  `threading.Thread`, mientras el hilo principal hace `to_wkt` espaciados. Es
  un smoke determinista del path que crasheaba, no una prueba de ausencia
  general de access violations. Sin QGIS el módulo se salta.

**Versión**: se mantiene `0.5.0` (aún no publicada) y se regenera el ZIP; no
hay bump a 0.5.1. El lock vive en `matsimkit` y no viaja en el ZIP; el warm-up
sí viaja en `import_logic.py` y `mainPlugin.py`.

## F3.3 — comando real del Controler (fix tras repro del usuario)

**Repro**: el usuario lanzó la simulación con el comando que armaba F3.1::

    java -Xmx8g -cp matsim.jar org.matsim.core.controler.Controler \
        --config C:\...\config.xml --output C:\...\out

`org.matsim.core.controler.Controler` trata `--config` como un archivo literal:
falla al buscar el escenario. El Controler clásico recibe el config como
**argumento posicional** y no tiene el flag `--output`; el directorio de salida
se fija en el propio config (`module name="controler"` /
`param name="outputDirectory"`).

**Comando final** (`run_logic.build_command`)::

    [java, -Xmx<mem>g, -cp, <jar>, <mainclass>, <config.xml>]

Sin `--config` ni `--output`. `output` sigue validándose (obligatorio y
ABSOLUTO) porque es el valor que se inyecta, pero ya no forma parte de argv.
`format_command` y el log del dock muestran ese argv; las rutas con espacios
viajan en la lista de argumentos de `QProcess` (sin shell), y solo el texto del
log lleva comillas por plataforma.

**Inyección de `outputDirectory`** (`run_logic.inject_output_dir`):

1. El task (`RunSimulationTask.run()`, hilo de trabajo) llama a
   `inject_output_dir(config, output)` antes de construir el comando. El
   `RunPanel` no escribe nada: si el usuario aborta antes de que el task
   arranque, no hay temporal.
2. Se parsea el config original con `matsimkit.io.xmlmini`
   (`parse_file`/`serialize_doc`), que conserva DOCTYPE, encoding, comentarios
   (también los del prólogo, antes de `<config>`), orden y EOL. Se muta el árbol:
   - `<param name="outputDirectory">` existente ⇒ se sustituye su `value`;
   - módulo `controler` sin el param ⇒ se añade;
   - sin módulo `controler` ⇒ se crea al final de la raíz con el param
     (`config_v1/v2.dtd` declara `config (module*)` y `module (param*)`; sin el
     DTD en disco queda `[SUPUESTO]` y se verifica con un parse real de
     matsimkit, no con validación DTD).
3. Se escribe una COPIA `config-<uuid8>.xml` en el directorio del config (o en
   `work_dir`), nunca el original; si el directorio no es escribible o no
   existe, falla con un mensaje accionable. El task no usa `work_dir`: la copia
   va junto al config para que las rutas relativas del escenario
   (`network.xml`, `population.xml`…) se resuelvan igual que con el original.
4. Post-verificación dentro de la función: se re-parsea la copia con matsimkit
   y `ConfigDoc.param("controler", "outputDirectory")` debe devolver el output
   exacto. Si no coincide, se borra el temporal, se devuelve `ok=False` y el
   proceso no se lanza. Un config corrupto produce un `ParseError` mapeado a un
   mensaje accionable (tampoco se lanza nada).
5. El task guarda `patched_config_path` y `command` para el log, y en su
   `finally` borra SIEMPRE el temporal (el original jamás se toca).

**Convención de runners**: el Controler usa config posicional (verificado con
el repro real); el launcher de eqasim puede requerir otra convención. El
mainclass es editable en F3.0 y la única pieza a ajustar sería
`build_command` + la inyección si ese launcher no lee `outputDirectory` del
config.

**Tests** (`plugin_tests/test_run_logic.py` + `test_ui_forms.py`): param
existente sustituido, param añadido, módulo creado, original byte-idéntico,
verificación con `ConfigDoc.param` (incluida la rama de fallo con el temporal
borrado), config corrupto sin restos, `work_dir` y nombres únicos, E2E con el
fixture F1 (`scenario_min`, sin módulo `controler`) y smoke headless
`RunPanel → RunSimulationTask` con `QProcess` doblado (comando sin flags,
temporal borrado en `finally`, `pushSuccess`). Añadidos en el cierre del audit:
`<parameterset>` intacto, comentario de cabecera conservado, config Latin-1 con
acentos y `&`, config CRLF, `controler` duplicado (error accionable) y
`finally` blindado.

## Compatibilidad del config en ejecución (MATSim ≥2025)

Repro del usuario al ejecutar F3.1: `checkConsistency` rechazaba el config por
dos motivos, ninguno del export. El fix vive SOLO en la copia temporal que
recibe MATSim; el config del usuario queda byte-idéntico (R0).

1. **`controler` deprecado.** MATSim ≥2025 resuelve `controler` como alias de
   `controller` (`ConfigAliases.java:28`) con warning de deprecación;
   `ControllerConfigGroup.GROUP_NAME` es `"controller"` (tags 2025.0/2026.0).
   El plugin creaba el módulo de salida como `controler` cuando el config no lo
   traía, y el config real podía traerlo legacy.
2. **Modo definido dos veces.** `RoutingConfigGroup.checkConsistency` lanza
   «mode "X" is defined both as teleportation (mode routing param) and for
   network routing» cuando un modo teleportado (incluidos los defaults del
   grupo) está también en `networkModes`; el repro era `ride`.

`run_logic.compat_fix_config(config, work_dir=None, winner="teleportation")`
escribe una COPIA (`config-<uuid8>.xml`) y devuelve
`(ok, mensaje, changes, patched_path)`:

- **Renombrado/fusión**: un único `controler` se renombra a `controller`; si
  coexisten, los `<param>` que falten se copian del legacy SIN sobrescribir los
  del moderno y el módulo legacy se elimina. Duplicados del mismo nombre →
  error accionable antes de escribir nada: vale tanto para módulos homónimos
  como para params repetidos DENTRO del `controler` (MATSim aplicaría el
  último y el resultado sería ambiguo, así que el plugin no elige por el
  usuario).
- **Deduplicación «teleportation gana»** (política pedida por el usuario): el
  modo se queda como teleportado y se elimina de `routing`/`planscalcroute.
  networkModes` (`planscalcroute` es alias, `ConfigAliases.java:30`). Los modos
  que solo están en un sitio no se tocan. Si `networkModes` queda sin modos se
  ELIMINA el param: `value=""` parsea como conjunto vacío
  (`CollectionUtils.stringToSet` descarta tokens vacíos), pero dejar un modo
  enrutado vacío no aporta y pierde el default de MATSim (`car`). La
  alternativa «network gana» queda como opción futura de settings; hoy
  `winner="network"` devuelve un error accionable.
- **Default `networkModes={car}` protegido (fail-closed)**: el grupo de MATSim
  arranca con `Collections.singletonList(car)`, así que un `car` teleportado
  viola `checkConsistency` aunque el config no traiga `networkModes`. Antes de
  borrar el param (o si falta y `car` es teleportado) `compat_fix_config`
  devuelve `ok=False` con un mensaje accionable y NO escribe copia: quitar
  `car` de los modos teleportados o declarar en `networkModes` un modo no
  teleportado. Nunca deja un config que parezca limpio y falle en MATSim.

Semántica de teleportados (verificada en el tag 2026.0,
`RoutingConfigGroup.addParam`/`addParameterSet`/constructor): defaults `bike,
walk, non_network_walk, ride, pt`; el primer modo teleportado EXPLÍCITO —un
`<parameterset type="teleportedModeParameters">` o cualquiera de los params
legacy `walkSpeed`, `bikeSpeed`, `ptSpeed`, `ptSpeedFactor`,
`undefinedModeSpeed`, `teleportedModeSpeed_<modo>`,
`teleportedModeFreespeedFactor_<modo>`— los SUSTITUYE en bloque;
`clearDefaultTeleportedModeParams=true` los borra; `value="null"` en un param
legacy conserva los defaults (cortocircuito de `addParam`). El plugin usa esa
misma lista de fuentes en `rules._teleported_modes` (CFG-005) y en
`run_logic._teleported_modes` (fix + post-verificación).

`teleportation.teleportedModes` NO se interpreta: MATSim core 2025/2026 no
define ese módulo, lo ignora y no crea modos teleportados. Leerlo producía
falsos positivos en CFG-005 y podía quitar de `networkModes` un modo legítimo;
el módulo se conserva tal cual en el temporal.

**Límites conocidos de la réplica** (documentados, sin fail-open):

- **Orden de documento.** MATSim aplica `<param>`/`<parameterset>` en el orden
  del archivo: un `clearDefaultTeleportedModeParams=true` POSTERIOR a un pset
  borra también ese pset, mientras que el plugin aplica «explícito gana» sin
  mirar el orden. Es una sobre-aproximación: CFG-005 puede avisar de más y la
  deduplicación puede quitar un modo de red que MATSim ya no consideraría
  teleportado; nunca deja pasar una violación.
- **`config_v1` ignora `<parameterset>`.** El reader V1 solo procesa
  `param/module/include`; el plugin interpreta los psets igualmente (no
  consulta `schema_version`), otra sobre-aproximación en la misma dirección.
- **`planscalcroute` no se renombra.** Es alias de `routing`
  (`ConfigAliases.java:30`) y se usa como fuente, pero el temporal conserva el
  nombre legacy: MATSim seguirá emitiendo el warning de alias. No afecta a
  `checkConsistency`.
- **Fusión `controler`/`controller` fuera de orden de documento.** MATSim
  resuelve ambos nombres al mismo grupo y aplicaría los params en el orden del
  archivo (un legacy POSTERIOR pisaría al moderno). El plugin aplica la
  política intencional «el moderno gana»: copia del legacy solo los params que
  falten y nunca sobrescribe los del `controller`. En un config con ambos
  módulos el resultado puede diferir del de MATSim, siempre en la dirección
  conservadora de no perder la configuración moderna.

En el task, `RunSimulationTask.run()` llama `compat_fix_config`, escribe cada
cambio como `[compat] …`, inyecta `outputDirectory` reescribiendo ESA copia
(`inject_output_dir(..., source_is_temp=True)`: un solo temporal) y la borra en
`finally`. Si un fix no verifica, no arranca Java y el temporal se elimina.

Panel (F1, `src/matsimkit/validation/rules.py`):

- **CFG-004** (warn): módulo `controler` deprecado (MATSim ≥2025 usa
  `controller`).
- **CFG-005** (warn): modo teleportado que también está en `networkModes`
  (`routing`/`planscalcroute`), por modo, con la misma semántica de defaults,
  parametersets y params legacy, y con el default `networkModes={car}` cuando
  el param falta. La etiqueta del mensaje distingue el default
  (`(default de MATSim)`).

Ambas son warnings (exit 2), configurables/waivables con
`matsimkit.rules.json`. El fixture `scenario_min` pasó `networkModes` de
`car,ride` a `car`: con los defaults de MATSim 2026 ese `ride` habría hecho
fallar `checkConsistency` y el fixture debe ser un escenario limpio.

## Pruebas

- `plugin_tests/test_run_logic.py` (56 passed + 1 skip con Python estándar):
  orden/`-Xmx`/config posicional/rutas absolutas de `build_command` (sin
  `--config` ni `--output`), rechazo de salida relativa y de rutas «rooted» sin
  unidad en Windows (`splitdrive`), Java/JAR/config inexistentes, memoria
  inválida y acotada en settings, quoting con espacios en lista de argumentos,
  `inject_output_dir` (param existente, param añadido, módulo creado como
  `controller`, original byte-idéntico, verificación con `ConfigDoc.param` y
  borrado si falla, config corrupto sin restos, raíz que no es `<config>`,
  `work_dir`/nombres únicos, `<parameterset>` intacto, comentario de prólogo,
  Latin-1 y CRLF, `controler` duplicado), `compat_fix_config` (renombrado,
  fusión sin pérdida, módulo creado al inyectar, deduplicación de defaults y
  de params legacy `teleportedModeSpeed_*`/`walkSpeed` con `changes`, modo
  solo en red intacto, `networkModes` vacío, `teleportation.teleportedModes`
  ignorado, default `car` fail-closed, param duplicado en `controler`,
  política no soportada), E2E con el fixture F1,
  round-trip de settings, sugerencia del export, `java_version_summary` (con
  prioridad de la línea `version` frente al ruido de `JAVA_TOOL_OPTIONS`) y
  `classify_run_end` (éxito, fallo, cancelada en cola, huérfano crítico con
  pid, kill no confirmado y redacción Windows/POSIX).
- Kill real (3 casos, no «3 kill» de árbol): `taskkill /T /F` sobre un padre
  con nieto (`skipif` fuera de Windows); `kill_process_tree` POSIX con
  `Popen(python -c sleep)` y `child.wait()` (`skipif` en Windows); y pid ya
  terminado sin reciclar (hijo propio sin reapear; `skipif` donde no hay
  `/proc`). En Windows se saltan los dos POSIX y en Ubuntu los dos Windows.
- `plugin_tests/test_ui_forms.py` (18 passed con QGIS headless): los 5 `.ui`
  cargan; `ConfigDialog` y `RunPanel` construyen, el error de aceptación es
  inline, el log es read-only con cola de 5000 y el deque del task se acota
  (`log_since` con delta absoluto y líneas descartadas). El flujo
  `RunPanel → RunSimulationTask` se ejecuta sin Java con `QProcess` doblado:
  inyecta `outputDirectory`, arma el argv posicional, borra la copia temporal
  en `finally` y deja `pushSuccess`. Las ramas de reporte se prueban contra el
  dock real con una tarea falsa: huérfano ⇒ `pushCritical` con el pid,
  cancelada en cola ⇒ `pushWarning`, y el guard `_ACTIVE_RUN` rechaza la
  segunda ejecución con un aviso accionable; el hook `aboutToQuit` descarga el
  dock y queda desconectado tras `unload`.
- Check headless con QGIS 3.40.10: los 5 formularios cargan, `Comprobar`
  devuelve `Java OK: openjdk version "17.0.15"`, `RunSimulationTask` cancela un
  hijo real (`killed=True`, `orphan_pid=0`, `kill_failed=False`, guard
  liberado) y el ciclo `initGui`/`unload` deja 4 acciones y 2 docks sin
  huérfanos.
- `plugin_tests/test_pyproj_concurrency.py` (2 passed con QGIS, se salta sin
  QGIS/pyproj): smoke de concurrencia descrito en F3.2 y warm-up idempotente
  con el pyproj de QGIS.
- Suites: F1 `95 passed` (88 + CFG-004/CFG-005 con defaults, parametersets,
  params legacy (`teleportedModeSpeed_*`, `walkSpeed`…), default
  `networkModes={car}`, módulo `teleportation` ignorado, POP-005 config-only y
  severidad por ctx); `plugin_tests`
  `136 passed, 20 skipped` con Python estándar (los
  Qt se saltan sin QGIS; el kill de Windows se salta en Ubuntu; el smoke de
  pyproj se salta sin QGIS). Smoke headless adicional del task con el Python de
  QGIS 3.40.10 y un config `controler` + `ride` duplicado: dos líneas
  `[compat]`, el argv apunta a la copia `config-<uuid8>.xml` y el temporal se
  borra.
- `scripts/verify_plugin_zip.py` espera ahora 4 acciones y los dos docks.

## F3 cierre (audit)

Correcciones de la auditoría F3.0/F3.1, todas verificadas por las suites:

- **Mensaje de cancelación veraz**: `RunSimulationTask` expone `orphan_pid` y
  `kill_failed`; `classify_run_end` (puro, testeado) decide nivel y texto.
  Huérfano ⇒ crítico con el pid en `messageBar`, kill no confirmado ⇒ aviso, y
  «árbol de procesos terminado» solo se afirma en Windows con el kill
  confirmado.
- **Cancelación en `Queued`**: `finished_ok is None` cuenta como cancelación
  («no llegó a arrancar»), no como fallo; `_cancel_run` no pisa el mensaje si
  `cancel()` ya emitió `taskTerminated` de forma síncrona.
- **Contrato POSIX**: Windows mata el árbol (`taskkill /T`); POSIX solo el
  proceso directo (`SIGKILL`), avisado en el log y en la UI. `_pid_alive`
  distingue `ProcessLookupError` de `PermissionError` y no confunde un zombie
  (Linux `/proc/<pid>/stat` en `Z`) con un proceso vivo.
- **Cierre de QGIS y guard**: `aboutToQuit` conectado en `initGui` y
  desconectado en `unload`; `_ACTIVE_RUN` (anclado al `QgsApplication`) impide
  un segundo JVM mientras muere el primero. Un cierre forzado de QGIS puede
  dejar el JVM vivo: no hay *Job Object* de Windows y el kill del task es
  asíncrono.
- **Menores**: log acotado (`deque(maxlen=10000)` + `log_total`/`log_dropped`,
  poll por índice absoluto), `_release_check` sin `waitForFinished` en el hilo
  GUI (kill + `state()` + pid reportado), rutas «rooted» sin unidad rechazadas
  en `output_error`, memoria acotada en `load_toolchain`, `java_version_summary`
  prioriza la línea de versión, `_norm_path` con docstring correcto,
  `KEY_EXPORT_OUT_DIR` importado de `run_logic` (una sola definición),
  `_detach_task` registra antes de `cancel()` y el polling se para/reanuda en
  `hideEvent`/`showEvent`.

## Cierre del audit F3.3 (condiciones de publicación)

Las condiciones del informe de auditoría quedan cerradas:

- **Comentarios del prólogo**: `serialize_doc` recorre los hijos de
  `tree.root` (comentarios antes y después de la raíz, más el elemento raíz)
  con sus tails, así que un config con `<!-- ... -->` de cabecera llega íntegro
  a la copia temporal. Como expat no entrega el whitespace exterior (Misc), un
  comentario de prólogo sin tail se separa con un salto de línea restituido:
  bytes idénticos en el formato de los configs de MATSim. R0 sigue siendo
  passthrough verbatim y R1 (`_same_document`) es coherente; hay test en
  `tests/test_roundtrip.py` (suite F1).
- **`controler` duplicado**: `_rename_legacy_controller` cuenta los módulos
  homónimos y, con más de uno, `inject_output_dir` devuelve «El config tiene N
  módulos 'controler'; deja uno solo…» sin escribir el temporal ni tocar el
  original (antes fallaba la verificación con un mensaje engañoso).
- **Cobertura de inyección**: `<parameterset>` dentro de un módulo (sobrevive y
  el param se añade sin tocar el set), comentario de cabecera, config Latin-1
  con acentos y `&` (declaración y bytes coherentes) y config CRLF (EOL del
  temporal, sin LF/CR sueltos).
- **`finally` blindado**: `RunSimulationTask._finalize` aísla
  `_cleanup_process` (un `RuntimeError` por un objeto C++ destruido ya no
  escapa) y borra la copia en un `finally` interno; un `os.remove` imposible se
  registra como «temporal no eliminado» sin propagar. Hay test headless con un
  `QProcess` doblado.

ZIP regenerado con `scripts/package_plugin.py` (`--check` OK, más
`scripts/verify_plugin_zip.py`); `metadata.txt` sigue en 0.5.0.
`qgis2matsim-0.5.0.zip` sha256
`de627af926b22f708f1d8c77cdfe952e9baa7979954ff3b27d819c6afc28d645`.

**Limitaciones declaradas (riesgo funcional antes de dar F3.1 por cerrada):**

- **Un solo JAR**: `build_command` arma `-cp <jar>` con un único archivo. Un
  despliegue de MATSim con varios JAR requiere classpath múltiple
  (`jar1:jar2` en POSIX, `jar1;jar2` en Windows) y aún no está soportado.
- **`[SUPUESTO]` resuelto para el Controler**: el repro real del usuario
  confirmó config posicional, sin `--config`/`--output`, con la salida en
  `controler.outputDirectory` (F3.3). Queda pendiente verificar el launcher de
  eqasim: si usa otra convención, se ajustan `build_command` y la inyección.
- **DTD no validado**: la inyección crea/añade `module`/`param` y verifica con
  matsimkit (XML bien formado + `ConfigDoc.param`), pero no valida contra
  `config_v1/v2.dtd` (no está en el checkout). El orden usado
  (`config (module*)`, `module (param*)`) es el del DTD de MATSim.

## Cierre del audit de paridad con `checkConsistency`

Condiciones del informe de revisión sobre `compat_fix_config`/CFG-005, cerradas:

- **Params legacy teleportados**: `rules._teleported_modes` y
  `run_logic._teleported_modes` interpretan `walkSpeed`, `bikeSpeed`,
  `ptSpeed`, `ptSpeedFactor`, `undefinedModeSpeed`,
  `teleportedModeSpeed_<modo>` y `teleportedModeFreespeedFactor_<modo>` como
  registro de un modo teleportado, con el modo derivado del nombre
  (`undefined` para `undefinedModeSpeed`) y `value="null"` conservando los
  defaults. `networkModes="car,air"` + `teleportedModeSpeed_air` dispara
  CFG-005 y el temporal quita `air` de `networkModes`.
- **Default `networkModes={car}`**: CFG-005 y `_compat_violations` usan
  `car` cuando el param falta (un param vacío es el conjunto vacío, no el
  default); `_dedupe_teleported_modes` falla cerrado con un mensaje accionable
  si borrar el param (o que falte) reintroduciría un `car` teleportado.
- **`teleportation.teleportedModes` fuera del dedupe**: el módulo no existe en
  MATSim core; no alimenta CFG-005 ni la deduplicación y se conserva intacto
  en el temporal. No hay CFG-006: mantener el módulo como heurística habría
  reintroducido los falsos positivos.
- **POP-005 config-only**: test sintético con `routing.networkModes="car,ride"`
  y un parameterset explícito sin `ride`: la unión red+routing+legacy incluye
  `ride`, el leg `ride` no dispara POP-005 y CFG-005 no lo marca como
  teleportado.
- **Etiqueta y duplicados**: el origen de CFG-005 dice «teleportation (defaults
  o teleportedModeParameters)»; un param repetido dentro de `controler` es
  error accionable (no se elige el último en silencio).

Los límites que quedan son los declarados arriba (orden de documento,
`config_v1` sin `<parameterset>` y alias `planscalcroute` sin renombrar): son
sobre-aproximaciones que nunca dejan pasar una violación de `checkConsistency`.

## F3.2 (cierre) — carpeta de salida, fin de la simulación y SimWrapper (0.5.1)

Cierra el ciclo de una corrida: qué hacer con la carpeta de salida, qué
preguntar al usuario al terminar y qué dejar preparado para SimWrapper.

### Limpiar carpeta de salida (`overwriteFiles`)

**Valor verificado** (matsim-libs master, no adivinado):

- `matsim/src/main/java/org/matsim/core/config/groups/ControllerConfigGroup.java`:
  `private static final String OVERWRITE_FILE = "overwriteFiles";` con
  ``private OverwriteFileSetting overwriteFileSetting =
  OverwriteFileSetting.failIfDirectoryExists;`` y
  `checkConsistency` avisando de que `overwriteExistingFiles` «is not
  recommended» y recomienda `deleteDirectoryIfExists` o
  `failIfDirectoryExists`.
- `matsim/src/main/java/org/matsim/core/controler/OutputDirectoryHierarchy.java`:
  ``public enum OverwriteFileSetting {failIfDirectoryExists,
  overwriteExistingFiles, deleteDirectoryIfExists}``; `createDirectories`
  borra el árbol con `IOUtils.deleteDirectoryRecursively` **solo** en
  `deleteDirectoryIfExists`, y `failIfDirectoryExists` lanza únicamente si el
  directorio **tiene contenido**.

Por eso «Limpiar carpeta de salida» se traduce a
`<param name="overwriteFiles" value="deleteDirectoryIfExists"/>` en el módulo
`controller`, no a `overwriteExistingFiles` (que mezcla salidas de corridas y
MATSim desaconseja).

**Cableado** (todo en la copia temporal, el config del usuario nunca se toca):

- `run_dock.ui`: `cleanOutputCheck` («Limpiar carpeta de salida», `checked=true`,
  tooltip explicativo) bajo `outputWidget` dentro del `formLayout`.
- `RunPanel._start_run` lee el checkbox y lo mete en
  `RunConfig.clean_output` (campo nuevo, default `False` en la dataclass: el
  borrado solo ocurre si la UI lo pide).
- `RunSimulationTask.run` pasa `clean_output` a `inject_output_dir`, que llama a
  `_ensure_controller_module(tree, output, overwrite=...)`.
- `inject_output_dir` **verifica** el temporal re-parseado: `overwriteFiles`
  debe valer `deleteDirectoryIfExists`; si no, borra la copia y no arranca Java.
- Desmarcado: **no se inyecta** el param (default de MATSim
  `failIfDirectoryExists`). Si el config traía `overwriteFiles`, se respeta su
  valor y el mensaje del log lo dice («se respeta el overwriteFiles=… del
  config»); si está marcado y traía otro valor, se sustituye y el log lo dice
  explícitamente («se sustituye overwriteFiles=<previo> del config»). El valor
  declarado se lee del árbol ya corregido, no de `ConfigDoc` (cuya foto es
  previa al renombrado `controler`→`controller`), para no perderlo en configs
  legacy. Un `overwriteFiles` presente con `value` vacío (o sin `value`) **no**
  se colapsa a «no declarado»: se devuelve error accionable con los tres valores
  válidos del enum, porque MATSim no sabría interpretarlo.

**Mitigaciones del borrado** (el checkbox sigue marcado por defecto, pedido por
el usuario; el riesgo se acota, no se esconde):

- `validate_run_inputs(..., clean_output=True)` **bloquea** la ejecución si la
  salida es el directorio del config o un ancestro suyo (incluida la raíz de
  la unidad, `C:\` o `/`): MATSim borraría el
  escenario (`config.xml`, red, planes). Con el checkbox desmarcado no aplica
  (MATSim falla solo con `failIfDirectoryExists` y ese es su comportamiento).
  `RunConfig.validate()` propaga el flag.
- `RunPanel._start_run` pide `QMessageBox.warning` «MATSim borrará TODO el
  contenido de <ruta absoluta> antes de correr. ¿Continuar?» (Yes/No, default
  No) cuando el checkbox está marcado y la carpeta **ya tiene contenido**; «No»
  aborta sin crear el task. Un directorio inexistente o vacío no pregunta.
  Corre en el hilo de UI, antes de `addTask`.
- `load_run_paths` sugiere `<export_dir>/output` (subcarpeta) en lugar del
  directorio del export: la sugerencia por defecto ya no apunta al escenario.
- El directorio de salida se crea (`makedirs`) solo después de que la copia
  temporal del config haya verificado: un config rechazado no deja carpetas.

### Fin de la simulación

`taskCompleted`/`taskTerminated` siguen conectados a
`RunPanel._on_task_completed`/`_on_task_terminated` → `_handle_finished`, que ya
corría en el hilo de UI. Ahí, **solo** si `classify_run_end` devuelve
`kind == "ok"` y el directorio existe, se muestra
`QMessageBox.question(parent=iface.mainWindow(),
"Simulación completada. ¿Quieres ver los resultados?")`:

- **Sí** → `_open_output()`: `QDesktopServices.openUrl(QUrl.fromLocalFile(abs))`.
- **No** → nada (queda el `statusLabel` con el resumen).
- Cancelada, fallida o `kind != "ok"` → **no** se pregunta; solo el estado.

El hilo del task no toca `iface` ni widgets: el diálogo vive en el slot de fin.
El guard `_ACTIVE_RUN` se libera igual que antes (`_register_active_run` conecta
`taskCompleted`/`taskTerminated` a `_release_active_run`) y no se toca en el
cierre nuevo. `openOutputButton` ya estaba cableado a `_open_output` y solo se
habilita con un directorio existente; no hubo que arreglar nada.

### SimWrapper

**Qué se verificó en el repositorio real** (`simwrapper/simwrapper`, `main`):

- `src/plugins/pluginRegistry.ts`: el visor de volúmenes se registra con
  ``filePatterns: ['**/viz-gl-link*.y?(a)ml', '**/viz-link*.y?(a)ml']`` → un
  `viz-links-<algo>.yaml` en la carpeta de salida abre el visor.
- `src/plugins/links-gl/NetworkLinks.vue`: `YAMLrequirementsLinks` está vacío
  (no hay campos obligatorios), `loadNetwork()` solo necesita `network` o
  `geojsonFile`, y sin `csvFile`/`datasets` llama a
  `showSimpleNetworkWithNoDatasets()` (pinta la red sola).
- `src/js/DashboardDataManager.ts`: `getRoadNetwork` pasa `options.crs` solo si
  el YAML trae `projection`; sin él, el parser XML usa el `coordinateSystem`
  del `global` del `output_config.xml` (`_getEPSGfromConfig`) y, si no lo
  encuentra, pregunta al usuario. Por eso el viz generado **no** lleva
  `projection`: inventarla sería peor que dejarla fuera.
- `docs/docs/matsim-link-vols.md` documenta los campos del `viz-links-*.yaml`
  (`title`, `description`, `csvFile`, `csvBase`, `network`, `projection`,
  `display`); `network` acepta directamente el `output_network.xml.gz` de
  MATSim.

**Qué genera el plugin**: tras una corrida con `exit code 0`, el propio task
(llamada pura, sin Qt) deja `viz-links-qgis2matsim.yaml` en la carpeta de
salida, solo si encuentra `*output_network.xml*`. Los sufijos siguen los cuatro
`CompressionType` del Controler (`gzip .gz`, `lz4 .lz4`, `zst .zst`, `none`
sin extensión), en ese orden de preferencia; entre varios nombres prefijados
con `runId` gana el **más reciente** (`mtime`), y el nombre exacto
(`output_network.xml.gz`) sigue ganando al `<runId>.output_network.*`:

```yaml
# Generado por QGIS2MATSim (F3.2). Ábrelo con SimWrapper
# (https://simwrapper.app) apuntando a esta carpeta.
title: 'Red de MATSim'
description: 'Red de la simulación importada con QGIS2MATSim. El visor de volúmenes de SimWrapper usa las coordenadas del config de salida.'
network: 'output_network.xml.gz'
```

Es idempotente (no reescribe si el contenido no cambia; si pisa un viz previo
con otro contenido avisa con «regenerado»), tolera un viz ilegible
(`UnicodeDecodeError` ⇒ se regenera) y nunca lanza. `ensure_simwrapper_viz`
distingue tres estados: `True` (escrito/al día), `None` (no aplica: sin
directorio de salida o sin red — el task lo registra como `Qgis.Info`, porque
una corrida sin red no es un problema) y `False` (error real de escritura ⇒
`Qgis.Warning`). **No** se genera ningún `dashboard-*.yaml` ni paneles de
trips/events:

- el visor de eventos **no** tiene YAML propio (`docs/docs/matsim-events.md`:
  «There is no YAML configuration available» y «Event animations cannot be
  embedded in a dashboard yet»);
- los paneles de trips/traffic de los dashboards por defecto dependen de los
  CSV que calcula el contrib `simwrapper` de MATSim (`org.matsim.simwrapper`),
  no de archivos que produzca el Controler por sí solo;
- ningún campo se inventa: no hay `projection`, `center`, `zoom`, `csvFile` ni
  `layout` en el YAML generado.

**Pendiente (no bloquea F3.2)**: abrir `simwrapper.app` con la carpeta cargada
necesita servirla (SimWrapper no abre `file://` arbitrario) o usar su API; hoy
se abre la carpeta con el navegador/SO. La detección y carga de
`output_network`/`output_trips` como capas de QGIS queda para F3.3.

### Pruebas

- `plugin_tests` (Python estándar, sin Qt): `157 passed, 30 skipped` (antes de
  F3.2: `136 passed, 20 skipped`).
- Headless con el Python de QGIS 3.40.10 LTR: `187 passed, 1 skipped`.
- Núcleo (raíz): `95 passed`.
- `scripts/package_plugin.py`: `dist/qgis2matsim-0.5.1.zip`, 20 archivos,
  versión 0.5.1, sha256
  `b19c620d860a17c59e05cff1f02cb70bb0a439835068ee738ef68f38ea78f220`
  (+ sidecar verificado por `--check`); `scripts/verify_plugin_zip.py` (con el
  Python de QGIS) en verde.
- Cobertura nueva: enum/constantes verificadas, `clean_output` (inyecta,
  sustituye con mensaje explícito, no inyecta, respeta el valor del config,
  módulo creado de cero con indentación anidada, módulo único self-closing,
  `controler` legacy con `overwriteFiles`, `value=""` rechazado con los tres
  valores válidos), bloqueo de salida que contiene el config
  (`validate_run_inputs`, con y sin `clean_output`, subcarpeta permitida) en el
  dock y también dentro del task (segunda barrera),
  `load_run_paths` sugiriendo `<export>/output`, `find_output_network` (nombre
  exacto, los cuatro sufijos, `mtime` entre prefijados, directorio
  inexistente, cadena vacía), `simwrapper_viz_yaml` (campos y escapado),
  `ensure_simwrapper_viz` (tri-estado sin red/directorio, idempotencia,
  «regenerado», viz no-UTF8, directorio con el nombre del viz, red con
  `runId`) y, con QGIS headless, la confirmación de borrado (Sí/No/vacío), el
  bloqueo cuando la salida es el directorio del config, la reactivación de
  controles en las cuatro salidas de `_handle_finished`, las dos ramas de
  `_open_output` (mock de `QDesktopServices`), el diálogo de fin
  (Sí/No/sin directorio/cancelada/fallida), el paso del checkbox al task y el
  viz generado/no generado según el exit code (también «exit 0 sin red»).
