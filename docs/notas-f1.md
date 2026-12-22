# Notas F1 — matsimkit (2026-11-13)

Decisiones, verificaciones y desvíos de la implementación de F1 respecto del
diseño v0.2. Referencia: matsim-libs commit `c3c0db8f8a6725290c4d433ada231b0516eda326`
(shallow, 2027.0-SNAPSHOT); target de compatibilidad **MATSim 2026.0** — el clone
no tiene el tag `2026.0` localmente (shallow + fetch de tags sin red) →
`[SUPUESTO]` verificar checkout 2026.0 antes de F4.

## Fidelidad I/O (arquitectura)

- **MiniTree (xmlmini.py)**: parser pyexpat incremental (stdlib; lxml queda como
  acelerador opcional, no implementado en F1) que retiene DOCTYPE (nombre+SYSTEM),
  declaración XML, orden de elementos/atributos, comentarios y whitespace original
  vía text/tail. El writer re-serializa ese árbol: la parte no editada sale
  byte-fiel en la práctica y R2 canónico se satisface por construcción.
- CDATA se re-serializa escapado (semánticamente idéntico; R0 no aplica a archivos
  editados porque son passthrough). Entidades se expanden y re-escapan en UTF-8.
- DOCTYPE con internal subset no soportado (no aparece en MATSim).
- **Streaming de poblaciones** (antes diferido, ya implementado):
  `xmlmini.iter_subtrees` entrega un `<person>` por vez con pyexpat incremental
  (bloques de 128 KB configurables 64-256 KB; el lote de subtrees retenidos por
  bloque acota el pico, no el subtree máximo), `.gz/.bz2/.zst` vía
  `compress.open_binary`, mismas `ParseError`, y captura la cabecera al vuelo
  (xml-decl, DOCTYPE, atributos de la raíz, EOL/trailing sobre bytes crudos).
  El subtree conserva text/tail completos (incluido el tail entre `</person>` y
  el siguiente hijo de la raíz), igual que el árbol. `readers.population_rows_stream`
  comparte la función de mapeo con `population_rows`, así que las filas son
  idénticas. `Scenario.load(stream_population=None|True|False)` materializa
  mk_persons/mk_plans/mk_activities/mk_legs por lotes de FILAS (commit cada 10k
  filas: un plan denso multiplica las filas) y deja un `PopulationDoc` stub sin
  árbol que NO se re-parsea (`tree`/`root`/`persons` y `population_rows` lanzan;
  el export de un editado se bloquea). Auto si el descomprimido estimado
  (>50 MB, ×10 en comprimidos: el XML comprime ~8×) supera el umbral; sin
  `out_gpkg` el stream se drena al cargar para detectar un XML truncado.
  POP-001..007 son por persona: se evalúan sobre el stream en un único
  recorrido y producen los mismos findings (ninguna se omite en streaming); un
  fallo del stream emite GEN-001 (no valida limpio). Export de population sigue
  siendo passthrough R0 (copyfile).
- **Desvío**: overrides de reglas en JSON (`matsimkit.rules.json`), no YAML:
  pyyaml no es stdlib ni está en extras.
- **Desvío**: CLI con argparse (stdlib), no typer; typer queda en extras para F2.

## Correcciones incorporadas

- **K1**: versión por archivo en `FileInfo.schema_version` (del DOCTYPE); writer
  reemite la versión declarada; default para nuevos = última soportada
  (`model.LAST_VERSIONS`). Tests dedicados en test_schema_version.
- **K2**: SRS registrado en gpkg_spatial_ref_sys + gpkg_contents/geometry_columns
  solo con CRS confirmado; sin confirmación no hay capas espaciales y export
  queda bloqueado (CRS-001). WKT del SRS = pyproj WKT1_GDAL si disponible, sino
  `undefined` con org/EPSG correctos. Geometrías no reproyectadas (x/y originales).
- **K3**: Tarjan SCC (iterativo) + Dijkstra one-to-many con cutoff en stdlib;
  scipy opcional (determinado en runtime) y nunca requisito. test_graph_stdlib
  fuerza ImportError de scipy/numpy/networkx.
- **K4**: `crs.CrsBackend` (protocol) + `PyprojBackend`; el core no asume pyproj.
  Sin backend: doctor lo reporta y CRS-002 informa "no verificable".

## Catálogo de reglas

Definiciones tomadas del diseño v0.2 y de fuentes verificadas; el catálogo completo
del doc no estaba a mano en disco (v0.2 se entregó inline en chat), así que las
semánticas específicas no cubiertas están marcadas `[SUPUESTO]` en la docstring:
POP-006 (primera actividad sin endTime), límites de reporte de NET-004/PT-002,
cutoff de PT-002 (3600 s), FAC-003 (bbox de red).

Fuentes citadas:
- `RoutingConfigGroup.java:51` (matsim/src/main/java/.../config/groups/): param
  `networkModes` del módulo `routing`. POP-005 usa unión red + `routing` +
  legacy `planscalcroute` `[SUPUESTO]` para 2026.0.
- `ConfigAliases.java:28` (`controler` → `controller`) y
  `RoutingConfigGroup.checkConsistency` (735-747, tag 2026.0): un modo
  teleportado que también está en `networkModes` lanza excepción. CFG-004 y
  CFG-005 detectan ambos casos en el panel; el plugin corrige SOLO la copia
  temporal que ejecuta (`compat_fix_config`). Los modos teleportados salen de
  tres fuentes (`RoutingConfigGroup` 2026.0): los defaults del constructor
  (bike/walk/non_network_walk/ride/pt), los `<parameterset
  type="teleportedModeParameters">` y los params legacy de `addParam`
  (`walkSpeed`, `bikeSpeed`, `ptSpeed`, `ptSpeedFactor`, `undefinedModeSpeed`,
  `teleportedModeSpeed_<modo>`, `teleportedModeFreespeedFactor_<modo>`); un
  modo explícito sustituye los defaults en bloque y
  `clearDefaultTeleportedModeParams=true` los borra. `networkModes` tiene
  default `{car}` (`Collections.singletonList(TransportMode.car)`), que CFG-005
  también compara cuando el param falta. `teleportation.teleportedModes` no
  existe en MATSim core (2025/2026): el módulo se ignora, no se usa para
  deduplicar ni para CFG-005.
- `eqasim-france/matsim/simulation/prepare.py:52-113`: layout de escenario
  (network/facilities/households/transit_schedule/transit_vehicles/vehicles/
  population .xml.gz + config.xml + generic_config.xml).
- DTDs verificados en disco: `matsim/src/main/resources/dtd/` (network_v1/v2,
  population_v5/v6 con root `population`, facilities_v1/v2, transitSchedule_v1/v2,
  config_v1/v2) y XSD counts_v1/v2, households_v1.0, vehicleDefinitions_v1/v2.
- `transitSchedule_v2.dtd`: departureTime requerido, vehicleRefId IMPLIED,
  transportMode elemento obligatorio, routeProfile/route/departures orden fijo.

## Verificación de parseo MATSim (DoD)

Sin jar en CI/F1: la validación "MATSim parsea sin warnings nuevos" se aproxima
con (a) reparseo con nuestro expat del export y (b) comparación canónica R2.
`[SUPUESTO]` → VERIFICADO (2026-12-22, Linux): fat jar con org.matsim **2026.0**
(pom.properties del clone `matsim-example-project`, Java 25 / jshell) parsea el
export completo de `examples/demo_berlin` (R0 verbatim Y R2 con edición:
`edit_attr` capacity del link "1") sin NINGÚN warning: network 15 nodos/23
links, population 100 personas, vehicles, counts 5 estaciones, config_v2.
DoD cumplido; queda el checkout del tag (shallow clone sin red) como formalidad.

## Pendientes F2/F4

- F2: plugin QGIS (qgis_adapter inyecta QgsCoordinateTransform; undo/redo desde
  mk_journal; edición population/PT completa).
- F4: run real por subproceso (el parseo con jar MATSim 2026.0 ya está
  verificado, 2026-12-22), checkout/tag de referencia.

## Cierre F1 (2026-11-13)

- **PT-002**: paradas consecutivas sobre el mismo link no se comprueban (MATSim
  sirve ambas sin recorrer arista); un `linkRefId` que no existe en la red emite
  un finding `info` por ruta + resumen, igual que el caso sin `linkRefId`, sin
  afectar a exit codes (los errores de red siguen en NET-001/PT-001).
- **GPKG de sesión protegido**: `Scenario.load(..., out_gpkg=...)` lanza
  `FileExistsError` si el destino ya existe, salvo `overwrite=True`
  (CLI `load --overwrite`). Política conservadora: también un GPKG sin journal
  exige overwrite; con él se recrea desde cero (journal/findings vacíos).
- **Coordenadas de población**: misma convención que `network_rows` (ausente,
  vacía o inválida ⇒ NaN, jamás excepción); el ROI exige x e y finitas y dentro
  del bbox. `_float_or_none` de reglas descarta NaN/Inf: FAC-003 ya no envenena
  el bbox, POP-003 trata coordenadas no finitas como ausencia de ubicación y
  NET-005/006/007 reportan valores no parseables/no positivos (atributo ausente
  solo es finding en NET-006, cuya docstring ya decía "o faltante").
- **Grafo determinista**: Tarjan itera nodos ordenados y, en empate de tamaño
  del SCC mayor, gana el que contiene el nodo lexicográficamente menor
  (fingerprints NET-004 estables entre PYTHONHASHSEED). Aristas con coste no
  finito/negativo (length<0, freespeed<=0, NaN/Inf) quedan fuera del grafo; sus
  nodos siguen existiendo. La rama scipy deduplica aristas paralelas por
  (from,to) con el mínimo coste y conserva ceros explícitos, así que da los
  mismos resultados que stdlib; la CSR se cachea por grafo.
- **CI**: `.github/workflows/ci.yml` (3.10–3.12) con matriz `core` (stdlib) y
  `accel` (+scipy/pyproj/zstandard); `scripts/ci.sh` reproduce ambas en venvs
  temporales. `tests/test_graph_scipy.py` cubre la rama scipy y se salta cuando
  scipy no está instalado.
- **EOL en R0**: `xmlmini` conserva el estilo de fin de línea del documento
  (`lf`/`crlf`/`cr`) y el whitespace posterior a la raíz, ambos capturados de los
  bytes crudos antes de que expat normalice CRLF/CR a LF: `serialize_doc` los
  restituye, así que un documento CRLF (checkout Windows) round-trippea byte a
  byte idéntico y `_same_document` sigue clasificando el export como `verbatim`.
