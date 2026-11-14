VERSION F3.1

# 🗺️ Roadmap y Backlog de QGIS2MATSim

Este documento registra las funcionalidades planificadas y las ideas para convertir QGIS2MATSim en una alternativa open-source a herramientas como MobilityStudio o Tramola.

## 🟢 Fase 1: Núcleo (Completado ✅)
- [x] Motor de lectura/escritura de XML de MATSim (`matsimkit`).
- [x] Validación de escenarios con reglas (findings).
- [x] Exportación a GeoPackage (GPKG).

## 🟡 Fase 2: Plugin QGIS (Completado ✅)
- [x] Diálogo de importación (QGIS ➡️ GPKG).
- [x] Diálogo de exportación (GPKG ➡️ XML MATSim).
- [x] Panel de validación visual con tabla de errores y exportación SARIF.
- [x] Sistema de "Waivers" (exclusiones de errores).
- [x] Empaquetado ZIP para distribución.

## 🟠 Fase 3: Ejecución y Resultados (En Progreso 🚧)
- [x] Configuración del motor Java (rutas, memoria JVM).
- [x] Botón de "Ejecutar Simulación" (QgsTask + QProcess, log en tiempo real, kill del árbol de procesos).
- [x] Compatibilidad de config con MATSim 2026 (`checkConsistency`): renombrado `controler`→`controller` y dedupe de modos teleportados vs `networkModes` en el config temporal de ejecución; reglas de validación CFG-004/CFG-005 en matsimkit y en el panel.
- [x] Inyección de `outputDirectory` en copia temporal del config (el original nunca se modifica).
- [ ] **F3.2 (Post-proceso)**: Detección automática de outputs (`output_network`, `output_trips`, etc.) y carga básica en QGIS.
- [ ] **Integración SimWrapper**: Botón "Ver Resultados" que lance el navegador con la carpeta de salida lista.

## 🔵 Fase 4: Calibración y Análisis (Pendiente 📝)
- [ ] **Carga de Conteos**: Lector de `counts.xml` o CSV para visualizar estaciones de conteo en QGIS.
- [ ] **Cálculo de GEH**: Función para comparar flujos simulados vs. observados usando el estadístico GEH.
- [ ] **Mapa de Calor de Calibración**: Pintar los links en QGIS (Verde < 5, Amarillo < 10, Rojo >= 10) según el GEH.
- [ ] **Asignación Estática**: Módulo rápido para estimar flujos sin lanzar la simulación completa de MATSim.

## 🟣 Fase 5: Edición Avanzada (Pendiente 📝)
- [ ] **Edición Gráfica**: Poder modificar atributos (capacidad, velocidad) directamente en la tabla de atributos de QGIS y reflejarlos en el XML.
- [ ] **Editor de Transporte Público**: Gestión visual de paradas y líneas de `transitSchedule.xml`.
- [ ] **Changesets**: Guardar "estados" de edición (ej. "Escenario Base" vs "Con nueva línea de bus") para comparar.

## 💡 Ideas Sueltas / Mejoras Futuras
- [ ] Descompresión automática de archivos `.zst` generados por MATSim para compatibilidad con herramientas antiguas.
- [ ] Generación automática de archivos `viz-*.yaml` para SimWrapper tras la simulación.
- [ ] Soporte para diferentes versiones del DTD de MATSim (v4, v5).