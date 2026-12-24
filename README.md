# matsimkit — núcleo F1

Núcleo Python (MIT) para editar, validar y calibrar escenarios MATSim sobre base GIS.
**F1**: I/O con round-trip, modelo, grafo, validación (SARIF), storage GeoPackage,
sesión y CLI. F4 añade conteos (`read_counts`: counts.xml v1/v2 y CSV) y
calibración (`geh`, `calibrate`, `read_link_volumes`: `output_links.csv`,
`linkstats.txt` y eventos) con regla de COBERTURA: el GEH diario exige un
conteo de 24 h; con conteo parcial solo se compara hora a hora. Sin QGIS (F2) y sin ejecución de MATSim en el
núcleo: la simulación la lanza el plugin por subproceso (F3).

## Instalar

```bash
uv venv && uv pip install -e ".[dev]"     # núcleo stdlib
uv pip install -e ".[dev,fast,accel]"     # con lxml/zstandard/pyproj/scipy/networkx
```

Python ≥ 3.10. Hard deps: solo stdlib (+ pyproj opcional para transformaciones CRS).

## Estado del plugin

Resumen único de qué puede hacer QGIS2MATSim hoy, limitaciones
conocidas y pendientes: `docs/ESTADO_PLUGIN.md` (versión HTML:
`docs/ESTADO_PLUGIN.html`).

## CLI

```bash
matsimkit load    --dir escenario/ --out escenario.gpkg --crs EPSG:2154 [--overwrite]
matsimkit validate --dir escenario/ --crs EPSG:2154 --format sarif
matsimkit validate --gpkg escenario.gpkg
matsimkit export  --gpkg escenario.gpkg --out-dir export/ [--formats network,config] [--overwrite]
matsimkit doctor  [--matsim-jar x.jar] [--eqasim-dir dir]
```

Exit codes de `validate`: `0` sin findings ≥ warn (waived no cuentan) · `1` error ·
`2` solo warn · `3` error interno/I/O.

## Alcance F1 y estado por formato

| Formato | Lectura | Edición (F1) | Escritura | Round-trip |
|---|---|---|---|---|
| network (v1/v2 DTD) | ✔ | ✔ (vía journal) | ✔ (misma versión declarada, K1) | R0 verbatim / R1 / R2 |
| population (v5/v6) | ✔ | ✘ (solo lectura+validación) | passthrough | R0 verbatim |
| facilities (v1/v2) | ✔ | ✔ | ✔ | R0/R1/R2 |
| transitSchedule (v1/v2) | ✔ | ✔ (stops/líneas) | ✔ | R0/R1/R2 |
| config (v1/v2) | ✔ | ✔ (params) | ✔ | R0/R1/R2 (+ enriquecido al exportar) |
| households/vehicles/transit_vehicles/counts (XSD) | retención fiel | ✘ | passthrough verbatim | R0 |

Los conteos se leen además con `matsimkit.counts.read_counts` (v1/v2 y CSV),
fuera del modelo de escenario: el export sigue siendo passthrough verbatim.

- **R0**: export sin edición ⇒ bytes idénticos (incl. `.gz`/`.zst`). La excepción
  intencional es el config: al exportar se completa lo que MATSim exige para
  correr (ver «Config completo al exportar»); `export(..., enrich=False)` da el
  R0 puro de todos los archivos.
- **Config completo al exportar** (`config_enrich`, sobre el XML ya escrito,
  idempotente y reportado en `export.json` → `enriched`): `activityParams` para
  cada `actType` de los planes (`typicalDuration` = sufijo `_NNNN` en segundos;
  los tipos sin sufijo numérico, `scoringThisActivityAtAll=false`), estrategias
  `ChangeExpBeta` para cada subpoblación explícita sin `strategysettings`, y
  `countsScaleFactor = 1/tasa` cuando hay `inputCountsFile` y la tasa es
  derivable (`mk_scenario_meta` o `...-Npct...` en el archivo de planes). Los
  modos de los planes fuera de `routing.networkModes` solo se avisan: cambiar el
  routing es decisión del usuario. Lo ya declarado nunca se toca ni se duplica.
- **R1**: con edición, releer = mismo modelo + cambios; MATSim parsea sin warnings nuevos.
- **R2**: diff canónico (elemento a elemento, atributos ordenados) = solo cambios.
- CRS sin confirmar → sin capas espaciales en el GPKG y export bloqueado (CRS-001).
- Memoria de poblaciones grandes: un population estimado >50 MB descomprimidos
  (×10 para `.gz/.bz2/.zst`: el XML de MATSim comprime ~8×) se materializa
  **en streaming persona a persona** (`xmlmini.iter_subtrees`,
  `readers.population_rows_stream`) haya o no GPKG de destino: el árbol completo
  (~×13 el XML) nunca se construye. El pico es O(subtrees cerrados en un bloque
  de 128 KB + lote de 10k filas), no O(persona): el parser entrega un lote por
  bloque y los buffers de filas se vacían con `executemany`. Sin GPKG el stream
  se drena al cargar para detectar un XML truncado; con `pop_limit` el corte en
  ese límite no valida la cola del documento. El stub de population cargado en
  streaming no se re-parsea (lanzaría el mismo pico): `doc.tree`/`doc.root`/
  `doc.persons` y `population_rows(doc)` lanzan `RuntimeError`, su export R0
  copia el original y las reglas POP-001..007 (más el GEN-001 de un stream roto)
  se evalúan sobre el stream en un único recorrido. En modo árbol (poblaciones
  menores o `stream_population=False`) se mantiene la liberación del árbol de
  solo lectura (medido 444 → 46 MB retenidos). El diálogo avisa del umbral y
  explica el streaming; cada importación deja `qgis2matsim_import.log` junto al
  GPKG (inicio, fin y traceback completo de los fallos).
- Reglas F1: NET-001..008, FAC-001..005, CFG-001..005, GEN-001..002, CRS-001..002,
  POP-001..007, PT-001..006. Overrides: `matsimkit.rules.json` (JSON, no YAML).

## Licencias

Core MIT. Plugin QGIS (F2–F3): GPL-2.0-or-later. MATSim/eqasim se invocan por subproceso,
no se enlazan ni se distribuyen. Clean-room respecto de MobilityStudio.
