# Notas F2 — plugin QGIS (F2.0–F2.4)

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

## F2.3 — panel de validación, SARIF y waivers

- **UI y dock**: `panel_validation.ui` (raíz `QDockWidget`) cargado con
  `uic.loadUiType` en `panel.py`; `ValidationPanel(QDockWidget)` con
  `QTableWidget` de 4 columnas (Regla / Severidad / Entidad / Mensaje) y
  `horizontalHeader().setStretchLastSection(True)` en código — ninguna propiedad
  de header en el `.ui` (lección F2.2). Fondo por severidad con `QColor`
  literales (rojo suave/ámbar/gris), filas waived tachadas y atenuadas con la
  justificación real en el tooltip. El dock se crea la primera vez que se pulsa
  la tercera acción (`qgis2matsimValidate`, checkable) y se añade con
  `iface.addDockWidget(RightDockWidgetArea, dock)`; `unload()` lo retira con
  `removeDockWidget` + `shutdown()` + `deleteLater`, y `initGui` sigue siendo
  idempotente (3 acciones). `visibilityChanged` sincroniza el check de la acción
  cuando el usuario cierra el dock con la X.
- **Findings persistidos (verificado)**: `Scenario.load` y la validación de
  matsimkit NO escriben `mk_findings` (en F1 `storage.upsert_finding` solo se usa
  en tests y para una fila temporal de `init_gpkg`). `validate_logic.revalidate`
  replica `validate --gpkg` (`scenario:src`/CRS de `mk_scenario_meta`,
  `Scenario.load(src, journal=gpkg)`, `run_rules`, `exit_code`) y guarda la foto
  en `mk_findings` con la API real (`storage.upsert_finding` dentro de
  `storage.transactional`). `load_findings` la relee por SQLite en modo lectura
  (rápido, sin cargar el escenario); si está vacía y el auto-revalidado está
  activo, el panel la rellena en background (ver viñeta siguiente), sin inventar
  findings ni tocar F2.1.
- **Threading**: `ValidationTask` (`tasks.py`) llama a `revalidate` en `run()`
  (sin `iface`/`QgsProject`/widgets), progreso 0/10/30/70/90/100 por
  `setProgress` y resultado por señales al hilo GUI. Revalidar se deshabilita
  mientras la tarea está en curso; `shutdown()` reutiliza `_detach_task`
  (señales desconectadas, `cancel()`, referencia en `_ORPHAN_TASKS` hasta
  `deleteLater`): nunca se mata el hilo a mitad de escritura.
- **SARIF**: `write_sarif` usa `matsimkit.validation.findings_to_sarif` — el
  mismo formateador que imprime `matsimkit validate --format sarif` — y escribe
  JSON 2.1.0 (tool `matsimkit`, levels error/warning/note, `fingerprints`
  `matsimkit/v1` y `properties.matsimkit`). La CLI solo imprime por stdout, así
  que el archivo lo escribe el plugin; al ser un JSON pequeño la escritura se
  hace en el hilo GUI inmediatamente después del `QFileDialog`. `mk_findings` no
  almacena `geometry_hint`: el SARIF de una revalidación fresca lo incluye y el
  de findings persistidos lo deja en `null`.
- **Waivers**: menú contextual por fila («Waive regla <ID>…» con
  `QInputDialog` de justificación obligatoria, «Quitar waiver de <ID>»).
  `set_waiver` escribe de forma atómica `matsimkit.rules.json` en el directorio
  del escenario (la ruta que la CLI acepta con `--rules-file`, misma estructura
  que `load_overrides`: `{"RULE-ID": {"waived": true, "justification": ...}}`),
  con confirmación previa del usuario. Al aplicar se relanza la revalidación en
  background; el JSON manda cuando existe (así quitar un waiver no resucita el
  espejo de `mk_findings`), y sin JSON se respetan los waived por fingerprint
  que aplica `validate --gpkg`.
- **Auto-revalidado al ligar el GPKG**: como el import no persiste findings, el
  panel aplica `should_auto_revalidate` (auto activo + `mk_findings` vacío +
  `scenario:src` presente) y lanza la misma `ValidationTask` en background al
  abrir un GPKG recién importado, mostrando «Sin findings persistidos: validando
  en segundo plano…» y poblando la tabla al terminar. Se desactiva con la
  casilla «Revalidar automáticamente si el GPKG no tiene findings»
  (`QGIS2MATSim/validate/auto_revalidate`, default on). No toca F2.1.
- **Settings y precarga**: `QGIS2MATSim/validate/{gpkg_path,severity_filter,auto_revalidate}`;
  si no hay GPKG propio se precarga `QGIS2MATSim/import/gpkg_path` (el que dejó
  la última importación) y se leen sus findings persistidos al abrir el dock.
  El filtro (Todas/Error/Warn/Info) y el resumen (`N error · M warn · K info ·
  exit_code=E`, con waived aparte) se recalculan sobre el estado mostrado.
- **Errores**: `MISSING_DEPENDENCY_MSG` reutilizada; GPKG ausente, extensión no
  `.gpkg`, ajeno/incompleto («impórtalo primero»), bloqueado o corrupto se
  distinguen con mensajes accionables; overrides JSON inválido devuelve error
  sin tocar el GPKG. `findings`/`summary` son dicts serializables (sin objetos
  de Qt ni de matsimkit) para poder probarlos con pytest estándar.
- **Pruebas**: `plugin_tests/test_validate_logic.py` (16 tests) cubre lectura
  persistida contra `run_rules`, revalidación de `corrupt` (exit_code=1 y
  conteos), auto-revalidado del GPKG recién importado
  (`should_auto_revalidate` + revalidación), waiver de NET-005 con JSON + espejo
  y su retirada, waivers por fingerprint sin JSON, SARIF idéntico a
  `findings_to_sarif`, errores de GPKG ajeno/corrupto/ausente y validaciones de
  waiver/filtro. `test_ui_forms.py` añade `panel_validation.ui` y el `setupUi`
  del dock (skipped sin QGIS). `metadata.txt` sube a `0.4.0` con changelog F2.3.




### F2.3 cierre (review)

- **M1 — persistencia visible**: `revalidate` añade `summary["persisted"]`.
  Cuando `_persist_findings` falla, `ok` sigue siendo `True` **a propósito**
  porque la corrida se devuelve en memoria (`summary["findings"]`), pero el
  panel muestra `pushWarning` + log `Warning` y añade «no persistido en el
  GPKG» al resumen, en vez de reportar éxito. Test:
  `test_revalidate_reporta_persisted_y_avisa_si_falla` (fallo simulado con
  `storage.transactional` bloqueado).
- **M2 — `validate:last_run`**: al persistir la foto se escribe
  `storage.set_meta(conn, "validate:last_run", <ISO UTC>)` en
  `mk_scenario_meta`; `should_auto_revalidate` exige que esa clave **no**
  exista. Un escenario limpio (0 findings) ya no se revalida en cada apertura
  del panel. Test: `test_escenario_limpio_no_auto_revalida`.
- **M3 — carrera de waivers**: `_update_controls` hace
  `findingsTable.setEnabled(not running)` (el menú contextual incluido) y
  `_apply_waiver` sale con `pushWarning` + estado si `self._task is not None`,
  sin retorno silencioso.
- **M4 — SARIF de la vista filtrada**: `_export_sarif` aplica
  `filter_findings(self._findings, self._severity)`, así que el archivo
  coincide con los «findings mostrados» del tooltip; sin filas visibles avisa
  en vez de exportar todo. Test: `test_write_sarif_respeta_la_vista_filtrada`.
- **M5 — cap de tabla**: máximo `MAX_TABLE_ROWS = 500` filas pintadas y
  `tableInfoLabel` en `panel_validation.ui` («Mostrando N de M findings»).
  El filtro, el resumen y el SARIF siguen usando la lista completa; no se
  reescribe a model/view en F2.3.
- **B3**: `_persist_findings` asegura `mk_findings` antes del `DELETE` (schema
  real vía `storage.upsert_finding` con una fila centinela que borra el propio
  `DELETE`) y `load_findings` trata «no such table» como lista vacía. Test:
  `test_persistencia_recrea_mk_findings_ausente`.
- **B5/B6**: `set_waiver` valida `rule_id` contra
  `matsimkit.validation.rules.REGISTRY`, escribe con
  `tempfile.mkstemp(dir=...)` + `fsync` + `os.replace` (helper
  `_atomic_write_json`, compartido con `write_sarif`) y `waive=False` sin JSON
  previo es un no-op con mensaje (nunca crea `{}`). Tests:
  `test_set_waiver_valida_regla_y_no_crea_json_vacio` y el de SARIF filtrado
  (sin `.tmp` huérfanos).
- **B8**: `should_auto_revalidate` comprueba `os.path.exists(src)` además de
  `scenario:src`. Test: `test_scenario_ausente_no_auto_revalida`.
- **B10**: `_on_auto_toggled` lanza el auto-revalidado inmediatamente si se
  activa la casilla con un GPKG cargado sin findings (y escenario válido).
- **B1/B2/B7/B9** (incluidos): B1 `waiver_rules_path` propaga `GpkgReadError`
  y el panel distingue GPKG bloqueado/corrupto de «no registra escenario»;
  B2 `_sqlite_message` separa «GPKG sin permisos de escritura» de «bloqueado
  por otro proceso»; B7 docstring de `_exit_code` alineado (0 sin findings,
  `None` sin matsimkit); B9 los docstrings de `test_ui_forms.py` hablan de los
  tres `.ui`.
- **B4 (documentado, sin cambio de código)**: borrar `matsimkit.rules.json`
  reactiva los waivers del espejo `mk_findings` (el panel ignora el espejo
  cuando el JSON existe y lo aplica cuando no), mientras el CLI
  `validate --gpkg` siempre mezcla los waived persistidos por fingerprint.
  Divergencia conocida del espejo: el JSON es la fuente de verdad mientras
  exista.
- **Pruebas**: `python -m pytest -q` 85 passed (F1); `python -m pytest -q
  plugin_tests` 34 passed + 6 skipped; `compileall` OK; `.ui` bien formados;
  sin marcadores pendientes en el plugin. `metadata.txt` sin bump (0.4.0 aún
  sin publicar).

## F2.4 — empaquetado de distribución

- **Script**: `scripts/package_plugin.py` (stdlib, sin deps) genera
  `dist/qgis2matsim-<version>.zip` leyendo la versión de
  `plugin/qgis2matsim/metadata.txt` (sin bump: 0.4.0). La carpeta
  `qgis2matsim/` va en la **raíz** del ZIP (formato de plugins.qgis.org) y el
  contenido se deriva del árbol del plugin con una lista de exclusión:
  `__pycache__/`, `*.pyc`/`*.pyo`, tests (`test_*.py`, `*_test.py`,
  `plugin_tests/`), notas/docs (`*.md`, `*.jsonl`), archivos ocultos, `*.tmp`
  y backups. Manifiesto obligatorio: los 9 módulos, los 3 `.ui`, `icon.png`,
  `metadata.txt`, `LICENSE` y `LICENSE-MIT-matsimkit.txt` (16 archivos). El
  script falla si falta cualquiera, si el `LICENSE` no incluye el texto
  completo GPL-2.0, si la copia MIT no coincide con el
  `LICENSE` de la raíz o si la versión del ZIP no concuerda con el nombre.
- **Determinismo**: entradas ordenadas por ruta, `ZipInfo.date_time` fijo a
  1980-01-01, `create_system=3`, permisos fijos (`0644`/`0755`) y
  `ZIP_DEFLATED` nivel 9 aplicado de verdad (`writestr(..., compresslevel=9)`,
  no solo en el constructor de `ZipFile`); escritura atómica con `mkstemp` +
  `os.replace`. Dos corridas sobre el mismo árbol dan el mismo sha256 (en esta
  máquina, Windows + Python 3.12.7: `da4d1db4…b0ed`) y el build escribe
  `dist/qgis2matsim-0.4.0.zip.sha256`. `.gitattributes` fija `text eol=lf` en
  `plugin/**` para que `core.autocrlf` no cambie el hash entre checkouts.
  `test_packaging.py` compara los bytes de dos builds, no un hash fijo, para
  no depender de la versión de zlib.
- **`--check`**: valida el ZIP existente sin generarlo — integridad, carpeta
  raíz, ausencia de rutas absolutas/`..`/`\`, manifiesto, patrones excluidos,
  sincronía con el árbol actual (faltantes/sobrantes), **contenido byte a byte
  de cada miembro contra el árbol** (incluido `metadata.txt` completo: un ZIP
  con código viejo bajo el mismo nombre falla), los 8 campos
  obligatorios de `metadata.txt`, versión interna = nombre del archivo = árbol,
  la copia MIT idéntica a la raíz, el texto GPL-2.0 del `LICENSE` y el sidecar
  `<zip>.sha256` si existe. Devuelve lista de errores y código 1; captura
  `UnicodeDecodeError`/`ValueError`/`RuntimeError`/`NotImplementedError` con
  mensaje accionable (metadata no UTF-8, compresión no soportada).
- **Licencias**: `plugin/qgis2matsim/LICENSE-MIT-matsimkit.txt` es copia exacta
  del `LICENSE` MIT de la raíz y viaja en el ZIP. El `LICENSE` del plugin lleva
  el aviso GPL-2.0-or-later **y el texto completo de la GPL-2.0** (antes solo el
  aviso), y su última frase ya no remite al «repository root LICENSE file»
  (referencia colgante detectada en el review de F2.0): ahora apunta al archivo
  empaquetado.
- **Verificación de carga headless**: `scripts/verify_plugin_zip.py` corre con
  el Python de QGIS 3.40.10 (`apps/Python312/python.exe`, `PYTHONPATH` a
  `apps/qgis-ltr/python`, `QT_QPA_PLATFORM=offscreen`). Descomprime el ZIP en un
  temporal, apunta `QGIS_PLUGINPATH` al padre, importa `qgis2matsim` desde ahí,
  verifica `classFactory` y `metadata.txt`, y ejercita `initGui()`/`unload()`
  con un `iface` stub (ventana, menú, toolbar, docks y message bar).
  `initGui()` debe registrar el menú `&MATSim`; la 3.ª acción se dispara con
  `trigger()` y debe crear **un** dock (`qgis2matsimValidationDock`) retenido
  por el plugin; `unload()` debe dejarlo a cero. Resultado (7 líneas):
  `OK metadata` / `OK import` / `OK classFactory: MatsimPlugin` /
  `OK initGui: 3 acciones, menú MATSim y 3 iconos` /
  `OK panel de validación: 1 dock creado por la 3.ª acción` / `OK unload: sin
  acciones, menú, iconos ni docks colgados` / `OK unload idempotente`, exit 0.
  No usa GUI real.
- **Checklist**: `docs/checklist-publicacion.md` cubre metadata obligatoria y
  recomendada, versión única + bump, estructura/contenido determinista del ZIP,
  ausencia de `resources.py`/`pyrcc5` (los `.ui` se cargan con `uic` en
  runtime), requisito externo de matsimkit (`pip install -e`/wheel, sin
  dependencias en el ZIP; vendoring = decisión separada), licencias
  GPL-2.0-or-later + MIT, grep de secretos, `experimental=True` en 0.4.0,
  verificación de carga y proceso OSGeo ID → subida → aprobación del staff
  (la cuenta es acción del usuario).
- **CI**: el job `plugin` de `.github/workflows/ci.yml` ejecuta
  `python scripts/package_plugin.py` y `--check` después de
  `pytest plugin_tests`; el empaquetado no necesita QGIS.
- **Pruebas**: `plugin_tests/test_packaging.py` (stdlib) construye el ZIP en
  `tmp_path` y cubre estructura/manifiesto, determinismo byte a byte,
  exclusión de binarios, exclusiones (parametrizadas), `--check` limpio,
  `__pycache__`/archivo fuera de la carpeta, ZIP desactualizado, **contenido
  obsoleto** (`panel.py` y `metadata.txt` con mismos nombres), ZIP truncado,
  metadata sin campos obligatorios, MIT divergente, versión desincronizada,
  sidecar sha256 correcto/corrupto/ausente, nivel de compresión aplicado, copia
  MIT empaquetada y el texto GPL completo del `LICENSE` (sin "bundled").
  `python -m pytest -q plugin_tests`: 76 passed + 6 skipped; F1: 85 passed;
  `compileall` OK.
- **F2.4 cierre (review)** — aplicación del informe `VerifyF2Zip`:
  - **GPL completa**: el `LICENSE` del plugin incluye el texto íntegro de la
    GPL-2.0 (aviso + copia canónica) y `package_plugin.py` falla si faltan sus
    marcadores; el ZIP ya no afirma «should have received a copy» sin llevarla.
  - **`--check` por contenido**: compara `archive.read(name)` con los bytes del
    árbol para cada miembro (no solo nombres), `metadata.txt` incluido; un ZIP
    con código viejo bajo el mismo nombre falla (test parametrizado).
  - **Sidecar sha256**: el build escribe `dist/<zip>.sha256` en formato
    `sha256sum` y `--check` lo valida si existe; se corrigió la afirmación del
    checklist que daba por guardado ese archivo.
  - **Compresión real**: `writestr(info, data, compresslevel=9)`; antes el
    `compresslevel` del constructor `ZipFile` no se aplicaba al pasar `ZipInfo`.
  - **Dock ejercitado**: `verify_plugin_zip.py` dispara la 3.ª acción, exige 1
    dock con el `objectName` esperado y `unload()` a 0; el comando del checklist
    pasó a PowerShell (Windows).
  - **Errores accionables**: `--check` captura `UnicodeDecodeError`/`ValueError`
    /`RuntimeError`/`NotImplementedError` con mensajes de metadata no UTF-8,
    compresión no soportada o ZIP corrupto.
  - **Metadata y docs**: `changelog` multilínea real (configparser ya no
    muestra `\n` literales), «9 módulos», `.gitattributes` con `eol=lf` en
    `plugin/**`; sin bump de versión (0.4.0 nunca se subió).

