VERSION F4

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
- [x] Inyección de `outputDirectory` en copia temporal del config (el original nunca se modifica).
- [x] **F3.2 (Post-proceso)**: cierre de la ejecución: checkbox «Limpiar carpeta de salida» (`overwriteFiles=deleteDirectoryIfExists` en el temporal, con confirmación si la carpeta no está vacía y bloqueo si la salida es/contiene el directorio del config), diálogo «¿Quieres ver los resultados?» en el slot de fin y apertura de la carpeta de salida; viz mínimo `viz-links-qgis2matsim.yaml` para SimWrapper tras una corrida correcta. La detección/carga automática de `output_network`/`output_trips` como capas de QGIS queda para F3.3.
- [x] **Integración SimWrapper**: hoy se abre la carpeta con el navegador/SO; falta el enlace directo a simwrapper.app con la carpeta cargada (requiere servidor local o API de SimWrapper).
## 🟠 Fase 3b: Ejecución y Resultados (Completado ✅)
- [x] Configuración del motor Java (rutas, memoria JVM).
- [x] Botón de "Ejecutar Simulación" (QgsTask + QProcess).
- [x] Detección de fin y mensaje de "Ver Resultados".
- [x] Generación automática de archivos `viz-*.yaml` para SimWrapper.
- [x] Post-proceso básico: apertura de carpeta de salida.

## 🔵 Fase 4: Calibración y Análisis (Completada 0.6.0 ✅)
- [x] **Carga de Conteos**: `counts.xml` de MATSim v1 (`<count loc_id>`, horas 1..24) y v2 (`<location refId>`, `t` en segundos) o CSV (`link_id` + `volumen_observado`, delimitador y variantes de encabezado detectados) en `matsimkit.counts`; acción «Cargar Conteos» que sitúa cada estación en el punto medio de su link (capa de red activa o `output_network.xml`/`network.xml`) en la capa de memoria «Conteos» e informa de los conteos sin link.
- [x] **Cálculo de GEH**: `geh(M, C) = sqrt(2*(M-C)^2/(M+C))` y `calibrate()` en `matsimkit.calibration`, contra los volúmenes reales de la corrida (`output_links.csv` diario por modo; `linkstats.txt` horario y eventos como fallback documentado), con GEH horario y máximo cuando ambas fuentes son horarias.
- [x] **Mapa de Calor de Calibración**: acción «Ver Calibración» que une la tabla de GEH por `link_id` a la red y aplica un `QgsRuleBasedRenderer` (Verde < 5, Amarillo 5–10, Rojo ≥ 10, Gris sin dato). Los ids de link se canonicalizan en todo el flujo (`canonical_link_id`): conteos con `1`, `1.0` o espacios casan con la red y el join de GEH funciona con campos de texto o numéricos.

## 🟣 Fase 5: Edición Avanzada (Pausada ⏸️ — F5.1 entregado en 0.7.0)
- [x] **F5.1 — Generador de Reportes de Calibración**: acción «Reporte de
      Calibración» (`report_logic.py` puro + wiring en `mainPlugin`) que
      escribe un HTML autocontenido (SVG/CSS inline, sin JS ni red) a partir
      de los mismos insumos que «Ver Calibración»: tarjetas de resumen,
      distribución por clases, histograma GEH, observado vs modelado de los
      peores links, peores horas y tabla completa ordenada por GEH
      descendente sin descartar links sin volumen ni conteos parciales.
      Entregado en 0.7.0.
- [x] **Edición Gráfica** (F5.2, completa en 0.9.0): acción «Registrar
      ediciones de red»: cambia capacity/freespeed/length/permlanes/modes en
      la tabla de atributos de QGIS (capa «MATSim links») y el journal del
      GPKG los aplica al XML al exportar (R2: solo esos cambios), con la
      API `Scenario.edit_session` que parsea solo la red. Acciones
      «Deshacer/Rehacer ediciones de red» (0.9.0) reversen/reaplican el
      grupo «edit» del journal (`Scenario.undo_group`/`redo_group`, cada
      operación se journaliza así el export la reproduce) y reescriben
      mk_links. **Altas (0.9.3)**: dibujar nodos/links y «Registrar
      ediciones de red» los journaliza como creaciones (`Scenario.add_node`
      /`add_link`); el export añade los tags al XML y el undo de la alta los
      elimina (export verbatim R0). **Autollenado (0.9.4)**: al dibujar, el
      formulario llega precargado — id consecutivo libre, length de la
      geometría, x/y del nodo, from_id/to_id del nodo más cercano a cada
      extremo (1 m) — editable y sin pisar lo que el usuario escribe.
      **Registro en un paso (0.9.6)**: «Registrar ediciones de red» sobre
      links journaliza y confirma TAMBIÉN los nodos dibujados de la hermana
      «MATSim nodes» cuando un link nuevo los usa como extremos (antes
      exigía registrar la capa de nodos primero); el autollenado de length
      usa la longitud planar (`length($geometry)`) — `$length` elipsoidal
      devolvía NaN en CRS geográficos con coordenadas planares. **Corte de
      link (F5.4, 0.9.5)**: «Dividir link en un punto» parte un
      link existente en dos mitades sobre un nodo nuevo (o interior
      existente), journalizado atómicamente (borrado + altas en el grupo
      «edit»), con undo byte-identical, `sync_nodes_table` y aviso de
      entradas de replay ignoradas.
      Renombrar/recablear entidades EXISTENTES sigue sin ser editable (ver
      BACKLOG.md).
- [ ] **Editor de Transporte Público**: Gestión visual de paradas y líneas de `transitSchedule.xml`.
- [ ] **Changesets**: Guardar "estados" de edición (ej. "Escenario Base" vs "Con nueva línea de bus") para comparar.

## 💡 Ideas Suellas / Mejoras Futuras
- [x] **Streaming de población**: parseo persona-a-persona sin retener el `MiniTree` completo (`xmlmini.iter_subtrees` + `readers.population_rows_stream`, auto >50 MB descomprimidos): el pico medido es O(persona + lote) en vez de ×13 el XML. Ver `docs/notas-f1.md` y `tests/test_stream_population.py`.
- [ ] **Asignación Estática**: Módulo rápido para estimar flujos sin lanzar la simulación completa de MATSim (movida de F4 al cerrarse la fase).
- [ ] Descompresión automática de archivos `.zst` generados por MATSim para compatibilidad con herramientas antiguas.
- [x] Generación automática de archivos `viz-*.yaml` para SimWrapper tras la simulación (mínimo verificado: red; los paneles de trips/events dependen de los CSV que produce el contrib de SimWrapper).
- [ ] Soporte para diferentes versiones del DTD de MATSim (v4, v5).

## 🌍 Proyecto Futuro: Eqasim

La generación de escenarios base (red + población + facilities a partir de
censo, matrices OD y uso de suelo) no es una fase de este roadmap: **Eqasim
es un módulo externo** (pipeline Python independiente de matsimkit y del
plugin) que exige insumos que QGIS2MATSim ni produce ni transforma — datos de
censo, matrices origen-destino y capas de uso de suelo por su lado.

Se abordará como **proyecto separado**: su propio repositorio, sus propias
dependencias y su propio ciclo de datos. La integración con este plugin, si
llega, sería puntual y por el lado del consumidor: QGIS2MATSim importa y
valida los XML que Eqasim genere (`matsimkit doctor --eqasim-dir` ya sabe
localizarlo), nunca al revés.

Nada de la Fase 5 en pausa ni de la publicación del plugin depende de Eqasim.