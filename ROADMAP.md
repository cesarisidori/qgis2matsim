VERSION 0.10.15 — Hitos 1–5 entregados; Fase 2 entregada; siguiente: publicación

# 🗺️ Roadmap y Backlog de QGIS2MATSim

Este documento registra las funcionalidades planificadas y las ideas para convertir QGIS2MATSim en una alternativa open-source a herramientas como MobilityStudio o Tramola.

## ✅ Fase 1: MVP (Completado — 0.9.8)

**Entregado**: núcleo `matsimkit` (lectura/escritura/validación XML MATSim), importación/exportación a GeoPackage, panel de validación SARIF, waivers, configuración motor Java, ejecución de simulación (QgsTask + QProcess), carga automática de resultados (`output_network.xml`, `output_links.csv`, `output_trips.xml`), calibración (conteos, GEH, mapa de calor), reporte de calibración HTML, edición gráfica (registrar/deshacer/rehacer, autollenado, split link atómico), empaquetado ZIP para distribución.

| hito | versión |
|---|---|
| Núcleo matsimkit + GPKG | 0.2.0–0.3.0 |
| Panel validación + SARIF + waivers | 0.4.0 |
| Motor Java + Ejecución simulación | 0.5.0 |
| Post-proceso + viz-links + auto-carga resultados | 0.5.1 / 0.9.7 |
| Calibración (conteos + GEH + mapa calor) | 0.6.0 |
| Reporte calibración HTML | 0.7.0 |
| Edición gráfica (R2 + undo/redo + altas + split) | 0.8.0–0.9.6 |
| CSV/simbología fixes + streaming población | 0.9.8 |

## ✅ Fase 2: Mejoras de Usabilidad y Análisis (Entregada — 0.9.8)

Los tres ítems planificados quedaron entregados de facto durante los Hitos 1–4 (dictamen del Revisor aprobado, 2026-12-02) y las sesiones posteriores:

- [x] **F5.6 — Simbología LOS A–F por HCM 6th ed.**: `vc_logic.py` concentra la fórmula V/C (fuente horaria y diaria con k_factor, flowCapacityFactor, capperiod), los umbrales HCM en `LOS_THRESHOLDS` (única fuente) y `los_class` con desborde «F»; los estilos QGIS viven en `symbology.py` y se aplican tanto a campos virtuales de tabla como a los campos materializados de la red.
- [x] **Editor de Transporte Público**: gestión visual de paradas y líneas de `transitSchedule.xml` (`editor de transporte público` con `route_between_stops`/`make_departures` y **export de transitSchedule.xml**; merge de transit al exportar).
- [x] **Changesets**: estados de edición guardados por variante («Escenario Base» vs «Con nueva línea de bus»), comparación vía algoritmo Processing «Comparar escenarios A vs B».

Complementos entregados en la misma fase (fuera del plan original): servidor HTTP local para SimWrapper (verificado contra el cliente real simwrapper.app), viz/dashboard YAML, Quick Adjust v2 (permlanes/modes, tabla 24h), scatter R²/%RMSE en el reporte, `move_node`/`add_bidirectional_link`/`reverse_link` con undo R0, menú MATSim propio de primer nivel en la barra.

## ✅ Hitos de calidad (dictamen del Revisor — aprobados)

| hito | alcance | estado |
|---|---|---|
| Hito 1 | correctitud/memoria (delete_node cascade + undo R0, export verbatim, V/C-LOS en `vc_logic.py`, streaming de población) | ✅ Aprobado |
| Hito 2 | refactor/rendimiento (fachadas `layers.py`/`run_logic.py`/`session.py`, `executemany` 10k links < 0.5 s, `QgsSpatialIndex`, workers sin `QgsVectorLayer`) | ✅ Aprobado |
| Hito 3 | SimWrapper/edición/transit (servidor HTTP, viz yaml, Quick Adjust v2, editor TP + export, changesets, comparar A vs B) | ✅ Aprobado |
| Hito 4 | split de archivos grandes (`journal.py` 1216→88 líneas; `network_edits.py` y `panel_quick_adjust.py` bajo el tope ~700) | ✅ Committeado |
| Hito 5 | split de `session.py` → `session_gpkg.py` (materialización GPKG + streaming de población), cierra la deuda N12 del dictamen | ✅ 0.9.9 |

## 🟡 Próximo hito: publicación en el repositorio de QGIS

- [ ] **Publicar el plugin en plugins.qgis.org**: metadata completa (icono, about, homepage, tracker), capturas de pantalla, revisión del repositorio, tags de release alineados con el ZIP de `dist/`.
- [ ] Deuda técnica restante antes de la publicación: `panel_quick_adjust.py` al límite de ~700 líneas (699); deuda menor N5/N6/N8/N9/N11 del dictamen del Hito 2. (Resuelto en 0.11.20: merge de transit actualiza líneas/rutas/paradas existentes con autoría del editor).
- [ ] CI verde estable con `zstandard` declarado en el extra `dev` (tests `.zst` condicionales al backend).

## 🔵 Eqasim (Proyecto futuro separado)

La generación de escenarios base (red + población + facilities a partir de censo, matrices OD y uso de suelo) **no es una fase de este roadmap: Eqasim es un módulo externo** (pipeline Python independiente de matsimkit y del plugin) que exige insumos que QGIS2MATSim ni produce ni transforma — datos de censo, matrices origen-destino y capas de uso de suelo por su lado.

Se abordará como **proyecto separado**: su propio repositorio, sus propias dependencias y su propio ciclo de datos. La integración con este plugin, si llega, sería puntual y por el lado del consumidor: QGIS2MATSim importa y valida los XML que Eqasim genere (`matsimkit doctor --eqasim-dir` ya sabe localizarlo), nunca al revés.

Nada de la publicación del plugin depende de Eqasim.

## 💡 Ideas Sueltas / Mejoras Futuras

- [x] **Streaming de población**: parseo persona-a-persona sin retener el `MiniTree` completo (`xmlmini.iter_subtrees` + `readers.population_rows_stream`, auto >50 MB descomprimidos): el pico medido es O(persona + lote) en vez de ×13 el XML. Ver `docs/notas-f1.md` y `tests/test_stream_population.py`.
- [ ] Descompresión automática de archivos `.zst` generados por MATSim para compatibilidad con herramientas antiguas. **Estado actual**: la descompresión `.zst` ya está implementada (`matsimkit.compress.open_binary`, requiere `zstandard` instalado, aviso y omisión si falta); lo pendiente es solo documentarlo como requisito del paquete.
- [x] Generación automática de archivos `viz-*.yaml` para SimWrapper tras la simulación (mínimo verificado: red; los paneles de trips/events dependen de los CSV que produce el contrib de SimWrapper).
- [ ] Soporte para diferentes versiones del DTD de MATSim (v4, v5).
