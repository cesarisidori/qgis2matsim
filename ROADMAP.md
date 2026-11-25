VERSION F4 — 0.9.8 (MVP closed)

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

## 🟡 Fase 2: Mejoras de Usabilidad y Análisis (Planificada)

- [ ] **F5.6 — Simbología LOS A–F por HCM 6th ed.**: renderer basado en `capacity`, `freespeed`, `permlanes` y volúmenes simulados (`output_links.csv`) para clasificar links en Level of Service A (flujo libre) a F (congestión severa). Requiere regla de clasificación configurable (HCM 2010/6th) y estilo QGIS (categorizado/graduado) reutilizable.
- [ ] **Editor de Transporte Público**: Gestión visual de paradas y líneas de `transitSchedule.xml`.
- [ ] **Changesets**: Guardar "estados" de edición (ej. "Escenario Base" vs "Con nueva línea de bus") para comparar.

## 🔵 Fase 3: Eqasim (Proyecto Externo)

La generación de escenarios base (red + población + facilities a partir de censo, matrices OD y uso de suelo) no es una fase de este roadmap: **Eqasim es un módulo externo** (pipeline Python independiente de matsimkit y del plugin) que exige insumos que QGIS2MATSim ni produce ni transforma — datos de censo, matrices origen-destino y capas de uso de suelo por su lado.

Se abordará como **proyecto separado**: su propio repositorio, sus propias dependencias y su propio ciclo de datos. La integración con este plugin, si llega, sería puntual y por el lado del consumidor: QGIS2MATSim importa y valida los XML que Eqasim genere (`matsimkit doctor --eqasim-dir` ya sabe localizarlo), nunca al revés.

Nada de la Fase 2 ni de la publicación del plugin depende de Eqasim.

## 💡 Ideas Sueltas / Mejoras Futuras

- [x] **Streaming de población**: parseo persona-a-persona sin retener el `MiniTree` completo (`xmlmini.iter_subtrees` + `readers.population_rows_stream`, auto >50 MB descomprimidos): el pico medido es O(persona + lote) en vez de ×13 el XML. Ver `docs/notas-f1.md` y `tests/test_stream_population.py`.
- [ ] **Asignación Estática**: Módulo rápido para estimar flujos sin lanzar la simulación completa de MATSim (movida de F4 al cerrarse la fase).
- [ ] Descompresión automática de archivos `.zst` generados por MATSim para compatibilidad con herramientas antiguas.
- [x] Generación automática de archivos `viz-*.yaml` para SimWrapper tras la simulación (mínimo verificado: red; los paneles de trips/events dependen de los CSV que produce el contrib de SimWrapper).
- [ ] Soporte para diferentes versiones del DTD de MATSim (v4, v5).