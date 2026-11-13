"""Clase principal del plugin QGIS2MATSim (F2.1).

Registra dos acciones (importar y exportar), un submenú MATSim en el menú
Plugins y los iconos de la toolbar de plugins. Importar abre `ImportDialog`
(formulario Qt Designer + `QgsTask`); exportar sigue con el stub hasta F2.2.
"""

import os

from qgis.core import Qgis, QgsMessageLog
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QAction

from .dialogs import ImportDialog, MatSimDialog

MENU_NAME = "&MATSim"


class MatsimPlugin:
    """Ciclo de vida del plugin: alta de GUI en initGui y limpieza en unload."""

    def __init__(self, iface):
        self.iface = iface
        self.plugin_dir = os.path.dirname(__file__)
        self.actions = []
        self.slots = {}
        self.dialog = None
        self.import_dialog = None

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
        if self.import_dialog is not None:
            # Una tarea en curso sigue en el task manager (no se mata el hilo):
            # se sueltan sus señales y el GPKG que escriba queda en disco.
            self.import_dialog.shutdown()
            self.import_dialog.deleteLater()
            self.import_dialog = None
        if self.dialog is not None:
            self.dialog.deleteLater()
            self.dialog = None

    def _create_action(self, text, object_name, slot, icon_path=None):
        icon = QIcon(icon_path) if icon_path and os.path.exists(icon_path) else QIcon()
        action = QAction(icon, text, self.iface.mainWindow())
        action.setObjectName(object_name)
        action.setToolTip(text)
        action.triggered.connect(slot)
        self.slots[object_name] = slot
        return action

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
        self._show_dialog("Exportar MATSim")

    def _show_dialog(self, title):
        try:
            dialog = MatSimDialog(title, self.iface.mainWindow())
            self.dialog = dialog
            dialog.exec()
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            QgsMessageLog.logMessage(
                str(exc), "QGIS2MATSim", Qgis.Critical
            )
            self.iface.messageBar().pushCritical(
                "QGIS2MATSim", f"No se pudo abrir el diálogo: {exc}"
            )
        finally:
            self.dialog = None
