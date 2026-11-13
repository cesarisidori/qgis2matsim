# Notas F2 — plugin QGIS (F2.0–F2.2)

- **Esqueleto**: `plugin/qgis2matsim/` con `__init__.py` (`classFactory`),
  `metadata.txt`, `mainPlugin.py` (`MatsimPlugin.initGui`/`unload`),
  `dialogs.py` y `LICENSE` GPL-2.0-or-later (el núcleo `src/matsimkit` sigue MIT).
- **GUI**: dos `QAction` (`qgis2matsimImport`, `qgis2matsimExport`) con parent
  `iface.mainWindow()`, añadidas al submenú `&MATSim` del menú Plugins
  (`addPluginToMenu`) y a la toolbar (`addToolBarIcon`), reutilizando `icon.png`.
- **Diálogos**: importación con formulario Qt Designer (`ImportDialog`, F2.1);
  exportación con su propio formulario (`ExportDialog`, F2.2). Sin stubs.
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

## F2.2 — diálogo real de exportación

- **UI**: `dialog_export.ui` (Qt Designer) cargado con `uic.loadUiType` en
  `dialogs.py`; objectNames estables (`gpkgWidget`, `outDirWidget`,
  `formatsList`, `overwriteCheck`, `resultsGroup`, `journalLabel`, `filesTable`,
  `jsonButton`, `buttonBox`, `progressBar`, `statusLabel`). `QgsFileWidget` con
  `GetFile`/`GetDirectory` y filtro `*.gpkg` (enums `QgsFileWidget::X` en el
  XML). Últimos valores en `QgsSettings` con prefijo
  `QGIS2MATSim/export/{gpkg_path,out_dir,overwrite}`.
- **Flujo**: `ExportDialog` → `ExportScenarioTask` (`QgsTask`, `run()` sin
  `iface`/`QgsProject`/widgets, import perezoso de matsimkit) →
  `export_logic.do_export`: lee `scenario:src`/`scenario:crs[_confirmed]` del
  GPKG (`storage.get_meta`), `Scenario.load(src, journal=gpkg)` (reaplica las
  ediciones), marca `edited` desde la meta del GPKG y llama a
  `sc.export(out_dir, formats, overwrite, conn)` — el mismo orden que
  `matsimkit export`. `sc.close()` en `finally`; progreso grueso 10/30/70/90.
- **Formatos**: la lista se deriva de `file:<nombre>:format` en el GPKG
  (`read_gpkg_formats`, sin `unknown`). Todo marcado (por defecto) equivale a
  `formats=None`, es decir, escenario completo; si se desmarca alguno, los
  excluidos aparecen como `orphan` en `export.json`. Sin lista (GPKG sin meta)
  se exporta todo. Cero formatos marcados deshabilita OK.
- **Validación y errores**: `validate_export_paths` (lógica pura compartida con
  `do_export`) exige GPKG existente con escenario registrado, directorio de
  salida válido y `Permitir directorio no vacío (sobrescribe los archivos
  exportados)` si no está vacío (guard de
  `session.py`). Errores reales mapeados a mensajes accionables:
  `ExportBlocked` (CRS-001 sugiere reimportar confirmando CRS; dir no vacío
  sugiere marcar la casilla de directorio no vacío), `OSError`/`sqlite3.Error`,
  `ImportError` (comando `python-qgis.bat -m pip install -e`) y catch-all del
  límite con matsimkit. Sin ramas `ParseError`: `Scenario.load` recoge los
  errores de parseo en `sc.parse_errors` y el replay ignora entradas rotas, así
  que no se propagan al export.
- **Resultado**: tras `taskCompleted`/`taskTerminated` se pinta
  `QTableWidget` (archivo / estado / sha256 abreviado a 12 con el completo en
  tooltip; los reserialized no tienen sha del original) y `journalLabel`
  (`applied=N, ignored=M` + ids ignorados). El diálogo no se cierra: deshabilita
  entradas, convierte OK en «Cerrar» y deja «Abrir export.json»
  (`QDesktopServices.openUrl`) — sin volcar el JSON crudo. `pushSuccess` y
  `QgsMessageLog` (tag `QGIS2MATSim`) en éxito; `pushCritical`/`pushWarning` en
  fallo o cancelación previa al arranque.
- **Capas y ciclo de vida**: el GPKG fuente no cambia, así que no se recargan
  capas (`layers.py` intacto). `ExportDialog.shutdown()` reutiliza
  `_detach_task` (señales desconectadas, cancelación pedida, referencia
  retenida en `_ORPHAN_TASKS` hasta `deleteLater`); `unload()` suelta
  `import_dialog` y `export_dialog`. Cierra el stub `MatSimDialog` y
  `_show_dialog` (código muerto eliminado).
- **Pruebas sin QGIS**: `plugin_tests/test_export_logic.py` (10 tests) cubre
  verbatim sin ediciones, journal reserializado (`applied=2`), bloqueo por
  directorio no vacío y su `overwrite`, CRS sin confirmar (`CRS-001`), filtro de
  formatos con `orphan`, validaciones de entrada/GPKG ajeno y
  `read_gpkg_formats`/`read_gpkg_source`. `metadata.txt` sube a `0.3.0`.

## F2.2 — cierre (review)

- **P1 (bloqueante)**: `dialog_export.ui` usa `QgsFileWidget::GetFile`; el enum
  `OpenFile` no existe (`GetFile|GetDirectory|GetMultipleFiles|SaveFile`) y
  `setupUi` lanzaba `AttributeError` al abrir `ExportDialog`. Verificado contra
  `qgsfilewidget.h` de QGIS 3.40 y corregida la nota de UI.
- **P2**: en el camino de fallo, `ExportDialog._handle_finished` llama primero a
  `_update_controls()` y después a `_show_status(msg)`, así `_inputs_valid` no
  borra el error del diálogo (mismo orden que `ImportDialog`).
- **P3/P4**: eliminada la rama muerta `FileExistsError` de `do_export` y el
  payload de `sc.export()` es la fuente del resumen; `export.json` solo se
  relee como verificación y, si falla, el export sigue siendo `ok=True` con
  aviso (nunca se invalida un export ya escrito).
- **P5/P6**: `validate_export_paths` captura `OSError` de `os.listdir` con
  mensaje de permisos/uso; `read_gpkg_source` distingue `no such table`
  (→ "sin escenario registrado") de un GPKG bloqueado o corrupto
  (`GpkgReadError` → "GPKG bloqueado o corrupto").
- **P7/P8**: casilla renombrada a "Permitir directorio no vacío (sobrescribe los
  archivos exportados)" (el export no borra archivos obsoletos), mensajes de
  validación/`_blocked_message` alineados y el tooltip de "reserializado" solo
  se aplica a filas con `status == "reserialized"`.
- **Suite**: F1 85 passed, `plugin_tests` 17 passed, `compileall` OK y ambos
  `.ui` sin `QgsFileWidget::OpenFile`.

## F2.2 — fix del AttributeError al abrir ExportDialog

- **Causa raíz**: `dialog_export.ui` declaraba
  `horizontalHeaderStretchLastSection` dentro del `QTableWidget` (`filesTable`).
  Es una propiedad de Qt Designer que `uic` emite como
  `setHorizontalHeaderStretchLastSection()`, método que no existe en
  `QTableWidget` (pertenece a `QHeaderView`), así que `setupUi` lanzaba
  `AttributeError` al abrir el diálogo.
- **Fix**: fuera la propiedad del `.ui`; en `ExportDialog.__init__`, tras
  `setupUi`, `self.filesTable.horizontalHeader().setStretchLastSection(True)`
  (API real de `QTableView`/`QHeaderView`). `dialog_import.ui` no tenía tabla ni
  la propiedad.
- **Prueba**: `plugin_tests/test_ui_forms.py` carga ambos `.ui` con
  `uic.loadUiType`, instancia `ImportDialog`/`ExportDialog` headless (QGIS
  3.40.10, `QT_QPA_PLATFORM=offscreen`) y verifica que `setupUi` no falla y que
  `filesTable.horizontalHeader().stretchLastSection()` es `True`; sin QGIS se
  salta con `importorskip` y la suite sigue verde (18 passed, 4 skipped).


