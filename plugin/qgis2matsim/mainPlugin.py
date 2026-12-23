"""Orquestador del plugin QGIS2MATSim: ciclo de vida, menús y docks.

La toolbar tiene UN solo icono, «Panel de Control MATSim», que alterna el
dock de ejecución (retitulado «Panel de Control MATSim»). El menú `&QGIS2MATSim`
agrupa las acciones en cuatro submenús: «Datos» (importar, exportar),
«Análisis» (validación, conteos, calibración, reporte), «Simulación»
(ejecución) y «Edición» (ediciones de red y simbología). Además registra el
proveedor de Processing (`qgis2matsim`: importar/exportar/validar como
algoritmos headless, `processing_provider.py`).

Este módulo solo orquesta: alta/baja de GUI, menús, docks, diálogos de
import/export y los hooks del proyecto. Los dominios viven en módulos con
dueño único y se componen como mixins de `MatsimPlugin`:

* `calibration_actions.py` — conteos, calibración, reporte y simbología GEH.
* `network_edits.py` — journal y deshacer/rehacer; `network_edits_tools.py` —
  corte de link, mover nodo, vía bidireccional, inversión de sentido y
  recableo de un extremo a otro nodo.
* `network_tools_actions.py` — herramientas «Mover nodo» / vía / sentido (3.2).
* `simwrapper_actions.py` — abrir la salida en SimWrapper y cerrar su servidor.
* `transit_actions.py` — editor de transporte público (dock + GPKG) (3.3).
* `changesets_actions.py` — variantes del journal: guardar/activar/comparar (3.3).
* `results_actions.py` — carga de los `output_*` de la simulación.
* `plugin_tasks.py` — infraestructura mínima de `QgsTask` (`TaskHost`).

`readProject` avisa si un proyecto guardado tiene estilo de calibración sin
datos GEH (tabla no persistida).
"""

import os

from qgis.core import (Qgis, QgsApplication, QgsMessageLog, QgsProject,
                       QgsSettings)
from qgis.PyQt.QtCore import Qt, QTimer
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QAction, QFileDialog, QMenu

from .bulk_edit_actions import BULK_EDIT_ACTION, BulkEditActions
from .calibration_actions import CalibrationActions, export_counts
from .changesets_actions import ChangesetsActions
from .counts_layers import layers_with_stale_geh_style
from .dialogs import ExportDialog, ImportDialog
from .eqasim_actions import (DIALOG_ATTRS as EQASIM_DIALOG_ATTRS,
                             EQASIM_ACTION, EqasimActions,
                             action_specs as eqasim_action_specs)
from .population_actions import (DIALOG_ATTRS as POPULATION_DIALOG_ATTRS,
                                 GLOBFP_ACTION, POPULATION_ACTION,
                                 PopulationActions,
                                 action_specs as population_action_specs)
from .import_logic import warmup_pyproj
from .isochrones_actions import ISOCHRONE_ACTION, IsochroneActions
from .static_assign_actions import (STATIC_ASSIGN_ACTION,
                                    STATIC_ASSIGN_TITLE,
                                    StaticAssignActions)
from .tp_coverage_actions import (TP_COVERAGE_ACTION, TP_COVERAGE_TITLE,
                                  TpCoverageActions)
from .network_edits import NetworkEdits
from .network_edits_tools import NetworkEditsTools
from .network_tools_actions import NetworkToolsActions
from .osm_actions import (DIALOG_ATTRS as OSM_DIALOG_ATTRS,
                          IMPORT_OSM_ACTION, OsmImportActions,
                          action_specs as osm_action_specs)
from .panel import ValidationPanel
from .panel_quick_adjust import QuickAdjustmentPanel
from .plugin_tasks import TaskHost
from .project_actions import (DEMO_ACTION, DIALOG_ATTRS as PROJECT_DIALOG_ATTRS,
                              NEW_PROJECT_ACTION, OPEN_PROJECT_ACTION,
                              ProjectSetupActions,
                              action_specs as project_action_specs)
from .results_actions import ResultsActions
from .run_panel import RunPanel, cancel_active_run
from .simwrapper_actions import SimWrapperActions
from .toolchain_assistant import ToolchainAssistantDialog
from .transit_actions import TransitActions

MENU_NAME = "&QGIS2MATSim"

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
SIMWRAPPER_ACTION = "qgis2matsimSimWrapper"
MOVE_NODE_ACTION = "qgis2matsimMoveNode"
BIDIRECTIONAL_ACTION = "qgis2matsimBidirectionalLink"
REVERSE_LINK_ACTION = "qgis2matsimReverseLink"
RECONNECT_LINK_ACTION = "qgis2matsimReconnectLink"
TRANSIT_ACTION = "qgis2matsimTransitEditor"
CHANGESETS_ACTION = "qgis2matsimChangesets"
TOOLCHAIN_ASSISTANT_ACTION = "qgis2matsimToolchainAssistant"

#: Agrupación del menú `&QGIS2MATSim`: (título del submenú, objectNames de las
#: acciones, en orden). El icono único de toolbar (PANEL_ACTION) no está en
#: el menú: su dock ya es alcanzable desde «Simulación».
MENU_GROUPS = (
    ("Datos", (NEW_PROJECT_ACTION, OPEN_PROJECT_ACTION, DEMO_ACTION,
               IMPORT_ACTION, IMPORT_OSM_ACTION, EQASIM_ACTION,
               POPULATION_ACTION, GLOBFP_ACTION, EXPORT_ACTION)),
    ("Análisis", (VALIDATE_ACTION, COUNTS_ACTION, EXPORT_COUNTS_ACTION,
                  CALIBRATE_ACTION, REPORT_ACTION, ISOCHRONE_ACTION,
                  TP_COVERAGE_ACTION, STATIC_ASSIGN_ACTION,
                  LOAD_RESULTS_ACTION, SIMWRAPPER_ACTION)),
    ("Simulación", (RUN_ACTION, TOOLCHAIN_ASSISTANT_ACTION)),
    ("Edición", (EDIT_ACTION, BULK_EDIT_ACTION, SPLIT_ACTION, MOVE_NODE_ACTION,
                 BIDIRECTIONAL_ACTION, REVERSE_LINK_ACTION,
                 RECONNECT_LINK_ACTION,
                 QUICK_ADJUST_ACTION, TRANSIT_ACTION, CHANGESETS_ACTION,
                 UNDO_ACTION, REDO_ACTION, RESTORE_STYLE_ACTION)),
)

class MatsimPlugin(TaskHost, SimWrapperActions, NetworkToolsActions, BulkEditActions,
                   ProjectSetupActions, OsmImportActions, EqasimActions,
                   PopulationActions,
                   TransitActions, ChangesetsActions, ResultsActions,
                   NetworkEdits, NetworkEditsTools, CalibrationActions,
                   IsochroneActions, TpCoverageActions, StaticAssignActions):
    """Ciclo de vida del plugin: alta de GUI en initGui y limpieza en unload.

    `TaskHost` aporta `_submit_task`/`_run_background`; los demás mixins, los
    slots de su dominio. Este módulo no implementa lógica de negocio.
    """

    def __init__(self, iface):
        self.iface = iface
        self.plugin_dir = os.path.dirname(__file__)
        self.actions = []
        self.slots = {}
        self.menu_groups = []
        self.matsim_menu = None
        self.provider = None
        self.import_dialog = None
        self.export_dialog = None
        self.new_project_dialog = None
        self.osm_import_dialog = None
        self.eqasim_dialog = None
        self.population_dialog = None
        self.globfp_dialog = None
        self.toolchain_assistant_dialog = None
        self.validation_dock = None
        self.run_dock = None
        self.about_to_quit_connected = False
        self.project_read_connected = False
        #: Map tool del corte (F5.4) y el que estaba activo antes de lanzarlo.
        self.split_tool = None
        self.quick_adjust_dock = None
        self.quick_adjust_tool = None
        #: Servidor efímero de SimWrapper (stop_fn) y su puerto.
        self.simwrapper_stop = None
        self.simwrapper_port = 0
        #: Editor de transporte público y diálogo de changesets.
        self.transit_dock = None
        self.changesets_dialog = None
        #: Map tool «Mover nodo» (3.2).
        self.move_node_tool = None
        self.move_node_previous_tool = None
        self.move_node_nodes_layer = None

    def _clear_matsim_menu(self):
        """Limpia entradas duplicadas del menú QGIS2MATSim.

        Quita un menú QGIS2MATSim de primer nivel huérfano (quedó tras un reload
        sin unload) y las entradas históricas en Co&mplementos (instalaciones
        anteriores a la migración a menú propio). Sin ventana principal (tests
        headless, `iface` mínimo) no hay menú que limpiar: la función es un
        no-op seguro en vez de desreferenciar None.
        """
        window = self.iface.mainWindow()
        if window is None:
            return
        menu_bar = window.menuBar()
        if menu_bar is None:
            return
        for action in menu_bar.actions():
            if 'matsim' in action.text().lower():
                menu_bar.removeAction(action)
                action.deleteLater()
                print(f"Eliminado menú QGIS2MATSim de primer nivel: {action.text()}")
                continue
            if 'complementos' in action.text().lower() or 'plugins' in action.text().lower():
                plugins_menu = action.menu()
                if plugins_menu:
                    for sub_action in list(plugins_menu.actions()):
                        if 'matsim' in sub_action.text().lower():
                            plugins_menu.removeAction(sub_action)
                            sub_action.deleteLater()
                            print(f"Eliminado menú QGIS2MATSim duplicado: {sub_action.text()}")


    def initGui(self):
        """Crea las acciones, el menú y los iconos de toolbar."""
        if self.actions:  # initGui idempotente: limpieza previa si falta unload
            self.unload()
        # El backend de CRS (osr: el PROJ del propio QGIS) se registra aquí,
        # en el hilo GUI, antes de que cualquier QgsTask (import/export/
        # validación/ejecución) use CRS desde un hilo secundario: importar
        # pyproj pip en QGIS son dos PROJ en un proceso y terminaba en
        # access violation. La reactivación del fallback pyproj precede al
        # warm-up para que su caída a pyproj (osgeo ausente) siga
        # funcionando tras un unload previo (R3 de 0.11.13).
        try:
            from matsimkit.crs import allow_pyproj_fallback

            allow_pyproj_fallback(True)
        except Exception:  # noqa: BLE001 - initGui nunca propaga
            pass
        warning = warmup_pyproj()
        if warning:
            QgsMessageLog.logMessage(warning, "QGIS2MATSim", Qgis.Warning)
        # Limpiar menú QGIS2MATSim existente para evitar duplicados al recargar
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
                "Configurar herramientas…",
                TOOLCHAIN_ASSISTANT_ACTION,
                self._open_toolchain_assistant,
                icon_path,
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
                "Calcular Isócrona…",
                ISOCHRONE_ACTION,
                self._open_isochrone,
                icon_path,
            ),
            self._create_action(
                TP_COVERAGE_TITLE,
                TP_COVERAGE_ACTION,
                self._open_tp_coverage,
                icon_path,
            ),
            self._create_action(
                STATIC_ASSIGN_TITLE,
                STATIC_ASSIGN_ACTION,
                self._open_static_assign,
                icon_path,
            ),
            self._create_action(
                "Abrir salida en SimWrapper",
                SIMWRAPPER_ACTION,
                self._open_simwrapper_output,
                icon_path,
            ),
            self._create_action(
                "Registrar ediciones de red",
                EDIT_ACTION,
                self._register_network_edits,
                icon_path,
            ),
            self._create_action(
                "Edición masiva de atributos…",
                BULK_EDIT_ACTION,
                self._open_bulk_edit,
                icon_path,
            ),
            self._create_action(
                "Dividir link en un punto",
                SPLIT_ACTION,
                self._split_network_link,
                icon_path,
            ),
            self._create_action(
                "Mover nodo (clic en el mapa)",
                MOVE_NODE_ACTION,
                self._toggle_move_node_tool,
                icon_path,
            ),
            self._create_action(
                "Crear vía bidireccional",
                BIDIRECTIONAL_ACTION,
                self._create_bidirectional_link,
                icon_path,
            ),
            self._create_action(
                "Invertir sentido del link",
                REVERSE_LINK_ACTION,
                self._reverse_network_link,
                icon_path,
            ),
            self._create_action(
                "Recablear link (extremo a otro nodo)",
                RECONNECT_LINK_ACTION,
                self._reconnect_network_link,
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
            self._create_action(
                "Editor de Transporte Público",
                TRANSIT_ACTION,
                self._open_transit_editor,
                icon_path,
            ),
            self._create_action(
                "Changesets (variantes)…",
                CHANGESETS_ACTION,
                self._open_changesets,
                icon_path,
            ),
        ]
        # Hito 6.1/6.2/11: acciones de «Datos» definidas en sus propios módulos.
        for spec in (project_action_specs(self) + osm_action_specs(self)
                     + eqasim_action_specs(self)
                     + population_action_specs(self)):
            self.actions.append(self._create_action(
                spec["title"], spec["object_name"], spec["slot"], icon_path,
                spec.get("checkable", False)))
        by_name = {action.objectName(): action for action in self.actions}
        # Menú propio de primer nivel en la barra; en tests headless
        # (`mainWindow()` es None) los submenús quedan sin padre.
        window = self.iface.mainWindow()
        menu_bar = window.menuBar() if window is not None else None
        self.matsim_menu = QMenu(MENU_NAME, window) if menu_bar is not None else None
        for title, names in MENU_GROUPS:
            submenu = QMenu(title, self.matsim_menu)
            for name in names:
                submenu.addAction(by_name[name])
            if self.matsim_menu is not None:
                self.matsim_menu.addMenu(submenu)
            self.menu_groups.append(submenu)
        if self.matsim_menu is not None:
            bar_actions = menu_bar.actions()
            anchor = bar_actions[-1] if bar_actions else None
            if anchor is not None and 'yuda' in anchor.text().lower():
                menu_bar.insertMenu(anchor, self.matsim_menu)
            else:
                menu_bar.addMenu(self.matsim_menu)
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
        self._finish_move_node_tool()
        self._finish_bidirectional_tool()
        self._finish_reconnect_tool()
        self._stop_simwrapper_server()
        self._close_transit_editor()
        if self.changesets_dialog is not None:
            dialog = self.changesets_dialog
            self.changesets_dialog = None
            try:
                dialog.reject()
            except Exception:  # noqa: BLE001 - nunca romper el unload
                pass
            dialog.deleteLater()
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
        menu = self.matsim_menu
        self.matsim_menu = None
        if menu is not None:
            window = self.iface.mainWindow()
            if window is not None and window.menuBar() is not None:
                window.menuBar().removeAction(menu.menuAction())
            menu.deleteLater()
        for submenu in self.menu_groups:
            submenu.deleteLater()
        self.menu_groups = []
        if panel is not None:
            self.iface.removeToolBarIcon(panel)
        if self.provider is not None:
            provider = self.provider
            self.provider = None
            QgsApplication.processingRegistry().removeProvider(provider)
        for attr in (("import_dialog", "export_dialog",
                      "toolchain_assistant_dialog")
                     + PROJECT_DIALOG_ATTRS + OSM_DIALOG_ATTRS
                     + EQASIM_DIALOG_ATTRS + POPULATION_DIALOG_ATTRS):
            dialog = getattr(self, attr)
            if dialog is not None:
                # Una tarea en curso sigue en el task manager (no se mata el
                # hilo): se sueltan sus señales y lo que escriba queda en disco.
                shutdown = getattr(dialog, "shutdown", None)
                if shutdown is not None:
                    shutdown()
                dialog.deleteLater()
                setattr(self, attr, None)
        release_auto_import = getattr(self, "_release_auto_import_task", None)
        if release_auto_import is not None:
            # La auto-importación OSM vive fuera de los diálogos: misma regla,
            # la tarea en vuelo se suelta sin matar el hilo.
            release_auto_import()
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
        # El plugin es el único inyector del backend osr: al descargar,
        # matsimkit vuelve a su backend por defecto (pyproj en la CLI). Pero
        # el proceso QGIS sigue vivo: un get_backend() tardío (worker
        # detached, recarga parcial) construiría PyprojBackend = dos runtimes
        # PROJ en el mismo proceso → access violation. Se desactiva el
        # fallback y el backend queda None (R3 de 0.11.13). Si alguien
        # recarga el plugin, initGui() reactiva el fallback y registra osr.
        try:
            from matsimkit.crs import allow_pyproj_fallback, set_backend

            set_backend(None)
            allow_pyproj_fallback(False)
        except Exception:  # noqa: BLE001 - unload nunca propaga
            pass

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
        self._stop_simwrapper_server()
        # Hito 11: el synpp de Eqasim puede llevar horas; sin este hook un
        # cierre de sesión del SO dejaría el proceso hijo vivo (mismo motivo
        # que el hook del JVM de MATSim).
        eqasim = self.eqasim_dialog
        if eqasim is not None:
            try:
                eqasim.shutdown()
            except Exception as exc:  # noqa: BLE001 - nunca fallar al cerrar
                QgsMessageLog.logMessage(str(exc), "QGIS2MATSim", Qgis.Critical)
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
            if checked:
                # Al tabificar QGIS el dock puede quedar detrás de otra
                # pestaña: show()/raise_() ponen su pestaña delante.
                dock.show()
                dock.raise_()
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

    def _open_import_dialog(self, _checked=False, scenario_dir: str = ""):
        """Abre el formulario de importación y espera a que se cierre.

        `scenario_dir` preselecciona el escenario (la acción del demo lo usa
        con la carpeta incluida `demo_berlin/`); vacío, el diálogo restaura el
        último escenario de los settings, como siempre.
        """
        if self.import_dialog is not None:
            return
        try:
            dialog = ImportDialog(self.iface, self.iface.mainWindow(),
                                  scenario_dir=scenario_dir)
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

    def _open_toolchain_assistant(self, _checked=False):
        """Abre el asistente de herramientas (motor MATSim + pt2matsim).

        Reutiliza `ConfigDialog` para el motor y `KEY_OSM_JAR` para pt2matsim:
        aquí no se duplica ningún campo ni ajuste.
        """
        if self.toolchain_assistant_dialog is not None:
            return
        dialog = None
        try:
            dialog = ToolchainAssistantDialog(self.iface,
                                              self.iface.mainWindow())
            self.toolchain_assistant_dialog = dialog
            dialog.exec()
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            QgsMessageLog.logMessage(str(exc), "QGIS2MATSim", Qgis.Critical)
            self.iface.messageBar().pushCritical(
                "QGIS2MATSim",
                f"No se pudo abrir la configuración de herramientas: {exc}")
        finally:
            self.toolchain_assistant_dialog = None
            if dialog is not None:
                dialog.deleteLater()

    # ------------------------------------------------------- conteos F4

    def _export_counts(self, _checked=False):
        """«Exportar Conteos»: delega en `calibration_actions.export_counts`.

        `QgsSettings`/`QFileDialog` se pasan desde este módulo para que los
        tests puedan seguir sustituyéndolos aquí (puntos de monkeypatch
        históricos) sin acoplarlos al módulo de calibración.
        """
        export_counts(self.iface, QgsSettings, QFileDialog)

