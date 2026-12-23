# 🚀 Roadmap V2 - Mejoras y Funcionalidades Futuras

Este documento registra ideas, mejoras de UX y funcionalidades avanzadas inspiradas en herramientas como MobilityStudio, 02Route 3D y 02TODLab, para ser implementadas una vez que el núcleo (Fases 1-4) esté 100% validado.

## 🤖 0. Asistente IA dentro del plugin (idea, 2026-12-16, usuario)
- [ ] **Chat para operar el plugin vía IA**: un panel de chat que ejecute las
  acciones (importar, editar, calibrar, simular) a partir de instrucciones en
  lenguaje natural. Requiere pensar el modelo de herramientas expuestas
  (las acciones del plugin como funciones invocables) y el backend (local
  vs. API). Queda como línea de exploración futura; nada de la publicación
  depende de esto.

## 🏗️ 1. Integración con Eqasim (Generación de Modelos)
- [ ] **Generador de Escenario Base**: Un botón en QGIS que ejecute el pipeline de Eqasim (Python) para generar `network.xml`, `population.xml` y `facilities.xml` a partir de datos de censo, matrices OD y uso de suelo.

## 🎨 2. Mejoras de Interfaz y UX (Inspirado en 02TODLab)
- [x] **Load Demo District (Cargar Escenario de Prueba)**: el menú «Datos → Cargar escenario de demostración…» carga el escenario `demo_berlin/` incluido con el plugin (equil trasladado a Berlín: red 15/23, población 100 agentes, conteos de 24 h y vehicles; ~96 KB, viaja en el ZIP). Flujo completo verificado: importar → cargar conteos → validar (solo findings `info`) → simular (exit 0) → cargar resultados → «Ver Calibración» (los 5 links con GEH < 5, con la muestra al 100 %).
- [x] **Proveedor de Processing**: Registrar las funciones clave (Importar, Exportar, Validar, Comparar escenarios A vs B) como algoritmos en la Caja de Herramientas de QGIS (`plugin/qgis2matsim/processing_provider.py`), para que usuarios avanzados puedan usarlas en scripts o en el Modelador Gráfico.
- [x] **Generador de Reportes HTML**: Un botón para exportar un informe de calibración autocontenido (HTML) con tablas de GEH, gráficos de barras (observado vs simulado) y capturas del mapa (`plugin/qgis2matsim/report_logic.py`, `reporte de calibración`).

## 📊 3. Análisis y Calibración Avanzada
- [x] **Asignación Estática de Flujos (F4.4)**: «Asignación estática…» en el
  menú «Análisis»: carga rápida de red SIN simulación MATSim completa. Motor
  aequilibrae 2.0 (`matsimkit[assign]`) lanzado por subproceso (`python -m
  matsimkit.cli assign`, nunca importado dentro del proceso de QGIS: exige
  py ≥3.11/pandas ≥3). Diálogo con fuente de red (capa de sesión o
  GPKG/XML), CSV de OD, propósito, algoritmo (AoN/BPR+MSA/FW/BFW),
  iteraciones, cores, salida e intérprete Python configurable. Resultado:
  capa «Cargas estáticas» (link, vol_car, forma compatible con la
  calibración existente) y resumen en la barra. Verificado en vivo vía MCP
  (QGIS 3.44.7, demo Berlín: 23 links, demanda 2800, BPR+MSA con venv).
  Limitación v1 declarada: zonas = ids numéricos de nodo, propósito trabajo.
- [x] **Análisis de Cobertura de TP (idea PTV Lines)**: «Cobertura de TP…» en el menú «Análisis»: buffer 400/500 m sobre las líneas de transporte del proyecto intersectado con la capa de población (p. ej. radios/AGEBs con POBTOT), reparto proporcional al área, resultado por línea + agregado (unión de buffers, sin doble conteo) en la capa «Cobertura TP» y resumen en la barra de mensajes. Lógica pura con shapely (`tp_coverage_logic.py`); el cálculo corre en `QgsTask`. Verificado en vivo con el proyecto PTV Lines Aguascalientes (3 líneas × 11.632 AGEBs, EPSG:6362): L1 @400 m = 17.262 / @500 m = 23.209, consistente con el contraste SQL espacial (17.266 / 23.214) y con el valor manual del usuario (16.075 con su método).
- [x] **Mapa de Calor de GEH**: además del mapa de calor por reglas, al pasar el ratón por un link calibrado el canvas muestra el Map Tip nativo de QGIS con GEH, volumen simulado y observado (los mismos valores que la tabla «Calibración GEH»; links sin GEH muestran «—»). Lógica pura en `counts_logic.geh_map_tip_expression`, wiring en `counts_layers.enable_geh_map_tips` (se activa con el estilo GEH y «Restaurar» lo apaga).
- [x] **Editor de Atributos en Mapa**: Edición de capacidad/velocidad/modos de un link reflejada en el XML al exportar. NOTA: se entrega vía sesión de edición + «Quick Adjust» (tabla 24 h, `panel_quick_adjust.py`), no con doble clic sobre el mapa.
- [x] **Integración con SimWrapper**: Generación automática de los archivos `viz-*.yaml` tras la simulación (red verificada; los paneles de trips/events dependen de los CSV que produce el contrib de SimWrapper) y servidor HTTP local verificado contra el cliente real simwrapper.app.

## 🌐 4. Extensiones de Simulación
- [x] **Soporte para Transporte Público**: Un editor visual para el archivo `transitSchedule.xml` (paradas, líneas y frecuencias) con export del schedule y merge al exportar (`plugin/qgis2matsim/transit_actions.py`).
- [x] **Changesets (Escenarios What-If)**: Guardar "estados" de edición (ej. "Base" vs "Con nueva línea de bus") y comparar resultados, vía el algoritmo Processing «Comparar escenarios A vs B» (`plugin/qgis2matsim/changesets_actions.py`, `compare_logic.py`).
- [ ] **Generación de Isochronas**: Calcular áreas de accesibilidad a partir de los resultados de MATSim.

## 🎨 6. Simbología y Visualización Avanzada (F5.6)
- [x] **Clasificación LOS (Levels of Service) para V/C**: Reemplazar la simbología actual de 3 colores (verde/amarillo/rojo) por la clasificación estándar de Niveles de Servicio (LOS) de la Highway Capacity Manual:
  - A: < 0.4 (Verde oscuro)
  - B: 0.4 - 0.6 (Verde claro)
  - C: 0.6 - 0.7 (Amarillo)
  - D: 0.7 - 0.9 (Naranja)
  - E: 0.9 - 1.0 (Rojo)
  - F: > 1.0 (Rojo oscuro)
- [x] **Campo LOS en tabla de atributos**: Que la tabla de atributos muestre la letra del LOS correspondiente (A-F) junto al valor V/C numérico (campos virtuales y campos materializados de la red, vía `vc_logic.py`/`symbology.py`).

## 🔧 5. Infraestructura y Sostenibilidad
- [ ] **Sincronización Multiplataforma**: Asegurar que los comandos de instalación de `matsimkit` (pip install) funcionen correctamente en Windows, Linux y macOS sin mensajes hardcodeados.
- [ ] **Tests de CI en GitHub Actions**: Existe el workflow (`.github/workflows/ci.yml`: core, accel y lógica del plugin sin QGIS) y queda en verde; lo pendiente es que las suites que exigen PyQGIS (p. ej. `test_counts_layers.py`) puedan correr en headless.