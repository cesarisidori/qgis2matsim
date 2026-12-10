# 📝 Borrador — próximos pasos (sesión pendiente de retomar)

Estado (2026-12): **0.10.15 en `origin/main`** — entregados y verificados el
editor de transporte público (F5.3), los changesets con comparación A vs B
(F5.4) y la carga automática de resultados como capas (F3.3): el editor TP
edita paradas/líneas de `transitSchedule.xml` y exporta el schedule con merge
(`plugin/qgis2matsim/transit_actions.py`, `plugin_tests/test_transit_actions.py`);
los changesets guardan variantes por grupo del journal y el algoritmo
Processing «Comparar escenarios A vs B» las contrasta
(`changesets_actions.py`, `compare_logic.py`, `processing_provider.py`); tras
cada corrida se detectan `output_network`/`output_trips` y se cargan como
capas (`run_logic.find_output_network`, `plugin_tests/test_load_results.py`).
Objetivo de fondo sigue siendo un «MobilityStudio» dentro de QGIS.

## Puntos siguientes (por prioridad)

1. **Conteos v2 multi-modo** (en curso)
   - Hoy una estación con volúmenes de varios modos se reduce a uno
     (`PREFERRED_MODES`: `car` > `any_vehicle` > primero, en
     `matsimkit/counts.py`). La corrección está en marcha: comparar contra
     `output_links.csv` por modo ya existe (`calibration.py`,
     `compare_logic.py`); falta que la reducción del grupo de volúmenes
     respete el modo en vez de descartar los demás.

2. **Load Demo District (Cargar escenario de prueba)** (en curso)
   - Botón que cargue el escenario `equil` (o uno propio preempaquetado) para
     probar el flujo completo sin buscar archivos en disco. Sin código aún en
     el plugin; es el siguiente ítem de UX.

3. **Generación de isochronas**
   - Calcular áreas de accesibilidad a partir de los resultados de MATSim
     (red + tiempos de viaje). Sin implementación; requiere decidir el motor
     (grafo propio de `matsimkit/graph.py` vs. herramienta externa).

4. **Asignación estática (F4.4)**
   - Módulo rápido de flujos sin lanzar la simulación completa; sigue
     pendiente (`docs/notas-f4.md`).

## Notas de contexto

- **Eqasim queda como proyecto separado** (ver ROADMAP.md): generador de
  escenarios base fuera de alcance para este plugin; nada de la publicación
  depende de él.
- El resto de deuda técnica consolidada: `BACKLOG.md`.
- Siguiente acción de publicación (usuario): empaquetar el ZIP de `dist/` y
  subirlo a <https://plugins.qgis.org> (metadatos, capturas, revisión del
  repositorio).
