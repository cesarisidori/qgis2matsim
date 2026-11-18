# 📝 Borrador — próximos pasos (sesión pendiente de retomar)

Estado al cierre (2026-11-18): **0.8.0 en `origin/main`** (F5.2 edición gráfica
incluida), `dist/qgis2matsim-0.8.0.zip` verificado (41 archivos, sha256
`5eda55365205da75042510ec37c06e7224a05fca123e364eebee53626eb07a37`), suites
en verde (277 núcleo / 343 plugin). Objetivo de fondo: un «MobilityStudio»
dentro de QGIS.

## Puntos siguientes (por prioridad)

1. **Undo/redo del journal + `permlanes`** (cierra F5.2 del todo)
   - Acción «Deshacer ediciones»: revertir por `group_id` usando los
     `before/after` que `mk_journal` ya guarda por operación.
   - Añadir columna `permlanes` a `mk_links` (cambio en `network_rows` +
     esquema C3) para editar carriles desde la tabla.
   - Detalle y riesgos en `BACKLOG.md` → «Edición de red (F5.2)».

2. **Editor de Transporte Público** (F5.3)
   - Gestión visual de paradas/líneas de `transitSchedule.xml`.
   - La base ya existe: `TransitScheduleDoc` es editable vía journal y
     `edit_session` se generaliza pasando los formats que toca.

3. **Changesets** (F5.4)
   - Guardar «estados» de edición («Base» vs «Con nueva línea de bus») y
     comparar resultados entre corridas; natural sobre el journal.

4. **F3.3 — resultados como capas**
   - Carga automática de `output_network`/`output_trips` tras la corrida;
   - lado «análisis» del studio (QGIS ya pinta bien los volúmenes).

5. **Publicación de la 0.8.0** (acción del usuario)
   - Subir `dist/qgis2matsim-0.8.0.zip` a <https://plugins.qgis.org> con el
     OSGeo ID; queda pendiente de aprobación del staff.
   - Checklist completa en `docs/checklist-publicacion.md` (§9 ya verificada).

## Notas de contexto

- Eqasim queda como **proyecto separado** (ver ROADMAP.md); nada del plugin
  depende de él.
- El resto de deuda técnica consolidada: `BACKLOG.md`.
- Flujo F5.2 para probar a mano: importar escenario → capa «MATSim links» →
  «Conmutar edición» → cambiar `capacity` → «Registrar ediciones de red» →
  exportar: el XML lleva solo ese cambio (R2).
