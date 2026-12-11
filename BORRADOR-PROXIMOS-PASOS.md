# 📝 Borrador — próximos pasos (sesión pendiente de retomar)

Estado (2026-12-11): **0.10.19 en `origin/main`** — entregados y verificados
los conteos v2 multi-modo (0.10.16), el RunDock tabificado (0.10.17), las
isócronas de accesibilidad con búsqueda robusta de capas (0.10.18), el
recableo manual de links (0.10.19), el selector de porcentaje de muestra
(1–100 %) que reemplaza el campo de «escala del simulado» en V/C y GEH, y la
exportación a PDF del reporte de calibración (layout QgsPrintLayout + QgsLayoutExporter).
Objetivo de fondo sigue siendo un «MobilityStudio» dentro de QGIS.

## Puntos siguientes (por prioridad)

1. **Journal completo de facilities (F5.2, Camino 2)**
   - DECISIÓN 2026-12-11 (ver `BACKLOG.md`): las facilities pasan a
     journalizarse en profundidad (altas/bajas/movimiento + undo R0) y la
     capa «MATSim facilities» entra al flujo de «Registrar ediciones de
     red». Se descartó el atajo del exportador sin journal. Postergado
     explícitamente hasta cerrar el ciclo actual y que el plugin esté
     estable.
2. **Load Demo District (Cargar escenario de prueba)**
   - Botón que cargue el escenario `equil` (o uno propio preempaquetado) para
     probar el flujo completo sin buscar archivos en disco. Sigue sin código
     en el plugin; es el siguiente ítem de UX.
3. **Asignación estática (F4.4)**
   - Módulo rápido de flujos sin lanzar la simulación completa; sigue
     pendiente (`docs/notas-f4.md`).
4. **Recableo manual: validación en vivo**
   - El recableo (0.10.19) está cubierto por tests (núcleo + wiring); falta
     la pasada manual con QGIS abierto (clic en link → clic en nodo destino,
     undo, facilities referenciadas).

## Notas de contexto

- **Eqasim queda como proyecto separado** (ver ROADMAP.md): generador de
  escenarios base fuera de alcance para este plugin; nada de la publicación
  depende de él.
- El resto de deuda técnica consolidada: `BACKLOG.md`.
- Siguiente acción de publicación (usuario): empaquetar el ZIP de `dist/`
  (`qgis2matsim-0.10.19.zip` ya generado y verificado) y subirlo a
  <https://plugins.qgis.org> (metadatos, capturas, revisión del repositorio).
