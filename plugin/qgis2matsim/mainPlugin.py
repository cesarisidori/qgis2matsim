"""Clase principal del plugin QGIS2MATSim (F2.3).

Registra tres acciones (importar, exportar y panel de validación), un submenú
MATSim en el menú Plugins y los iconos de la toolbar de plugins. Importar abre
`ImportDialog`; exportar abre `ExportDialog`; el panel de validación es un
`QDockWidget` persistente que alterna con la tercera acción (sin diálogo).
"""

import os

from qgis.core import Qgis, QgsMessageLog
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QAction

from .dialogs import ExportDialog, ImportDialog
from .panel import ValidationPanel

MENU_NAME = "&MATSim"

DOCK_OBJECT_NAME = "qgis2matsimValidationDock"
VALIDATE_ACTION = "qgis2matsimValidate"


class MatsimPlugin:
    """Ciclo de vida del plugin: alta de GUI en initGui y limpieza en unload."""

    def __init__(self, iface):
        self.iface = iface
        self.plugin_dir = os.path.dirname(__file__)
        self.actions = []
        self.slots = {}
        self.import_dialog = None
        self.export_dialog = None
        self.validation_dock = None

    def initGui(self):
        """Crea las acciones, el menú y los iconos de toolbar."""
        if self.actions:  # initGui idempotente: limpieza previa si falta unload
            self.unload()
        icon_path = os.path.join(self.plugin_dir, "icon.png")
        self.actions = [
            self._create_action(
                "Importar MATSim",
                "qgis2matsimImport",
                self._open_import_dialog,
                icon_path,
            ),
            self._create_action(
                "Exportar MATSim",
                "qgis2matsimExport",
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
        ]
        for action in self.actions:
            self.iface.addPluginToMenu(MENU_NAME, action)
            self.iface.addToolBarIcon(action)

    def unload(self):
        """Elimina menú, toolbar, diálogos y conexiones creados por initGui()."""
        for action in self.actions:
            slot = self.slots.pop(action.objectName(), None)
            if slot is not None:
                action.triggered.disconnect(slot)
            self.iface.removePluginMenu(MENU_NAME, action)
            self.iface.removeToolBarIcon(action)
            action.deleteLater()
        self.actions = []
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
