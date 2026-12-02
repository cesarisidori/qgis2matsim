"""Clase principal del plugin QGIS2MATSim (F4/F5).

La toolbar tiene UN solo icono, «Panel de Control MATSim», que alterna el
dock de ejecución (retitulado «Panel de Control MATSim»). El menú `&MATSim`
agrupa las acciones en cuatro submenús: «Datos» (importar, exportar),
«Análisis» (validación, conteos, calibración, reporte), «Simulación»
(ejecución) y «Edición» (ediciones de red y simbología). Además registra el
proveedor de Processing (`qgis2matsim`: importar/exportar/validar como
algoritmos headless, `processing_provider.py`). Importar/exportar abren sus
diálogos; validación y ejecución son `QDockWidget` persistentes; las de
calibración trabajan sobre la capa de red (conteos, GEH y restauración del
estilo previo), salvo el reporte, que solo necesita conteos y volúmenes;
«Registrar ediciones de red» journaliza los cambios sin confirmar de la
capa «MATSim links» en el GPKG de sesión y los confirma. `readProject` avisa
si un proyecto guardado tiene estilo de calibración sin datos GEH (tabla no
persistida).
"""

import os

from qgis.core import (Qgis, QgsApplication, QgsCoordinateTransform,
                       QgsFeatureRequest, QgsMessageLog, QgsProject,
                       QgsSettings)
from qgis.PyQt.QtCore import Qt, QTimer, QUrl
from qgis.PyQt.QtGui import QDesktopServices, QIcon
from qgis.PyQt.QtWidgets import QAction, QFileDialog, QMenu, QMessageBox

from .counts_layers import (SNAP_TOLERANCE_M, apply_geh_style,
                            build_geh_table, counts_export_rows,
                            create_counts_layer, find_network_layer,
                            join_geh_layer, layer_midpoints,
                            layers_with_stale_geh_style, persist_layer,
                            restore_previous_style, snap_counts_to_network)
from .counts_logic import (CALIBRATION_GPKG, COUNTS_GPKG, CalibrationWorkError,
                           KEY_COUNTS, KEY_COUNTS_DIR, counts_export_from_rows,
                           counts_export_summary, counts_link_field,
                           counts_rows, existing_dir, find_network_source,
                           find_volume_source, format_calibration_message,
                           format_counts_export_message,
                           format_counts_message, format_no_volumes_message,
                           geh_rows, load_counts_scale, load_volumes,
                           network_midpoints, volumes_are_hourly)
from .dialogs import ExportDialog, ImportDialog
from .edit_logic import (attr_text, format_rejections, format_undo_result,
                         layer_gpkg_path, link_create_rows, link_edit_rows,
                         link_delete_rows, node_create_rows, node_delete_rows,
                         session_table)
from .import_logic import MISSING_DEPENDENCY_MSG, warmup_pyproj
from .panel import ValidationPanel
from .panel_quick_adjust import QuickAdjustmentPanel
from .run_logic import KEY_EXPORT_OUT_DIR, KEY_RUN_CONFIG, KEY_RUN_OUTPUT
from .run_panel import RunPanel, cancel_active_run
from .split_logic import (apply_split, count_referencing_facilities,
                          format_split_summary, nearest_link, split_plan)
from .split_tool import SplitLinkTool, map_point_to_layer, pixel_tolerance

MENU_NAME = "&MATSim"

DOCK_OBJECT_NAME = "qgis2matsimValidationDock"
IMPORT_ACTION = "qgis2matsimImport"
EXPORT_ACTION = "qgis2matsimExport"
VALIDATE_ACTION = "qgis2matsimValidate"
RUN_ACTION = "qgis2matsimRun"
RUN_DOCK_OBJECT_NAME = "qgis2matsimRunDock"
QUICK_ADJUST_DOCK_OBJECT_NAME = "qgis2matsimQuickAdjustDock"
COUNTS_ACTION = "qgis2matsimCounts"
EXPORT_COUNTS_ACTION = "qgis2matsimExportCounts"
CALIBRATE_ACTION = "qgis2matsimCalibrate"
REPORT_ACTION = "qgis2matsimReport"
EDIT_ACTION = "qgis2matsimEditNetwork"
SPLIT_ACTION = "qgis2matsimSplitNetworkLink"
UNDO_ACTION = "qgis2matsimUndoNetwork"
REDO_ACTION = "qgis2matsimRedoNetwork"
RESTORE_STYLE_ACTION = "qgis2matsimRestoreStyle"
PANEL_ACTION = "qgis2matsimPanel"
QUICK_ADJUST_ACTION = "qgis2matsimQuickAdjust"
LOAD_RESULTS_ACTION = "qgis2matsimLoadResults"

#: Agrupación del menú `&MATSim`: (título del submenú, objectNames de las
#: acciones, en orden). El icono único de toolbar (PANEL_ACTION) no está en
#: el menú: su dock ya es alcanzable desde «Simulación».
MENU_GROUPS = (
    ("Datos", (IMPORT_ACTION, EXPORT_ACTION)),
    ("Análisis", (VALIDATE_ACTION, COUNTS_ACTION, EXPORT_COUNTS_ACTION,
                  CALIBRATE_ACTION, REPORT_ACTION, LOAD_RESULTS_ACTION)),
    ("Simulación", (RUN_ACTION,)),
    ("Edición", (EDIT_ACTION, SPLIT_ACTION, QUICK_ADJUST_ACTION, UNDO_ACTION,
                 REDO_ACTION, RESTORE_STYLE_ACTION)),
)

#: Filtro del diálogo de conteos (todo lo que `compress` + `read_counts`
#: aceptan: XML/CSV/TXT/TSV y .gz/.bz2/.zst/.zstd).
COUNTS_FILTER = (
    "Conteos (*.xml *.csv *.txt *.tsv "
    "*.xml.gz *.xml.bz2 *.xml.zst *.xml.zstd "
    "*.csv.gz *.csv.bz2 *.csv.zst *.csv.zstd "
    "*.txt.gz *.txt.bz2 *.txt.zst *.txt.zstd "
    "*.tsv.gz *.tsv.bz2 *.tsv.zst *.tsv.zstd);;"
    "Todos los archivos (*)")


class MatsimPlugin:
    """Ciclo de vida del plugin: alta de GUI en initGui y limpieza en unload."""

    def __init__(self, iface):
        self.iface = iface
        self.plugin_dir = os.path.dirname(__file__)
        self.actions = []
        self.slots = {}
        self.menu_groups = []
        self.provider = None
        self.import_dialog = None
        self.export_dialog = None
        self.validation_dock = None
        self.run_dock = None
        self.about_to_quit_connected = False
        self.project_read_connected = False
        #: Map tool del corte (F5.4) y el que estaba activo antes de lanzarlo.
        self.split_tool = None
        self.quick_adjust_dock = None
        self.quick_adjust_tool = None

    def _clear_matsim_menu(self):
        """Limpia entradas duplicadas del menú MATSim en Co&mplementos."""
        menu_bar = self.iface.mainWindow().menuBar()
        for action in menu_bar.actions():
            if 'complementos' in action.text().lower() or 'plugins' in action.text().lower():
                plugins_menu = action.menu()
                if plugins_menu:
                    for sub_action in list(plugins_menu.actions()):
                        if 'MATSim' in sub_action.text() or '&MATSim' in sub_action.text():
                            plugins_menu.removeAction(sub_action)
                            sub_action.deleteLater()
                            print(f"Eliminado menú MATSim duplicado: {sub_action.text()}")


    def initGui(self):
        """Crea las acciones, el menú y los iconos de toolbar."""
        if self.actions:  # initGui idempotente: limpieza previa si falta unload
            self.unload()
        # PROJ se inicializa aquí, en el hilo GUI, antes de que cualquier
        # QgsTask (import/export/validación/ejecución) pueda usar pyproj desde
        # un hilo secundario: ese primer uso concurrente era el access violation.
        warning = warmup_pyproj()
        if warning:
            QgsMessageLog.logMessage(warning, "QGIS2MATSim", Qgis.Warning)
        # Limpiar menú MATSim existente para evitar duplicados al recargar
        self._clear_matsim_menu()
        self._connect_about_to_quit()
        self._connect_project_read()
        icon_path = os.path.join(self.plugin_dir, "icon.png")
        self.actions = [
            self._create_action(
                "Importar MATSim",
                IMPORT_ACTION,
                self._open_import_dialog,
                icon_path,
            ),
            self._create_action(
                "Exportar MATSim",
                EXPORT_ACTION,
                self._open_export_dialog,
                icon_path,
            ),
            self._create_action(
                "Panel de validación MATSim",
                VALIDATE_ACTION,
                self._toggle_validation_panel,
                icon_path,
                checkable=True,
            ),
            self._create_action(
                "Ejecutar simulación MATSim",
                RUN_ACTION,
                self._toggle_run_panel,
                icon_path,
                checkable=True,
            ),
            self._create_action(
                "Cargar Conteos",
                COUNTS_ACTION,
                self._load_counts,
                icon_path,
            ),
            self._create_action(
                "Exportar Conteos",
                EXPORT_COUNTS_ACTION,
                self._export_counts,
                icon_path,
            ),
            self._create_action(
                "Ver Calibración",
                CALIBRATE_ACTION,
                self._show_calibration,
                icon_path,
            ),
            self._create_action(
                "Reporte de Calibración",
                REPORT_ACTION,
                self._export_calibration_report,
                icon_path,
            ),
            self._create_action(
                "Cargar resultados de simulación…",
                LOAD_RESULTS_ACTION,
                self._load_simulation_results,
                icon_path,
            ),
            self._create_action(
                "Registrar ediciones de red",
                EDIT_ACTION,
                self._register_network_edits,
                icon_path,
            ),
            self._create_action(
                "Dividir link en un punto",
                SPLIT_ACTION,
                self._split_network_link,
                icon_path,
            ),
            self._create_action(
                "Deshacer ediciones de red",
                UNDO_ACTION,
                self._undo_network_edits,
                icon_path,
            ),
            self._create_action(
                "Rehacer ediciones de red",
                REDO_ACTION,
                self._redo_network_edits,
                icon_path,
            ),
            self._create_action(
                "Restaurar simbología de la red",
                RESTORE_STYLE_ACTION,
                self._restore_network_style,
                icon_path,
            ),
            self._create_action(
                "Panel de Control MATSim",
                PANEL_ACTION,
                self._toggle_run_panel,
                icon_path,
            ),
            self._create_action(
                "Ajuste Rápido de Link",
                QUICK_ADJUST_ACTION,
                self._toggle_quick_adjust,
                icon_path,
                checkable=True,
            ),
        ]
        by_name = {action.objectName(): action for action in self.actions}
        for title, names in MENU_GROUPS:
            submenu = QMenu(title, self.iface.mainWindow())
            for name in names:
                submenu.addAction(by_name[name])
            self.iface.addPluginToMenu(MENU_NAME, submenu.menuAction())
            self.menu_groups.append(submenu)
        # Toolbar limpia: UN solo icono, el del panel de control.
        self.iface.addToolBarIcon(by_name[PANEL_ACTION])
        self._register_processing_provider()

    def _register_processing_provider(self):
        """Alta del proveedor «MATSim» en la Caja de Herramientas."""
        from .processing_provider import MatsimProvider

        self.provider = MatsimProvider()
        QgsApplication.processingRegistry().addProvider(self.provider)

    def unload(self):
        """Elimina menú, toolbar, diálogos, docks y provider de initGui()."""
        self._finish_split_tool()
        self._disconnect_about_to_quit()
        self._disconnect_project_read()
        panel = None
        for action in self.actions:
            slot = self.slots.pop(action.objectName(), None)
            if slot is not None:
                action.triggered.disconnect(slot)
            if action.objectName() == PANEL_ACTION:
                panel = action
            action.deleteLater()
        self.actions = []
        for submenu in self.menu_groups:
            self.iface.removePluginMenu(MENU_NAME, submenu.menuAction())
            submenu.deleteLater()
        self.menu_groups = []
        if panel is not None:
            self.iface.removeToolBarIcon(panel)
        if self.provider is not None:
            provider = self.provider
            self.provider = None
            QgsApplication.processingRegistry().removeProvider(provider)
        for attr in ("import_dialog", "export_dialog"):
            dialog = getattr(self, attr)
            if dialog is not None:
                # Una tarea en curso sigue en el task manager (no se mata el
                # hilo): se sueltan sus señales y lo que escriba queda en disco.
                dialog.shutdown()
                dialog.deleteLater()
                setattr(self, attr, None)
        if self.validation_dock is not None:
            dock = self.validation_dock
            self.validation_dock = None
            try:
                dock.visibilityChanged.disconnect(self._on_validation_visibility)
            except (TypeError, RuntimeError):
                pass
            self.iface.removeDockWidget(dock)
            # Igual que los diálogos: la tarea en curso no se mata, se suelta.
            dock.shutdown()
            dock.deleteLater()
        if self.run_dock is not None:
            dock = self.run_dock
            self.run_dock = None
            try:
                dock.visibilityChanged.disconnect(self._on_run_visibility)
            except (TypeError, RuntimeError):
                pass
            self.iface.removeDockWidget(dock)
            # `shutdown()` cancela el feedback: el task mata el proceso (árbol
            # completo solo en Windows) y se registra en el guard `_ACTIVE_RUN`
            # hasta su fin para no lanzar un segundo JVM al reactivar.
            dock.shutdown()
        if self.quick_adjust_dock is not None:
            dock = self.quick_adjust_dock
            self.quick_adjust_dock = None
            self.iface.removeDockWidget(dock)
        self._deactivate_quick_adjust_tool()

    def _create_action(self, text, object_name, slot, icon_path=None,
                       checkable=False):
        icon = QIcon(icon_path) if icon_path and os.path.exists(icon_path) else QIcon()
        action = QAction(icon, text, self.iface.mainWindow())
        action.setObjectName(object_name)
        action.setToolTip(text)
        action.setCheckable(checkable)
        action.triggered.connect(slot)
        self.slots[object_name] = slot
        return action

    # -------------------------------------------------------- cierre de QGIS

    def _connect_about_to_quit(self):
        """Enlaza el cierre de QGIS con la cancelación de la simulación.

        Sin este hook, cerrar QGIS sin `unload()` deja el JVM de MATSim vivo
        (Windows no mata al hijo con el padre). El hook pide la cancelación y
        el task mata el proceso/árbol en su bucle.
        """
        app = QgsApplication.instance()
        if app is None:
            return
        try:
            app.aboutToQuit.connect(self._on_about_to_quit)
            self.about_to_quit_connected = True
        except (TypeError, RuntimeError):
            self.about_to_quit_connected = False

    def _disconnect_about_to_quit(self):
        app = QgsApplication.instance()
        if app is not None and self.about_to_quit_connected:
            try:
                app.aboutToQuit.disconnect(self._on_about_to_quit)
            except (TypeError, RuntimeError):
                pass
        self.about_to_quit_connected = False

    def _connect_project_read(self):
        """Avisa tras abrir un proyecto con estilo GEH pero sin tabla unida."""
        project = QgsProject.instance()
        if project is None:
            return
        try:
            project.readProject.connect(self._on_project_read)
            self.project_read_connected = True
        except (TypeError, RuntimeError):
            self.project_read_connected = False

    def _disconnect_project_read(self):
        project = QgsProject.instance()
        if project is not None and self.project_read_connected:
            try:
                project.readProject.disconnect(self._on_project_read)
            except (TypeError, RuntimeError):
                pass
        self.project_read_connected = False

    def _on_project_read(self, *_args):
        """Diferido: rearma la edición de sesión y los joins tras leer."""
        QTimer.singleShot(0, self._rearm_session_editing)
        QTimer.singleShot(0, self._warn_stale_geh_style)

    def _rearm_session_editing(self):
        """Vuelve a conectar autofill/guardia en las capas de sesión del proyecto.

        Las conexiones PyQGIS no se serializan con el proyecto: al reabrirlo,
        `configure_session_editing` las rearma (idempotente por sesión).
        """
        try:
            from .layers import LAYER_TITLES, configure_session_editing
            for layer in QgsProject.instance().mapLayers().values():
                if layer.name() in LAYER_TITLES.values():
                    configure_session_editing(layer)
        except Exception as exc:  # noqa: BLE001 - nunca romper la carga
            QgsMessageLog.logMessage(f"rearme de edición de sesión: {exc}",
                                     "QGIS2MATSim", Qgis.Warning)

    def _warn_stale_geh_style(self):
        """Mensaje accionable si el mapa quedaría gris por falta de tabla GEH."""
        try:
            stale = layers_with_stale_geh_style(QgsProject.instance())
        except Exception as exc:  # noqa: BLE001 - nunca romper la carga
            QgsMessageLog.logMessage(str(exc), "QGIS2MATSim", Qgis.Warning)
            return
        if not stale:
            return
        text = ("El proyecto tiene estilo de calibración sin datos GEH en: "
                + ", ".join(stale)
                + ". Vuelve a ejecutar «Ver Calibración» para repintar.")
        QgsMessageLog.logMessage(text, "QGIS2MATSim", Qgis.Warning)
        self.iface.messageBar().pushWarning("QGIS2MATSim", text)

    def _on_about_to_quit(self):
        """Cierre de QGIS: cancela el dock y cualquier ejecución registrada."""
        dock = self.run_dock
        if dock is not None:
            try:
                dock.shutdown()
            except Exception as exc:  # noqa: BLE001 - nunca fallar al cerrar
                QgsMessageLog.logMessage(str(exc), "QGIS2MATSim", Qgis.Critical)
        # Cubre una ejecución detached de un dock ya descargado: la tarea se
        # registra en `run_panel._ACTIVE_RUN` porque el módulo se borra al
        # descargar el plugin. `cancel_active_run` pide el kill del proceso.
        cancel_active_run()

    # ------------------------------------------------------- panel de validación

    def _ensure_validation_dock(self):
        """Crea el dock la primera vez y lo registra en la ventana principal."""
        if self.validation_dock is not None:
            return self.validation_dock
        dock = ValidationPanel(self.iface, self.iface.mainWindow())
        dock.setObjectName(DOCK_OBJECT_NAME)
        self.iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
        dock.visibilityChanged.connect(self._on_validation_visibility)
        self.validation_dock = dock
        return dock

    def _toggle_validation_panel(self, checked=False):
        """La acción alterna la visibilidad del dock (no abre diálogos)."""
        try:
            dock = self._ensure_validation_dock()
            dock.setVisible(bool(checked))
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            QgsMessageLog.logMessage(str(exc), "QGIS2MATSim", Qgis.Critical)
            self.iface.messageBar().pushCritical(
                "QGIS2MATSim", f"No se pudo abrir el panel de validación: {exc}")

    def _on_validation_visibility(self, visible):
        """Sincroniza el estado del dock (cerrado con la X) con la acción."""
        for action in self.actions:
            if action.objectName() == VALIDATE_ACTION:
                action.blockSignals(True)
                action.setChecked(bool(visible))
                action.blockSignals(False)

    # ------------------------------------------------------- ejecución MATSim

    def _ensure_run_dock(self):
        """Crea el dock de ejecución la primera vez y lo registra en QGIS."""
        if self.run_dock is not None:
            return self.run_dock
        dock = RunPanel(self.iface, self.iface.mainWindow())
        dock.setObjectName(RUN_DOCK_OBJECT_NAME)
        self.iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
        dock.visibilityChanged.connect(self._on_run_visibility)
        self.run_dock = dock
        return dock

    def _toggle_run_panel(self, checked=False):
        """La acción alterna la visibilidad del dock de ejecución."""
        try:
            dock = self._ensure_run_dock()
            dock.setVisible(bool(checked))
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            QgsMessageLog.logMessage(str(exc), "QGIS2MATSim", Qgis.Critical)
            self.iface.messageBar().pushCritical(
                "QGIS2MATSim", f"No se pudo abrir la ejecución: {exc}")

    def _on_run_visibility(self, visible):
        """Sincroniza la acción del menú y el icono del panel con el dock."""
        for action in self.actions:
            if action.objectName() in (RUN_ACTION, PANEL_ACTION):
                action.blockSignals(True)
                action.setChecked(bool(visible))
    # ---------------------------------------------------- panel de ajuste rápido

    def _ensure_quick_adjust_dock(self):
        """Crea el dock de ajuste rápido la primera vez."""
        if self.quick_adjust_dock is not None:
            return self.quick_adjust_dock
        dock = QuickAdjustmentPanel(self.iface, self.iface.mainWindow())
        dock.setObjectName(QUICK_ADJUST_DOCK_OBJECT_NAME)
        self.iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
        self.quick_adjust_dock = dock
        return dock
    def _toggle_quick_adjust(self, checked=False):
        """La acción alterna la visibilidad del dock de ajuste rápido y activa la herramienta de mapa."""
        try:
            dock = self._ensure_quick_adjust_dock()
            if dock is None:
                QgsMessageLog.logMessage(
                    "_ensure_quick_adjust_dock devolvió None: falló la creación del panel",
                    "QGIS2MATSim", Qgis.Critical)
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    "No se pudo crear el panel de ajuste rápido. Verifique los logs.")
                return
            dock.setVisible(bool(checked))
            if checked:
                self._activate_quick_adjust_tool()
            else:
                self._deactivate_quick_adjust_tool()
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            QgsMessageLog.logMessage(str(exc), "QGIS2MATSim", Qgis.Critical)
            self.iface.messageBar().pushCritical(
                "QGIS2MATSim", f"No se pudo abrir el ajuste rápido: {exc}")

    def _activate_quick_adjust_tool(self):
        """Activa la herramienta de mapa para selección de links."""
        from .quick_adjust_tool import QuickAdjustTool

        canvas = self.iface.mapCanvas()
        self.quick_adjust_previous_tool = canvas.mapTool()
        self.quick_adjust_tool = QuickAdjustTool(
            canvas,
            lambda layer, feature: self._on_quick_adjust_click(layer, feature),
            self._deactivate_quick_adjust_tool)
        canvas.setMapTool(self.quick_adjust_tool)
        self.iface.messageBar().pushInfo(
            "QGIS2MATSim",
            "Haz clic sobre un link en la capa \"Resultados\" o \"Calibración GEH\" (Esc para cancelar).")

    def _deactivate_quick_adjust_tool(self):
        """Desactiva la herramienta de mapa y restaura la anterior."""
        if self.quick_adjust_tool is None:
            return
        try:
            canvas = self.iface.mapCanvas()
            tool = self.quick_adjust_tool
            previous = self.quick_adjust_previous_tool
            self.quick_adjust_tool = None
            self.quick_adjust_previous_tool = None
            if canvas.mapTool() is tool:
                canvas.unsetMapTool(tool)
                if previous is not None:
                    canvas.setMapTool(previous)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            self.quick_adjust_tool = None
            self.quick_adjust_previous_tool = None
            QgsMessageLog.logMessage(str(exc), "QGIS2MATSim", Qgis.Warning)

    def _on_quick_adjust_click(self, layer, feature):
        """Callback cuando se hace clic en un link: muestra el panel con sus datos."""
        dock = self._ensure_quick_adjust_dock()
        dock.show_for_feature(layer, feature)

    def _open_import_dialog(self, _checked=False):
        """Abre el formulario de importación y espera a que se cierre."""
        if self.import_dialog is not None:
            return
        try:
            dialog = ImportDialog(self.iface, self.iface.mainWindow())
            self.import_dialog = dialog
            dialog.exec()
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            QgsMessageLog.logMessage(str(exc), "QGIS2MATSim", Qgis.Critical)
            self.iface.messageBar().pushCritical(
                "QGIS2MATSim", f"No se pudo abrir la importación: {exc}")
        finally:
            if self.import_dialog is not None:
                self.import_dialog.deleteLater()
                self.import_dialog = None

    def _open_export_dialog(self, _checked=False):
        """Abre el formulario de exportación y espera a que se cierre."""
        if self.export_dialog is not None:
            return
        try:
            dialog = ExportDialog(self.iface, self.iface.mainWindow())
            self.export_dialog = dialog
            dialog.exec()
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            QgsMessageLog.logMessage(str(exc), "QGIS2MATSim", Qgis.Critical)
            self.iface.messageBar().pushCritical(
                "QGIS2MATSim", f"No se pudo abrir la exportación: {exc}")
        finally:
            if self.export_dialog is not None:
                self.export_dialog.deleteLater()
                self.export_dialog = None

    # ------------------------------------------------------ calibración F4

    def _network_search_dirs(self, settings) -> list[str]:
        """Carpetas donde buscar red/volúmenes si no hay capa de red activa.

        Salida y config de la última corrida (F3) y el directorio del último
        export (F2.2). De cada valor se toma el directorio si es un archivo.
        """
        directories = []
        for key in (KEY_RUN_OUTPUT, KEY_RUN_CONFIG, KEY_EXPORT_OUT_DIR):
            value = settings.value(key, "", type=str)
            if not value:
                continue
            directories.append(value if os.path.isdir(value)
                                else os.path.dirname(value))
        return directories

    def _persistence_base(self, settings) -> str | None:
        """Carpeta donde persistir conteos/calibración como GeoPackage.

        Se prefiere la salida de la última corrida; después la carpeta del
        proyecto, el export y el config. Devuelve ``None`` si ninguna existe
        (se trabajará con capas de memoria y se avisará).
        """
        project = QgsProject.instance()
        home = project.homePath() or ""
        project_file = project.fileName() or ""
        return existing_dir(
            settings.value(KEY_RUN_OUTPUT, "", type=str),
            home or project_file,
            settings.value(KEY_EXPORT_OUT_DIR, "", type=str),
            settings.value(KEY_RUN_CONFIG, "", type=str),
        )

    def _confirm_network_layer(self, layer) -> bool:
        """Pregunta antes de usar como red una capa que solo tiene ``id``."""
        try:
            answer = QMessageBox.question(
                self.iface.mainWindow(), "QGIS2MATSim",
                f"La capa «{layer.name()}» tiene un campo de id pero no "
                "señales de red MATSim (capacity/freespeed/from_id/to_id). "
                "¿Usarla como red para la calibración?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            return answer == QMessageBox.Yes
        except Exception:  # noqa: BLE001 - sin diálogo se falla cerrado
            return False

    def _load_counts(self, _checked=False):
        """«Cargar Conteos»: counts.xml/CSV → capa de puntos «Conteos»."""
        try:
            from matsimkit import read_counts

            settings = QgsSettings()
            last_dir = settings.value(KEY_COUNTS_DIR, "", type=str)
            path, _selected = QFileDialog.getOpenFileName(
                self.iface.mainWindow(), "Cargar conteos (counts.xml o CSV)",
                last_dir, COUNTS_FILTER)
            if not path:
                return
            counts = read_counts(path)

            project = QgsProject.instance()
            layer, _field = find_network_layer(
                self.iface, project, confirm=self._confirm_network_layer)
            note = ""
            if layer is not None:
                midpoints, _id_field = layer_midpoints(layer)
                crs = layer.crs()
                network_source = layer.name()
                if not crs.isValid():
                    note = (" La red no tiene CRS válido: la capa «Conteos» se "
                            "crea sin CRS y los puntos usan sus coordenadas.")
            else:
                source = find_network_source(self._network_search_dirs(settings))
                if source is None:
                    self.iface.messageBar().pushCritical(
                        "QGIS2MATSim",
                        "No hay red para situar los conteos: activa la capa de "
                        "links (campo id) o ejecuta/exporta un escenario con "
                        "network.xml u output_network.xml.")
                    return
                midpoints = network_midpoints(source)
                crs = project.crs()
                canvas = self.iface.mapCanvas()
                if (not crs.isValid()) and canvas is not None:
                    crs = canvas.mapSettings().destinationCrs()
                network_source = source
                if crs.isValid():
                    note = (f" La red XML no declara CRS: los puntos usan el "
                            f"CRS del proyecto ({crs.authid()}).")
                else:
                    note = (" La red XML no declara CRS y el proyecto no tiene "
                            "CRS: los puntos se dibujan con coordenadas crudas.")

            rows, missing = counts_rows(counts, midpoints)
            if not rows:
                sample = ", ".join(repr(link) for link in missing[:5])
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    f"Ningún link del conteo ({sample}) existe en la red: "
                    "revisa que los loc_id/refId sean ids de link de MATSim.")
                return

            layer = create_counts_layer(project, rows, crs)
            base = self._persistence_base(settings)
            if base:
                persisted = persist_layer(
                    project, layer, os.path.join(base, COUNTS_GPKG),
                    layer.name())
                if persisted is None:
                    note += (" No se pudo persistir «Conteos» como GeoPackage: "
                             "al reabrir el proyecto la capa no estará.")
            settings.setValue(KEY_COUNTS, path)
            settings.setValue(KEY_COUNTS_DIR, os.path.dirname(path))
            message = format_counts_message(
                counts, rows, missing, network_source) + note
            if missing:
                self.iface.messageBar().pushWarning("QGIS2MATSim", message)
            else:
                self.iface.messageBar().pushSuccess("QGIS2MATSim", message)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            self._report_calibration_error(exc, "cargar los conteos")

    def _export_counts(self, _checked=False):
        """«Exportar Conteos»: capa de puntos de QGIS → counts.xml v1."""
        try:
            from dataclasses import replace

            from matsimkit.counts import write_counts_xml

            layer = self.iface.activeLayer()
            rows, _extract_warnings = counts_export_rows(layer)
            project = QgsProject.instance()

            # Sin link_id en la capa: asignar el link más cercano por
            # distancia a la geometría de la red (una red XML no sirve, hace
            # falta la capa con geometrías).
            headers: list[str] = []
            for row in rows:
                for key in row:
                    if key not in headers:
                        headers.append(key)
            link_field = counts_link_field(headers)
            needs_snap = bool(rows) and (
                link_field is None
                or any(row.get(link_field) is None
                       or not str(row.get(link_field)).strip()
                       for row in rows))
            network_layer = None
            snap_warnings = ()
            if needs_snap:
                network_layer, _field = find_network_layer(
                    self.iface, project, confirm=self._confirm_network_layer)
                if network_layer is None:
                    self.iface.messageBar().pushCritical(
                        "QGIS2MATSim",
                        "La capa activa no tiene link_id asignado y no hay "
                        "una capa de red para asignarlo: activa la capa de "
                        "links de MATSim (con id y capacity/freespeed) o "
                        "asigna link_id a los puntos antes de exportar.")
                    return
                rows, snap_warnings = snap_counts_to_network(
                    rows, network_layer, SNAP_TOLERANCE_M,
                    source_crs=layer.crs())
            stations, warnings = counts_export_from_rows(rows)

            # x/y: CRS de la red si hay una; si no, el del proyecto. Sin CRS
            # utilizable o si la transformación falla, la estación va sin
            # coordenadas (MATSim las acepta opcionales).
            if network_layer is None:
                network_layer, _field = find_network_layer(self.iface, project)
            if (network_layer is not None
                    and network_layer.crs().isValid()):
                target_crs = network_layer.crs()
            elif project.crs().isValid():
                target_crs = project.crs()
            else:
                target_crs = None
            source_crs = layer.crs() if layer is not None else None
            if (target_crs is None or source_crs is None
                    or not source_crs.isValid()):
                stations = [replace(station, x=None, y=None)
                            for station in stations]
            elif source_crs != target_crs:
                transform = QgsCoordinateTransform(
                    source_crs, target_crs, project)
                moved = []
                for station in stations:
                    if station.x is None or station.y is None:
                        moved.append(station)
                        continue
                    try:
                        point = transform.transform(station.x, station.y)
                    except Exception:  # noqa: BLE001 - sin x/y es válido
                        moved.append(replace(station, x=None, y=None))
                    else:
                        moved.append(replace(station, x=point.x(),
                                             y=point.y()))
                stations = moved

            settings = QgsSettings()
            last_dir = settings.value(KEY_COUNTS_DIR, "", type=str)
            suggested = (os.path.join(last_dir, "counts.xml") if last_dir
                         else "counts.xml")
            path, _selected = QFileDialog.getSaveFileName(
                self.iface.mainWindow(),
                "Exportar conteos a counts.xml", suggested,
                "counts.xml (*.xml);;Todos los archivos (*)")
            if not path:
                return
            name = os.path.splitext(os.path.basename(path))[0]
            write_counts_xml(
                path, stations, name=name,
                desc=f"Conteos exportados desde «{layer.name()}»")
            settings.setValue(KEY_COUNTS, path)
            settings.setValue(KEY_COUNTS_DIR, os.path.dirname(path))

            summary = counts_export_summary(rows)
            message = format_counts_export_message(
                path, summary["stations"], summary["skipped_null"],
                summary["without_link"], summary["partial"])
            if snap_warnings:
                message += " " + " ".join(snap_warnings)
            if warnings or snap_warnings:
                self.iface.messageBar().pushWarning("QGIS2MATSim", message)
            else:
                self.iface.messageBar().pushSuccess("QGIS2MATSim", message)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            self._report_calibration_error(exc, "exportar los conteos")

    def _show_calibration(self, _checked=False):
        """«Ver Calibración»: calcula el GEH de la última corrida y lo pinta.

        Lee los conteos de la última acción «Cargar Conteos» y los volúmenes
        simulados de la salida registrada por el dock de ejecución
        (`QGIS2MATSim/run/output`). Etiqueta la escala (diario vs máximo
        horario) y la cobertura; sin capa de red, conteos o volúmenes no se
        pinta nada y el mensaje dice exactamente qué falta.
        """
        try:
            from matsimkit import calibrate, read_counts
            from matsimkit.calibration import summary

            settings = QgsSettings()
            project = QgsProject.instance()
            layer, target_field = find_network_layer(
                self.iface, project, confirm=self._confirm_network_layer)
            if layer is None or not target_field:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    "No hay capa de red activa con campo de id de link (id/"
                    "link_id): activa la capa «MATSim links» importada o "
                    "exportada antes de ver la calibración.")
                return

            counts_path = self._counts_path_or_none(settings)
            if counts_path is None:
                return
            volume_source = self._find_volume_file(settings)
            if volume_source is None:
                output_dir = settings.value(KEY_RUN_OUTPUT, "", type=str)
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim", format_no_volumes_message(output_dir))
                return

            counts = read_counts(counts_path)
            volumes = load_volumes(volume_source)
            scale = load_counts_scale(settings)
            results = calibrate(counts, volumes, scale=scale)
            report = summary(results, scale=scale)
            if not results:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim", "Los conteos no tienen links que comparar.")
                return
            if report["evaluated"] == 0 and report["hourly_links"] == 0:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    f"Ningún link del conteo se puede comparar con "
                    f"{os.path.basename(volume_source)}: o no están en el "
                    "archivo, o el conteo es diario de 0/0 y no hay GEH que "
                    "calcular. Revisa los ids de link y los volúmenes.")
                return

            table = build_geh_table(project, geh_rows(results), layer,
                                    target_field)
            if table is None:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    "No se pudo crear la tabla de calibración (GEH).")
                return
            base = self._persistence_base(settings)
            if base:
                persisted = persist_layer(
                    project, table, os.path.join(base, CALIBRATION_GPKG),
                    table.name())
                if persisted is None:
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        "No se pudo persistir la tabla de calibración: al "
                        "reabrir el proyecto el mapa quedará gris. Vuelve a "
                        "ejecutar «Ver Calibración».")
                else:
                    table = persisted

            if not join_geh_layer(layer, table, target_field):
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    f"No se pudo unir la tabla de GEH a «{layer.name()}»: "
                    f"ningún valor de link_id coincide con el campo "
                    f"«{target_field}». Comprueba que la capa es la red de la "
                    "corrida y que sus ids son los de MATSim.")
                return
            apply_geh_style(layer)
            message = format_calibration_message(
                report, volume_source, volumes.mode,
                volumes_are_hourly(volumes))
            self.iface.messageBar().pushSuccess("QGIS2MATSim", message)
            if report["scale"] == "horario":
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    f"Conteo parcial (cobertura {report['coverage']}/24 h): no "
                    "hay GEH diario; el mapa pinta el máximo horario "
                    "(geh_max_hora) y la tabla conserva el desglose por hora.")
            elif report["partial"] and not volumes_are_hourly(volumes):
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    f"{report['partial']} link(s) con conteo parcial no se "
                    "comparan contra el volumen diario; usa linkstats.txt o "
                    "completa esas estaciones a 24 h.")
            if report["unmatched"]:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    f"{report['unmatched']} link(s) del conteo no están en "
                    f"{os.path.basename(volume_source)}: quedan en gris "
                    "(sin GEH).")
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            self._report_calibration_error(exc, "calcular la calibración")

    def _counts_path_or_none(self, settings):
        """Ruta del último counts cargado, o ``None`` con mensaje crítico."""
        path = settings.value(KEY_COUNTS, "", type=str)
        if path and os.path.isfile(path):
            return path
        self.iface.messageBar().pushCritical(
            "QGIS2MATSim",
            "No hay conteos cargados: ejecuta antes «Cargar Conteos».")
        return None

    def _find_volume_file(self, settings):
        """Volúmenes de la salida registrada o de las carpetas de red, o ``None``."""
        output_dir = settings.value(KEY_RUN_OUTPUT, "", type=str)
        volume_source = find_volume_source(output_dir) if output_dir else None
        if volume_source is None:
            for directory in self._network_search_dirs(settings):
                volume_source = find_volume_source(directory)
                if volume_source is not None:
                    break
        return volume_source

    def _export_calibration_report(self, _checked=False):
        """«Reporte de Calibración»: HTML autocontenido de conteos vs simulado.

        Mismos insumos que «Ver Calibración» (conteos de la última carga,
        volúmenes de la salida registrada y escala persistida) pero SIN capa
        de red: escribe `REPORT_FILENAME` junto a la salida/conteos y lo abre
        con el navegador del sistema. El archivo se sobrescribe en cada
        ejecución, igual que las tablas GeoPackage de la calibración.
        """
        try:
            from matsimkit import calibrate, read_counts
            from matsimkit.calibration import summary

            settings = QgsSettings()
            counts_path = self._counts_path_or_none(settings)
            if counts_path is None:
                return
            volume_source = self._find_volume_file(settings)
            if volume_source is None:
                output_dir = settings.value(KEY_RUN_OUTPUT, "", type=str)
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim", format_no_volumes_message(output_dir))
                return

            counts = read_counts(counts_path)
            volumes = load_volumes(volume_source)
            scale = load_counts_scale(settings)
            results = calibrate(counts, volumes, scale=scale)
            report = summary(results, scale=scale)
            if not results:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim", "Los conteos no tienen links que comparar.")
                return
            if report["evaluated"] == 0 and report["hourly_links"] == 0:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    f"Ningún link del conteo se puede comparar con "
                    f"{os.path.basename(volume_source)}: o no están en el "
                    "archivo, o el conteo es diario de 0/0 y no hay GEH que "
                    "calcular. Revisa los ids de link y los volúmenes.")
                return

            document = build_calibration_report(
                results, report, counts_path=counts_path,
                volume_path=volume_source, mode=volumes.mode)
            base = (self._persistence_base(settings)
                    or os.path.dirname(counts_path))
            path = os.path.join(base, REPORT_FILENAME)
            with open(path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(document)
            if report["evaluated"]:
                detail = (f"{report['evaluated']} link(s) con GEH diario, "
                          f"{report['pct_ok']:.0f} % con GEH < 5.")
            else:
                detail = (f"{report['hourly_links']} link(s) con GEH horario "
                          "(conteo parcial, sin GEH diario).")
            self.iface.messageBar().pushSuccess(
                "QGIS2MATSim",
                f"Reporte de calibración generado en '{path}' ({detail})")
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            self._report_calibration_error(exc, "generar el reporte")
    def _load_simulation_results(self, _checked=False):
        """«Cargar resultados de simulación»: selecciona carpeta y carga output_*."""
        try:
            from qgis2matsim.layers import load_simulation_outputs
            from qgis.PyQt.QtWidgets import QFileDialog
            from qgis.PyQt.QtCore import QSettings

            settings = QSettings()
            last_dir = settings.value("qgis2matsim/lastLoadResultsDir", "", type=str)
            output_dir = QFileDialog.getExistingDirectory(
                self.iface.mainWindow(),
                "Seleccionar carpeta de salida de simulación MATSim",
                last_dir or "",
                QFileDialog.Option.ShowDirsOnly | QFileDialog.Option.DontResolveSymlinks)
            if not output_dir:
                return

            settings.setValue("qgis2matsim/lastLoadResultsDir", output_dir)

            loaded, warnings = load_simulation_outputs(output_dir, self.iface)

            if loaded:
                msg = f"Resultados cargados: {len(loaded)} capa(s)"
                self.iface.messageBar().pushSuccess("QGIS2MATSim", msg)
                QgsMessageLog.logMessage(msg, "QGIS2MATSim", Qgis.Success)
            else:
                msg = "No se encontraron archivos de salida MATSim en la carpeta"
                self.iface.messageBar().pushWarning("QGIS2MATSim", msg)
                QgsMessageLog.logMessage(msg, "QGIS2MATSim", Qgis.Warning)

            for w in warnings:
                self.iface.messageBar().pushWarning("QGIS2MATSim", w)

        except Exception as exc:  # noqa: BLE001
            self.iface.messageBar().pushCritical(
                "QGIS2MATSim", f"Error cargando resultados: {exc}")
            QgsMessageLog.logMessage(
                f"Error cargando resultados: {exc}", "QGIS2MATSim", Qgis.Critical)


    def _register_network_edits(self, _checked=False):
        """«Registrar ediciones de red»: buffer de la capa de red → journal.

        El usuario edita capacity/freespeed/length/permlanes/modes en la tabla
        de atributos de «MATSim links» (mk_links del GPKG de sesión) o DIBUJA
        nodos/links en «MATSim nodes»/«MATSim links»; esta acción journaliza
        los cambios SIN CONFIRMAR en el mismo GPKG (`Scenario.edit_session`:
        solo parsea la red, no el escenario entero) y confirma la capa. Las
        EDICIONES viajan como siempre (R2: solo los cambios); las ALTAS viajan
        como creaciones (`Scenario.add_link`/`add_node`), así el export añade
        los <link>/<node> nuevos al XML. Si un link nuevo usa como extremos
        nodos DIBUJADOS sin registrar en la hermana «MATSim nodes», sus
        altas se journalizan en la misma sesión (antes que los links) y la
        capa hermana también se confirma (0.9.6). Topología e id se
        rechazan con motivo; la geometría no existe en el XML de red y
        solo se avisa. Si algo falla, el journal se revierte DE VERDAD
        (`rollback_journal_since`): cada add_*/edit_attr commitea su
        propio savepoint y close() NO deshace nada a medias.
        """
        try:
            layer = self.iface.activeLayer()
            gpkg = layer_gpkg_path(layer.source()) if layer is not None else None
            table = session_table(layer.source()) if layer is not None else None
            if layer is None or gpkg is None or table is None:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    "Activa una capa «MATSim links» o «MATSim nodes» del "
                    "GPKG importado antes de registrar ediciones (la capa "
                    "activa no es de un GeoPackage de sesión).")
                return
            buffer = layer.editBuffer()
            if buffer is None:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    f"«{layer.name()}» no está en edición: activa «Conmutar "
                    "edición», cambia capacity/freespeed/length/permlanes/modes "
                    "en la tabla de atributos o dibuja nodos/links y vuelve a "
                    "ejecutar «Registrar ediciones de red».")
                return
            changed = buffer.changedAttributeValues()
            added = buffer.addedFeatures()
            deleted = buffer.deletedFeatureIds()
            if not changed and not added and not deleted:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    f"«{layer.name()}» no tiene cambios sin guardar que "
                    "registrar.")
                return
            if buffer.changedGeometries():
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    "La capa tiene geometrías movidas: el XML de red se "
                    "define por nodos (from/to), no por geometría, y esos "
                    "cambios NO viajan al journal.")

            fields = layer.fields()
            names = {index: fields.at(index).name()
                     for index in range(fields.count())}
            # Altas: los attrs están en el PROPIO feature del buffer (los fids
            # negativos no existen en el provider todavía); el autollenado ya
            # llenó id/length/extremos si el usuario no los escribió.
            created_plain = {fid: {names[index]: feature.attribute(index)
                                   for index in range(fields.count())}
                             for fid, feature in added.items()}
            created_ids = {fid: values.get("id")
                           for fid, values in created_plain.items()}
            if table == "mk_links":
                creates, create_rejected = link_create_rows(created_plain,
                                                            created_ids)
                plain = {fid: {names[index]: value
                               for index, value in per_field.items()}
                         for fid, per_field in changed.items()}
                link_ids = {}
                for fid in plain:
                    # id del PROVIDER (valor confirmado), no del buffer: si el
                    # usuario cambió el id en esta edición, el journal debe
                    # apuntar al link que existe en la red; el cambio de id ya
                    # se rechaza como topología (link_edit_rows).
                    request = QgsFeatureRequest(fid)
                    request.setFlags(QgsFeatureRequest.NoGeometry)
                    feats = list(layer.dataProvider().getFeatures(request))
                    committed = feats[0] if feats else None
                    value = committed["id"] if committed is not None else None
                    if value is not None and hasattr(value, "isNull") \
                            and value.isNull():
                        value = None  # QVariant NULL (PyQt no lo convierte)
                    link_ids[fid] = value
                edits, edit_rejected = link_edit_rows(plain, link_ids)
                # Bajas: obtener ids del provider para features borrados
                link_ids_deleted = {}
                for fid in deleted:
                    request = QgsFeatureRequest(fid)
                    request.setFlags(QgsFeatureRequest.NoGeometry)
                    feats = list(layer.dataProvider().getFeatures(request))
                    committed = feats[0] if feats else None
                    value = committed["id"] if committed is not None else None
                    if value is not None and hasattr(value, "isNull") \
                            and value.isNull():
                        value = None
                    link_ids_deleted[fid] = value
                deletes, delete_rejected = link_delete_rows(link_ids_deleted)
            else:
                creates, create_rejected = node_create_rows(created_plain,
                                                            created_ids)
                edits, edit_rejected = [], []
                if changed:
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        f"{len(changed)} cambio(s) de nodos YA existentes no "
                        "viajan al journal todavía (solo las altas de nodos): "
                        "el export mantiene el nodo original.")
                # Bajas de nodos
                node_ids_deleted = {}
                for fid in deleted:
                    request = QgsFeatureRequest(fid)
                    request.setFlags(QgsFeatureRequest.NoGeometry)
                    feats = list(layer.dataProvider().getFeatures(request))
                    committed = feats[0] if feats else None
                    value = committed["id"] if committed is not None else None
                    if value is not None and hasattr(value, "isNull") \
                            and value.isNull():
                        value = None
                    node_ids_deleted[fid] = value
                deletes, delete_rejected = node_delete_rows(node_ids_deleted)

            from matsimkit import Scenario

            # Nodos dibujados SIN registrar en la capa hermana «MATSim
            # nodes»: si un link nuevo los usa como extremo, sus altas se
            # journalizan AQUÍ (misma sesión, ANTES que los links) en vez
            # de exigir al usuario registrar primero la otra capa. Como la
            # confirmación de la hermana es de TODO su buffer, TODAS sus
            # altas pendientes deben poder journalizarse.
            sibling = None
            sibling_creates: list[dict] = []
            sibling_rejected: list[dict] = []
            sibling_ids: dict = {}
            if table == "mk_links":
                from .layers import _pythonize, _sibling_session_layer
                sibling = _sibling_session_layer(layer, "mk_nodes")
                if sibling is not None and sibling.isEditable():
                    sbuffer = sibling.editBuffer()
                    sadded = sbuffer.addedFeatures() if sbuffer else {}
                    if sadded:
                        sfields = sibling.fields()
                        snames = {index: sfields.at(index).name()
                                  for index in range(sfields.count())}
                        splain = {fid: {snames[index]:
                                           feature.attribute(index)
                                       for index in range(sfields.count())}
                                  for fid, feature in sadded.items()}
                        sibling_ids = {fid: _pythonize(values.get("id"))
                                       for fid, values in splain.items()}
                        sibling_creates, sibling_rejected = node_create_rows(
                            splain, sibling_ids)

            sc = Scenario.edit_session(gpkg)
            # marca de atomicidad: cada add_*/edit_attr commitea SU savepoint,
            # así que un fallo a mitad NO lo deshace close() — el journal se
            # revierte explícitamente con rollback_journal_since (B1).
            pre_max = sc.conn.execute(
                "SELECT COALESCE(MAX(gid), 0) FROM mk_journal").fetchone()[0]
            try:
                doc = sc.docs["network"]
                failed: list[str] = []
                node_altas: list[dict] = []
                if table == "mk_links" and sibling is not None:
                    # extremos de los links nuevos que aún no existen en
                    # la red; si están dibujados en la hermana se
                    # registran aquí (0.9.6): add_link los exige.
                    needed = set()
                    for entry in creates:
                        for node_id in (entry["attrs"].get("from_id"),
                                        entry["attrs"].get("to_id")):
                            if node_id and node_id not in doc.nodes:
                                needed.add(node_id)
                    # misma normalización que link_create_rows (attr_text):
                    # str() crudo rompería con QVariant double ("9.0") o
                    # espacios.
                    drawn = {attr_text(value)
                             for value in sibling_ids.values()
                             if value is not None and str(value).strip() != ""}
                    if needed & drawn:
                        # confirmar la hermana compromete TODO su buffer:
                        # cualquier alta dibujada que no pueda journalizarse
                        # aborta el registro completo (nada a medias).
                        node_altas = sibling_creates
                        for rejection in sibling_rejected:
                            pending_id = sibling_ids.get(rejection["fid"])
                            label = (f"nodo '{attr_text(pending_id)}'"
                                     if pending_id not in (None, "")
                                     else "un nodo dibujado")
                            failed.append(f"{label}: {rejection['reason']}")
                        for entry in node_altas:
                            if entry["node_id"] in doc.nodes:
                                failed.append(f"{entry['node_id']}: id de "
                                              "nodo duplicado en la red")
                                continue
                            if not sc.add_node(entry["node_id"],
                                               entry["attrs"]):
                                failed.append(f"{entry['node_id']}: la red "
                                              "no aceptó el alta de nodo")
                for entry in creates:
                    eid = (entry["link_id"] if table == "mk_links"
                           else entry["node_id"])
                    attrs = entry["attrs"]
                    if eid in (doc.links if table == "mk_links"
                               else doc.nodes):
                        failed.append(f"{eid}: id duplicado en la red")
                        continue
                    if table == "mk_links":
                        faltan = [n for n in (attrs.get("from_id"),
                                              attrs.get("to_id"))
                                  if n not in doc.nodes]
                        if faltan:
                            failed.append(
                                f"{eid}: nodo(s) extremo(s) inexistente(s): "
                                + ", ".join(faltan)
                                + " — dibuja el nodo en «MATSim nodes» y "
                                "vuelve a ejecutar esta acción")
                            continue
                        ok = sc.add_link(eid, attrs)
                    else:
                        ok = sc.add_node(eid, attrs)
                    if not ok:
                        failed.append(f"{eid}: la red no aceptó el alta")
                for entry in edits:
                    if not sc.edit_attr("network", entry["link_id"],
                                        entry["attr"], entry["value"]):
                        failed.append(f"{entry['link_id']}: el link no existe "
                                      "en la red")
                # Bajas: procesar deletes
                for entry in deletes:
                    if table == "mk_links":
                        if not sc.delete_link(entry["link_id"]):
                            failed.append(f"{entry['link_id']}: el link no existe "
                                          "en la red para borrar")
                    else:
                        if not sc.delete_node(entry["node_id"]):
                            failed.append(f"{entry['node_id']}: el nodo no existe "
                                          "en la red para borrar")
                if not failed:
                    sc.conn.commit()
                else:
                    # B1: revertir de verdad lo journalizado a medias (el
                    # reintento no debe chocar con ids duplicados).
                    sc.conn.rollback()
                    sc.rollback_journal_since(pre_max)
            finally:
                sc.close()
            if failed:
                detail = "; ".join(failed[:5])
                if len(failed) > 5:
                    detail += f" …y {len(failed) - 5} más"
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    f"No se pudo registrar {len(failed)} alta(s)/cambio(s): "
                    f"{detail}. NADA quedó registrado y la capa sigue sin "
                    "confirmar: corrige y reintenta.")
                return
            from .layers import set_journal_commit
            # M2: la marca es global — si un commit lanza, debe quedar
            # SIEMPRE apagada o silenciaría avisos de guardado directo de
            # cualquier capa por el resto de la sesión.
            set_journal_commit(True)
            try:
                committed = layer.commitChanges()
                sibling_committed = True
                if node_altas and sibling is not None:
                    sibling_committed = sibling.commitChanges()
            finally:
                set_journal_commit(False)
            problems = []
            if not committed:
                errors = "; ".join(layer.commitErrors() or ["sin detalle"])
                problems.append(f"«{layer.name()}» ({errors})")
            if node_altas and sibling is not None and not sibling_committed:
                errors = "; ".join(sibling.commitErrors() or ["sin detalle"])
                problems.append(f"«{sibling.name()}» ({errors})")
            if problems:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    f"Registradas {len(creates) + len(node_altas)} alta(s) y "
                    f"{len(edits)} cambio(s) en el journal del GPKG, pero "
                    "QGIS no pudo confirmar " + " y ".join(problems)
                    + ": las tablas mk_* quedaron desincronizadas. Confirma "
                    "la capa a mano; NO reimportes sin confirmar "
                    "(reimportar recrea el GPKG y perdería el journal).")
            extra = (f" (+{len(node_altas)} alta(s) de nodos dibujados en "
                     f"«{sibling.name()}», capa hermana confirmada)"
                     if node_altas else "")
            message = (f"Registradas {len(creates)} alta(s), {len(edits)} "
                       f"cambio(s) y {len(deletes)} baja(s){extra} en el "
                       "journal: el export los aplicará y la capa quedó "
                       "confirmada.")
            detail = format_rejections(create_rejected + edit_rejected + delete_rejected)
            if node_altas and sibling is not None:
                # M1: el commit de la hermana confirma TODO su buffer, pero
                # solo las ALTAS viajan al journal — el resto queda solo en
                # la tabla y hay que decirlo, no callarlo.
                sbuffer = sibling.editBuffer()
                drift = (0 if sbuffer is None else
                         len(sbuffer.deletedFeatureIds())
                         + len(sbuffer.changedAttributeValues())
                         + len(sbuffer.changedGeometries()))
                if drift:
                    detail = "; ".join(filter(None, [
                        detail,
                        f"{drift} cambio(s)/baja(s) de nodos YA "
                        "existentes confirmados en la tabla SIN journal "
                        "(el export mantiene el nodo original)"]))
            if detail:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim", f"{message} Rechazos: {detail}")
            else:
                self.iface.messageBar().pushSuccess("QGIS2MATSim", message)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            self._report_calibration_error(exc, "registrar las ediciones de red")

    def _warn_ignored_replay(self, source):
        """Avisa de entradas del journal que el replay de red NO pudo aplicar.

        Acepta un `Scenario` (usa su ``journal_report``) o el dict que devuelve
        `split_logic.apply_split` (con la clave ``ignored``). Una entrada
        descartada deja el GPKG desincronizado del journal: el usuario debe ver
        el motivo, no descubrirlo al exportar.
        """
        report = getattr(source, "journal_report", None)
        if report is None and isinstance(source, dict):
            report = source
        ignored = (report or {}).get("ignored") or []
        if not ignored:
            return
        detail = "; ".join(
            f"{entry.get('entity_type')} '{entry.get('entity_id')}': "
            f"{entry.get('reason')}" for entry in ignored[:5])
        if len(ignored) > 5:
            detail += f" …y {len(ignored) - 5} más"
        self.iface.messageBar().pushWarning(
            "QGIS2MATSim",
            f"{len(ignored)} entrada(s) del journal no se pudieron reaplicar "
            f"({detail}): el GPKG puede quedar desincronizado del journal.")

    def _split_network_link(self, _checked=False):
        """«Dividir link en un punto»: corte interactivo de un link (F5.4).

        Exige una capa de sesión activa y su hermana «MATSim links» SIN
        edición (un buffer abierto pisaría las tablas que reescribe el corte).
        Activa un `QgsMapTool` que captura un clic, calcula el link y el plan
        de corte y pide confirmación; la aplicación del plan (journal + tablas
        + recarga de AMBAS capas) la hace `_on_split_click`.
        """
        try:
            # relanzar la acción con el tool ya activo no debe apilar tools
            self._finish_split_tool()
            layer = self.iface.activeLayer()
            gpkg = layer_gpkg_path(layer.source()) if layer is not None else None
            table = session_table(layer.source()) if layer is not None else None
            if layer is None or gpkg is None or table is None:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    "Activa una capa «MATSim links» o «MATSim nodes» del "
                    "GPKG importado antes de dividir un link (la capa activa "
                    "no es de un GeoPackage de sesión).")
                return
            from .layers import _sibling_session_layer

            links = (layer if table == "mk_links"
                     else _sibling_session_layer(layer, "mk_links"))
            nodes = (layer if table == "mk_nodes"
                     else _sibling_session_layer(layer, "mk_nodes"))
            if links is None:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    "No se encontró la capa «MATSim links» del mismo "
                    "GeoPackage: el corte necesita el trazado para proyectar "
                    "el punto.")
                return
            if nodes is None:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    "No se encontró la capa «MATSim nodes» del mismo "
                    "GeoPackage: el corte crea/reusa un nodo y necesita sus "
                    "ids.")
                return
            for target in (links, nodes):
                if target.isEditable():
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        f"«{target.name()}» está en edición: confirma o "
                        "descarta sus cambios antes de dividir un link (un "
                        "buffer sin confirmar pisaría las tablas reescritas).")
                    return
            canvas = self.iface.mapCanvas()
            self.split_previous_tool = canvas.mapTool()
            self.split_tool = SplitLinkTool(
                canvas,
                lambda point: self._on_split_click(point, links, nodes, gpkg),
                self._finish_split_tool)
            canvas.setMapTool(self.split_tool)
            self.iface.messageBar().pushInfo(
                "QGIS2MATSim",
                "Haz clic sobre el link que quieres dividir (Esc para "
                "cancelar).")
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            self._report_calibration_error(exc, "activar «Dividir link en un punto»")

    def _on_split_click(self, point, links, nodes, gpkg):
        """Clic del map tool: busca el link, confirma el plan y lo aplica."""
        try:
            # La capa pudo ENTRAR en edición entre activar el tool y el clic:
            # un buffer sin confirmar pisaría las tablas que reescribe el corte,
            # así que se aborta y se desactiva el tool.
            for target in (links, nodes):
                if target.isEditable():
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        f"«{target.name()}» entró en edición: confirma o "
                        "descarta sus cambios antes de dividir un link. El "
                        "corte no se aplicó.")
                    self._finish_split_tool()
                    return
            canvas = self.iface.mapCanvas()
            layer_point = map_point_to_layer(canvas, links, point)
            hit = nearest_link(links, layer_point, pixel_tolerance(canvas, links))
            if hit is None:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    "No hay ningún link a menos de ~12 px del clic: pulsa "
                    "sobre el trazado o acerca el mapa.")
                return
            _fid, feature = hit
            plan = split_plan(links, nodes, feature, layer_point)
            if plan is None:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    "No se pudo calcular el corte: el link no tiene geometría "
                    "usable o no declara una length válida (> 0).")
                return
            if plan.get("reason"):
                self.iface.messageBar().pushWarning("QGIS2MATSim", plan["reason"])
                return
            facilities = count_referencing_facilities(gpkg, plan["link_id"])
            answer = QMessageBox.question(
                self.iface.mainWindow(), "QGIS2MATSim",
                format_split_summary(plan, facilities),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes)
            if answer != QMessageBox.StandardButton.Yes:
                self._finish_split_tool()
                return
            try:
                result = apply_split(gpkg, plan)
            except ValueError as exc:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim", f"No se aplicó el corte: {exc}")
                return
            self._warn_ignored_replay(result)
            for target in (links, nodes):
                target.reload()
                target.triggerRepaint()
            self._finish_split_tool()
            message = (
                f"Link '{result['first_id']}' dividido en el nodo "
                f"'{result['node_id']}': mitad-1 '{result['first_id']}' y "
                f"mitad-2 '{result['second_id']}' registradas en el journal.")
            if facilities:
                message += (f" {facilities} facility(ies) siguen enlazadas a "
                            f"'{result['first_id']}' (conserva el id).")
            self.iface.messageBar().pushSuccess("QGIS2MATSim", message)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            self.iface.messageBar().pushCritical(
                "QGIS2MATSim", f"No se pudo dividir el link: {exc}")

    def _finish_split_tool(self):
        """Desactiva el tool del corte y restaura el map tool anterior."""
        if self.split_tool is None:
            return
        try:
            canvas = self.iface.mapCanvas()
            tool = self.split_tool
            previous = self.split_previous_tool
            self.split_tool = None
            self.split_previous_tool = None
            if canvas.mapTool() is tool:
                canvas.unsetMapTool(tool)
                if previous is not None:
                    canvas.setMapTool(previous)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            self.split_tool = None
            self.split_previous_tool = None
            QgsMessageLog.logMessage(str(exc), "QGIS2MATSim", Qgis.Warning)

    def _undo_network_edits(self, _checked=False):
        """«Deshacer ediciones de red»: revierte el grupo «edit» del journal."""
        self._reapply_network_edits("undo")

    def _redo_network_edits(self, _checked=False):
        """«Rehacer ediciones de red»: reaplica el grupo «edit» del journal."""
        self._reapply_network_edits("redo")

    def _reapply_network_edits(self, verb: str):
        """Deshacer/rehacer las ediciones registradas del GPKG de sesión.

        Usa `Scenario.undo_group`/`redo_group` (cada reversión/reaplicación se
        journaliza, así el export la reproduce) y reescribe ``mk_links`` desde
        la red; la capa de QGIS se recarga del GPKG. Exige la capa SIN
        edición: un buffer sin confirmar pisaría la tabla recién reescrita.
        """
        undo = verb == "undo"
        try:
            layer = self.iface.activeLayer()
            gpkg = layer_gpkg_path(layer.source()) if layer is not None else None
            if layer is None or gpkg is None:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    f"Activa la capa «MATSim links» del GPKG importado antes "
                    f"de {verb} ediciones (la capa activa no es de un "
                    "GeoPackage de sesión).")
                return
            if layer.isEditable():
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    f"«{layer.name()}» está en edición: confirma o descarta "
                    f"sus cambios antes de {verb} ediciones (un buffer sin "
                    "confirmar pisaría la tabla reescrita).")
                return
            from matsimkit import Scenario

            sc = Scenario.edit_session(gpkg)
            self._warn_ignored_replay(sc)
            try:
                if undo:
                    result = sc.undo_group("edit")
                else:
                    result = sc.redo_group("edit")
                applied = result.get("reverted", result.get("reapplied", 0))
                if not applied and not result.get("skipped"):
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        ("No hay ediciones registradas que deshacer: aún no "
                         "se ejecutó «Registrar ediciones de red» sobre este "
                         "GPKG." if undo else
                         "No hay ediciones que rehacer: no se deshizo nada, "
                         "reaplicar es un no-op."))
                    return
                sc.sync_links_table()
                sc.sync_nodes_table()
                sc.conn.commit()
            finally:
                sc.close()
            layer.reload()
            layer.triggerRepaint()
            from .layers import _sibling_session_layer

            nodes = _sibling_session_layer(layer, "mk_nodes")
            if nodes is not None:
                nodes.reload()
                nodes.triggerRepaint()
            message = (f"Deshechas {format_undo_result(result)} del journal: "
                       "el export ya no las aplicará."
                       if undo else
                       f"Reaplicadas {format_undo_result(result)} del journal: "
                       "el export las aplicará de nuevo.")
            self.iface.messageBar().pushSuccess("QGIS2MATSim", message)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            self._report_calibration_error(exc, f"{verb} las ediciones de red")

    def _restore_network_style(self, _checked=False):
        """Devuelve a la capa de red el estilo guardado antes del GEH."""
        try:
            layer, _field = find_network_layer(
                self.iface, QgsProject.instance(),
                confirm=self._confirm_network_layer)
            if layer is None:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    "No hay capa de red activa para restaurar la simbología.")
                return
            if restore_previous_style(layer):
                self.iface.messageBar().pushSuccess(
                    "QGIS2MATSim",
                    f"Simbología previa restaurada en «{layer.name()}».")
            else:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    f"«{layer.name()}» no tiene una simbología guardada por "
                    "QGIS2MATSim (aún no se aplicó la calibración o ya se "
                    "restauró).")
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            QgsMessageLog.logMessage(str(exc), "QGIS2MATSim", Qgis.Critical)
            self.iface.messageBar().pushCritical(
                "QGIS2MATSim", f"No se pudo restaurar la simbología: {exc}")

    def _report_calibration_error(self, exc, action: str):
        """Mensaje accionable de un fallo de F4 (nunca se traga el detalle)."""
        try:
            from matsimkit.calibration import CalibrationError
            from matsimkit.compress import CompressUnavailable
            from matsimkit.counts import CountsError
        except ImportError:
            text = f"{MISSING_DEPENDENCY_MSG} ({exc})"
        else:
            known = (CompressUnavailable, CountsError, CalibrationError,
                     CalibrationWorkError)
            if isinstance(exc, known):
                text = str(exc)
            else:
                QgsMessageLog.logMessage(
                    f"{type(exc).__name__}: {exc}", "QGIS2MATSim", Qgis.Critical)
                text = f"Error inesperado al {action}: {exc}"
        self.iface.messageBar().pushCritical("QGIS2MATSim", text)
