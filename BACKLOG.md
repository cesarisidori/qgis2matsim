# BACKLOG — Problemas técnicos pendientes

Deuda técnica y limitaciones conocidas, consolidadas de las notas de fase y
del roadmap. Lo que aquí no está y es funcionalidad deseada, está en
`ROADMAP.md` / `ROADMAP V2.md`.

## Validación externa contra Baviera (MiD / eqasim-Bavaria) — piloto completo (2026-12-22)

- **Ticket**: preparar datos de Baviera y comparar el generador propio contra
  referencias externas. **Universalidad confirmada**: el flujo completo
  corrió con datos alemanes SIN cambios de código (105 Gemeinden del área de
  München × 826.023 edificios Overture → 1.239.710 hogares EXACTOS del Zensus
  y 2.431.758 personas = Σ(tamaño×hogares) con residuo 0.002 %; 7 zonas con
  IPU de mejor esfuerzo, residual ≤ 0.4 %). Informe completo con tablas de
  contraste, fuentes/licencias y receta reproducible: `docs/bavaria_validation.md`.
- **Refinamientos derivados** (no bugs, sesgos estructurales): (1) incorporar
  la Pendlerstatistik 2022 (Gemeinde↔Gemeinde) como matriz OD del plugin —
  la mediana del viaje al trabajo gravitario salió 15,4 km vs 7,8 km (MiD);
  (2) zonas más finas para el umbral walk de 2 km (99,8 % car con zonas
  Gemeinde de 20 km de lado); (3) modos pt/bici/pasajero para comparar Modal
  Split contra MiD; (4) dimensión de edad en el IPU (los Regionaltabellen ya
  traen clases de edad por Gemeinde). Comparación directa contra el output de
  eqasim-Bavaria: diferida (su pipeline no publica outputs y exige 8 datasets
  manuales + corrida de horas; receta en su docs/population.md).

## Renombres de menú + reporte de población (resuelto, evidencia 2026-12-21)

- **Ticket**: revisión de menús «Generar Escenario con Eqasim…» vs «Generar
  población MATSim…» (0.11.17, commit `d1a588a`). Revisión con
  code-reviewer: flujos INDEPENDIENTES — `eqasim_actions` no importa de
  `population_*` ni al revés; Eqasim es lanzador externo (comando tal cual,
  default `uv run -m synpp config.yml`; persiste `KEY_JAR`/`KEY_MAIN_CLASS`
  y abre la importación precargada solo si exit 0 y hay `config.xml`), el
  flujo de población es propio (H2b→H2→IPU→hogares→H3→H1,
  `population.xml.gz` + reporte, sin auto-importar). Ambos convergen solo en
  el pipeline de importación, y ahí por código únicamente Eqasim.
- **Renombres**: «Lanzar pipeline Eqasim (externo)…» y «Generar población
  (flujo propio)…» (asistente y tooltips alineados). Nota introductoria en
  el diálogo de población (`populationIntroLabel`): genera `population.xml.gz`
  y NO se importa solo.
- **Fix del reporte** (`population_actions.py`): `done()` escribe
  `population_report.txt` aunque el diálogo ya esté cerrado (carrera de
  cierre sobre el callback: antes lo saltaba) y el `OSError` al escribirlo
  se reporta en el log de QGIS (antes `pass` silencioso). Tests de
  regresión: reporte con diálogo cerrado sin `QMessageBox`; fallo de
  escritura logueado; nota y títulos.
- **Evidencia en vivo (QGIS 3.40.10, recarga MCP desde el repo)**: menú
  «Datos» muestra los dos títulos nuevos; el diálogo de población trae la
  nota y el título nuevo; `done()` con `_closed=True` escribe el
  `population_report.txt` y el `OSError` con carpeta inválida queda en el
  log (tag «QGIS2MATSim/población»). 172 tests del ciclo en verde (QGIS
  4.0.0); ZIP `dist/qgis2matsim-0.11.17.zip` regenerado y `--check` OK.

## Cobertura de TP (resuelto, evidencia 2026-12-21)

- **Ítem**: «Cobertura de TP…» (menú «Análisis», versión 0.11.16): buffer
  400/500 m sobre una capa de líneas del proyecto + intersección con una
  capa de polígonos de población (reparto proporcional al área); resultado
  por línea + agregado (unión de buffers) en la capa de memoria «Cobertura
  TP». Lógica pura con shapely en `tp_coverage_logic.py` (decisión del plan:
  capa virtual SQL descartada — el proyecto y el plugin no usan
  `QgsVirtualLayer` y la lógica pura es testeable sin QGIS; el SQL espacial
  quedó como CONTRASTE, no como implementación). Cálculo en `QgsTask`
  (TaskHost). No modifica la capa de líneas: si ya trae `pob_servida`, el
  aviso lo declara y el resultado va en capa nueva.
- **Evidencia en vivo (QGIS 3.44.7, proyecto PTV Lines Aguascalientes,
  densidad_aguascalientes.gpkg)**: Lineas (3 líneas, EPSG:6362) ×
  Poblacion_original (11.632 AGEBs, POBTOT suma 864.184, min 0). Resultado:
  @400 m L1 17.262.5 / L2 19.139.6 / L3 17.771.0, TOTAL 48.656.3;
  @500 m L1 23.209.2 / L2 25.863.5 / L3 22.764.0, TOTAL 61.336.6.
  Contraste: SQL espacial con ST_Buffer/ST_Intersection/ST_Area sobre las
  mismas capas dio L1 17.266 @400 m y 23.214 @500 m (diferencia < 0.03 %,
  redondeos de GEOS); el valor manual previo del usuario (16.075) es
  consistente con buffer ≈400 m proporcional. `pob_servida` de `Lineas`
  intacta (16075) tras ambas corridas.
- **Bug corregido en vivo**: los combos de capa del diálogo usaban
  `QComboBox.setFilters` (no existe): el diálogo quedaba medio construido y
  la acción daba error; ahora usan `qgis.gui.QgsMapLayerComboBox` con
  filtros Line/Polygon (commit separado, sin tests nuevos: es wiring Qt).

## Hover de GEH (resuelto, evidencia 2026-12-21)

- **Ítem**: Map Tip nativo de QGIS sobre la capa de red calibrada
  (`counts_logic.geh_map_tip_expression` puro + `counts_layers.enable_geh_map_tips`,
  activado por `apply_geh_style` y apagado por `restore_previous_style`).
  Versión 0.11.15 (viaja en el ZIP). Evidencia en vivo (QGIS 3.44.7,
  calibración real del demo): `MATSim links` con join de la tabla GEH →
  `showMapTips=True`, expresión válida y evaluación idéntica a la tabla:
  link «1» → «GEH: 1,26 · Simulado: 100 · Observado: 113»; link «3» (sin
  conteo) → «GEH: — · Simulado: — · Observado: —» sin romper el tooltip.
  Nota de locale: `format_number` respeta el locale de QGIS (coma decimal
  en es); el separador «·» evita ambigüedad.

## Demo District (resuelto, evidencia 2026-12-21)

- **Ítem**: «Cargar Escenario de Prueba» ya está implementado como acción
  `qgis2matsimLoadDemo` («Datos → Cargar escenario de demostración…»,
  `plugin/qgis2matsim/project_actions.py`). El escenario `demo_berlin/`
  (~96 KB) viaja como datos del plugin en el ZIP; 7 tests en
  `plugin_tests/test_demo_scenario.py`. Verificado en vivo sobre QGIS 3.44:
  import → conteos (120 filas snappeadas a la red) → validación (24 findings
  `info`) → simulación con el config del demo (exit 0, 15 nodos/23
  links/100 agentes) → cargar resultados (23 links, 201 viajes) → «Ver
  Calibración»: los 5 links con GEH < 5 (con muestra 100 %; con muestra
  1 % persistida de otra sesión los volúmenes escalan ×100 y el GEH sale
  alto: es comportamiento esperado, no bug).

## Simulación y config (F3)

- **Sincronización de modos**: los modos presentes en los planes pero
  ausentes de `routing.networkModes` solo se **avisan** al exportar
  (`config_enrich`); sincronizarlos (añadirlos al routing o teleportarlos) es
  decisión manual del usuario. `compat_fix_config` corrige el conflicto
  networkModes/teleportados SOLO en la copia temporal que ejecuta la corrida;
  el config original nunca se toca (por diseño).
- **Launcher de eqasim sin verificar**: el config posicional del Controler se
  confirmó con repro real, pero el launcher de eqasim podría usar otra
  convención; si es así, se ajustan `build_command` y la inyección.
  (`docs/notas-f3.md`)
- **Classpath de un solo JAR**: `build_command` arma `-cp <jar>` con un único
  archivo; un despliegue de MATSim con varios JAR no está soportado.
  (`docs/notas-f3.md`)
- **DTD del config no validado**: la inyección de `outputDirectory` verifica
  XML bien formado + `ConfigDoc.param`, pero no valida contra
  `config_v1/v2.dtd` (no está en el checkout). (`docs/notas-f3.md`)
- **SimWrapper directo**: resuelto en lo esencial con el servidor HTTP local
  de solo lectura (`plugin/qgis2matsim/simwrapper_server.py`, verificado
  contra el cliente real simwrapper.app). Queda como caveats: el acceso a
  `http://localhost:<puerto>` puede requerir aceptar el aviso de
  Local Network Access del navegador, y SimWrapper no abre `file://`
  arbitrario. (`docs/notas-f3.md`)
- **Compatibilidad con MATSim real (VERIFICADO 2026-12-22)**: el DoD
  «MATSim parsea sin warnings nuevos» ya no es `[SUPUESTO]`: fat jar con
  org.matsim **2026.0** (pom.properties del clone `matsim-example-project`,
  Java 25 / jshell) parsea el export de `examples/demo_berlin` sin NINGÚN
  warning, tanto R0 (verbatim) como R2 (con `edit_attr` de capacity). Queda
  como formalidad el checkout del tag `2026.0` (shallow clone sin red); la
  versión del jar ya es la de referencia. (`docs/notas-f1.md`)
- **PT-002 falsos negativos**: un par de paradas consecutivas admite rutas
  alternativas cuando hay bypass entre `to(link_prev)` y
  `from(link_actual)`; y un stop sin `linkRefId` resoluble se omite sin
  diagnóstico. (`docs/auditoria-f1.md`)

- **Numeración de planes O(n²)**: `readers.py` usa `plans.index(plan)+1`
  (dependiente de identidad de objeto); POP-006 cuenta todos los hijos del
  plan y un `<attributes>` basta para un falso positivo. (`docs/auditoria-f1.md`)
- **Fixtures DTD-inválidos**: falta `permlanes`, `<transitLines>` no existe
  en el DTD, `<link refId>` en facility y `<activity>` en population_v5; con
  validación DTD real de MATSim estos fixtures fallarían.
  (`docs/auditoria-f1.md`)
- **Asignación estática (F4.4) — IMPLEMENTADO el módulo (2026-12-22)**:
  `src/matsimkit/static_assign.py` + comando `matsimkit assign` (GPKG/XML +
  OD largo → CSV `link,vol_car` con ids MATSim, listo para la calibración
  existente). Motor **aequilibrae 2.0** (evaluación en `docs/notas-f4.md`
  §9: 10k nodos/50k OD → AoN 11 s, BPR+MSA ~30 s) en el extra
  `matsimkit[assign]`, con import perezoso y validación de entrada ANTES del
  motor; el plugin lo lanzará por SUBPROCESO (exige py ≥3.11/pandas ≥3,
  incompatible con el proceso de QGIS). Sanity e2e demo: demanda 920 →
  link "1"=800, "2"=300. 13 tests (`tests/test_static_assign.py`, 2 de
  motor con importorskip); núcleo 1079 passed.

- **Recableo manual de links (F5.2) — EVIDENCIA EN VIVO (2026-12-23)**: la
  deuda de registro quedó saldada: pasada manual completa en QGIS 3.44.7 vía
  MCP sobre el demo Berlín (GPKG de sesión, 23 links). «Recablear link
  (extremo a otro nodo)» activado con `action.trigger()`, y los DOS clics
  reales inyectados como eventos de ratón nativos al viewport del canvas
  (press+release con `QMouseEvent`, cadena completa Qt → `QgsMapTool`).
  Flujo observado: mensaje del tool («clic sobre el link CERCA del extremo…
  luego el nodo destino… Esc») → primer clic cerca del extremo `to` del
  link «1» → «Link marcado provisionalmente» → segundo clic sobre el nodo
  «12» → pushSuccess «Link '1' recableado: 1→12 con length 20000». Estado
  del GPKG verificado fuera de QGIS: `mk_links` (1→12, length 20000,
  geometría `LineString(786300 5828000, 806300 5828000)` reconstruida);
  journal con UNA entrada `edit/link '1'` con before/after exactos (`to`
  2→12, `length` '10000.00'→'20000'). Facilities: el demo no tiene
  facilities sobre el link 1 (y el recableo no borra el link — las
  referencias quedan válidas por diseño; el aviso de confirmación de
  facilities no aplica a esta operación, solo al corte y la bidireccional).
  «Deshacer ediciones de red» (acción real) → «Deshechas 1 cambio(s) del
  journal»; `mk_links` y geometría restaurados (1→2, 10000). Export
  posterior: con edición en el historial re-serializa el archivo (R2) —
  diff SOLO de estilo self-close (` />` vs `/>`), nodos y links
  canónicamente IDÉNTICOS (verificado con comparación de atributos);
  sin edición, `matsimkit export` del GPKG fresco es byte-idéntico al
  `demo_berlin/network.xml` (R0 verificado en vivo). El ítem F5.2 de
  recableo manual queda COMPLETADO de punta a punta. Observación menor,
  no bug: tras undo el flag "edited" persiste y el export toma el camino de
  re-serialización (diferencia cosmética, sin cambios de contenido).
- **Asignación estática (F4.4) — COMPLETADO de punta a punta (2026-12-23,
  0.11.18)**: cerrado el PENDIENTE de UI. Acción de menú «Asignación
  estática…» en «Análisis» (`plugin/qgis2matsim/static_assign_actions.py` +
  lógica pura `static_assign_logic.py`, 21 tests + 3 de wiring con PyQGIS):
  diálogo con fuente de red (capa de sesión mk_links o GPKG/XML), CSV de OD,
  propósito, algoritmo (AoN/BPR+MSA/FW/BFW), iteraciones, cores, CSV de
  salida e intérprete Python con `matsimkit[assign]` (default el de QGIS,
  persistido en `QGIS2MATSim/assign/python`; aequilibrae exige py ≥3.11 →
  venv aparte). Lanza `python -m matsimkit.cli assign` por `subprocess.run`
  dentro de `TaskHost._run_background` (sin GUI en el worker, limpia
  PYTHONHOME/PYTHONPATH heredados de QGIS). Errores accionables por exit
  code: 2 validación (incluye «aequilibrae no instalado → pip install
  "matsimkit[assign]"» y zonas no numéricas), 3 I/O, resto crash; detalle
  completo al log QGIS2MATSim. El CSV `link,vol_car` se carga como capa de
  memoria «Cargas estáticas» (link, vol_car) y resumen en messageBar (links,
  pares OD, demanda, avisos de viajes sin asignar); no se une a mk_links.
  Fix núcleo: `cmd_assign` clasifica demanda inválida como exit 2 (era 3).
  **Prueba en vivo vía MCP (QGIS 3.44.7, demo Berlín, 23 links, 4 pares OD,
  demanda 2800, BPR+MSA con venv matsimkit[assign])**: capa «Cargas
  estáticas» cargada con 23 features y volúmenes correctos (link 1=2800,
  link 4=1200); ruta de error sin aequilibrae → exit 2 con mensaje de
  instalación; ruta de error zona desconocida (999) → exit 2 con detalle
  accionable. Suites: núcleo 1081 passed, plugin_tests 1151 passed.

- **F4.4, investigación del RecursionError reportado (2026-12-23)**: los 4
  «maximum recursion depth exceeded» del log de la prueba en vivo eran del
  **arnés de prueba MCP**, no del plugin: el script parcheaba el atributo de
  módulo `create_static_assign_dialog` con una función que volvía a llamar al
  MISMO atributo parcheado (recursión infinita de Python, traceback
  apuntando al `<qgis_mcp execute_code>` de la línea del parche, no a
  `static_assign_actions.py`); el handler genérico de la acción lo capturó
  y lo presentó como error inesperado (comportamiento correcto). Descartada
  recursión en el plugin: la cadena real de señales
  `QDialogButtonBox.accepted` → `accept()` (valida) → `super().accept()` no
  recursa (el `accepted` que emite `QDialog.done()` es la señal del DIÁLOGO,
  no la del button box) — verificado en vivo con el clic nativo del botón
  Aceptar (result Accepted, sin error) y fijado con test de regresión
  `plugin_tests/test_clic_real_en_ok_no_recursa` en
  `test_static_assign_wiring.py` (clic real con input válido: acepta sin
  aviso; con out que pisa el OD: avisa y no cierra). Sin cambios de código
  en el plugin ni en el núcleo. Suites tras la investigación: núcleo 1081
  passed, plugin_tests 1152 passed.

- **Journal de facilities (Camino 2, 0.10.26) — EVIDENCIA EN VIVO + HALLAZGO
  (2026-12-23)**: pasada manual completa en QGIS 3.44.7 vía MCP sobre una
  sesión con facilities (demo Berlín + facilities.xml con 3 facilities, 2
  con actividades). Ediciones a mano en la capa «MATSim facilities» con el
  buffer ABIERTO (así lo exige el flujo: con el buffer ya confirmado el
  registro avisa «no está en edición» y no registra): alta «f_new» (x/y +
  geometría + link_id «12»), movida de «f1» (x 790000→791000, x/y y
  geometría), «attrs_json» sucio en «f2» y baja de «f3» (con actividad
  `<shop>` en el XML). «Registrar ediciones de red» (acción real) →
  «Registradas 1 alta(s), 0 cambio(s), 1 movimiento(s) y 1 baja(s) en el
  journal… Rechazos: attrs_json: campo de proyección de la capa, no del
  escenario» — el rechazo con motivo funciona en vivo. Journal verificado:
  3 entradas `facility` con before/after exactos. **Replay del export
  verificado** (`matsimkit export --formats facilities`): f1 en la posición
  nueva, f_new presente (x="800000"), f3 ausente, f2 con su `<activity
  type="work">` intacto. «Deshacer ediciones de red» → «Deshechas 4
  cambio(s)» y el export resultante es canónicamente IDÉNTICO al
  `facilities.xml` original (ids, atributos, orden y actividades), con las
  entradas inversas journalizadas para redo (R0 en vivo). El aviso de
  «actividad(es) de la población» en la baja NO se disparó porque el demo
  no tiene actividades que referencien facilities (condición exacta del
  test `test_registrar_facilities_baja_avisa_referencias`, que pasa).
  **HALLAZGO (bug real, reproducible)**: una segunda ronda de registro
  sobre una facility que SOLO existe en el journal (alta de una ronda
  anterior) falla con «f_new: la facility no existe en el escenario para
  borrar» y no registra nada (fail-safe). Causa:
  `session.edit_session` difiere el replay del journal de facilities al
  export (comentario en `session.py:303-305`), y `_register_facility_edits`
  (`journal_ops.py`) usa `self.docs["facilities"]` SIN replay; los tests de
  0.10.26 nunca registraron dos rondas sobre la misma facility nueva.
  Impacto: errores accionables (no corrompe el journal: todo la ronda
  falla o se registra con before coherente para undo), pero bloquea el
  flujo alta→baja/movida en dos rondas. FIX propuesto (ticket de bug): en
  `edit_session` aplicar también el replay de facilities (o en
  `_register_facility_edits` repasar el journal de facilities antes de
  resolver `known`), con test de regresión de dos rondas.
  **CORREGIDO (2026-12-23, b6ab1a1)**: `_register_facility_edits` reaplica
  al empezar las entradas `facility` del journal en orden `gid`
  (tolerante, como `replay_journal`), dejando el doc en el MISMO estado
  que el export aplicará; `edit_session` queda intacto (el replay de
  facilities sigue diferido al export por diseño). Test de regresión
  `test_register_facility_edits_dos_rondas_sobre_facility_nueva`
  (alta en ronda 1 → edición+baja en ronda 2 con sesiones reabiertas):
  falla antes / pasa después; `undo_group` completo restaura
  `facilities.xml` byte-idéntico. **Verificación en vivo vía MCP
  (QGIS 3.44.7)**: ronda 1 alta de «f_new» (buffer de edición + «Registrar
  ediciones de red») → «Registradas 1 alta(s)…», tabla y capa confirmadas;
  ronda 2 baja de «f_new» (solo existe en el journal) → «Registradas …
  1 baja(s)» — el caso que fallaba antes del fix; journal con before/after
  coherentes (el `before` de la baja = el `after` del alta); «Deshacer» →
  «Deshechas 2 cambio(s)» y `matsimkit export --formats facilities`
  BYTE-IDÉNTICO al `facilities.xml` original. El hallazgo queda cerrado.

- **Validación Baviera — OD Pendlerstatistik 2022 (2026-12-23)**: la
  integración NO requiere código nuevo: el insumo OD ya es contrato del
  plugin (`PopulationInputs.od_csv`/`mode`, `load_od_matrix`). Documentado
  en `docs/bavaria_validation.md` §9: fuente (Regionaldatenbank EVAS 12211
  / GENESIS 12211-0001, licencia amtliche Statistik), receta de conversión
  (AGS→ARS-12, formato largo con propósito `work`, flujo intra-Gemeinde
  excluido porque es distancia intra-zona no observada) y cómo pasarlo en
  `run_munich.py`. Mecanismo verificado end to end en vivo vía MCP
  (misma corrida con y sin `od_csv` sobre 5 zonas locales a 10 km, EPSG:32720,
  mismos insumos y semilla): mediana de distancia al trabajo **10,7 km
  (gravitario, dominado por la zona vecina — el mismo sesgo de Baviera) →
  20,7 km con OD** (teórico 20 km, todo el trabajo hacia la zona a 40 km);
  hogares (4.000), personas (10.000) y legs de trabajo (6.250) INVARIANTES
  entre corridas. **La re-corrida del piloto de 105 Gemeinden sigue
  BLOQUEADA por datos**: los assets están en `C:\Cesar\…\bavaria_validation\`
  (máquina Windows), no en el entorno Linux de esta verificación; retomar
  copiando la carpeta o corriendo en Windows y contrastando con
  `analyze_output.py`.

- **Editor TP — verificación en vivo con MATSim 2026.0 (2026-12-23)**: pasada
  completa editor → export → validador oficial → simulación corta en
  /tmp/tplive (proyecto real de `project_setup`, red de 3 links l1-l3
  car,pt, 3 paradas con linkRefId). El camino de escritura del editor
  (`read_transit_inputs` + `TransitPanel` + `write_transit_plan`, el mismo
  que llama el dock) creó la línea «L10»/ruta «R10» (3 paradas, offsets
  acumulados 00:00/00:10/00:20, 5 salidas 06:00-07:30 con
  `vehicleRefId=veh_L10_R10_N`, «auto») y el export por CLI creó el
  transitSchedule.xml desde cero con la estructura del DTD v2. **BUG
  encontrado y corregido (cb4b4d1)**: la última parada del routeProfile
  salía SIN `arrivalOffset` — el DTD lo declara opcional pero MATSim lo
  exige (el validador oficial marcaba «The last stop does not contain any
  arrival offset», Schedule is NOT valid, no simulable). Fix:
  `transit_merge.py` lo repone si falta (= departureOffset del final, el
  vehículo termina el servicio ahí; cubre planes legacy ya guardados) y
  `transit_panel._profile` lo emite en ambas ramas (offsets explícitos y
  calculados). Tests de regresión: panel y export (plan nuevo + plan
  legacy sin el atributo), falla antes / pasa después. Suites: núcleo 1083
  passed, plugin_tests 1153 passed. **Evidencia post-fix**: re-export con
  el plan legacy → `arrivalOffset="00:00:20"` en s3 y
  **`Schedule appears valid!`** de `TransitScheduleValidator` con red real
  (rutas de red, contención de paradas y offsets verificados); simulación
  corta (`useTransit=true`, Java 25, MATSim 2026.0): 5 servicios completos
  (5× TransitDriverStarts, 15 VehicleArrives/DepartsAtFacility = 5 × 3
  paradas, buses l1→l3 en 22 s), SIN errores de schedule ni excepciones.
  Release: 0.11.19 (el fix toca el ZIP), ZIP regenerado y verificado con
  `package_plugin.py --check`. Nota del harness (no es del plugin):
  project_setup crea un network.xml vacío (scaffold) — la red real vive en
  el GPKG; para el validador/simulación se construyó la red a mano. La
  verificación fue por CLI (export con `--gpkg`, que pasa la conexión al
  merge de sesión): un `Scenario.export` manual SIN conexión no fusiona el
  transit del GPKG (contrato documentado).

- **Isócronas — verificación en vivo (cierre del orden de deuda técnica,
  2026-12-24)**: pasada en vivo vía MCP (QGIS 3.44.7, GPKG demo Berlín
  `berlin_demo.gpkg`, 23 links, plugin del perfil sincronizado a 0.11.19;
  `isochrones_actions.py` era ya idéntico entre perfil y repo). Camino
  feliz: acción de menú «Calcular Isócrona…» disparada por la QAction real
  con clic nativo en OK del diálogo (origen «2», 15 min, car) → capas
  «Isócrona (2, 15 min, car): nodos» (12 features: 2=0.0 s, vecinos 360.0,
  12=540.0, 13=899.9) y «Isócrona (2, 15 min, car)» (polígono convexo,
  nodo=2, minutos=15, modo=car, EPSG:32230, área 118.5e6 m²). Contraste
  independiente con el núcleo puro
  (`matsimkit.isochrones.isochrone_reachable` sobre el mismo insumo del
  GPKG, fuera del arnés): dict de tiempos IDÉNTICO al de la capa en vivo.
  Bordos verificados en vivo: origen «999» (fuera de la red) → mensaje
  crítico «El nodo de origen «999» no existe en «MATSim nodes»
  (mk_nodes): elige un id de la lista.» y cero capas creadas; Cancelar →
  `result=0` (rejected) y cero capas; origen vacío → el diálogo NO cierra
  (OK con errorLabel «Selecciona el nodo de origen.»); proyecto sin capas
  de sesión (mk_* removidas) → mensaje crítico «No encontré capas de la
  red MATSim…» SIN abrir el diálogo y con restauración correcta; modo
  walk 5 min desde «2» (1,1 m/s ⇒ solo el origen alcanzable) → warning
  «menos de 3 nodos alcanzables… solo se creó la capa de puntos, sin
  polígono» (capa de puntos sí creada). Validación pura adicional:
  `validate_fields` rechaza t=0/4/121, modo inválido y origen vacío con
  mensajes accionables; núcleo con `max_seconds=0` devuelve solo el
  origen (`{'2': 0.0}`) y lanza `IsochroneError` accionable para origen
  desconocido y modo inválido. **Journal/undo: NO aplica** — las
  isócronas no abren sesión de edición ni tocan el GPKG: solo crean capas
  de memoria (puntos + polígono) y el proyecto queda sin cambios de datos
  (verificado: cero features añadidos a mk_*). Nota del arnés (no es del
  plugin): tras recargar módulos del plugin en la sesión viva, la QAction
  conservó el módulo `isochrones_actions` del arranque; el arnés debe
  parchear la factoría vía `inst.__class__._open_isochrone.__globals__`,
  no la de `sys.modules` (el camino feliz y los bordes corrieron contra
  el módulo vivo de la acción).   **Ítem «Isocronas» del orden de deuda
  técnica (renombres → bug report → recableo → Camino 2 → Isocronas)
  queda CERRADO de punta a punta.** Suites: `tests/test_isochrones.py` +
  `plugin_tests/test_isochrones_actions.py` 27 passed; sin cambios de
  código ni bump (sigue 0.11.19).

- **Documento de estado del plugin (2026-12-24, docs-only)**:
  `docs/ESTADO_PLUGIN.md` + `docs/ESTADO_PLUGIN.html` (pandoc) — resumen
  único de capacidades verificadas por área (import/Round-trip R0/R1/R2,
  validación SARIF, edición de red/facilities con journal y undo,
  editor TP con merge de existentes, simulación MATSim + SimWrapper,
  resultados/calibración GEH-V/C-LOS, análisis — isócronas, cobertura
  TP, asignación estática F4.4 —, población híbrida, Eqasim, doctor),
  limitaciones conocidas (sesgo del generador de población sin insumos
  finos, caveat del JAR shaded sin base EPSG completa para
  population.xml con CRS, asignación estática v1 entre nodos,
  residuales del merge de transit, sin GTFS nativo) y pendientes
  reales con su bloqueo. Enlazado desde `README.md`. Sin bump (no viaja
  en el ZIP).
- **Merge de transit — actualización de líneas/rutas/paradas existentes
  (deuda de publicación cerrada, 2026-12-24, 0.11.20)**:
  `_merge_transit_entities` y `_merge_stops` (`src/matsimkit/transit_merge.py`)
  ya actualizan in-place entidades existentes cuando tienen autoría del
  editor (`attrs_json.route_profile` en `mk_transit_routes`): reconstruye
  `<transitRoute>` (modo, `routeProfile`, `route`, `departures` incluidas
  bajas en `mk_departures`), actualiza `name`/`<attributes>` de
  `<transitLine>` si alguna ruta fue tocada y actualiza atributos
  conocidos por `mk_stops` (`x`/`y`/`name`/`linkRefId`/`isBlocking`) sin
  tocar extras XML. Solo aplica si el contenido canónico difiere
  (`_serialize_elem`), manteniendo idempotencia en re-export; rutas
  importadas sin `route_profile` siguen intactas (solo añade salidas
  ausentes). Aviso del editor (`transit_actions.py`) actualizado a «se
  ACTUALIZA». Tests: `tests/test_transit_from_scratch.py` (3 nuevos:
  edición + bajas + idempotencia, ruta sin `route_profile` intacta, parada
  existente), `plugin_tests/test_transit_actions.py`. Suites: núcleo 1086
  passed, plugin_tests 1153 passed. **Evidencia en vivo (2026-12-24)**:
  escenario `/tmp/tplive2` importado con `L1`/`R1` originales → edición en
  QGIS vía `read_transit_inputs` + `TransitPanel` + `write_transit_plan` →
  `matsimkit export` → `transit_schedule.xml` actualizado (`linea 1 editada`,
  offsets recalculados `00:00:00`/`00:00:18`/`00:00:36` con
  `arrivalOffset`, `d1`/`d2` reemplazados por `L1_R1_1..3` sin duplicados);
  re-export byte-idéntico; `TransitScheduleValidator` (MATSim 2026.0 con
  red real) → **`Schedule appears valid!`**; simulación corta
  `useTransit=true` → 3 `TransitDriverStarts`, 9 `VehicleArrivesAtFacility`/
  `VehicleDepartsAtFacility`, 3 `PersonEntersVehicle`, `stuckAndAbort=0`.

## Calibración (F4)

- **Conteos v2 multi-modo (COMPLETADO en 0.10.16)**: cada grupo `volumes`
  (`networkMode`) de una location de counts_v2 es su propia `CountStation`
  por modo (se eliminó `_pick_volume_measurement`/`PREFERRED_MODES`, que
  reducía a uno con la prioridad `car` > `any_vehicle` > primero); la
  comparación por modo contra `output_links.csv`/`linkstats` ya existía y los
  tests `tests/test_counts_multimode.py` cubren lector, agregación y GEH por
  modo. El ticket de 2026-12-19 confirmó que el código ya respeta el modo;
  solo quedó por actualizar `docs/notas-f4.md` y este BACKLOG.
- **Bin de overflow (hora 25)**: con conteos de 24 h y eventos con tráfico
  >24 h, el GEH diario incluye el bin de overflow que el conteo no contiene:
  sesgo conocido, documentado y testeado. (`docs/notas-f4.md`)
- **CSV/TSV de volúmenes en memoria**: se cargan enteros (bytes + texto +
  `StringIO`); aceptado para redes medianas. Eventos/`.zst` sí tienen
  streaming puro. (`docs/notas-f4.md`)


## Edición de facilities (F5.2, solicitado 2026-12-11) — ENTREGADO en 0.10.26

- **Nota (2026-12-21)**: esta sección quedó obsoleta — el Camino 2 se
  entregó en 0.10.26 (changelog en `metadata.txt`): journal completo de
  facilities (`add_facility`/`delete_facility`/`move_facility` + replay y
  undo R0 byte-idéntico, incluidos los hijos `<activity>`;
  `src/matsimkit/journal_ops.py:395-506`) y la capa «MATSim facilities» en
  el flujo de registro (`edit_logic.MANDATORY_FIELDS` tiene `mk_facilities`).
  Se conserva como registro histórico de la decisión; NO es deuda pendiente.

- **DECISIÓN (2026-12-11)**: se adopta el **Camino 2** (journal completo de
  facilities, sin el atajo del exportador). Queda postergado hasta cerrar el
  ciclo actual (isócronas, informes PDF, selector de porcentaje de muestra) y
  que el plugin esté estable; NO implementar en medio de ese ciclo.
- **Facilities fuera del journal y del registro de ediciones**: el journal de
  red solo cubre `link`/`node` (altas, bajas, cortes, movimientos, recableo,
  vía bidireccional); las facilities solo admiten edición de ATRIBUTOS vía
  `edit_attr` (`journal_ops._locate` ya las resuelve), no ediciones
  espaciales. En el plugin, «Registrar ediciones de red» solo escucha
  `mk_links`/`mk_nodes` (`edit_logic.MANDATORY_FIELDS` no tiene
  `mk_facilities`) y «MATSim facilities» es solo lectura: un alta/baja/movida
  hecha a mano en la tabla del GPKG NO se journaliza y el export la puede
  ignorar o reproducir sin garantías. **Descartado junto con la decisión**:
  la reconciliación GPKG ↔ XML en el exportador sin journal (el atajo del
  Camino 1) NO se implementará por separado; el Camino 2 la hace innecesaria.
  El trabajo del Camino 2 es:
  1. Journal completo de facilities (altas/bajas/movimiento + undo R0),
     extendiendo `journal_ops`/`journal_replay` al contenedor
     `<facilities>` (los edits de atributo ya van en el journal; falta la
     topología).
  2. Cablear la capa «MATSim facilities» en el flujo de registro
     (`edit_logic.MANDATORY_FIELDS`, «Registrar ediciones de red»).
  Nota: mover una facility solo cambia x/y del punto (el linkReference se
  conserva); los cambios de `link` referenciado sí alteran la demanda.
  (Fuentes: `src/matsimkit/journal_ops.py`, `plugin/qgis2matsim/edit_logic.py`,
  `session_gpkg.py`.)

## Edición de red (F5.2)

- **Topología de entidades EXISTENTES parcialmente editable**: `id` se
  sigue rechazando al editar (el journal localiza entidades por id;
  renombrar en sitio no tiene semántica de replay). Entregado y verificado:
  altas desde 0.9.3 (`Scenario.add_node`/`add_link`), corte de links desde
  0.9.5 (`Scenario.delete_link`/`split_link`) y borrado de nodos usados con
  recableo en cascada + undo R0 (Hito 1 del dictamen del Revisor,
  `delete_node`). El recableo manual de un extremo hacia otro nodo
  (reconectar sin borrar) quedó ENTREGADO en 0.10.19 (`reconnect_link` en
  `src/matsimkit/journal_ops.py`: recalcula la length sobre la geometría
  nueva y lanza error si produciría un self-loop o si el link ya conecta
  esos nodos; acción «Recablear extremo de link» en el plugin, tests de
  núcleo + wiring en `tests/test_edit_session.py` y
  `plugin_tests/test_edit_flow.py`). Registro pendiente: la pasada manual
  con QGIS abierto (clic en link → clic en nodo destino, undo, facilities
  referenciadas) aún no tiene evidencia en vivo.
- Corte de link (F5.4) ENTREGADO en 0.9.5 (nota histórica): acción «Dividir
  link en un punto» (menú Edición) parte un link existente en dos mitades
  sobre un nodo nuevo en el punto del clic (o un nodo interior a ≤1 m; los
  extremos del propio link se excluyen para no crear self-loops), con
  journal atómico de las 4 operaciones en el grupo «edit», longitudes
  proporcionales a la DECLARADA, `sync_nodes_table`, confirmación previa
  con facilities referenciadas y `rollback_journal_since` si el sync
  falla. El caso real de la sesión Berlín (calle de sentido único
  colgando de los links 22/23) ya se resuelve dentro de QGIS.
- Undo/redo del journal y la columna `permlanes` quedaron entregados en
  0.9.0 (`Scenario.undo_group`/`redo_group`/`sync_links_table`, acciones
  «Deshacer/Rehacer ediciones de red»); reimportar un escenario es necesario
  para ver `permlanes` en GPKGs creados antes de 0.9.0.

## Infraestructura y tests

- **`.lz4` de MATSim sin soporte**: no hay backend en las dependencias del
  plugin; el resto de comprimidos (`.gz/.bz2/.zst/.zstd`) sí.
- **Suite según intérprete**: `plugin_tests/test_counts_layers.py` requiere
  el Python de QGIS (PyQGIS); bajo el Python del sistema falla con
  `ModuleNotFoundError: qgis`. Correr cada suite con su intérprete:
  núcleo y tests de lógica con Python normal, capas y empaquetado-QGIS con
  el de OSGeo4W.
- **DTD antiguos**: population v4/v5 (elemento `<act>`) sin soporte declarado
  en lectura.

## Ciclo 0.11.6 → 0.11.7 (remediación post-auditoría)

Hallazgos de prioridad **baja** del informe de auditoría externa, diferidos al
siguiente ciclo (decisión del propietario, 2026-12-19; la numeración es la del
informe completo — el plan de remediación incluyó solo los de prioridad
alta/media):

| ID | Prioridad | Estado |
|---|---|---|
| 1.8 | baja | diferido · sin descripción disponible (triaje 2026-12-19) |
| 2.5 | baja | diferido · sin descripción disponible (triaje 2026-12-19) |
| 3.4 | baja | completado en 0.11.8 (bbox del escenario: unión proyectada + muestreo del perímetro) |
| 3.5 | baja | completado en 0.11.8 (caché de métricas de edificios por corrida, sin estado global) |
| 3.6 | baja | diferido · sin descripción disponible (triaje 2026-12-19) |
| 4.1 | baja | diferido |
| 4.2 | baja | completado en 0.11.8 (hardening real de `_unzip`: copia en streaming + validación de destinos) |
| 4.3 | baja | completado en 0.11.8 (redirecciones HTTP de la descarga GloBFP validadas salto por salto) |
| 5.2 | baja | completado en 0.11.8 (pulidos: campo source case-insensitive, resumen dinámico, aliases/lock/documentación) |
| 6.1 | baja | completado en 0.11.8 (validación censal Rosario documentada en docs §10: sin sesgo, sin código) |
| 6.2 | baja | diferido · sin descripción disponible (triaje 2026-12-19) |

Triaje (2026-12-19, docs-only): el informe externo que originó esta numeración
NO está accesible (repo, historial de prompts y sesiones revisados — el plan de
remediación solo incluyó los hallazgos alta/media 1.1–1.5, 2.1–2.3, 3.1–3.3).
Para desbloquear 1.8/2.5/3.6/6.2: obtener el informe del revisor externo, o
re-derivar los hallazgos con una revisión fresca del código actual.
Nota: las descripciones "completado en 0.11.8" de 3.4/3.5/4.2/4.3/5.2/6.1 son
el mapeo inferido por orden de los 6 ítems de ese patch, no citas del informe.

Hallazgos derivados de revisión fresca (2026-12-19, HEAD d276dc2; 7/7 con
evidencia confirmada por segunda revisión). No provienen del informe perdido
(derivación independiente; pueden o no corresponder a 1.8/2.5/3.6):
- R1 COMPLETADO (0.11.12): `metrics_cache.clear()` justo antes del
  `del buildings, enriched, records, apt` (el cache solo sirve a
  classify+allocate); además el bucle de fuentes ya no liga el último
  `Building` en la variable del frame. Test falla-antes/pasa-después con
  weakrefs (tests/test_population_r1_r6.py).
- R2 COMPLETADO (0.11.13, `e9f0d26`): bloque pyproj de `is_geographic_crs` y
  `proj4_for_crs` bajo `with _PYPROJ_LOCK:` (Lock no reentrante intacto; los 7
  call-sites verificados fuera de todo lock; OsmImportError liberando el lock
  al propagarse). Test de rastreo con SpyLock: falla-antes «pyproj fuera del
  lock», pasa-después (tests/test_crs.py).
- R3 COMPLETADO (0.11.13, `c606673`): `allow_pyproj_fallback(bool)` en
  matsimkit.crs (default True: CLI sin cambios); `unload()` la desactiva junto
  a `set_backend(None)` y `initGui()` la reactiva ANTES de `warmup_pyproj()`
  (la caída a pyproj con osgeo ausente sigue funcionando al recargar).
  `get_backend()` con flag False y sin override devuelve None sin construir
  PyprojBackend (tests/test_crs_fallback.py, centinela de construcción).
- R4 COMPLETADO (0.11.11): `prepare_rosario_data.py` emite `source='overture'`
  (DuckDB: literal en el SELECT; CLI: etiquetado del GeoJSON) y
  `_buildings_from_dicts` default `"user"`.
- R5 COMPLETADO (0.11.11): `globfp_shp` solo se persiste si la editó el usuario
  (`_globfp_shp_edited`); la restauración (`resolve_default_globfp_shp`) exige
  `isfile`/`isdir` (la carpeta guardada se respeta); defaults de
  `Building.source`/`load_buildings_geojson` a `"user"` y `_tag_overture_source`
  robusto a `properties` null/ausente. La restauración cae a `last_shp` →
  `default_globfp_shp`.
- R6 COMPLETADO (0.11.12): la obtención del backend quedó dentro del manejo
  `PopulationError` (helper compartido `_bbox_no_backend_error`, mismo
  mensaje; los otros dos `require_backend` ya estaban dentro de su try).
  Escenario vacío → `None` verificado con test (tests/test_population_r1_r6.py).
- R7 COMPLETADO (0.11.14, `14a7ece`): docstring de building_localization y
  docs:483 apuntan al gate en population_pipeline.py (fachada) y a la
  reproyección bulk en el worker; skill actualizada (caché dict local por
  corrida desde 0.11.8; bulk por chunks). Barrido acotado: 9 menciones
  revisadas sin cambios (fachada correcta, GUI extrae capas / worker
  reproyecta el tile, fallbacks per-vértice internos correctos). El docstring
  viaja en el ZIP → release 0.11.14 (ZIP regenerado y --check OK).

Propuesta de ataque: R4 y R5 (S, usuario visible), R1+R6 (S, RAM/errores),
R2+R3 (concurrencia), R7 al cierre. 6.2 quedó cerrado como documentado (caveat
del jar EPSG, confirmado por el propietario).
Áreas revisadas sin hallazgos: population_globfp_source (URLs/zip-bomb/caché),
population_inputs/settings, building_heights, population_synth
(IPU/integerize), activity_assignment (GravityCache/STRtree/streaming),
population_pipeline (progreso/cancelación/streaming), licencias MIT/GPL.

Otros tickets conocidos fuera del ciclo:
- COMPLETADO (0.11.10): `population_logic.py` partido en 7 módulos temáticos
  (`population_settings/inputs/ipu/globfp_source/globfp_reproject/entities/pipeline.py`)
  con fachada de re-exports; cuerpos byte-idénticos verificados por revisión
  (94/95) y prueba en vivo vía MCP (run_pipeline real en QGIS 3.40.10).
- COMPLETADO (0.11.9): los 2 tests de `plugin_tests/test_project_open.py`
  bajo QGIS 4.0 eran test-side (`int(QFileDialog.Option.*)` crudo sobre enums
  strict de PyQt6) → corregidos con `qt_compat.as_int` e import perezoso.
- COMPLETADO (0.11.9): el fallo de `test_project_actions.py` bajo QGIS 3.40
  reveló un bug real de producción — la conexión sqlite3 temporal de
  `ensure_columns` en `session_layers.add_gpkg_layers` nunca se cerraba
  (ciclo conn↔cursor en Py 3.12 → handle sin FILE_SHARE_DELETE → WinError 32
  intermitente en el «Reemplazar proyecto»); cerrada en try/finally con
  test de regresión determinista (gc.disable).
- Import de `population.xml` con atributo `coordinateReferenceSystem` requiere
  un jar de MATSim con la base EPSG de geotools (caveat del jar shaded del
  ejemplo; documentado en la skill).
