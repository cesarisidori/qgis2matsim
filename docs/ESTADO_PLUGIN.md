# Estado del Plugin QGIS2MATSim (`0.11.20`)

Documento único de referencia sobre el estado actual de **QGIS2MATSim** y su núcleo **`matsimkit`**: qué puede hacer hoy, qué limitaciones conocidas tiene, qué falta por hacer y cuál es el estado de release.

---

## 1. Resumen ejecutivo y estado de release

| Concepto | Estado |
|---|---|
| **Versión del plugin** | `0.11.20` (`plugin/qgis2matsim/metadata.txt`) |
| **Versión del núcleo (`matsimkit`)** | `0.2.3` (`pyproject.toml`) |
| **Compatibilidad** | QGIS ≥ `3.28` (`qgisMaximumVersion=4.99`), Python ≥ `3.10` |
| **Suites de tests** | Núcleo `tests`: **1086 passed, 2 skipped** · Plugin `plugin_tests`: **1153 passed, 2 skipped** |
| **Paquete ZIP** | `dist/qgis2matsim-0.11.20.zip` (131 archivos, verificado con `package_plugin.py --check` y `verify_plugin_zip.py`) |
| **Publicación (`plugins.qgis.org` / PyPI)** | **Aplazada** hasta orden explícita |

### Qué viaja en el ZIP
- `plugin/qgis2matsim/` (código PyQGIS, iconos, `demo_berlin/`, `metadata.txt`, licencias GPL-2.0-or-later y `LICENSE-MIT-matsimkit.txt`).
- `src/matsimkit/` (núcleo Python puro MIT, empaquetado dentro del plugin para funcionar sin instalación externa).

---

## 2. Qué puede hacer hoy (capacidades verificadas)

### 2.1 Importación, GeoPackage y Round-Trip (R0 / R1 / R2)
- **Importar escenarios MATSim** (`Scenario.load`, diálogo «Importar MATSim…» o «Cargar escenario de demostración…») a un GeoPackage de sesión (`mk_nodes`, `mk_links`, `mk_facilities`, `mk_stops`, `mk_transit_*`, `mk_persons`, `mk_plans`, `mk_activities`, `mk_legs`, `mk_config_modules`, `mk_findings`, `mk_journal`, `mk_scenario_meta`).
- **Compresión transparente**: lectura/escritura `.gz`, `.bz2` y `.zst` (requiere `zstandard`).
- **Streaming de población**: archivos `population.xml` >50 MB descomprimidos se procesan persona a persona (`xmlmini.iter_subtrees` + `readers.population_rows_stream`) con pico de memoria $O(\text{lote})$, sin construir el árbol completo en RAM.
- **Round-trip R0/R1/R2**:
  - **R0**: export sin ediciones = bytes idénticos al original (salvo enriquecimiento intencional de `config.xml`).
  - **R1**: con ediciones, MATSim parsea sin warnings nuevos.
  - **R2**: diff canónico = solo los cambios journalizados.
  - **Guardia CRS-001**: export bloqueado hasta confirmar el CRS del escenario.
- **Modo proyecto persistente**: «Nuevo proyecto…» y «Abrir proyecto…» (`project.json` + GPKG).

### 2.2 Validación SARIF y Waivers
- Reglas **NET-001..008, FAC-001..005, CFG-001..005, GEN-001..002, CRS-001..002, POP-001..007, PT-001..006**.
- Panel de validación con tabla de findings, severidades y **waivers** configurables en `matsimkit.rules.json` (compartido con la CLI).
- La validación es informativa (no bloquea export ni simulación, salvo CRS-001).

### 2.3 Edición gráfica de red y facilities
- **Journal completo con Undo / Redo (R0)** y replay al exportar:
  - Edición de atributos y geometría en `mk_links`, `mk_nodes` y **facilities** (Camino 2, incluyendo múltiples rondas sobre facilities creadas en el journal).
  - Herramientas en canvas: mover nodo (`move_node`), añadir link bidireccional (`add_bidirectional_link`), invertir link (`reverse_link`), dividir link atómicamente (`split_link`), **recableo manual de extremos (`reconnect_link`, F5.2)**, edición masiva de atributos.
  - Autollenado de campos obligatorios y guardia de commit en capas de sesión.
- **Changesets**: guardar variantes de edición y comparar escenarios A vs B vía algoritmo de Processing.

### 2.4 Transporte Público (Editor TP)
- **Dock de Transporte Público**: gestión visual de paradas (`mk_stops`), rutas sobre la red (`transit_panel.py`), perfiles de paradas (`routeProfile` con `arrivalOffset` en la última parada) y bandas de salidas (`mk_departures`).
- **Export y Merge (`0.11.20`)**:
  - Creación de `transitSchedule.xml` desde cero si el proyecto no tenía schedule.
  - **Actualización de existentes**: rutas con autoría del editor (`attrs_json.route_profile`) se actualizan *in-place* al exportar (modo, `routeProfile`, `route`, `departures` incluidas altas, cambios y bajas), así como `name`/`<attributes>` de la `transitLine` y atributos de `mk_stops` (`x`/`y`/`name`/`linkRefId`/`isBlocking`).
  - Rutas importadas sin `route_profile` quedan intactas (solo añade salidas ausentes).
  - Validado en vivo con `TransitScheduleValidator` de MATSim 2026.0 («Schedule appears valid!») y simulación `useTransit=true`.

### 2.5 Simulación MATSim y SimWrapper
- **Ejecución de simulación** por subproceso (`QgsTask` + `QProcess`, sin bloquear la GUI) con configuración de JVM/JAR/memoria.
- **Auto-carga de resultados**: `output_network.xml`, `output_links.csv`, `output_trips.xml`.
- **SimWrapper**: servidor HTTP local de solo lectura (puertos `8000–8048`) y generación de archivos `viz-*.yaml` / dashboard.

### 2.6 Resultados, Calibración y Reportes
- **Conteos y Calibración**: soporte `counts.xml` v1/v2 horario (1..24 y 0..23 sin aplanar) y CSV con detección de dialecto (`;`/`,` Windows en español). Cálculo de **GEH** (horario/diario), **hover de GEH** en canvas, escala de muestra persistida.
- **V/C y LOS A–F (HCM 6th ed.)**: fórmula unificada en `vc_logic.py` (base diaria con `k_factor`, `flowCapacityFactor`, `capperiod`, `sample_scale`, o base horaria directa) y simbología en `symbology.py`.
- **Ajuste Rápido (Quick Adjust v2)**: edición rápida de `permlanes`/`modes`, tabla 24 h y enlace con calibración.
- **Reporte de calibración**: exportación HTML/PDF con scatter $R^2$ / %RMSE.

### 2.7 Análisis espacial y de transporte
- **Isócronas** (`Calcular Isócrona…`): accesibilidad por modo (`car`, `bike`, `walk`) desde nodo origen con corte en minutos (`5–120`); genera capa de puntos alcanzables y polígono convexo en memoria (verificado en vivo).
- **Cobertura de TP** (`Cobertura de TP…`): población servida por línea y en agregado mediante buffers sobre CRS proyectado (`pob_servida`).
- **Asignación estática rápida (F4.4)** (`Asignación estática…`): asignación AoN / BPR+MSA / Frank-Wolfe / BFW con `aequilibrae` lanzado por subproceso en venv (`matsimkit[assign]`), cargando capa «Cargas estáticas» (`link, vol_car`) sin necesidad de correr MATSim.

### 2.8 Población híbrida, OSM y Ecosistema
- **Generador propio de población híbrida**: flujo H2b → H2 → IPU → hogares → H3 → H1 (`population.xml.gz` + `population_report.txt`), con soporte de matriz OD externa (validado en Baviera con 105 Gemeinden y 826.023 edificios).
- **Lanzador externo Eqasim**: ejecución de pipeline externo (`Lanzar pipeline Eqasim (externo)…`) independiente del flujo propio.
- **Asistente de entorno**: `matsimkit doctor` e instalación asistida.

---

## 3. Qué NO puede hacer / Limitaciones conocidas

- **Sesgo estructural del generador de población sin datos finos**: en el piloto de Baviera (zonas Gemeinde de ~20 km y sin matriz OD / modos `pt`/`bike`), el modelo gravitario produjo 99,8 % `car` vs 29 % MIV en MiD y mediana de 15,4 km vs 7,8 km. El mecanismo de matriz OD externa ya está verificado, pero requiere insumos OD y zonificación fina del usuario.
- **Cadenas de actividad limitadas**: el generador propio cubre patrones básicos (p. ej. `home-work-home`); no reemplaza un modelo completo basado en actividades.
- **Asignación estática v1 (F4.4)**: asigna demanda entre **ids numéricos de nodo** de la red, no entre polígonos/zonas TAZ directamente.
- **Caveats del JAR de MATSim (shaded vs completo)**:
  - Un `population.xml` con atributo de CRS puede fallar al importarse/ejecutarse con un JAR *shaded* sin base EPSG completa; el JAR oficial de MATSim con GeoTools EPSG completo lo resuelve.
- **Residuales del merge de transit (`0.11.20`)**:
  - Los `<attributes>` XML de una ruta importada que no están representados en el GPKG se pierden si esa ruta se edita posteriormente en el panel.
  - Un `Scenario.export` manual **sin** conexión GPKG (`conn=None`) no fusiona las tablas de transit del GPKG.
- **Sin soporte GTFS nativo**: no importa feeds GTFS directamente a `transitSchedule.xml` (requiere conversión previa o edición manual en el panel).
- **Deuda técnica menor de código**: `panel_quick_adjust.py` está en el límite de ~700 líneas (699); ítems menores N5/N6/N8/N9/N11 del dictamen del Hito 2.

---

## 4. Qué falta hacer (pendientes reales)

| Ítem | Estado / Bloqueo |
|---|---|
| **Publicación en `plugins.qgis.org` y PyPI** | **Aplazada** hasta orden explícita del usuario |
| **Re-corrida piloto Baviera con Pendlerstatistik 2022** | **Bloqueada por datos**: los assets están en Windows (`C:\Cesar\…\bavaria_validation\`), no en el entorno Linux actual |
| **Ítems de deuda menor (`panel_quick_adjust.py` split, N5/N6/N8/N9/N11)** | Pendiente antes de publicación |
| **CI con `zstandard` en extra `dev`** | Documentado en `ROADMAP.md` (tests `.zst` condicionales al backend) |
| **Soporte GTFS real** | Pendiente (no implementado) |
| **Evaluación ActivitySim / integración avanzada aequilibrae** | Pendiente de evaluación |
| **Integración SUMO** | Largo plazo |
| **Ítems 1.8 / 2.5 / 3.6 / 6.2** | Pendientes de informe externo |
