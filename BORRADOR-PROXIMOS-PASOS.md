# 📝 Borrador — próximos pasos (sesión pendiente de retomar)

Estado (2026-11-19): **0.9.3 en `origin/main`** — el límite de altas del journal quedó resuelto (dibujar nodos/links → «Registrar ediciones de red» → export los añade al XML; undo/redo incluidos). El
punto 1 original (undo/redo del journal + `permlanes`) quedó entregado en
0.9.0 y F5.2 está completa con altas de red (0.9.3). Objetivo de fondo: un «MobilityStudio»
dentro de QGIS.

## Puntos siguientes (por prioridad)

1. **Editor de Transporte Público** (F5.3)
   - Gestión visual de paradas/líneas de `transitSchedule.xml`.
   - La base ya existe: `TransitScheduleDoc` es editable vía journal y
     `edit_session` se generaliza pasando los formats que toca.

2. **Changesets** (F5.4)
   - Guardar «estados» de edición («Base» vs «Con nueva línea de bus») y
     comparar resultados entre corridas; natural sobre el journal.

3. **F3.3 — resultados como capas**
   - Carga automática de `output_network`/`output_trips` tras la corrida;
   - lado «análisis» del studio (QGIS ya pinta bien los volúmenes).

4. **Publicación de la 0.9.0** (acción del usuario)
   - Empaquetar `dist/qgis2matsim-0.9.0.zip` (§9 del checklist) y subirlo a
     <https://plugins.qgis.org> con el OSGeo ID; queda pendiente de
     aprobación del staff.

## Notas de contexto

- Eqasim queda como **proyecto separado** (ver ROADMAP.md); nada del plugin
  depende de él.
- El resto de deuda técnica consolidada: `BACKLOG.md`.
- Flujo F5.2 para probar a mano: importar escenario → capa «MATSim links» →
  «Conmutar edición» → cambiar `capacity` → «Registrar ediciones de red» → «Deshacer/Rehacer ediciones de red» →
  exportar: el XML lleva solo ese cambio (R2).
