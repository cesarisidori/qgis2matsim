# Notas F2 — plugin QGIS (F2.0–F2.1)

- **Esqueleto**: `plugin/qgis2matsim/` con `__init__.py` (`classFactory`),
  `metadata.txt`, `mainPlugin.py` (`MatsimPlugin.initGui`/`unload`),
  `dialogs.py` y `LICENSE` GPL-2.0-or-later (el núcleo `src/matsimkit` sigue MIT).
- **GUI**: dos `QAction` (`qgis2matsimImport`, `qgis2matsimExport`) con parent
  `iface.mainWindow()`, añadidas al submenú `&MATSim` del menú Plugins
  (`addPluginToMenu`) y a la toolbar (`addToolBarIcon`), reutilizando `icon.png`.
- **Diálogos**: importación con formulario Qt Designer (`ImportDialog`, F2.1);
  exportación sigue con el stub modal (título + botón Cerrar) hasta F2.2.
- **Limpieza**: `unload()` desconecta `triggered`, llama a `removePluginMenu` y
  `removeToolBarIcon` para cada acción y libera las acciones; sin señales
  colgantes ni UI fantasma.
- **Sin Processing**: no se registra proveedor de algoritmos (F2.3+).

## F2.1 — diálogo real de importación

- **UI**: `dialog_import.ui` (Qt Designer) cargado con `uic.loadUiType` en
  `dialogs.py`; objectNames estables (`scenarioDirWidget`, `gpkgWidget`,
  `crsWidget`, `overwriteCheck`, `buttonBox`, `progressBar`, `statusLabel`).
  `QgsFileWidget` se declara como custom widget `<header>qgis.gui</header>` con
  `storageMode` `GetDirectory`/`SaveFile` en el XML; el CRS por defecto
  (EPSG:2154) se fija en Python porque el widget no serializa bien el tipo.
  Últimos valores persistidos en `QgsSettings` con prefijo
  `QGIS2MATSim/import/{scenario_dir,gpkg_path,crs,overwrite}`.
- **Threading**: `ImportScenarioTask` (`tasks.py`) hace solo E/S en `run()`
  (nunca `iface`/`QgsProject`/widgets); matsimkit se importa de forma perezosa
  dentro de `run()` y el fallo de dependencia deja un mensaje con el comando
  `python-qgis.bat -m pip install -e`. Progreso grueso 0/10/90/100 vía
  `setProgress`; `Scenario.load` no ofrece callback de progreso ni cancelación,
  así que Cancelar solo se atiende antes de arrancar y el diálogo espera al fin
  de la tarea (nunca se mata el hilo a mitad de escritura). Diálogo modal con
  `exec()`: la carga corre en background y la barra sigue viva sin exponer la
  ventana principal a ediciones concurrentes.
- **Errores**: `FileExistsError` (guard del GPKG, sugiere "Reemplazar"),
  `ExportBlocked`, `ParseError`, `OSError`/`sqlite3.Error` y `ImportError` de
  matsimkit se traducen a mensajes accionables. `Scenario.load` no escribe
  findings (solo `parse_errors`/`skipped`): el resumen usa esas listas reales y
  avisa de que el GPKG quedó incompleto en vez de borrarlo.
- **Capas**: tras éxito se leen las tablas espaciales realmente registradas en
  `gpkg_contents` (`mk_facilities`, `mk_links`, `mk_nodes`, `mk_stops`) y se
  añaden con `QgsVectorLayer(f"{gpkg}|layername=…", title, "ogr")`, saltando
  ausentes. Las capas ya cargadas con el mismo origen no se duplican: se
  refresca su `setDataSource` para que un reemplazo muestre los datos nuevos.
  Sin CRS confirmado no hay capas espaciales → `pushWarning` explicando que el
  export queda bloqueado hasta confirmarlo.
- **Ciclo de vida**: `unload()` cierra/libera `ImportDialog`; si hay tarea en
  curso se desconectan sus señales y se pide cancelación sin matar el hilo. La
  referencia del `QgsTask` se retiene en `_ORPHAN_TASKS` (módulo `dialogs`) y
  solo se suelta con `deleteLater` al llegar `taskCompleted`/`taskTerminated`:
  destruir un task en vuelo cae QGIS. El GPKG que llegue a escribirse queda en
  disco y el guard de F1 lo protege.
- **Pruebas sin QGIS**: `plugin_tests/test_import_logic.py` (7 tests) ejercita
  `import_logic._do_import` y `validate_gpkg_target` con los fixtures F1: éxito,
  sin CRS, overwrite, parse errors y validaciones de entrada/destino; job
  `plugin` en CI. La suite F1 sigue en 85 passed.

## F2.1 — cierre (review condicionado)

- **P1 (alta)**: antes de crear el `QgsTask` con *Reemplazar* se llama a
  `layers.remove_gpkg_layers(gpkg_path)`, que quita del proyecto las capas OGR
  cuyo dataset es el GPKG destino (comparación `normcase`/`abspath`). Sin ello,
  el `os.remove` de `Scenario.load(overwrite=True)` falla en Windows con el
  dataset abierto por OGR. Se avisa por la barra de mensajes de que se
  recargarán al terminar.
- **P2 (media)**: `ImportDialog.shutdown()` ya no suelta el `QgsTask` en vuelo:
  desconecta sus señales, pide `cancel()`, retiene la referencia en el set de
  módulo `_ORPHAN_TASKS` y solo la libera con `deleteLater` al recibir
  `taskCompleted`/`taskTerminated`; también cancela el `QgsFeedback`.
- **P4 (media-baja)**: `add_gpkg_layers` indexa las capas existentes por source
  y, si la capa ya está cargada, refresca con `setDataSource(..., "ogr")` en
  lugar de omitirla: el proyecto no muestra datos viejos tras un overwrite.
- **P8 (baja)**: `validate_gpkg_target()` (lógica pura en `import_logic.py`,
  compartida con `_do_import`) valida en el diálogo que el destino acabe en
  `.gpkg` y que un GPKG existente exija *Reemplazar*; con CRS válido pero sin
  `authid` se avisa de que la importación seguirá sin CRS confirmado.
- **Limpieza**: eliminado el archivo `git` vacío de la raíz; `metadata.txt`
  sube a `0.2.0` con changelog de F2.1.

