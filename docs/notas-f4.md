# Notas F4 — calibración: conteos, GEH y mapa de calor (0.6.0)

F4 añade la calibración de la simulación contra conteos de tráfico. Núcleo
(matsimkit 0.2.0, MIT): `src/matsimkit/counts.py` y
`src/matsimkit/calibration.py`, puros (sin Qt/QGIS). Plugin (0.6.0,
GPL-2.0-or-later): tres acciones de calibración en el menú `&MATSim` — «Cargar
Conteos», «Ver Calibración» y «Restaurar simbología de la red» —, con la lógica
pura en `counts_logic.py` y la parte QGIS en `counts_layers.py`.

Flujo de uso: **Cargar Conteos → ejecutar/exportar el escenario → Ver
Calibración** (la segunda acción también calcula el GEH si aún no existe).

## 1. Formato de `counts.xml` (verificado en matsim-libs master)

Los DTD no existen: MATSim valida los conteos con **XSD**.

| Fuente | Evidencia |
|---|---|
| v1: `<counts name desc year>` + `<count loc_id cs_id x y>` + `<volume h val>` | `matsim/src/main/resources/dtd/counts_v1.xsd`; `org/matsim/counts/CountsReaderMatsimV1.java` |
| v2: `<counts name description source year>` + `<location refId id name x y>` + `<measurements type networkMode interval>` + `<value t val>` | `counts_v2.xsd`; `CountsReaderMatsimV2.java` |
| `type` de volumen es `volumes` (`Measurable.VOLUMES`); `interval` en SEGUNDOS (3600 horario, 86400 diario) | `org/matsim/counts/Measurable.java` |
| `t` es el SEGUNDO de inicio del intervalo: `t=0` es la hora 1 (`setAtHour(h-1)` → `setAtSecond((h-1)*3600)`) | `Measurable.setAtHour`/`setAtSecond` |
| `t % interval != 0` es inválido: `setAtSecond` lanza «Time value doesn't match the interval!» | `Measurable.setAtSecond` |
| Un link repetido es error («There is already a measurement object for location») | `org/matsim/counts/Counts.java` |
| Una estación sin `type="volumes"` es válida en el esquema (velocities/passengers) | `Measurable.VELOCITIES/PASSENGERS` |

Decisiones de lectura (`read_counts`):

- v1: `h` entre **1 y 24**; MATSim rechaza 0 (`Count.createVolume`). Total =
  suma de horas.
- v2: `hour = t // 3600 + 1` (1..24) SOLO si el intervalo permite agregación
  horaria (`interval <= 3600` y divisor de 3600, como
  `Measurable.supportsHourlyAggregate`); `interval >= 86400` es diario; otro
  intervalo (7200, 1000, 43200…) es error claro (no se hace bucketing falso).
  `t % interval != 0` es error con el texto de MATSim. Desde 0.10.16 una
  estación v2 con varios grupos `volumes` produce UNA `CountStation` POR GRUPO
  (modo en `CountStation.mode`); ya no se reduce a uno con la prioridad
  `car` > `any_vehicle` > primero (`_pick_volume_measurement`/`PREFERRED_MODES`
  fueron eliminados); un par (link, modo) repetido es error accionable.
- Estaciones sin observación: un `<count>` v1 sin `<volume>` o un
  `<measurements type="volumes">` v2 sin `<value>` se OMITEN con aviso en
  `CountsData.warnings` (nunca se comparan contra 0, igual que MATSim solo
  compara horas con `volume != null`); solo es error que no quede ninguna.
- CSV: `link_id` + `volumen_observado` con variantes de encabezado
  (normalización sin acentos/mayúsculas/separadores y coincidencia por
  PREFIJO para alias de 4+ letras: `Volumen observado (veh/día)` casa con
  `volumenobservado`), delimitador detectado (`,` `;` tab `|`), columna
  opcional `hora`, UTF-8 con BOM y respaldo Latin-1. **UTF-16/UTF-32
  se rechazan** con mensaje claro. Mezclar filas con y sin `hora` para el
  mismo link es error.
- **Horas 0..23 y 1..24**: el estándar de MATSim etiqueta las horas 1..24
  (la hora `h` cubre `[h-1, h)`), pero muchas herramientas exportan 0..23,
  donde la hora `h` cubre `[h, h+1)` y la hora 0 también es 00:00–01:00. La
  hora 0 delata el formato: si un link/estación la trae, TODAS sus horas se
  desplazan +1 (`normalize_hour_labels`, 0→1 … 23→24) y un día completo son
  24 valores únicos en cualquiera de los dos rangos; sin hora 0, las
  etiquetas son 1..24 y no cambian. Mezclar una etiqueta 24 con 0..23 en el
  mismo link/estación es error (desborda el día). Cobertura < 24 valores
  únicos sigue avisando como conteo parcial. Se aplica a `h` de counts_v1, a
  la columna `hora` del CSV de conteos y a la columna `hora` del CSV
  horario de volúmenes.
- **Separadores de miles**: se RECHAZAN, no se adivinan. Con delimitador `;`
  se detecta `^\d{1,3}(\.\d{3})+$`; con cualquier otro, el patrón con coma. El
  error pide el número sin separadores (un `1.234` mal interpretado produce un
  GEH 1000× erróneo en silencio).
- Las coordenadas de la estación (`x`/`y`, solo v2) se conservan en
  `CountStation`, pero la capa sitúa cada punto en el **punto medio del link**
  (el GEH se cruza por `link_id`).
- `.gz/.bz2/.zst` siempre vía `matsimkit.compress`.

API (matsimkit):

```python
CountsData(stations, source, fmt, name, year, warnings)
  .observed_by_link() -> {link: total}          # suma de estaciones del link
  .hourly_by_link()   -> {link: {hora: valor}}
read_counts(path) -> CountsData
```

## 2. Volumen simulado: qué escribe MATSim 2026 (verificado)

**Fuente principal: `output_links.csv`.**

- `org/matsim/core/controler/Controler.java` (`DefaultFiles`:
  `linkscsv("links.csv")`, `linkstats("linkstats.txt")`) y
  `OutputDirectoryHierarchy.getOutputFilename` (prefijo `output_` + sufijo de
  compresión `controller.compressionType`).
- `org/matsim/analysis/LinkStatsControlerListener.java`: `notifyShutdown`
  escribe `output_links.csv` si el listener está ligado
  (`LinkStatsModule` con `writeLinkStatsInterval >= 1`, default 50).
  Encabezado: `link, from_node, to_node, length, freespeed, capacity, lanes,
  modes, vol_<modo>…, <atributos del link>, geometry`; cada `vol_<modo>` es la
  suma de TODOS los bins del `VolumesAnalyzer` ⇒ **diario** (incluye el bin de
  overflow >24 h).
- `ITERS/it.<n>/<n>.linkstats.txt` (`CalcLinkStats.writeFile`): TSV
  `HRS<h>-<h+1>min/avg/max` (h 0..23) + `HRS0-24min/avg/max`; `nofHours = 24`,
  el `avg` divide por las iteraciones acumuladas y mezcla todos los modos
  (`getVolumesPerHourForLink`). Su columna diaria suma SOLO 0..23, así que un
  evento >24 h cuenta en `vol_car` pero no en `linkstats` (solo afecta a
  corridas de más de 24 h).
- `org/matsim/analysis/VolumesAnalyzer.java`: bins de 3600 s con
  `maxTime = 24*3600-1` y **25 bins** (0..24); `time > 86399` cae en el índice
  24 (overflow). **Solo `handleEvent(LinkLeaveEvent)` incrementa volumen**;
  `handleEvent(VehicleEntersTrafficEvent)` únicamente registra el modo.

**Fallback horario: `linkstats.txt`** (iteración más alta; es una media sobre
iteraciones).

**Último recurso: `output_events.xml`.** `volumes_from_events` cuenta EVENTOS
`left link` (un incremento por evento, **sin deduplicar** por vehículo), igual
que `VolumesAnalyzer`; `vehicle enters traffic` NO suma y el atributo
`vehicle` no se usa (un evento sin él cuenta). El tiempo debe ser no negativo;
`time > 86399` se expone como **hora 25** (overflow) y el diario lo incluye.
La lectura es streaming real (`io.TextIOWrapper` sobre `compress.open_binary`,
también `.zst`), no carga el archivo en memoria.

**Detección de formato**: por nombre (`output_links.csv`, `...events.xml`) y
por contenido (encabezado CSV/TSV o XML), no por extensión. Un archivo de
eventos renombrado (`sim.xml.gz`) se reconoce por su XML; si no es de eventos,
el error lo dice.

**Prefijo de `runId`**: MATSim escribe `<runId>.<archivo>` (p. ej.
`hannover-1pct.output_links.csv.zst`, `hannover-1pct.output_events.xml.zst`,
`hannover-1pct.output_network.xml.zst`; en ITERS,
`it.N/N.<runId>.linkstats.txt`). La búsqueda prueba primero el nombre exacto
(compatibilidad) y después `<*>.<basename>` con los sufijos de compresión,
devolviendo el primer match alfabético para que sea determinista. El patrón
`ITERS/it.*/*.linkstats.txt*` ya cubre el nombre con `runId`.

**Descompresión**: para CSV/TSV hay UNA descompresión COMPLETA (se lee una vez
a `str` y se reutiliza para delimitador, cabecera y filas) más un *peek*
acotado de la primera línea para detectar el formato. `.zst` se descomprime en
STREAMING (`io.BufferedReader` sobre el descompresor), cruza frames
concatenadas (`read_across_frames=True`) y traduce `ZstdError` a `OSError` con
la ruta; `.gz/.bz2` truncados (`EOFError`) también dan «archivo truncado o
comprimido incompleto» en conteos y volúmenes.

## 3. Decisión de agregación y COBERTURA (regla dura)

MATSim nunca compara escalas distintas: `CountsComparisonAlgorithm.compare`
recorre `hour = 1..24` y solo compara las horas presentes en el conteo
(`if volume != null`) contra el volumen de ESA hora.

- **GEH diario por LINK si su conteo cubre las 24 h** (o es un valor diario
  explícito: CSV diario o v2 con `interval >= 86400`). Un link completo
  conserva su GEH diario aunque otro link sea parcial.
- **Link parcial + fuente diaria** ⇒ ese link no se compara (nunca se suma un
  día parcial contra un total diario). Si NINGÚN link comparable se puede
  evaluar, `calibrate` lanza `CalibrationError` («El conteo cubre N de 24 h …
  usa linkstats.txt o completa el conteo a 24 h»).
- **Link parcial + fuente horaria** ⇒ solo GEH por hora de las horas
  presentes; `geh` (diario) queda `None`, `coverage` dice las horas cubiertas
  y el mapa usa el **máximo horario** (`geh_max_hora`).
- Un conteo parcial de un link que no está en la simulación no invalida la
  comparación de los demás (se queda en `unmatched`).
- Con fuente horaria y conteo completo se guardan AMBOS: GEH diario y
  desglose por hora.
- **0/0 no es una calibración**: `geh(0, 0)` devuelve 0.0 como guarda
  algebraica, pero `calibrate` deja `geh=None` (gris) y no lo cuenta en
  `pct_ok`.
- `output_links.csv`: modo `car` por defecto; si falta, primer `vol_*`; un
  atributo del link llamado `vol_x` no se confunde con un modo porque solo se
  consideran las columnas `vol_` CONTIGUAS tras `modes`. Si el encabezado es
  de MATSim y no hay ningún `vol_*`, el error lo dice explícitamente.
- `linkstats` y eventos son multimodo (`mode=""`); en CSV horario de
  volúmenes un `(link, hora)` duplicado es error (igual que en conteos).
- **Escala del simulado**: `calibrate(counts, volumes, scale=1.0)` multiplica
  el volumen simulado (diario y horario) ANTES del GEH; `scale=100` compara
  una corrida del 1 % con la demanda real. El `modelled` del resultado es el
  volumen YA escalado. `scale <= 0` o no numérico lanza `CalibrationError`;
  `summary(..., scale=...)` lo expone en `scale_factor` y el mensaje lo
  declara («escala del simulado ×100») solo cuando no es 1.0. El dock
  «Panel de Control MATSim» tiene el campo «Escala del simulado», persistido en
  `QGIS2MATSim/calibration/scale` y prellenado con
  `counts.countsScaleFactor` del config seleccionado.

## 4. GEH

```
GEH = sqrt(2 * (M - C)^2 / (M + C))     M = modelado, C = observado
```

Estándar UK (Royal 1978); es la fórmula de
`org/matsim/counts/CountSimComparisonImpl.calculateGEHValue` (MATSim no tiene
guarda 0/0 y daría NaN; aquí ese caso es «sin dato»). `geh()` rechaza
negativos, NaN, infinitos, booleanos y no numéricos con `ValueError`.
Clases: `< 5` bueno, `5 ≤ GEH < 10` revisar, `≥ 10` malo, `None`/`True` ⇒
`sin_dato`.

`CalibrationResult` expone `observed`, `modelled`, `geh`, `hourly`,
`max_hourly_geh` y **`coverage`** (horas del día del conteo; 24 = completo o
valor diario). `summary()` devuelve links, matched/unmatched, clases,
`pct_ok`, medio, peor link, `hourly_links`, `max_hourly_geh`, `scale`
(`diario`/`horario`/`sin_dato`) y `coverage` de los links comparables.

## 5. Plugin: acciones, capas, persistencia y simbología

### «Cargar Conteos» (`qgis2matsimCounts`)

1. `QFileDialog` con filtro XML/CSV/TXT/TSV y `.gz/.bz2/.zst/.zstd`.
2. `matsimkit.read_counts` (import perezoso: el plugin arranca sin matsimkit).
3. Red, en este orden:
   - capa activa (elección explícita) si es de líneas y tiene `id`/`link_id`/`link`;
   - capas del proyecto con **evidencia de red MATSim** (`id` + `capacity`/
     `freespeed`/`from_id`/`to_id`), prefiriendo nombres «MATSim links»/
     «mk_links»/«links»;
   - una capa que SOLO tiene `id` no se repinta sin más: `QMessageBox` pide
     confirmación;
   - si no hay capa, `output_network.xml`/`network.xml` de la salida/config
     del último export/corrida. El CRS es el del proyecto (se avisa; si el
     proyecto tampoco tiene CRS, se avisa de coordenadas crudas).
4. Punto medio interpolado al 50 % de la longitud (`QgsGeometry.interpolate`),
   no el centroide.
5. Capa «Conteos» (persistida como `qgis2matsim_conteos.gpkg` en la salida del
   run o junto al proyecto): `link_id`, `volumen_observado` (total de la
   estación) y `hora` (0 = total diario; con CSV horario, la hora de la fila).
6. Mensaje: estaciones, puntos, **links del conteo ausentes de la red** y
   avisos de lectura (estaciones omitidas). Ruta y carpeta en
   `QGIS2MATSim/calibration/counts{,_dir}`.

### «Ver Calibración» (`qgis2matsimCalibrate`)

1. Exige capa de red (misma resolución con evidencia/confirmación).
2. Lee los conteos guardados; si no hay, pide cargarlos.
3. Busca volúmenes en la salida registrada: `output_links.csv(.gz/.bz2/.zst)`
   o `<runId>.output_links.csv…` → `ITERS/it.<n>/<n>.linkstats.txt` (mayor n,
   también `N.<runId>.linkstats.txt`) → `output_events.xml` o
   `<runId>.output_events.xml`.
4. `read_link_volumes`/`volumes_from_events` + `calibrate` + `summary`, con la
   «Escala del simulado» del dock (`scale`) aplicada al modelado.
   - conteo parcial + fuente diaria ⇒ mensaje **critical** con la cobertura;
   - sin ningún link comparable ⇒ aviso;
   - parcial + fuente horaria ⇒ éxito etiquetado «GEH máximo horario» y aviso
     de cobertura.
5. Tabla «Calibración GEH» con `link_id`, `observado`, `modelado`, `geh`,
   `geh_max_hora`. El `link_id` sale CANÓNICO (`canonical_link_id`: `"1.0"` →
   `"1"`), igual que en la capa «Conteos», para que el join case con el id de
   la red aunque el CSV traiga decimales. Se persiste como
   `qgis2matsim_calibracion.gpkg` antes de
   unirla (así el join sobrevive a reabrir el proyecto). Si no se puede
   persistir, se conserva la capa de memoria y se avisa.
6. `link_id` se crea con el TIPO del campo de id de la red (string/integer/
   int8/double/Integer64, con fallback al enum QVariant) y tras `addJoin` se
   verifica que al menos una feature resuelve `observado` (un campo de la
   tabla unida que existe incluso en 0/0; `geh` puede ser NULL y QGIS no
   expone la clave del join). Si no, se quita el join y se da error
   accionable (nunca «éxito» con todo gris).
7. Renderer `QgsRuleBasedRenderer` con
   `coalesce("geh", "geh_max_hora")`:

   | Regla | Expresión | Color |
   |---|---|---|
   | `GEH < 5 (bueno)` | `coalesce(...) IS NOT NULL AND coalesce(...) < 5` | `#238b45` |
   | `5 ≤ GEH < 10 (revisar)` | `coalesce(...) >= 5 AND coalesce(...) < 10` | `#f0c419` |
   | `GEH ≥ 10 (malo)` | `coalesce(...) >= 10` | `#cb181d` |
   | `Sin dato` (ELSE) | — | `#a0a0a0` |

8. Simbología con `layer.styleManager()`: el original se captura en
   `qgis2matsim_prev`; el GEH se escribe en un estilo DEDICADO
   `qgis2matsim_geh` (nunca en el original); «Restaurar simbología de la red»
   (`qgis2matsimRestoreStyle`) copia el original a `qgis2matsim_restored`, lo
   deja como estilo ACTUAL y elimina el estilo GEH. Así
   aplicar→restaurar→reaplicar→restaurar conserva el original idéntico (test
   dedicado).
9. `readProject`: al abrir un proyecto cuyo estilo GEH quedó sin campo `geh`
   (tabla no persistida), se avisa en la barra de mensajes en vez de dejar
   todo gris en silencio.
10. Mensajes etiquetan **escala** («GEH diario» / «GEH máximo horario»),
    **fuente** (diaria/horaria), **modo**, **factor del simulado** (solo si
    ≠ 1.0) y **cobertura N/24 h**.

## 6. Pruebas

| Suite | Antes F4 | Después |
|---|---|---|
| raíz (`tests/`) | 95 passed | **207 passed** (+112) |
| plugin (`plugin_tests/`, Python QGIS 3.40.10) | 187 passed | **235 passed, 1 skipped** (POSIX) |

Nuevos: `tests/test_counts.py`, `tests/test_calibration.py` y
`tests/test_compress.py` (multiframe/streaming/errores `.zst`);
`plugin_tests/test_counts_logic.py` (prioridad de archivos, red de respaldo,
puntos medios, filas, mensajes y persistencia),
`plugin_tests/test_counts_layers.py` (PyQGIS: capas, persistencia GPKG, join
verificado/coercionado, estilo previo y detección de estilo huérfano) y
`plugin_tests/test_counts_flow.py` (flujo completo: diario, parcial con error,
parcial con linkstats, join fallido, restauración y mensajes).
`plugin_tests/conftest.py` centraliza una única `QgsApplication` por sesión.

## 7. Empaquetado

`metadata.txt` → 0.6.0 con changelog; `scripts/package_plugin.py` incluye
`counts_logic.py` y `counts_layers.py` en `REQUIRED_FILES`; el ZIP es
determinista con sidecar `.sha256`. `scripts/verify_plugin_zip.py` verifica 7
acciones, 7 entradas de menú, 7 iconos y el ciclo de vida. matsimkit pasa a
0.2.0 (`pyproject.toml` y `__version__`) por la nueva API pública.

## 8. Limitaciones / futuro

- `.lz4` no está soportado por `compress`; `output_links.csv.lz4` se ignora al
  buscar y el mensaje pediría otro archivo.
- `linkstats.txt` es una media por iteraciones y mezcla modos; el GEH horario
  con él es orientativo. Su diario excluye el overflow >24 h (diferencia de
  una hora con `vol_car`).
- El fallback de eventos recorre el XML entero (streaming, pero costoso) y es
  el último recurso.
- Los CSV/TSV de volúmenes se cargan ENTEROS en memoria (bytes + texto +
  `StringIO`): límite aceptado para redes medianas; para eventos/`.zst` sí hay
  streaming puro.
- Con 24 h de conteo y eventos con tráfico >24 h, el GEH diario incluye el bin
  de overflow (hora 25) que el conteo no puede contener: sesgo conocido,
  documentado y testeado; el GEH horario sí se limita a 1..24.
- Asignación estática (F4.4) pendiente de implementación; evaluación de aequilibrae (2026-12-22) favorable — ver §9.
- Memoria de poblaciones: liberar el árbol tras materializar el GPKG reduce la
  memoria RETENIDA (444→46 MB medidos); el pico del parseo (~×13 el XML,
  dominado por `parse_file`) se evita con el streaming persona-a-persona
  (`iter_subtrees` + `population_rows_stream`, auto >50 MB descomprimidos
  estimados ×10: el XML comprime ~8×), cuyo pico es O(subtrees cerrados en un
  bloque de 128 KB + lote de 10k filas). `pop_limit` («Límite de personas»)
  sigue disponible para recortar el propio GPKG, y el aviso de 50 MB explica
  ambos modos.
- Los conteos v2 con varios modos de volumen NO se reducen a uno: desde
  0.10.16 cada grupo `volumes` de una location es su propia estación por modo
  (comparación por modo contra `output_links.csv`; ver la decisión de lectura
  v2 al principio de este documento).

## 9. Evaluación aequilibrae para la asignación estática (F4.4, 2026-12-22)

Motor candidato según nota del propietario (2026-12-16): **aequilibrae 2.0.0**
(PyPI, MIT + cláusula de atribución). Prototipo y benchmark corridos en venv
aislado (`/tmp/f44/proto_aequilibrae.py`, `bench_aequilibrae.py`), Python
3.12.3, sin QGIS.

**Ajuste al problema** (confirmado con corrida real):

- Acepta una red arbitraria como DataFrame (`link_id, a_node, b_node,
  direction, capacity, length, free_flow_time`): la red MATSim del GPKG se
  mapea 1:1 — un link dirigido por fila con `direction=1` (verificado en el
  demo), costo = `length/freespeed`.
- Demanda: `AequilibraeMatrix.from_df` desde el CSV largo del plugin
  (`zona_origen/zona_destino/proposito/viajes`) filtrado a `work`, con
  zonas = nodos (o agregación a centroides si hay zonas multi-nodo).
- Asignación: `TrafficAssignment` con algoritmos `all-or-nothing`, `msa`,
  `fw`, `bfw` y VDFs BPR/BPR2/Conical/INRETS/Akcelik; salida = cargas por
  link (`car_ab/_ba/_tot` + PCE) — la MISMA forma que `output_links.csv`
  (`link, vol_car`), así que «Ver Calibración», V/C (`vc_logic`) y GEH se
  reutilizan SIN cambios. Reporta demanda no asignada (OD inalcanzable).
- **Precisión del prototipo**: red demo Berlín (15 nodos/23 links), demanda
  sintética 12 pares desde el nodo 1, AoN: carga link "1" = 1181 = demanda
  total EXACTA (topología estrella: todo sale por ese link).
- **Escala** (grid sintético): 1024 nodos/3968 links/5k OD → graph 0.01 s,
  AoN 0.11 s, BPR+MSA 10 it 0.26 s. 10000 nodos/39600 links/50k OD → graph
  0.05 s, AoN 11.1 s, BPR+MSA 10 it ~30 s. Cumple el objetivo «rápido sin
  lanzar la simulación completa» con margen enorme.

**Restricciones** (todas con mitigación en el diseño propuesto):

- Python ≥ 3.11 + pandas ≥ 3.0 + numpy ≥ 2.4.6 (matsimkit mantiene base
  3.10; el Python de QGIS puede ser 3.9–3.12): NO debe importarse dentro del
  proceso del plugin. Mitigación: extra `matsimkit[assign]` con
  `aequilibrae>=2.0`, módulo con import perezoso y error accionable, y
  ejecución por SUBPROCESO (patrón ya usado por el runner MATSim).
- Dependencias pesadas (geopandas, pyogrio, rtree, h5py, openmatrix,
  pyarrow, scipy): solo viven en el entorno extra; el ZIP del plugin no
  cambia de tamaño.
- Licencia MIT compatible con GPL-2 del plugin; la cláusula adicional exige
  citar aequilibrae en la documentación de lo desarrollado con él → se
  cita en la nota de la acción de análisis y aquí.
- Semántica: es una asignación macroscópica estática (BPR/FW), no el
  equilibrio dinámico de MATSim — se declara en la UI del módulo.

**Decisión recomendada**: adoptar aequilibrae como motor de F4.4 con este
diseño: (1) extra `assign` en `pyproject.toml`; (2) `matsimkit/static_assign.py`
(GPKG sesión + OD CSV → DataFrame links → Network/Graph → TrafficAssignment →
CSV de cargas con columnas `link, vol_car`); (3) acción de menú «Análisis» en
el plugin que lo lanza por subproceso y luego reusa la pipeline de calibración
existente. Queda como decisión de diseño confirmada; pendiente implementar.

### 9.1 Implementación (2026-12-22)

Entregado el módulo según el diseño de §9: `src/matsimkit/static_assign.py`
(`links_rows_from_gpkg`/`links_rows_from_scenario` → validación de entrada →
`run_static_assign` con import perezoso del motor) y el comando
`matsimkit assign` en la CLI (`--gpkg|--dir|--file`, `--od`, `--out`,
`--purpose`, `--algorithm all-or-nothing|msa|fw|bfw`, `--iterations`,
`--cores`); extra `matsimkit[assign]` en `pyproject.toml`. Decisiones de la
implementación:

- El id MATSim del link puede no ser numérico: se mapea a un id interno
  secuencial para aequilibrae y el CSV de salida conserva el MATSim en el
  ORDEN de la red (join directo con la pipeline de calibración).
- Los ids de zona del CSV de OD se convierten a entero estricto (error
  accionable) y se VALIDAN contra los nodos de la red antes de tocar el
  motor: la validación no requiere aequilibrae (patrón del front del plugin:
  `matsimkit assign ...` por subproceso; exit 2 con mensaje accionable).
- AoN corre con `max_iterations=1` (exigencia de aequilibrae 2.0).
- `unassigned_demand` del motor se reporta como AVISO en stderr.
- Tests: `tests/test_static_assign.py` — 13 (2 de motor con
  `pytest.importorskip("aequilibrae")`); suite núcleo 1079 passed.
- Sanity e2e (demo Berlín vía CLI, OD 1→11/1→13/11→1): demanda 920 → link
  "1"=800, link "2"=300, sentidos inversos 0. Verificado.

Pendiente: acción de menú «Análisis» en el plugin que lance
`python -m matsimkit.cli assign` por subproceso y cargue el CSV de cargas.
