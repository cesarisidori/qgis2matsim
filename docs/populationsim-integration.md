# PopulationSim en qgis2matsim — diseño de integración genérica (2026-12-17)

Estado: **diseño** (sin código). Este doc consolida la investigación empírica
(agente `PopSimResearch`: repo `/tmp/populationsim`, commit `64449c8`, venv
`/tmp/psvenv`, ejecución real de `example_calm`), el análisis de integración
(agente `PopSimIntegration`) y el patrón del asistente eqasim
(`EqasimWizardDesign2`). Todo lo marcado con `file:line` fue verificado contra
el repo clonado en ese entorno; `[SUPUESTO]` = inferencia razonada, no
comprobada por ejecución.

Objetivo: que el plugin acepte **cualquier** par (microdatos semilla, controles
de censo) de cualquier país, con un mapeo de columnas del usuario, y produzca
una población sintética importable a MATSim. **No** atado a PUMS/EE.UU. ni a
INDEC/Argentina; Rosario aparece solo como ejemplo ilustrativo.

---

## (a) Qué es PopulationSim y su CLI (verificada)

PopulationSim (ActivitySim org, PyPI `populationsim` 0.10.0) sintetiza una
población ajustada a controles marginales por zona. Incluye su propio núcleo y
**no depende del runtime de ActivitySim ni de Java** (`getting_started.rst:5-7`,
pyproject verificado). Solvers: ortools/GLPK vía cvxpy, numba opcional
(`USE_NUMBA`).

Instalación verificada: `uv tool install --python 3.12 populationsim` o
`uv pip install populationsim` en un venv (PyPI wheel exige Python >=3.9,<3.13;
ojo: el wheel pide `numpy<2` y `ortools>=5.1.4045`, el repo HEAD va por
delante con `numpy>=2.0.0`, `ortools>=9.14.0` y Python >=3.10,<3.15 — para el
plugin conviene fijar **la versión del wheel**, no el HEAD).

CLI (salida real de `populationsim --help`; flags documentados en
`run.py:53-110`):

```
populationsim [-w PATH] [-c PATH] [-o PATH] [-d PATH] [-r STEPNAME]
              [-p FILE] [-s FILE] [--households_sample_size N] [--fast]
              [-e PATH] [-m [(N)]]
```

- `-w/--working_dir`: dir del proyecto con `configs/`, `data/`, `output/`
  (forma preferida). Sin `-w` ni los tres dirs, falla con mensaje explícito
  (`run.py:135-141`).
- `-c`/`-d` acumulables; `-o` **no** lo es (único); `-r` reanuda tras un
  checkpoint; `-m [N]` multiproceso (añade `configs_mp` al frente de la
  búsqueda de configs) — **requiere `configs_mp/settings.yaml`**: sin ese
  archivo, `run.py:193-200` activa multiproceso igual y `mp_tasks` falla por
  falta de `multiprocess_steps` (`core/mp_tasks.py:1562-1566`).
- Corrida verificada: `populationsim -c configs -d data -o output` sobre
  `example_calm` → exit 0 en ~113 s single-proceso, ~77 s con `-m 2`, salidas
  idénticas. Smoke rápido: `examples/example_test` (~7 s,
  `NO_INTEGERIZATION_EVER: True`) — solo útil como smoke del pipeline: omite
  integerización y `write_synthetic_population`, no sirve para validar
  `synthetic_*.csv` (ver §c, geografía semilla).
- El runner limpia al inicio los outputs `.h5/.csv/.txt/.yaml/.prof/.omx`
  (`cleanup_output_files`, `run.py:225-243`, invocado en `run.py:308`) — si
  hay `resume_after`, no.
- Sin soporte MPI; el paralelismo es `multiprocessing` de Python sobre slices
  de una geografía (`slice_geography`).

Pipeline real (settings.yaml `models`, verificado en example_calm; los "5
steps históricos" `household_weights`/`person_weights`/`expanded_persons` **no
existen** en 0.10):

```
input_pre_processor → setup_data_structures → initial_seed_balancing
→ meta_control_factoring → final_seed_balancing → integerize_final_seed_weights
→ sub_balancing.geography=<GEOG>… → expand_households → write_data_dictionary
→ summarize → write_tables → write_synthetic_population
```

Motor (resumen): balanceo de pesos de semilla por geografía con cuadrados
mínimos ponderados (`np_balancer_py`), sub-balancing hacia geografías más
finas, e integerización por LP de máxima entropía con el control total de
hogares como restricción de igualdad. Los controles de **personas** se
agregan a nivel hogar (incidencia por conteo de personas en el hogar).

---

## (b) Entradas y salidas reales

### Entradas (contrato `configs/settings.yaml` + CSV; nombres de archivo libres)

| Archivo | Rol | Mínimo necesario |
|---|---|---|
| `seed_households.csv` | microdatos de hogares | id único (`household_id_col`: sin default en el paquete, `setup_data_structures.py:47` lo lee — el settings generado lo declara siempre), peso (`household_weight_col`, p.ej. `WGTP`), geografía semilla, atributos usados en expressions |
| `seed_persons.csv` | personas de esos hogares | mismo id de hogar, `per_num`, atributos de persona |
| `geo_cross_walk.csv` | jerarquía de geografías | una columna por nivel de `geographies` |
| `control_totals_<GEOG>.csv` | valores de los marginales | columna de geografía + una columna por `control_field` |
| `configs/controls.csv` | especificación de controles | 6 columnas requeridas (ver (c)) |

Claves de settings relevantes (example_calm `configs/settings.yaml`,
verificado): `geographies: [REGION, PUMA, TRACT, TAZ]`, `seed_geography`,
`household_weight_col`, `household_id_col`, `total_hh_control: num_hh`,
`control_file_name: controls.csv`, `input_table_list` (tabla→archivo,
`rename_columns`, `drop_columns`), `output_synthetic_population` (filenames y
columnas de salida), `output_tables`, `multiprocess`/`num_processes`/
`slice_geography` en `configs_mp/settings.yaml`.

### Salidas (corrida real, example_calm)

| Archivo | Contenido |
|---|---|
| `output/synthetic_households.csv` | `household_id,<geogs>,<attrs elegidos>` — 1 fila por hogar sintético |
| `output/synthetic_persons.csv` | `<geogs>,household_id,per_num,<attrs elegidos>` |
| `output/final_expanded_household_ids.csv` | `hh_id` por hogar sintético (join manual con la semilla) |
| `output/final_summary_<GEOG>.csv` | `<control>_control/_result/_diff` por zona |
| `output/pipeline.h5` | checkpoint HDF5 (213 MB en calm — dimensionar disco) |
| `populationsim.log`, `timing_log.csv`, `mem.csv`, `data_dict.csv/txt` | logs |

**Corrección importante** (el informe de integración asumió otro nombre):
`final_households.csv` / `final_persons.csv` **NO existen** — 0 hits en el
repo. El prefijo `final_` es del checkpoint final sobre `output_tables`; la
población sintética se llama según `output_synthetic_population.*.filename`
(default `households.csv`/`persons.csv`, `write_synthetic_population.py:122,153`;
example_calm usa `synthetic_households.csv`/`synthetic_persons.csv`). El
detector de salida del plugin y el conversor deben apuntar a
**`synthetic_households.csv` + `synthetic_persons.csv`** (o a los nombres que
el settings generado fije; el plugin los fija él mismo para no depender del
default).

---

## (c) Diseño genérico de controles

### Cómo separa PopulationSim spec y valores

- **`configs/controls.csv`** (se lee del dir de configs,
  `setup_data_structures.py:18-26`): *qué* controlar, sobre *qué tabla*, en
  *qué geografía* y *cómo se calcula* la incidencia. 6 columnas requeridas
  (el lector admite columnas extra como `control_group`,
  `setup_data_structures.py:79`), verificadas en el ejemplo y en la doc:

  ```
  target,geography,seed_table,importance,control_field,expression
  ```

  `target` = nombre de columna nueva en la tabla semilla (único; el target
  igual a `total_hh_control` es **obligatorio**); `control_field` también
  debe ser único, incluso entre geografías (`application_configuration.rst:862`;
  el código arma un dict `control_field→target` en `setup_data_structures.py:185`
  que colapsaría duplicados); `seed_table` = `households` | `persons`;
  `expression` = expresión Python evaluable contra `households.`/`persons.`
  con **nombres canónicos post-renombres** (p.ej. `(households.hh_size == 1)`;
  ver contrato de namespace abajo).
- **`data/control_totals_<GEOG>.csv`**: los *valores* numéricos por zona, una
  columna por `control_field`.
- El **control total de hogares en la geografía más baja con controles es
  obligatorio y estricto** (doc oficial, `application_configuration.rst:93`).

### Contrato de namespace de columnas (expressions)

PopulationSim aplica `drop_columns` → `rename_columns` → `index_col` sobre las
tablas de entrada **antes** de evaluar cualquier expression
(`core/input.py:109-181`; `setup_data_structures.py:59-66`; `core/assign.py:73-87`):
la spec de `controls.csv` y las expressions viven en el **esquema efectivo
post-renombres**, no en el header original de los CSV.

Decisión del diseño: el plugin **normaliza los seed CSV a esquema canónico al
escribirlos** (el staging del wizard ya guarda columnas renombradas; los CSV
generados traen headers canónicos) y emite `settings.yaml` **sin**
`rename_columns` de atributos. Consecuencias:

- Targets y expressions usan solo nombres canónicos:
  `households.{hh_id, weight, hh_size, age_head, vehicles, income, workers,
  dwelling_type, hh_type_filter}` y `persons.{per_num, age, sex, student,
  occupation, labor}`.
- **PS-E004 valida contra ese esquema efectivo** (headers de los seed CSV que
  el plugin escribe), no contra el header original del CSV del usuario.
- El usuario ve su nombre de columna en la UI; el nombre canónico aparece
  solo en la expression de preview (página 4).

### Archivo de controles del usuario (única entrada, formato largo por zona)

El usuario entrega **un** CSV (`controles_censo.csv`): una fila por zona de la
geografía más fina que quiera controlar, columnas de conteo por categoría.
Dialecto del repo: `;` o `,` con detección, UTF-8 (BOM→Latin-1), coma decimal
opcional, separadores de miles **rechazados** (misma política que counts,
notas-f4).

```csv
zona_id;departamento_id;total_hogares;hh_tam_1;hh_tam_2;hh_tam_3;hh_tam_4mas;hh_edad_jefe_15_24;...;pers_edad_0_14;...
1001;R;1200;180;340;210;470;95;...
1002;R;890;150;260;150;330;60;...
```

Reglas de forma:

1. **Primera columna = id de zona** de la geografía más fina (único, no
   vacío). Columnas opcionales siguientes = ids de geografías superiores
   (construyen la `geo_cross_walk`); si solo hay un nivel, el plugin genera
   una jerarquía degenerada `[ZONA]` o `[SEMILLA, ZONA]` (ver abajo).
2. **`total_hogares` es obligatorio** en la geografía más fina con controles
   (regla dura, espejo del requisito de PopulationSim). Sin ella, error
   bloqueante PS-E001.
3. Resto de columnas = marginales por categoría. Cada columna se mapea (UI,
   ver (d)) a `(dimensión, categoría)`, y de ahí salen `target`,
   `control_field` y `expression` generadas.
4. Columna opcional `importancia` por fila no tiene sentido por zona; la
   importancia se fija **por columna/dimensión** en la UI (o default), porque
   es un atributo del control, no de la zona.

### Qué genera el plugin solo y qué exige al usuario

| Pieza | Origen |
|---|---|
| `data/control_totals_<geog>.csv` (uno por nivel) | **generado**: copia/rename de las columnas del usuario a slugs `control_field`; geografías superiores por **suma** de conteos vía cross-walk (los marginales son aditivos) |
| `configs/controls.csv` | **generado**: targets derivados de `dimensión_categoría`, expressions derivadas de la definición de categorías, importance de la UI/default |
| `geo_cross_walk.csv` | **generado** de las columnas de ids del usuario (o de la capa de zonas del proyecto si coincide el id) |
| `configs/settings.yaml` (+ `configs_mp/settings.yaml` si multiproceso) | **generado** completo, con las reglas de «Reglas de generación de settings.yaml» (abajo) |
| seed CSVs | **usuario** (microdatos reales). El plugin renombra columnas al canónico y —única excepción al no-fabricar— aplica el filtro opcional de hogares colectivos **recortando filas** de hogares y de las personas de esos hogares, de forma coherente; nunca añade filas |
| breakpoints de rangos | **usuario** (edades, ingresos) en la UI; el plugin genera las expressions |

### Reglas de generación de settings.yaml

- `geographies` (meta→fina) y `seed_geography` según §Geografías.
- `input_table_list`: `households` (staging hh, `index_col: hh_id`),
  `persons`, `geo_cross_walk`, y una tabla `<GEOG>_control_data` por nivel con
  su archivo `control_totals_<GEOG>.csv`. Sin `rename_columns` de atributos
  (los CSV ya salen canónicos — contrato de namespace).
- Claves reservadas: `household_weight_col: weight`, `household_id_col: hh_id`,
  `total_hh_control: num_hh`, `control_file_name: controls.csv`.
- `models`: pipeline base fijo (`input_pre_processor`, `setup_data_structures`,
  `initial_seed_balancing`, `meta_control_factoring`,
  `final_seed_balancing`, `integerize_final_seed_weights`,
  `expand_households`, `write_data_dictionary`, `summarize`, `write_tables`,
  `write_synthetic_population`) + `sub_balancing.geography=<G>` **solo para
  los niveles más finos que `seed_geography`**, en orden de más grueso a más
  fino (ejemplo `configs/settings.yaml:130-138`).
- Sin `trace_geography` (es opcional y específico del ejemplo; no copiar).
- `output_tables`: `action: include` con `summary_<GEOG>` por cada nivel
  controlado + `expanded_household_ids` — sin esta clave no se escriben
  `final_summary_*.csv` ni `final_expanded_household_ids.csv`
  (`steps/output.py:144`; ejemplo `configs/settings.yaml:97-108`).
- `output_synthetic_population`: filenames fijados por el plugin
  (`synthetic_households.csv`/`synthetic_persons.csv`, `:122,153`) + columnas
  canónicas de salida elegidas en la UI.
- Fila `num_hh` obligatoria en `controls.csv` para la geografía más fina con
  controles: `seed_table=households`, `importance=1000000000`, `control_field`
  = columna `total_hogares` del usuario, `target = total_hh_control`, y la
  expression canónica del ejemplo generalizada a la columna de peso
  (`(households.weight > 0) & (households.weight < np.inf)`).
- Flags default: `USE_NUMBA: True`, `INTEGERIZE_WITH_BACKSTOPPED_CONTROLS:
  True`, `GROUP_BY_INCIDENCE_SIGNATURE: True`, `max_expansion_factor: 30`.
- **YAML con writer propio** (~40 líneas): PyYAML no está en `pyproject.toml`
  (ni core ni extras) — mismo criterio que `EqasimWizardDesign2`: dict → YAML
  plano con claves ordenadas, **strings siempre entrecomillados** (valores con
  `:`/`#`), releer el archivo emitido y validar post-escritura.
- `configs_mp/settings.yaml` (solo si el usuario activa multiproceso):
  `inherit_settings: True`, `multiprocess: True`, `num_processes: N`,
  `slice_geography: <nivel más fino con suficientes zonas>`, `models` en
  grupos serial y `multiprocess_steps` con `begin:`/`slice.tables`/`coalesce`
  siguiendo el ejemplo `examples/example_calm/configs_mp/settings.yaml`. Sin
  este archivo el checkbox `-m` queda deshabilitado (con mensaje): `-m N` sin
  `multiprocess_steps` falla (`run.py:193-200`, `mp_tasks.py:1562-1566`).

**Importances default** (valores reales del ejemplo, `configs/controls.csv:2-32`):
`num_hh` → `1000000000`; tamaño del hogar → `5000`; edad del jefe / ingresos /
estudiantes → `500`; trabajadores / tipo de vivienda / ocupación → `1000`.
Para el diseño genérico: controles de persona → `500`, resto de controles de
hogar → `1000` (el `5000` del tamaño refleja su peso demográfico); la UI
permite override por dimensión. No exponer más knobs: esto no es un
formulario de tuning.

### Geografías: niveles, nombres de tabla y seed_geography

El wizard define los niveles en **orden meta→fina**: la primera columna del
CSV de controles es el nivel más fino (`zona_id`); las columnas opcionales
siguientes son niveles cada vez más gruesos (`departamento_id`, …); la capa
de zonas del proyecto corresponde al nivel más fino. `geographies` se emite
en ese orden meta→fina y cada nivel toma su nombre de su columna de id.

**Convención obligatoria de PopulationSim** (`core/helper.py:15-17`; ejemplo
`configs/settings.yaml:71-75`): cada tabla de controles debe llamarse
**`<GEOG>_control_data`** en `input_table_list`, la **columna de geografía de
cada archivo de controles usa el nombre del nivel** (el generador renombra
`zona_id` → `ZONA` en `control_totals_<ZONA>.csv` y emite
`tablename: ZONA_control_data`), y las tablas base mantienen `tablename`
`households`, `persons`, `geo_cross_walk`.

**seed_geography**: el nivel más grueso para el que la semilla tiene id
propio. Casos genéricos:

- Microdatos publicados a nivel intermedio (p.ej. un PUMS local, muestra
  censal por departamento) → `seed_geography` = ese nivel, y sus controles
  salen de sumar las zonas del usuario (o de datos propios del usuario).
- Microdatos sin geografía (una muestra urbana única) → el plugin crea una
  seudogeografía constante (p.ej. `CIUDAD=1` en seed y cross-walk, jerarquía
  `[CIUDAD, ZONA]`), con controles de `CIUDAD` = suma de todos los controles
  de zona. `[SUPUESTO]`: la doc espera controles en todos los niveles de
  `geographies`; el caso de un solo PUMA es el extremo del ejemplo calm
  (600 PUMAs con controles escalados en `scaled_control_totals_meta.csv`) y
  el sub-balancing ZONA no exige controles en la semilla más allá del total.
  Banco de prueba real (las dos variantes anteriores): fixture propia pequeña
  en los tests de matsimkit (semilla sintética de ~500 hogares + controles de
  2-4 zonas, y su variante de seudogeografía constante) y, como comparación de
  esquema de salidas, un subconjunto de `example_calm` (1 TRACT / pocas TAZ
  re-cortadas). `example_test` no sirve para esto: `NO_INTEGERIZATION_EVER:
  True` omite `write_synthetic_population` (`write_synthetic_population.py:69-72`)
  y sus geografías son `[DISTRICT, PUMA, TRACT, TAZ]`, no un caso de un nivel.

### Validaciones (códigos PS-E bloqueantes / PS-W aviso)

| Código | Regla |
|---|---|
| PS-E001 | falta `total_hogares` en la geografía de controles más fina (regla dura) |
| PS-E002 | `target` duplicado tras generación (plugin deduplica con sufijo y avisa; si colisiona con `num_hh` reservado → error); `control_field` duplicado → error duro (ver §c, contrato de controls.csv: el dict `control_field→target` colapsa duplicados) |
| PS-E003 | `seed_table` ∉ {households, persons} (imposible por UI, se valida por si el mapeo viene de settings reutilizados) |
| PS-E004 | columna referida por una expression no existe en el **esquema efectivo post-renombres** (headers canónicos de los seed CSV generados — ver contrato de namespace; listar hasta 20) |
| PS-E005 | valores de control no numéricos, negativos o faltantes (fila, columna) |
| PS-E006 | ids de zona del CSV ausentes en la cross-walk/capa de zonas (máx. 20 listados) |
| PS-W011 | Σ categorías de una dimensión ≠ `total_hogares` (o ≠ Σ dimensión base) más allá de tolerancia (default 2 %) — PopulationSim lo relajará con pérdida de ajuste |
| PS-W012 | categorías de una dimensión no exhaustivas (falta un tramo, p.ej. edades que no cubren 0..∞) |
| PS-W013 | columna de control toda en ceros → se descarta con aviso (control sin incidencia) |
| PS-W014 | importancia no definida → default aplicado (aviso una vez por dimensión) |

Generación determinista: misma receta (mapeo + breakpoints) → archivos
byte-idénticos (misma disciplina que los fingerprints de NET-004).

---

## (d) Controles de example_calm: genérico vs específico PUMS/EE.UU.

Verificado contra `configs/controls.csv` + `data/control_totals_*.csv` del
ejemplo. "Reemplazo" = qué usaría el mapeo del usuario en una ciudad
cualquiera.

| Control (example_calm) | seed var | Clase | Reemplazo genérico |
|---|---|---|---|
| `num_hh` (HHBASE) | WGTP>0 | **Genérico** — obligatorio | total de hogares por zona (`total_hogares`) |
| `hh_size_1..4_plus` (HHSIZE1-4) | NP | **Genérico** | tamaño del hogar: `==1/==2/==3/>=4` sobre la col. de miembros |
| `hh_age_15_24…65_plus` (HHAGE1-4) | AGEHOH | **Genérico** (concepto) — los tramos son convención US | edad del jefe con breakpoints del usuario; expression generada `(x>a)&(x<=b)`, último `<= np.inf` |
| `hh_inc_15…60_plus` (HHINC1-4) | HHINCADJ | **Específico**: HHINCADJ es ingreso ajustado PUMS (`ADJINC`) y los cortes (21297/42593/85185) son USD ajustados | ingreso del hogar en moneda local, breakpoints del usuario; ⚠️ unidades y ajuste son del usuario |
| `students_by_(non)family_housing_type` (OSUFAM/OSUNFAM) | OSUTAG | **Específico local**: flag de estudiantes de Oregon State University | flag de estudiante de cualquier censo (p.ej. asistencia escolar); o descartar |
| `hh_wrks_0..3_plus` (HHWORK0-3) | NWESR | **Genérico** | nº de trabajadores/ocupados en el hogar |
| `hh_by_type_sf/mf/mh/dup` (SF/MF/MH/DUP) | HTYPE | **Genérico** (concepto), codificación PUMS | tipo de vivienda local (casa/depto/otro): igualdad de código o string según la semilla |
| `persons_occ_1..8` (OCCP1-8) | OCCP | **Específico**: códigos de ocupación PUMS 1-8 | clasificación de ocupación local (o descartar si no existe) |

Variables de semilla también a clasificar en la UI: `WGTP` (peso), `TYPE`
(filtro de group quarters — en otros países: instituciones/colectivas),
`SERIALNO`/`hhnum` (id), `SPORDER` (orden de persona), `ADJINC`/`ADJHSG`
(ajustes PUMS — solo US). En una semilla argentina ilustrativa: `HOGAR_ID`,
`PONDERA`/`PONDERADOR`, `MIEMBROS`, `EDAD_JEFE`, `VIVIENDA_TIPO`, y en
personas `EDAD`, `SEXO`, `ESTUDIA`, `OCUPACION`.

Lección operativa: **todo** control de example_calm salvo OSUFAM/OSUNFAM
(local) y OCCP (codificación) es trasponible con solo cambiar columna y
breakpoints; eso confirma que el diseño por (dimensión, categoría) cubre el
caso real.

---

## (e) Arquitectura de integración en el plugin

Patrón de ejecutores externos del repo (OSM/Eqasim/MATSim, `PopSimIntegration`)
+ patrón del asistente eqasim (`EqasimWizardDesign2`). Se reutiliza el patrón,
**no** las clases acopladas a `config.xml`/`.jar`.

### Módulos

```
src/matsimkit/
  populationsim_io.py        # puro: generador del proyecto (settings.yaml,
                             # controls.csv, control_totals_*.csv, cross_walk),
                             # lector/validador de synthetic_*.csv,
                             # conversor synthetic_*.csv → population.xml
plugin/qgis2matsim/
  populationsim_logic.py     # puro (sin imports de qgis): claves y formateadores
                             # (QGIS2MATSim/populationsim/*) con stored_*/save_*(settings),
                             # validate_populationsim_inputs, split_command/unclosed_quote,
                             # find_uv / resolución python|uv,
                             # detect_populationsim_outputs, mensajes accionables
                             # (el acceso QgsSettings vive en actions/dialogs —
                             # patrón toolchain_logic.py:23-35,511-556)
  populationsim_actions.py   # PopulationSimRunTask (QgsTask+QProcess), acción,
                             # action_specs, encadenado a import
  populationsim_wizard_actions.py / _layers.py / _tasks.py
  dialogs.py (ampliado)      # PopSimWizardDialog (QWizard) — sin lógica de datos
```

### Ejecutor (PopulationSimRunTask)

Contrato idéntico a `EqasimRunTask`/`OsmConvertTask` (evidencia en
`PopSimIntegration`):

- `QProcess` creado **dentro de `run()` y sin parent** (hilo de trabajo),
  `MERGED_CHANNELS`, polling `waitForReadyRead(200)` / `waitForFinished`.
- Señal `log_line(str)` worker→GUI, buffer acotado `deque(maxlen=…)` con
  contador de descartes; línea inicial `$ <comando>`.
- `run()` sin excepciones propagadas (`try/except` + `QgsMessageLog`);
  cancelación cooperativa `isCanceled()`/`QgsFeedback`; cancelada-antes-de-
  arrancar ≠ fallo.
- Terminación con `kill_process_tree` (`run_logic.py`): Windows `taskkill /T
  /F`; POSIX solo el proceso directo con aviso `POSIX_KILL_NOTE`. **Límite
  PyQt5**: `QProcess` no crea sesión propia y matar el grupo de proceso
  mataría a QGIS — por eso los tasks del repo llaman con
  `process_group=False` (`run_logic.py:30-36`); "extender el contrato" no es
  una opción. Mitigación elegida: en POSIX, si `setsid` está disponible,
  lanzar vía wrapper (`setsid populationsim …`) para que el árbol quede en
  sesión propia y pueda terminarse con `killpg` sin tocar QGIS; sin wrapper,
  declarar el límite como hoy y reportar `orphan_pid`/`kill_failed` en log y
  barra. **Riesgo específico**: `-m N` lanza workers hijos → huérfanos en
  POSIX al cancelar si no hubo wrapper.
- `_finalize` en `finally`; reporte de `orphan_pid`/`kill_failed`.
- Entorno: **strip de `PYTHONHOME`/`PYTHONPATH`** (`PYTHON_ENV_KEYS_TO_STRIP`,
  `toolchain_logic.py:571`; `eqasim_actions.py:221-230`) — obligatorio para un
  Python externo (venv/uv/conda) que no debe cargar módulos de QGIS. No usar
  `qgis_python_interpreter()` salvo `pip install` opcional.
- `setWorkingDirectory(work_dir)`; resolución de `uv`/`python` a ruta absoluta
  **antes** de `QProcess.start` (evita el error críptico de Windows; reutilizar
  `find_uv`/`resolve_eqasim_argv` y añadir resolución `python`/`python3`,
  hoy solo sustituye `uv`/`uv.exe`).
- Sin timeout (como Eqasim); cancelación manual con confirmación.
- **Borrar salidas previas** (`synthetic_*.csv`, `final_*`, `pipeline.h5`) al
  lanzar sin resume, patrón OSM (`osm_actions.py:232-252`), para no confundir
  corrida fallida con éxito.
- Lanzamiento: `populationsim -c configs -d data -o output` dentro del dir del
  proyecto generado (o `-w`); `-m N` solo si el usuario activó multiproceso
  **y el generador escribió `configs_mp/settings.yaml`** (regla completa en
  §Reglas de generación de settings.yaml).
- No tocar `QGIS2MATSim/matsim/jar|mainclass` (PopulationSim no tiene jar;
  el flujo Eqasim sobrescribe el motor y eso no debe heredarse).

### Detector de salida propio (no `config.xml`/.jar)

`detect_populationsim_outputs(out_dir)`: exige `synthetic_households.csv` y
`synthetic_persons.csv` (o los filenames del settings generado), tamaño > 0 y
header legible con columnas mínimas (`household_id` + geografías; `per_num` +
`household_id` en persons). Mensaje accionable `missing_populationsim_outputs_message`
(estilo `missing_eqasim_config_message`) apuntando al `populationsim.log` del
output — es donde el fallo real deja rastro.

### Conversor CSV → population.xml (pieza faltante, nueva en matsimkit)

Hoy el plugin no tiene ningún escritor de población: solo lee XML
(`readers.py:183-247`), crea `plans.xml` vacío (`project_setup.py`) y
normaliza tiempos. PopulationSim no tiene punto de entrada sin esta pieza.

`matsimkit.populationsim_io.write_population_xml(synthetic_dir, out, zone_points)`:

- Lee `synthetic_households.csv` + `synthetic_persons.csv` en streaming
  (diálecto detectado; archivos grandes: cientos de MB posibles).
- Escribe `population.xml` (`population_v6` con DOCTYPE, convención del
  writer XML del repo): `<person id>` con `<attribute>`s de interés (p.ej.
  `age`, `sex`, `household_id`, y los atributos de salida que el usuario
  eligió en `output_synthetic_population.columns`) y un `<plan selected="yes">`
  mínimo: **una sola `<activity type="home" x= y=/>`** en el centroide de la
  zona del hogar. Sin plan `selected="yes"` el lector lo marca `no/unknown`;
  MATSim exige un plan seleccionado para puntuar — el motivo no es un candado
  del plugin (`check_config_inputs` solo exige ≥1 `<person>`, `runner.py:333`,
  y las reglas POP no lo bloquean), sino la convención de MATSim.
- Coordenadas: tabla `zone_id → (x, y)` provista por el hilo GUI (centroide de
  la capa de zonas en el CRS del proyecto, bajo el lock pyproj existente); el
  worker nunca toca QGIS. Zona sin centroide → error accionable (no inventar
  coordenadas).
- `households.xml` opcional (passthrough `RawDoc` en matsimkit; no hay
  `mk_households` en GPKG) — solo si el usuario lo pide; no es necesario para
  MATSim base.
- ⚠️ La población así generada es **demográfica, no de actividad**: un plan de
  una actividad `home` es un placeholder válido (pasa POP-* y
  `check_config_inputs`) pero no simula viajes. Ver (g).
- Post-verificación: releer el XML emitido y validar contra las reglas POP-*
  (patrón de post-verificación del asistente eqasim).

### Asistente de mapeo (ver (d) para las páginas)

Mismo esqueleto que `EqasimWizardDesign2`: `QWizard` modal, staging en
`qgis2matsim_popsim_stage.gpkg` (tablas `stage_seed_hh`, `stage_seed_per`,
`stage_controls`, `stage_zones`) con columnas renombradas al canónico y WKT +
CRS declarado; `PopSimWizardTask` vía `TaskHost._run_background` (worker puro,
nunca QgsVectorLayer); findings PS en vivo; persistencia de la receta en
`QGIS2MATSim/populationsim/wizard/*` (doble JSON como `run_logic.load_toolchain`).

---

## (f) Datos que el usuario debe preparar (genérico)

| Insumo | Qué es | De dónde sale (cualquier país) |
|---|---|---|
| `seed_households.csv` | microdatos: 1 fila por hogar, con id único, **peso de expansión** y atributos que se van a controlar (tamaño, edad del jefe, vehículos, ingresos, tipo de vivienda, trabajadores…) | muestra censal (p.ej. PUMS-like nacional), encuesta de hogares con pesos, o microdatos censales por fracción |
| `seed_persons.csv` | 1 fila por persona con el id de hogar de su hogar y atributos (edad, sexo, estudiante, ocupación…) | mismo origen, nivel persona |
| `controles_censo.csv` | conteos por zona: `total_hogares` (obligatorio) + marginales por categoría que coincidan con atributos de la semilla | censo/tabla de zonificación/estimaciones propias |
| ids de geografía | columna(s) de zona (y padres opcionales) | capa de zonas del proyecto (el id debe coincidir) |
| breakpoints | tramos de edad/ingreso que defina el usuario | definición del estudio |

Ejemplo ilustrativo Rosario/Argentina (no es un conector): semilla = microdatos
de la EPH o muestra del Censo con `PONDERA`; controles = radios censales
INDEC con hogares por tamaño y personas por edad/sexo; zonas = radios
(`zona_id` = `RADIO_REF`). Solo nombres; **el plugin no entiende formatos
INDEC**: todo entra por mapeo de columnas.

Regla de oro para el usuario: **los controles solo pueden medir atributos
presentes en la semilla** (PS-E004). Si el censo tiene una marginal que la
semilla no tiene, esa columna no se controla (aviso PS-W, se omite).

---

## (d′) UI de mapeo de columnas (patrón asistente eqasim)

Páginas del `QWizard` (la 4 es el mapeo, reutilizable embebido):

- **Página 1 — Semilla de hogares**: archivo CSV + mapeo canónico ↔ columna
  usuario, con alias es/en y preview de 20 filas. Campos canónicos y alias
  sugeridos (`POB_TOT|poblacion|population`-style, mayúsc./minúsc.
  indiferente, regex por palabra):

  | Canónico | Alias (es/en) | Uso |
  |---|---|---|
  | `hh_id` | `hh_id|hogar_id|id_hogar|serial` | id único (regla dura: duplicado → PS-E) |
  | `weight` | `wgtp|weight|peso|pondera*|factor_expansion|expansion` | peso de expansión (obligatorio; `>0` o aviso duro) |
  | `seed_geo` | columna de geografía semilla | si no hay, seudogeografía constante |
  | `hh_size` | `np|tamano|miembros|personas_hogar|size` | dimensión tamaño |
  | `age_head` | `agehoh|edad_jefe|edad_referente|age_head` | dimensión edad jefe |
  | `vehicles` | `veh|vehiculos|autos|vehicles` | dimensión vehículos |
  | `income` | `hincp|hhincadj|ingreso|income|ingreso_hogar` | dimensión ingresos |
  | `workers` | `nwesr|trabajadores|ocupados|workers` | dimensión trabajadores |
  | `dwelling_type` | `htype|tipo_vivienda|dwelling|bld` | dimensión tipo vivienda |
  | `hh_type_filter` | `type|tipo_hogar` | filtro de hogares colectivos (opcional): **lo aplica el plugin al generar los seed CSV** (recorte coherente de hogares y de las personas de esos hogares); PopulationSim no soporta filtrado de filas en `input_table_list` (`core/input.py:40-52,109-181`) |
- **Página 2 — Semilla de personas**: `per_num`
  (`sporder|per_num|id_persona|nro`), `age` (`agep|edad|age`), `sex`
  (`sex|sexo`), `student` (`sch|estudia|student|asistencia`), `occupation`
  (`occp|ocupacion|occupation`), `labor` (`esr|actividad|trabaja|employed`),
  `person_geo` (opcional). Preview 20 filas, mismas validaciones.
- **Página 3 — Controles del censo**: el `controles_censo.csv` + selección de
  la capa de zonas (para cross-walk/centroides). Tabla de columnas de control
  con tres columnas editables: *columna usuario*, *dimensión* (combo:
  `tamaño_hogar, edad_jefe, ingresos, vehículos, trabajadores,
  tipo_vivienda, edad_persona, ocupación, estudiante, custom`), *categoría*
  (p.ej. `1`, `2`, `3`, `4+`; o `0-14`, `15-64`, `65+` para la custom).
  Sugerencia automática por alias de nombre de columna
  (`hh_tam_1` → tamaño_hogar/cat 1; `pers_edad_0_14` → edad_persona/0-14) con
  override manual siempre disponible.
- **Página 4 — Definición de categorías / expressions**: por dimensión activa,
  lista de categorías con su definición. Para rangos (edad, ingresos):
  breakpoints editables en tabla (`0|14`, `15|64`, `65|∞`) y el plugin genera
  las expressions con nombres canónicos (contrato de namespace, §c)
  (`(persons.age > 14) & (persons.age <= 64)`; último tramo
  `<= np.inf`; para `custom`: columna de semilla + operador `==`/`in`/rango +
  valores). Para códigos (tipo vivienda, ocupación): lista valor semilla →
  categoría. Preview de la expression y **conteo de incidencia real** sobre
  las 20 filas de la semilla (aviso si incidencia = 0: control inservible,
  PS-W013 anticipado).
- **Página 5 — Validación y generación**: resumen + findings PS; bloqueantes
  deshabilitan «Generar»; gate de CRS solo afecta a los centroides (página
  home del placeholder de actividad). Al aceptar: `PopSimWizardTask` escribe
  el proyecto PopulationSim completo (settings.yaml, controls.csv,
  control_totals_*.csv, geo_cross_walk.csv, seed CSVs renombrados/copiados)
  en una carpeta de salida, + `popsim_report.json`.
- **Página 6 — Ejecutar**: comando (editable, default `populationsim`), dir
  de salida, checkbox multiproceso (`-m N`); `_refresh` en vivo; botón
  deshabilitado sin resolución de intérprete (ni si el usuario activa
  multiproceso y el generador no escribió `configs_mp/settings.yaml` — ver
  (e)). Tras exit 0: `detect_populationsim_outputs` → mensaje con filas por
  archivo + botón «Importar a MATSim» que lanza el conversor y
  `preload_import_settings` + `_open_import_dialog` (encadenado igual que
  Eqasim, pero con `population.xml`, no jar).

Coerción y validación de columnas (común a las 3 páginas de datos): parseo
real de 20 filas, tasa de faltantes ≥ 20 % → aviso, separadores de miles
rechazados, numéricos coercidos con reporte de pérdidas, ids únicos, pesos
`>0`. Mapeo persistido en settings y en el staging GPKG (columnas ya
renombradas) para que nada se reinterprete después.

---

## (g) Limitación declarada: solo población

Esta integración produce **población sintética demográficamente consistente**
(personas con edad/sexo/ocupación/etc. y hogares con su composición), no
planes de actividad ni viajes. El plan de `home` único es un placeholder que
satisface el esquema MATSim. Los planes de actividad requieren un paso
posterior: (i) el asistente eqasim (`EqasimWizardDesign2`) genera demanda con
actividades desde OD/encuesta — su población puede sustituirse por la de
PopulationSim; (ii) un futuro paso de síntesis de cadenas de actividades
sobre la población ajustada (fuera de alcance aquí). El doc del plugin lo
declara en la UI final («población sin planes; los viajes se agregan con el
asistente de datos eqasim o importando planes existentes»).

---

## (h) Riesgos y fases

### Riesgos

1. **Versión**: wheel 0.10.0 (`numpy<2`, Py <3.13) vs repo HEAD (`numpy>=2`).
   El plugin debe fijar/instalar el wheel y fallar temprano con mensaje si el
   entorno del usuario tiene un HEAD. Accionable: sugerir
   `uv tool install populationsim`.
2. **Multiprocessing y cancelación**: workers huérfanos en POSIX si
   `kill_process_tree` sigue matando solo el proceso directo. Mitigar con
   grupo de proceso o documentar el límite (patrón `POSIX_KILL_NOTE`).
3. **Semilla sin geografía / un solo nivel**: comportamiento del sub-balancing
   con seudogeografía constante no verificado en runtime (`[SUPUESTO]`,
   §c). Probar con la fixture propia pequeña + subconjunto de example_calm
   (§c, banco de prueba real) antes de Fase PS-2.
4. **Controles inconsistentes** (Σ categorías ≠ total): PopulationSim los
   relaja y degrada el ajuste silenciosamente → los PS-W011 son la defensa;
   surface `final_summary_<GEOG>.csv` (diffs) en el reporte final.
5. **Tamaño**: `pipeline.h5` (213 MB en un county) y CSVs grandes → streaming
   en el conversor; aviso de disco en la página de ejecución.
6. **Duplicación de maquinaria de proceso** (4º ejecutor): extraer
   `ExternalProcessTask` base (o mixin) para `_run_process/_kill_tree/
   _finalize`, parametrizado por parser de comando, cwd, env y detector de
   salida; los propios comentarios del repo piden mantenerlos en sincronía.
7. **Ingresos**: unidades/ajuste PUMS no aplican fuera de EE.UU. → el mapeo
   deja las unidades al usuario y el reporte registra los breakpoints tal
   cual se definieron (auditable).
8. **PyTables/dtypes**: columnas mixtas degradan el pipeline (el ejemplo hace
   `drop_columns` por eso); el generador de settings debe escribir
   `drop_columns` para columnas de la semilla no mapeadas de tipo sospechoso
   (o dejar solo las mapeadas en `output_synthetic_population.columns`).
9. **Frescura de salidas**: borrar outputs previos al lanzar sin resume
   (patrón OSM); en Windows, archivos bloqueados → mensaje accionable.
10. **CRS/centroides**: los centroides para el placeholder de actividad los
    calcula el GUI bajo el lock pyproj; CRS sin confirmar → bloquea la
    generación del XML (invariante CRS-001), no la corrida de PopulationSim.

### Fases de implementación (propostas)

- **PS-0 — Ejecutor + detector**: `populationsim_logic.py` (settings,
  validación, resolución uv/python, strip env, detector de salidas) +
  `PopulationSimRunTask` sobre un proyecto preparado a mano. Criterio: correr
  `example_calm` desde el plugin y detectar las salidas.
- **PS-1 — Generador de proyecto (matsimkit, puro)**: mapeo → settings.yaml +
  controls.csv + control_totals_*.csv + cross_walk, con validaciones PS-E/PS-W
  y reporte JSON. Testeable con pytest sin QGIS (ejemplo genérico mínimo + el
  example_calm como fixture de comparación).
- **PS-2 — Asistente de mapeo**: QWizard 6 páginas, staging GPKG, alias
  es/en, preview, generación de expressions con conteo de incidencia.
- **PS-3 — Conversor CSV → population.xml + encadenado**: streaming,
  placeholder `home` con centroides, post-verificación POP-*, botón
  «Importar a MATSim».
- **PS-4 — Población → planes de actividad**: integración con el asistente
  eqasim (población como base demográfica) y síntesis de cadenas. Fuera de
  este doc; solo se fija el contrato de entrada (atributos de persona en el
  XML).

Orden elegido: ejecutor primero (independiente del asistente), generador
antes que UI (toda la lógica testeable), conversor al final porque su valor
depende de las salidas correctas de las fases previas.
