# Diseño: flujo híbrido de generación de población MATSim (sin Eqasim)

Estado: **implementado y optimizado** (diseño original 2026-12-18; implementación
0.11.x, optimizaciones de rendimiento 0.11.6 y Ola 3). Los módulos H1–H5
(`population_writer.py`, `building_localization.py`, `activity_assignment.py`,
`population_synth.py`, `population_logic.py`/`population_actions.py`) existen y
están cableados; ver §9 para el estado real (H2b, atractores en el Hito H3, IPU de H4,
streaming y optimizaciones). Consolida:

- el patrón de lógica pura + acciones del repo (`osm_import.py` + `osm_actions.py`,
  `toolchain_logic.py` + `eqasim_actions.py`, `processing_provider.py`,
  `TaskHost._run_background`),
- el diseño previo de PopulationSim (`docs/populationsim-integration.md`, verificado
  empíricamente contra `example_calm`),
- la metodología verificada del prototipo «del radio censal al edificio»
  (JoaquinDiLorenzo/del-radio-censal-al-edificio, `docs/METODOLOGIA.md`),
- el modelo/validación de matsimkit (`model.py`, `io/writers.py`, `io/readers.py`,
  `io/xmlmini.py`, `validation/rules.py` POP-001..007, `runner.check_config_inputs`).

Objetivo: pasar de **insumos censo + edificios + OD** a un `population.xml`
(population_v6) válido para MATSim, en tres etapas puras encadenadas y una
cuarta de escritura, con una sola decisión estructural: PopulationSim queda
como camino opcional y la síntesis pura en matsimkit como camino por defecto.
Ambos caminos desembocan en el **mismo contrato** (`synthetic_households.csv` /
`synthetic_persons.csv` canónicos), así que la localización, las actividades y
el escritor se comparten.

---

## 0. Decisiones confirmadas (2026-12-18)

| # | Decisión | Efecto |
|---|---|---|
| D-1 | **Alturas 2020 de 3D-GloBFP** (CC BY 4.0) aceptadas como tradeoff: alturas desactualizadas donde hubo torres nuevas. | `building_heights.py` resuelve alturas con la cadena real `floors` → Overture (`num_floors`/`height_m`) → GloBFP → default; GBA (CC BY-NC) queda opt-in con aviso. |
| D-2 | **3D-GloBFP bajo demanda por el plugin**: acción «Descargar alturas 3D-GloBFP» (descarga del tile figshare correspondiente, no se empaqueta). | Un tile SHP ~103 MB por grid; el join se hace por solapamiento (STRtree). |
| D-3 | **shapely como extra `geo` de matsimkit** y bootstrap del plugin instala `matsimkit[geo]`. | Única dependencia nueva; import perezoso con mensaje accionable. |
| D-4 | **Semilla sintética degenerada** para el IPU (hogares tipológicos desde los propios marginales), documentando el reemplazo por EPH/REDATAM. | Camino B funciona sin microdatos; R2 queda cerrado. |
| D-5 | **Fallback gravitatorio** para actividades (atractor = población del radio); tabla de equivalencia ENODAR→radios 2022 pospuesta. | `activity_assignment.py` no requiere OD en la primera versión; R4 parcialmente cerrado. |

---

## 1. Arquitectura del flujo

```mermaid
flowchart TD
    subgraph IN["Entradas (capa QGIS o archivos)"]
        R1["Radios censales INDEC<br/>GeoPackage/GeoJSON: polígono,<br/>población, hogares, variables"]
        R2["Edificios (Overture ODbL, altura)<br/>+ GBA opcional (CC BY-NC)<br/>+ POIs Overture (exclusión, opcional)"]
        R3["Microdatos semilla (EPH/censo)<br/>o PopulationSim (opcional)"]
        R4["Matriz OD (ENODAR 2008 o genérica)<br/>y/o atracción por zona"]
        R5["config.xml del escenario<br/>(CRS, typicalDurations, modos)"]
    end

    subgraph MK["src/matsimkit/ — 100 % puro, pytest sin QGIS"]
        S1["population_synth.py<br/>IPU/IPF + integerización"]
        S2["building_localization.py<br/>radio → edificio (área×pisos)"]
        S3["activity_assignment.py<br/>OD + reglas fallback"]
        S4["population_writer.py<br/>XML population_v6 en streaming"]
        S0["populationsim_io.py (diseño PS-1)<br/>generador de proyecto + lector CSV"]
    end

    subgraph PL["plugin/qgis2matsim/ — Qt/QgisTask wrapper"]
        P1["population_pipeline.py (puro, fachada<br/>population_logic.py):<br/>settings, validación de insumos, CRS"]
        P2["population_actions.py:<br/>PopulationPipelineTask (TaskHost)<br/>+ acción GUI"]
        P3["processing_provider.py:<br/>algoritmo generate_population"]
    end

    R1 --> MK
    R2 --> MK
    R3 --> S1
    R4 --> MK
    R5 --> MK

    S0 -->|"Camino A (opcional,<br/>subprocess populationsim)"| CAN
    S1 -->|"Camino B (default,<br/>función pura)"| CAN["Contrato canónico:<br/>synthetic_households.csv<br/>+ synthetic_persons.csv"]
    CAN --> S2 --> ALLOC["hogar → edificio:<br/>household_id, x, y,<br/>zone_id, building_id"]
    ALLOC --> S3 --> PLAN["plan por persona:<br/>actividades + legs + endTimes"]
    PLAN --> S4 --> OUT["population.xml.gz<br/>(population_v6, CRS declarado)"]

    P1 --> P2 --> MK
    P2 --> OUT
    P3 --> P2
    OUT --> VAL["validate_logic.revalidate:<br/>POP-001..007, CRS-001/002<br/>runner.check_config_inputs"]
```

Contratos entre pasos:

| Paso | Entra | Sale | Dónde vive |
|---|---|---|---|
| 1. Composición | radios (controles), semilla | `synthetic_households.csv`, `synthetic_persons.csv` | A: `populationsim_io.py` + subprocess; B: `population_synth.py` |
| 2. Localización | radios (geometría+población), edificios, CSV canónico | `AllocationResult`: hogar → edificio (x,y) | `building_localization.py` (puro) |
| 3. Actividades | `AllocationResult`, OD, config | lista de planes por persona | `activity_assignment.py` (puro) |
| 4. Escritura | planes, CRS, atributos | `population.xml` | `population_writer.py` (puro, streaming) |
| envoltorio | rutas de archivos/capas | ejecución de 1–4 | `population_pipeline.py` (fachada `population_logic.py`) + `population_actions.py` (+ Processing) |

Reglas de ubicación (invariantes del repo): nunca `import qgis`/PyQt en
`src/matsimkit/` (check `rg`); el worker de `TaskHost._run_background` solo
manipula datos (estructuras y rutas, como el conversor de PopulationSim);
toda geometría/CRS que venga de capas QGIS se materializa a WKT/coordenadas
en el hilo GUI antes de entrar al worker; la lectura de GPKG/GeoJSON a
estructuras puras vive en matsimkit (ver §5).

---

## 2. Módulos nuevos y dependencias

Dependencias actuales (`pyproject.toml`): **ninguna obligatoria**; extras
`fast` (lxml, zstandard, pyproj), `accel` (scipy, networkx), `dev` (pytest).
shapely no está en matsimkit, pero el plugin ya la consume de facto
(`osm_download.py` la importa perezosa; llega con `osmnx`).

### 2.1 Propuesta de dependencias

| Dep | Dónde | Decisión |
|---|---|---|
| `shapely>=2.1` | nuevo extra `geo` | **Sí, única dependencia nueva**. La localización necesita área real, `point_on_surface`, buffer de 8 m para POIs: no hay fallback stdlib razonable. Import perezoso con mensaje accionable (patrón `osm_download.py:57-67` / `graph.py` con scipy). El plugin instala `matsimkit[geo]` en su bootstrap (`toolchain_logic` ya gestiona paquetes pip). |
| `h3` (Uber H3) | descartable | El prototipo usa Uber H3 **solo para agregar/visualizar** por celda; la asignación edificio-decide-todo (D10) no lo necesita. Si algún día se quiere una grilla de diagnóstico, extra `geo` opt-in (`geo = ["shapely>=2.1", "h3>=4.1"]`). No entra en este hito. No confundir con el Hito H3 de actividades (`activity_assignment.py`). |
| `geopandas` | descartable | Trazaría pandas+fiona/pyogrio. Los insumos entran como GeoJSON (stdlib `json` + shapely) o estructuras en memoria; GPKG se lee con `sqlite3` + decodificador GPB propio (§5) o columnas WKT (la sesión del repo ya guarda WKT en el staging). |
| numpy/scipy | ya presentes vía `accel` | El IPU corre en Python puro con listas/`dict` (controles por radio son pequeños); si `accel` está instalado, camino opcional con `scipy.optimize` para el balancing. Igual que `graph.py`: stdlib default, accel como aceleración. |

### 2.2 `src/matsimkit/population_synth.py` — IPU puro (camino B)

```python
@dataclass(frozen=True)
class ControlZone:            # una fila de controles por radio
    zone_id: str
    total_households: int     # obligatorio (análogo total_hogares de PS-E001)
    marginals: dict[str, dict[str, int]]  # dimensión → categoría → conteo

@dataclass(frozen=True)
class DimensionSpec:
    name: str                 # "hh_size", "age_person", ...
    table: str                # "households" | "persons"
    categories: tuple[str, ...]
    matches: Callable[[Any], str | None]   # valor semilla → categoría o None

@dataclass
class SeedHousehold:
    hh_id: str; weight: float; members: tuple[SeedPerson, ...]
    attributes: dict[str, str]

def fit_ipu(seed: Sequence[SeedHousehold], zones: Sequence[ControlZone],
            dims: Sequence[DimensionSpec], *, max_iter: int = 30,
            tol: float = 1e-4) -> dict[str, list[float]]:
    """IPU por zona: devuelve {zone_id: [peso_ajustado por hogar semilla]}.
    IPF con incidencia de personas agregada a nivel hogar (igual criterio
    que PopulationSim); celdas vacías → respaldo de marginales."""

def integerize(weights: Sequence[float], target: int, *, rng=None) -> list[int]:
    """Peso → nº de réplicas por hogar semilla (restos mayores), conservando
    EXACTAMENTE `target` hogares en la zona."""

def synthesize_zone(zone: ControlZone, seed: Sequence[SeedHousehold],
                    dims: Sequence[DimensionSpec], *, rng=None) -> list[SyntheticHousehold]

def write_canonical_csvs(households, persons, out_dir: str) -> tuple[str, str]:
    """Escribe synthetic_households.csv / synthetic_persons.csv (contrato §1)."""
```

Por qué este módulo y no PopulationSim por defecto: ver §4. La validación
reutiliza los códigos PS-E/PS-W ya definidos (sumas de marginales, categorías
no exhaustivas, columna sin incidencia).

### 2.3 `src/matsimkit/building_localization.py` — del radio al edificio

Detalle completo en §5. API resumida:

```python
def classify_buildings(buildings: Sequence[Building],
                       pois: Sequence[Poi] | None = None,
                       *, poi_radius_m: float = 8.0) -> list[Building]
def allocate_population(radios: Sequence[Radio],
                        buildings: Sequence[Building],
                        *, rng: random.Random | None = None
                        ) -> AllocationResult
def distribute_variables(radios, buildings, variables: Iterable[str]
                         ) -> dict[str, dict[str, float]]   # opcional, §5
```

### 2.4 `src/matsimkit/activity_assignment.py` — OD a destinos

```python
def load_od_matrix(path: str, *, purpose_column: str = "proposito",
                   dialect: str = "auto") -> dict[str, dict[str, dict[str, float]]]
    # propósito → {zona_origen → {zona_destino → viajes}}

def attraction_weights(destinations: Sequence[Destination]) -> dict[str, float]
    # puestos de trabajo / matrícula por zona; fallback uniforme

def assign_destination(person: PersonDraft, home_zone: str, purpose: str,
                       od: dict | None, attractions: dict[str, float],
                       zones: dict[str, Point], *, rng) -> tuple[str, Point]

def draw_end_times(person: PersonDraft, typicals: dict[str, str], *, rng
                   ) -> list[str]
    # typicals = typicalDuration del config.xml (misma fuente que
    # population_times.normalize_population_times); nunca hardcoded
```

### 2.5 `src/matsimkit/population_writer.py` — el escritor (§3)

### 2.6 Plugin

- `plugin/qgis2matsim/population_logic.py` — **fachada** (0.11.10, solo
  re-exports; el código vive en los módulos temáticos
  `population_settings.py`, `population_inputs.py`, `population_ipu.py`,
  `population_globfp_source.py`, `population_globfp_reproject.py`,
  `population_entities.py` y `population_pipeline.py`;
  patrón `toolchain_logic.py`): claves `QGIS2MATSim/population/*` con
  `stored_*/save_*`, validadores de insumos (`validate_population_inputs`:
  existen radios, ≥1 edificio, semilla u OD según modo), resolución de CRS
  del proyecto y mensajes accionables. Los módulos son puros; la fachada
  re-exporta (incl. `os`/`json` para los patches de tests).
- `plugin/qgis2matsim/population_actions.py`: `PopulationPipelineTask`
  (`QgsTask` + `TaskHost._run_background`, worker = datos puros; GUI/log en
  `done()`), botón en el panel y encadenado a import/validate. Sin
  `QProcess`: no hay ejecutable externo en el camino B.
- `processing_provider.py`: algoritmo `qgis2matsim:generate_population`
  reusando exactamente las funciones puras (patrón de los 4 algoritmos
  actuales); opcional, último hito.

---

## 3. El escritor de `population.xml` en detalle

### 3.1 Por qué NO reusar `io/writers.py` tal cual

`writers.make_doc("population", …)` hoy solo fabrica el **esqueleto** (root
vacío) y `write_doc` serializa el árbol completo de un doc ya cargado: para
100 k–500 k personas construiría el `MiniTree` entero en RAM. Además
`PopulationDoc` es de solo lectura (`releasable = True`, streaming en
escenarios grandes): el export R0 de una población existente copia el
archivo original y el modelo deliberadamente **no** edita poblaciones.

Decisión: un **escritor de streaming propio**, con el precedente exacto de
`population_times.normalize_population_times` (expat, `compress.write_bytes`,
`.gz/.zst`): escribe la cabecera (xml-decl + DOCTYPE + `<population>` +
`<attributes>` de raíz) y luego emite cada `<person>` serializado individual
nunca materializando el documento. `writers.make_doc` queda para el caso
chico/tests y `LAST_VERSIONS["population"] = "population_v6"` ya fija la
versión y `schema_url_for` el DOCTYPE (se reusan).

### 3.2 API y formato

```python
def write_population(path: str, persons: Iterable[PersonPlan], *,
                     crs: str | None = None,
                     version: str = "population_v6",
                     compression: str | None = None) -> str

@dataclass
class PersonPlan:
    pid: str
    attributes: dict[str, str]      # age, sex, income, householdId, ...
    plan: list[Act | Leg]           # secuencia válida por construcción
```

Cabecera: xml-decl UTF-8, DOCTYPE `population_v6.dtd` (`schema_url_for`), raíz
`<population>` con `<attributes><attribute name="coordinateReferenceSystem">`
(es la convención MATSim; el plugin la fija al CRS confirmado — si
`crs_confirmed` es False, `CRS-001` bloquea antes, invariante respetado) y
`crsSupported` con los EPSG declarados.

Cuerpo por persona (plan típico trabajador, home→work→home):

```xml
<person id="p-000012">
  <attributes>
    <attribute name="sex">F</attribute>
    <attribute name="age">34</attribute>
    <attribute name="income">185000</attribute>
    <attribute name="householdId">hh-000045</attribute>
    <attribute name="subpopulation">person</attribute>
    <attribute name="employed">yes</attribute>
    <attribute name="license">yes</attribute>
    <attribute name="car_avail">yes</attribute>
  </attributes>
  <plan selected="yes">
    <activity type="home" x="431234.56" y="5980123.45" end_time="07:41:00"/>
    <leg mode="car" dep_time="07:41:00"/>
    <activity type="work" x="433902.10" y="5977544.88"
              start_time="07:52:00" end_time="17:30:00"/>
    <leg mode="car" dep_time="17:30:00"/>
    <activity type="home" x="431234.56" y="5980123.45"/>
  </plan>
</person>
```

Atributos estándar a escribir: `age`, `sex`, `income` (moneda local, unidades
del usuario; el reporte registra breakpoints como PopulationSim §d7 del doc
previo), `householdId` (join con hogares; compatible con integración de
`households.xml` futura), `subpopulation` (es el único atributo que
`readers._person_attrs` materializa hoy en el GPKG), `employed`, `license`,
`car_avail` derivados de la semilla/controles.

### 3.3 POP-001..006 por construcción

| Regla | Cómo se garantiza |
|---|---|
| POP-001 | `PersonPlan.plan` se valida al construir (`Act/Leg` alternados, empezando y terminando en actividad, no vacío); el escritor lo re-checa y rechaza con error, no emite. |
| POP-002 | Toda persona del iterable genera exactamente 1 plan `selected="yes"`. |
| POP-003 | Toda actividad lleva ubicación: `link`/`facility` no vacíos o `x`,`y` finitos y completos (formato fijo 4 decimales ≈ 0,1 m en UTM). Coordenadas presentes pero no finitas (NaN/Inf) se rechazan aunque haya `link`/`facility`. |
| POP-004 | `Leg.mode` obligatorio en el dataclass. |
| POP-005 | Los modos salen de un parámetro `allowed_modes` que el plugin llena desde `config.xml` (routing + planscalcroute, igual que la regla); default razonable `car`/`walk` con aviso si no están en la red. |
| POP-006 | La primera actividad lleva `end_time` si el plan continúa; la última actividad NO lleva `end_time` (plan cerrado). |

Post-verificación obligatoria en el pipeline: releer el XML emitido con
`population_rows_stream` y correr las reglas POP (patrón de post-verificación
del asistente eqasim). `runner.check_config_inputs` pasa por diseño (≥1
`<person>` si la síntesis produjo ≥1 hogar; si 0 → error temprano, no escribir
archivo vacío).

#### Notas de implementación (H1, `population_writer.py`)

- **POP-005 (`allowed_modes`)** no se valida en el escritor: los modos válidos
  salen de red+config (`validation.rules`), así que se comprueban
  post-escritura con las reglas POP; el escritor solo exige `mode` no vacío
  (POP-004).
- **La validación vive en `write_population`**, no en la construcción de
  `PersonPlan` (dataclass frozen simple): un solo punto de control con mensajes
  accionables; los planes inválidos levantan `InvalidPlanError(ValueError)`.
- **Los formatos de tiempo no se validan** (los parsea MATSim): se emiten
  verbatim los strings del llamador.
- **`pid` duplicado no se chequea en el escritor**: las reglas POP no lo
  exigen; el índice de import es quien lo detectaría.
- **La escritura es atómica** (patrón `population_times`): tempfile en el
  directorio destino + `os.replace`; cualquier fallo limpia el temporal y deja
  el destino intacto o inexistente.

---

## 4. PopulationSim vs síntesis pura en matsimkit

| Criterio | PopulationSim (camino A) | IPU puro (camino B) |
|---|---|---|
| Dependencias | wheel 0.10.0 exige `numpy<2`, Py ≥3.9,<3.13, `ortools` (~50 MB); env propio fuera de QGIS (uv/pip) | ninguna nueva; `scipy` opcional |
| Ejecución | subprocess + `QProcess` (4º ejecutor del repo; huérfanos POSIX documentados) | función pura dentro del worker `TaskHost` |
| Testeo | solo end-to-end con fixtures reales (113 s `example_calm`) | pytest unitario, segundos |
| Calidad del ajuste | probada en producción, LP de máxima entropía, multi-geografía | IPF/IPU clásico: bien entendido; calidad depende del seed |
| Requisitos de semilla | microdatos con pesos (PUMS-like) | los mismos; pero admite seed degenerada sintetizada desde los propios marginales |
| Geografías | jerarquía completa (meta→fina) | un nivel (radio censal) — es lo que el flujo necesita |
| Costos operativos | `pipeline.h5` 213 MB/condado, output que hay que limpiar | RAM acotada, sin disco intermedio |
| Ya diseñado | sí, completo en `docs/populationsim-integration.md` (PS-0..PS-3) | módulo nuevo pero pequeño (~300 líneas) |

**Recomendación: camino B como default, camino A como opción avanzada.**
Criterios:

1. **El problema es plano.** Los controles INDEC llegan a un solo nivel
   (radio censal) con totales exactos; no se necesita el sub-balancing
   multi-geografía que justifica la maquinaria de PopulationSim.
2. **Repo-ethos.** matsimkit = funciones puras testeables; el prototipo del
   que parte este flujo ya asume composición uniforme dentro del radio
   (§6 del METODOLOGIA), así que la exigencia de ajuste fino marginal a
   marginal es moderada: IPU con `GROUP_BY_INCIDENCE`-style agregación a
   nivel hogar lo resuelve.
3. **Entorno QGIS.** Instalar ortools/numpy<2 en el entorno del plugin es el
   mayor punto de fracción de instalación documentado; el camino B cero deps
   garantiza que el flujo funcione con el install mínimo.
4. **No se descarta PopulationSim**: el diseño de
   `docs/populationsim-integration.md` sigue vigente como camino A para
   usuarios con microdatos ricos y jerarquía zona→subzona; ambos caminos
   escriben el **mismo** par `synthetic_*.csv` canónico, de modo que §2.3–2.5
   no saben cuál produjo los datos. El generador de proyecto (`populationsim_io`)
   es prerrequisito del camino A y se reusa del diseño previo.

---

## 5. Localización: del radio censal al edificio (función pura)

Reimplementación del prototipo (su D10: el punto representativo decide el
radio; su §4: pesos área×pisos; su §3: reglas «apto») sin Postgres/Docker.

### 5.1 Entrada

Estructuras en memoria (el plugin/GUI materializa desde capas o archivos):

```python
@dataclass(frozen=True)
class Radio:
    zone_id: str
    polygon: BaseGeometry          # CRS proyectado en metros (obligatorio)
    population: int                # total del censo, se conserva EXACTO
    households: int | None
    variables: dict[str, float]    # variables aditivas opcionales

@dataclass(frozen=True)
class Building:
    bid: str
    polygon: BaseGeometry
    height_m: float | None         # Overture `height` (default) o GBA
    floors: int | None             # si el dato trae pisos, manda sobre height
    source: str                    # "overture" | "gba" | "user"

@dataclass(frozen=True)
class Poi:
    category: str                  # salud/educación/gobierno/culto/...
    point: BaseGeometry
```

Lectores de archivos (mismo módulo, puros): `load_radios_geojson(path)`,
`load_buildings_geojson(path)`, `load_radios_gpkg(path, layer)` /
`load_buildings_gpkg(...)` con `sqlite3` + decodificador GeoPackageBinary
(GPB → WKB → shapely, ~60 líneas puro; es el único punto donde un GPKG entra
en matsimkit sin geopandas). Alturas: Overture `height` como fuente
preferida; GBA opcional con la regla de cobertura del prototipo (GBA entra si
Overture cubre <60 % de superficie).

### 5.2 Pisos y reglas «apto»

```python
def floors_of(b: Building) -> int:
    if b.floors: return b.floors
    if b.height_m is None: return 1                 # default del prototipo
    h = max(b.height_m, 2.5)                        # clamp mínimo 2,5 m
    return max(1, round(h / 3.0))
```

Apto (mismas reglas del prototipo, parametrizadas):

- `12 <= área <= 500 m²`; área > 500 solo si `floors >= 3`;
- POI institucional a ≤ 8 m → excluido (opcional: sin POIs cargados, no
  excluye);
- comercio de planta baja a ≤ 8 m → excluye solo si `floors <= 2`;
- otros lugares a ≤ 8 m → excluyen solo edificios de 1 piso;
- hoteles/hostels no excluyen (parametrizable).

### 5.3 Asignación

```python
def allocate_population(radios, buildings, *, rng=None) -> AllocationResult:
```

1. Cada edificio toma el radio que contiene su **punto representativo**
   (`point_on_surface`, siempre interior). Edificio fuera de todo radio →
   descartado con contador (no se fuerza).
2. Peso del edificio apto dentro de su radio: `w = área_m2 × pisos`.
3. `población_edificio = población_radio × w / Σ w` del radio; **conservación
   exacta**: la parte fraccional se reparte por restos mayores sobre los
   edificios ordenados por `bid` (determinista con `rng=None`), garantizando
   `Σ población_edificio == población_radio` por radio y en total.
4. Hogares: la asignación de personas se materializa como asignación de
   **hogares sintéticos** (del contrato `synthetic_persons.csv`):
   `hogares_del_radio = round(estado)` se reparte igual por peso, y cada
   hogar sintético del CSV cae en el edificio i-ésimo por muestreo sistemático
   proporcional al peso (orden estable, semilla del rng). Las personas del
   hogar heredan la coordenada: el edificio recibe su punto representativo
   desplazado por un jitter determinista mínimo (sub-metro) para no apilar
   cientos de personas en el mismo x,y exacto (evita nudos en el network
   assignment; parametrizable, `jitter_m=0.5`, `rng` sembrado).
5. `AllocationResult` = `list[HouseholdPlace(household_id, building_id,
   zone_id, x, y, person_ids)]` + `report` (personas asignadas, edificios
   con población, radios sin aptos, edificios descartados, contadores por
   fuente de altura).

### 5.4 Radios sin edificios aptos

Orden de fallback (cada nivel suma una nota al reporte, nunca un error
fatal si hay población):

1. Edificios aptos del radio **vecino más cercano** (distancia entre
   polígonos, reusar el `graph`/índice espacial simple por bbox) dentro de
   un radio configurable (default 500 m).
2. Si no hay ninguno: un **pseudo-edificio** en el punto representativo del
   radio (toda la población en un punto) con nota `LO-W002`.
3. Radio con población 0: sin asignación, sin nota.

### 5.5 Uber H3 y variables

- **Uber H3 (no confundir con el Hito H3 de actividades): descartable en
  este paso.** Solo era agregación/visualización en el prototipo; la
  localización MATSim trabaja edificio↔radio directamente. Queda como extra
  futuro para diagnósticos por celda. La agregación de atractores del Hito H3
  usa `shapely.strtree.STRtree`, no Uber H3.
- **Variables del censo** (opcional, segunda pasada): se reparten con el
  mismo peso que la población (`distribute_variables`), igual que el §6 del
  prototipo: sirve para llenar `age`/`sex`/`income` por edificio cuando el
  usuario no tiene microdatos y quiere atributos plausibles. Supuesto
  declarado: composición uniforme dentro del radio (ganancia de ubicación,
  no de composición).

CRS: la función asume metros y **no** transforma; el gate `CRS-001`/`CRS-002`
(comprobación de magnitud de coordenadas) corre en
`population_globfp_reproject.py` (fachada: `population_logic.py`)
antes de llamarla. Transformaciones reales vía backend `crs.py`; en H2b el
tile 3D-GloBFP se reproyecta en el worker (`reproject_globfp_records` usa
`OsrCrsBackend` con lock: seguro fuera del hilo GUI).

---

## 6. Actividades: OD y reglas fallback

### 6.1 Formato del archivo OD

CSV con dialecto del repo (detección `;`/`,` con BOM→Latin-1, UTF-8, coma
decimal, sin separadores de miles — misma política que counts, notas-f4).
Formato **largo** (uno por propósito o columna de propósito):

```csv
zona_origen;zona_destino;proposito;viajes
R0101;R0407;trabajo;312
R0101;R0203;educacion;58
```

- `zona_*` deben matchear `Radio.zone_id` (si no, error accionable, no
  ignora silenciosamente; se listan hasta 20 ids no encontrados).
- ENODAR 2008: su zonificación histórica no coincide 1:1 con radios 2022 →
  el módulo acepta una tabla de equivalencia opcional
  (`zona_od;zona_censo;factor`) y reparte la fila por `factor`. Sin tabla,
  matchea por id y advierte los restantes.
- Coordenada de destino: centroide (representative point) de la zona destino,
  salvo que existan POIs/facilities de empleo → punto del POI más cercano al
  hogar dentro de la zona (mejora rutas; parametrizable).

### 6.2 Fallback sin OD (o zona sin fila)

Modelo gravitatorio determinista: `T_ij ∝ A_j × f(d_ij)`, `f = exp(-d/d0)`
con `d0` default 5 km para trabajo y 2 km para educación (constant del
módulo), `A_j` = atracción por zona (puestos de trabajo/matrícula del
usuario); sin `A_j` → uniforme por zona. Semilla fija por defecto →
corridas reproducibles. Si una persona no debe viajar (desocupado, <edad
escolar): plan de actividad única `home` (válido: POP-006 no aplica porque
el plan no continúa).

**Atractores implementados (Hito H3):** `aggregate_attractor_weights` /
`aggregate_attractor_weights_with_report` (`activity_assignment.py`) agregan
features puntuales o poligonales por zona con `shapely` (STRtree + verificación
exacta, desempate por `zone_id` ascendente) y pesos `capacity → área × factor
de categoría → factor de categoría` (`DEFAULT_CATEGORY_WEIGHTS`). En el
pipeline, la capa de atractores pisa al campo `attractor_field` solo en las
zonas con features; las demás conservan población/campo por zona. La elección
gravitatoria se cachea por `(origen, propósito, d0)` (`GravityCache`, misma
aritmética y secuencia RNG que el cálculo por persona).

### 6.3 endTimes

- Salida del hogar: distribución paramétrica sembrada (picos 07:30/08:15);
  escolar antes.
- Duración de `work`/`educacion`: de `typicalDuration` del `config.xml`
  (misma lectura que `population_times._typical_durations` — nunca
  hardcodeada); `end_time` actividad primera = hora de salida.
- Legs con `dep_time` igual al `end_time` previo y sin `trav_time` (MATSim
  lo calcula al rutar) — POP-* no lo exigen.

---

## 7. Hitos priorizados

| # | Hito | Archivos | Test nuevo (pytest, sin PyQGIS) |
|---|---|---|---|
| H1 | **Escritor population_v6** (desbloquea ambos caminos, incl. conversor PS del doc previo) | `src/matsimkit/population_writer.py` | `tests/test_population_writer.py`: roundtrip con `population_rows_stream`; POP-001..006 en verde vía `validation.rules` sobre el archivo emitido; CRS declarado; compresión `.gz`; rechazo de plan inválido; determinismo byte a byte |
| H2 | **Localización radio→edificio** | `src/matsimkit/building_localization.py` (+ fixtures GeoJSON en `tests/fixtures/`) | `tests/test_building_localization.py`: conservación exacta por radio y total; `floors_of` (clamp 2,5, default 1, ≥3 pisos para >500 m²); reglas apto con/sin POIs; radio sin aptos → fallbacks 1/2 con notas; reproducibilidad `rng=None` |
| H3 | **Actividades (Hito H3; no Uber H3)** | `src/matsimkit/activity_assignment.py` | `tests/test_activity_assignment.py`: loader dialecto/esquema/ids faltantes; gravedad determinista; atractores por STRtree; `GravityCache` y streaming `iter_assign_destinations`; endTimes dentro de typicals del config; plan de actividad única para no-trabajadores |
| H4 | **IPU (camino B)** | `src/matsimkit/population_synth.py` | `tests/test_population_synth.py`: marginales dentro de tolerancia en fixture chico; conservación de `total_households` tras integerize; PS-E001/PS-W011; determinismo |
| H5 | **Pipeline + plugin** | `population_pipeline.py` (fachada `population_logic.py`), `population_actions.py`, `plugin_tasks.py` (worker puro), `mainPlugin.py` (registro) | `tests/test_population_logic.py` (validadores, settings); test del worker puro con estructuras en memoria (patrón de `test_toolchain_logic.py`) |
| H6 | **Processing** (opcional) | `processing_provider.py` | el algoritmo reusa H5; solo smoke si se hace |
| H7 | Camino A PopulationSim (opcional, fuera de este flujo) | `populationsim_io.py`, `populationsim_logic.py`, `populationsim_actions.py` | según fases PS-0..PS-3 del doc previo; comparte H1 |

Orden: H1 antes que H2/H4 porque ambos caminos desembocan en él y lo
necesitan para validar el contrato; H2 antes que H4 porque la localización
es el diferencial del flujo (y testeable sin semilla real). Cada hito es
independiente y verde por separado.

---

## 8. Riesgos y decisiones abiertas para el usuario

| # | Riesgo/decisión | Pregunta al usuario |
|---|---|---|
| R1 | **shapely como dep**: la localización no tiene fallback stdlib. Propongo extra `geo` + bootstrap del plugin, import perezoso con mensaje accionable. | ¿Aceptás `matsimkit[geo]` en el bootstrap del plugin, o preferís forzarla como dependencia core de matsimkit? |
| R2 | **Semilla**: sin microdatos (EPH/censo REDATAM), el IPU necesita semilla degenerada sintetizada desde los propios marginales → hogares tipológicos uniformes. | ¿Qué semilla real habrá (EPH por aglomerado, muestra censal)? ¿Se acepta la semilla sintética como default de primera versión? |
| R3 | **Alturas**: Overture `height` es ODbL (libre); GBA es CC BY-NC → uso no comercial. | Confirmar que el default es Overture y GBA queda opt-in con aviso de licencia. |
| R4 | **ENODAR 2008** vs radios 2022: zonificación distinta. | ¿Existe tabla de equivalencia zona_od→radio_2022, o arrancamos con el fallback gravitatorio? |
| R5 | **Atributos de persona**: income en pesos corrientes; edad/sexo por reparto uniforme del radio si no hay semilla (supuesto declarado del prototipo). | ¿Qué marginales INDEC (radio) están disponibles como tabla ya procesada? El catálogo de 98 variables del prototipo sugiere que casi todo se puede repartir. |
| R6 | **Jitter espacial** para no apilar personas en el mismo punto: 0,5 m default. | ¿Nivel de jitter aceptable / necesidad de conservar x,y exactos por edificio para calibración de counts? |
| R7 | **Planes de una sola cadena** (home→work→home): sin cadenas complejas ni modos de tránsito. | ¿Es suficiente para la primera versión, o se pide desde ya educación→otro eslabón intermedio? |
| R8 | **Escala**: partido grande (~660 k hab en el prototipo) → writer streaming obligatorio; IPU por radio escala bien, pero la localización con 400 k edificios necesita índice bbox, no R-tree de shapely `STRtree` está bien (shapely 2 lo trae). | Confirmar RAM objetivo (el worker corre dentro de QGIS). |
| R9 | **Licencia del resultado**: población generada hereda atribución Overture (ODbL) si se usan sus footprints. | ¿Se documenta la atribución en el reporte/export del plugin? |

---

## 9. Estado implementado y optimizaciones (0.11.x)

Los hitos H1–H5 están implementados en `src/matsimkit/` y el plugin. Decisiones
y cambios de rendimiento vigentes:

- **H2 (localización)**: `building_localization.py` con conservación exacta
  por radio, fallbacks LO-W001/LO-W002, aptitud `12–500 m²` (o `floors >= 3`),
  reglas POI y `allocate_households` por muestreo sistemático. Las métricas
  por edificio (`área`, `apto`) se cachean en un dict LOCAL a la corrida
  (`metrics_cache`, sin estado global de módulo) que `run_pipeline` comparte
  entre `classify_buildings` y `allocate_population` (una sola llamada a
  `sp.area` por edificio y corrida).
- **H2b (alturas 3D-GloBFP) CABLEADO**: `run_pipeline` llama
  `prepare_globfp_records` (lectura `read_globfp_shapefile` + reproyección
  `reproject_globfp_records`) y `apply_heights` **antes** de
  `classify_buildings`. El lector .dbf decodifica solo `height_field` y
  `bid_field`; `bbox_wgs84` descarta polígonos fuera del escenario antes de
  construir geometrías shapely; la construcción vectorizada de anillos se
  hace por lotes (un anillo corrupto aislado va a nota GH-W002, no invalida el
  tile); la reproyección bulk acumula vértices en chunks de ~50 000 por
  llamada a `transform_points` con salida idéntica; `apply_heights` calcula
  áreas de registros GloBFP solo para los candidatos de `hits`.
  `allocate_with_heights` queda **deprecada** (salta `classify_buildings` y
  la exclusión POI) sin cambios de comportamiento; el plugin no la usa.
- **H3 (actividades) con atractores**: `assign_destinations` y
  `iter_assign_destinations` (misma secuencia de hogares/personas, mismo
  consumo de RNG); `run_pipeline` escribe el population.xml en **streaming**
  desde `iter_assign_destinations` hacia `write_population` y acumula
  estadísticas al vuelo (misma salida y RNG que materializar la lista).
  `aggregate_attractor_weights` usa `STRtree` de shapely con verificación
  exacta y fallback lineal si no está disponible. `GravityCache` guarda solo
  `zones/cumsum/total/argmax/all_zero` (sin el atributo muerto `weights`).
- **H4 (IPU) implementado**: `population_synth.py` con semilla degenerada,
  raking dual de Newton, fallback IPF (incidencia hogar→celda precalculada
  fuera del bucle), integerización exacta y CSV canónico.
- **Pipeline y memoria**: bbox del escenario en WGS84 (`_scenario_bbox_wgs84`)
  = **radios ∪ edificios**: la unión de bbox se calcula en el CRS proyectado
  (una llamada a `sp.bounds` por geometría, sin transformar vértices) y solo
  ~20 puntos muestreados del perímetro del rectángulo (con margen del 1 %)
  se transforman a WGS84; se pasa a la lectura GloBFP; callbacks de
  progreso opcionales en `prepare_globfp_records` / `reproject_globfp_records`
  / `assign_destinations` (compatibles con `setProgress`, sin consumir RNG);
  liberación de referencias muertas (`buildings`, `enriched`, `records`,
  `synthetic`) tras cada etapa.
- **Consolidaciones**: normalización NFKD única en `matsimkit.textnorm`
  (`normalize_header`/`normalize_key`); `is_geographic_crs` y los EPSG
  conocidos viven en `matsimkit.crs` (re-export en `osm_import.py`);
  `plausible_wgs84` reemplaza `_coords_look_geographic` (equivalencia exacta
  en bordes inclusivos y NaN).

## 10. Validación censal (run Rosario 0.11.7 vs INDEC 2022)

Comparación de la salida sintética con los microdatos del Censo INDEC 2022
para el departamento Rosario (PERSONA, `cod_dep=084`):

| Métrica | Simulado (0.11.7) | Censo INDEC 2022 | Diferencia |
|---|---|---|---|
| Personas | 1,322,792 | 1,337,958 | −15,166 (−1.1 %) |
| Actividades `work` | 635,290 | ocupada = 642,072 (`PERSONA_CONDACT=1`) | −6,782 (−1.1 %) |
| Actividades `education` | 432,550 | asiste = 426,364 (`PERSONA_CONASI=1`) | +6,186 (+1.5 %) |

Modos simulados (referencia): car = 1,561,848 legs; walk = 573,832 legs;
planes con 5 actividades = 1,067,840.

**Nota metodológica.** Los marginales de PERSONA que consume el IPU son
**hogares con presencia** (incidencia binaria por hogar), NO conteos de
personas: en `radios_pure_v3` se usaron 246,699 hogares con al menos un
ocupado, 319,742 hogares con al menos un estudiante y 503,575 hogares
exactos. Por eso la comparación contra `ocupada`/`asiste` (conteos de
personas del censo) es una validación de ORDER DE MAGNITUD, no de igualdad:
una persona puede ser simultáneamente ocupada y estudiante, y el número de
personas con la condición difiere del número de hogares que la contienen.

**Conclusión.** Desviaciones de ±1.5 % en persons/work/education: sin sesgo
grave detectable; NO requiere cambios de código en `population_synth`.
