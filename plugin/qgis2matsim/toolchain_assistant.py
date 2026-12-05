"""Asistente «Configurar herramientas…» (Hito 7).

Una sola superficie para las dos dependencias externas del plugin:

- **Motor MATSim**: no duplica campos. Muestra el estado guardado
  (`run_logic.load_toolchain`) y delega la edición en `ConfigDialog`, que sigue
  siendo el único formulario de java/JAR/clase runner/memoria.
- **pt2matsim**: JAR bajo `KEY_OSM_JAR` (el MISMO ajuste que usa
  `osm_dialog.py`), instrucciones oficiales del proyecto y verificación con
  `matsimkit.osm_import.check_pt2matsim`, que ya valida java, existencia y ZIP.

La lógica pura (verificación estática del JAR, resumen, persistencia) vive en
`toolchain_logic.py`; este módulo solo compone la GUI y no lanza procesos.
"""

from __future__ import annotations

from qgis.core import Qgis, QgsMessageLog, QgsSettings
from qgis.gui import QgsFileWidget
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import (QDialog, QDialogButtonBox, QFormLayout,
                                 QGroupBox, QHBoxLayout, QLabel, QPushButton,
                                 QVBoxLayout)

from matsimkit.osm_import import (PT2MATSIM_BUILD_INSTRUCTIONS,
                                  PT2MATSIM_RELEASE_HINT, check_pt2matsim)

from .run_logic import load_toolchain
from .toolchain_logic import (JAR_FILTER, file_storage_mode,
                              save_pt2matsim_jar, stored_pt2matsim_jar,
                              stored_pt2matsim_java, toolchain_summary)

LOG_TAG = "QGIS2MATSim"
ERROR_COLOR = "#8a4b00"
OK_COLOR = "#1b5e20"


class ToolchainAssistantDialog(QDialog):
    """Motor MATSim (vía `ConfigDialog`) + JAR de pt2matsim en un diálogo."""

    def __init__(self, iface, parent=None, jar="", java="", settings=None):
        super().__init__(parent)
        self.setWindowTitle("Configurar herramientas")
        self.setMinimumWidth(640)
        self.iface = iface
        self._settings = settings if settings is not None else QgsSettings()
        self._java_hint = str(java or "").strip()
        self._engine_dialog = None
        #: Última ruta persistida por el asistente (`None` = aún no se guardó).
        self.saved_jar = None
        self._build_ui()
        initial = str(jar or "").strip() or stored_pt2matsim_jar(self._settings)
        if initial:
            self.jarWidget.setFilePath(initial)
        self._refresh_engine()
        self._show_result("")

    # ------------------------------------------------------------- UI

    def _build_ui(self):
        layout = QVBoxLayout(self)
        intro = QLabel(
            "Configura las dos herramientas externas del plugin. El motor "
            "MATSim se guarda en el perfil de QGIS y lo reutiliza «Ejecutar "
            "simulación MATSim»; el JAR de pt2matsim lo comparten la "
            "importación OSM y este asistente.")
        intro.setWordWrap(True)
        layout.addWidget(intro)

        engine = QGroupBox("Motor MATSim")
        engine_layout = QVBoxLayout(engine)
        self.engineLabel = QLabel()
        self.engineLabel.setObjectName("engineLabel")
        self.engineLabel.setWordWrap(True)
        self.engineLabel.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        engine_layout.addWidget(self.engineLabel)
        self.engineButton = QPushButton("Abrir configuración del motor…")
        self.engineButton.setToolTip(
            "Abre la configuración del motor (java, JAR, clase runner y "
            "memoria). Es el mismo formulario que usa la ejecución.")
        self.engineButton.clicked.connect(self._open_engine_config)
        engine_layout.addWidget(self.engineButton)
        layout.addWidget(engine)

        pt = QGroupBox("pt2matsim")
        pt_layout = QVBoxLayout(pt)
        form = QFormLayout()
        self.jarWidget = QgsFileWidget()
        self.jarWidget.setStorageMode(file_storage_mode(QgsFileWidget))
        self.jarWidget.setFilter(JAR_FILTER)
        self.jarWidget.setToolTip(
            "Ruta al .jar de pt2matsim: `mvn clean package` lo deja en "
            "target/, o descarga el -shaded.jar de las releases.")
        form.addRow("JAR de pt2matsim", self.jarWidget)
        pt_layout.addLayout(form)

        help_label = QLabel(
            PT2MATSIM_BUILD_INSTRUCTIONS + " " + PT2MATSIM_RELEASE_HINT)
        help_label.setWordWrap(True)
        pt_layout.addWidget(help_label)

        row = QHBoxLayout()
        self.verifyButton = QPushButton("Verificar")
        self.verifyButton.setToolTip(
            "Comprueba Java y el JAR (existe y es un ZIP) sin ejecutar la "
            "conversión; guarda la ruta en el perfil.")
        self.verifyButton.clicked.connect(self._verify)
        row.addWidget(self.verifyButton)
        self.resultLabel = QLabel()
        self.resultLabel.setObjectName("resultLabel")
        self.resultLabel.setWordWrap(True)
        row.addWidget(self.resultLabel, 1)
        pt_layout.addLayout(row)
        layout.addWidget(pt)

        self.buttonBox = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Close)
        self.buttonBox.rejected.connect(self.reject)
        layout.addWidget(self.buttonBox)

    # --------------------------------------------------------- estado

    def _jar_path(self) -> str:
        return self.jarWidget.filePath().strip()

    def _persist(self, jar) -> str:
        """Guarda el JAR en `KEY_OSM_JAR` y recuerda lo escrito."""
        self.saved_jar = save_pt2matsim_jar(self._settings, jar)
        return self.saved_jar

    def _refresh_engine(self):
        """Repinta el resumen del motor desde el perfil de QGIS."""
        self.engineLabel.setText(
            toolchain_summary(load_toolchain(self._settings)))

    def _show_result(self, text, ok=True):
        self.resultLabel.setText(text)
        self.resultLabel.setVisible(bool(text))
        self.resultLabel.setStyleSheet(
            f"color: {OK_COLOR if ok else ERROR_COLOR};")

    # ------------------------------------------------------ motor MATSim

    def _open_engine_config(self):
        """Reutiliza `ConfigDialog`: aquí no se duplica ningún campo."""
        if self._engine_dialog is not None:
            return
        from .dialogs import ConfigDialog

        dialog = None
        try:
            dialog = ConfigDialog(self.iface, self)
            self._engine_dialog = dialog
            dialog.exec()
        except Exception as exc:  # noqa: BLE001 - nunca desde un slot Qt
            QgsMessageLog.logMessage(
                f"No se pudo abrir la configuración del motor: {exc}",
                LOG_TAG, Qgis.Critical)
        finally:
            self._engine_dialog = None
            if dialog is not None:
                dialog.deleteLater()
            self._refresh_engine()

    # -------------------------------------------------------- pt2matsim

    def _verify(self):
        """Valida java + JAR con matsimkit y persiste la ruta elegida.

        El Java del dominio OSM (el que usa pt2matsim) manda sobre el del
        motor: abierto desde el menú, el asistente no debe ignorar lo que el
        usuario configuró en «Importar red desde OSM…».
        """
        try:
            jar = self._persist(self._jar_path())
            self._refresh_engine()
            java = (self._java_hint
                    or stored_pt2matsim_java(self._settings)
                    or load_toolchain(self._settings).java)
            error = check_pt2matsim(jar, java)
            if error:
                self._show_result(error, ok=False)
                return
            self._show_result(
                "pt2matsim listo: Java y el JAR están disponibles.", ok=True)
        except Exception as exc:  # noqa: BLE001 - nunca desde un slot Qt
            QgsMessageLog.logMessage(
                f"No se pudo verificar pt2matsim: {exc}",
                LOG_TAG, Qgis.Critical)
            self._show_result(
                f"No se pudo verificar pt2matsim: {exc}", ok=False)

    # ---------------------------------------------------------- cierre

    def done(self, result):
        """Cualquier cierre (X, Esc o Cerrar) guarda el JAR escrito."""
        self._persist(self._jar_path())
        super().done(result)


__all__ = ["ToolchainAssistantDialog"]
