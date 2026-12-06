"""Arranque reducido del plugin cuando falta el núcleo `matsimkit`.

`classFactory` devuelve esta clase en lugar de `MatsimPlugin` cuando
``importlib.util.find_spec("matsimkit")`` no encuentra el paquete: así QGIS
carga el plugin y el usuario puede instalarlo desde el asistente, en vez de
ver el complemento roto por un ``ModuleNotFoundError``.

Este módulo es deliberadamente ligero: NO importa `mainPlugin` ni nada que
arrastre `matsimkit` a nivel de módulo. El asistente se importa solo al pulsar
la acción.
"""

from qgis.core import Qgis, QgsMessageLog
from qgis.PyQt.QtWidgets import QAction, QMenu

LOG_TAG = "QGIS2MATSim"

#: Debe coincidir con `mainPlugin.MENU_NAME`; no importamos `mainPlugin` para
#: no arrastrar `matsimkit`.
MENU_NAME = "&QGIS2MATSim"

INSTALL_ACTION_NAME = "qgis2matsimInstallMatsimkit"


class MatsimkitBootstrap:
    """Menú mínimo con «Instalar matsimkit…» mientras falta el núcleo."""

    def __init__(self, iface):
        self.iface = iface
        self.menu = None
        self.action = None
        self._dialog = None

    # ------------------------------------------------------------- GUI

    def initGui(self):
        """Registra el menú reducido y avisa de que el plugin va incompleto."""
        if self.menu is not None:
            return
        QgsMessageLog.logMessage(
            "Falta el paquete Python 'matsimkit': el plugin cargó en modo "
            "reducido. Instálalo desde «Instalar matsimkit…» y reinicia QGIS.",
            LOG_TAG, Qgis.Warning)
        self._warn_user()

        window = self.iface.mainWindow() if self.iface is not None else None
        menu_bar = window.menuBar() if window is not None else None
        menu = QMenu(MENU_NAME, window)
        action = QAction("Instalar matsimkit…", menu)
        action.setObjectName(INSTALL_ACTION_NAME)
        action.setToolTip(
            "Instala el núcleo Python 'matsimkit' con el pip del Python de "
            "QGIS. Después hay que reiniciar QGIS para que el plugin cargue "
            "completo.")
        action.triggered.connect(self._open_installer)
        menu.addAction(action)
        self.menu = menu
        self.action = action

        if menu_bar is not None:
            bar_actions = menu_bar.actions()
            anchor = bar_actions[-1] if bar_actions else None
            if anchor is not None and "yuda" in anchor.text().lower():
                menu_bar.insertMenu(anchor, menu)
            else:
                menu_bar.addMenu(menu)

    def unload(self):
        """Retira el menú y la acción del arranque reducido."""
        menu, self.menu = self.menu, None
        action, self.action = self.action, None
        if action is not None:
            action.deleteLater()
        if menu is not None:
            window = self.iface.mainWindow() if self.iface is not None else None
            if window is not None and window.menuBar() is not None:
                window.menuBar().removeAction(menu.menuAction())
            menu.deleteLater()
        dialog, self._dialog = self._dialog, None
        if dialog is not None:
            try:  # el asistente abierto no debe sobrevivir al unload
                dialog.done(0)
            except RuntimeError:  # ya destruido por Qt
                pass
            dialog.deleteLater()

    # --------------------------------------------------------- acciones

    def _open_installer(self, _checked=False):
        """Abre el asistente de herramientas; nunca propaga a Qt."""
        dialog = None
        try:
            from .toolchain_assistant import ToolchainAssistantDialog

            iface = self.iface
            dialog = ToolchainAssistantDialog(
                iface, iface.mainWindow() if iface is not None else None)
            self._dialog = dialog
            dialog.exec()
        except Exception as exc:  # noqa: BLE001 - nunca desde un slot Qt
            QgsMessageLog.logMessage(
                f"No se pudo abrir el instalador de matsimkit: {exc}",
                LOG_TAG, Qgis.Critical)
            self._push("pushCritical",
                       f"No se pudo abrir el instalador de matsimkit: {exc}")
        finally:
            self._dialog = None
            if dialog is not None:
                dialog.deleteLater()

    def _warn_user(self):
        self._push(
            "pushWarning",
            "Falta el paquete Python 'matsimkit': QGIS2MATSim cargó en modo "
            "reducido. Usa «Instalar matsimkit…» y reinicia QGIS.")

    def _push(self, method, text):
        """Aviso en la barra de QGIS si hay `iface`."""
        iface = self.iface
        message_bar = getattr(iface, "messageBar", None) if iface else None
        if message_bar is None:
            return
        try:
            getattr(message_bar(), method)("QGIS2MATSim", text)
        except Exception as exc:  # noqa: BLE001 - la barra nunca aborta
            QgsMessageLog.logMessage(
                f"No se pudo mostrar el aviso del arranque reducido: {exc}",
                LOG_TAG, Qgis.Warning)


__all__ = ["INSTALL_ACTION_NAME", "MENU_NAME", "MatsimkitBootstrap"]
