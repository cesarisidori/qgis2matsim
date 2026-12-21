"""Asistente «Configurar herramientas…» (Hitos 7 y 8).

Una sola superficie para las dependencias externas del plugin:

- **matsimkit (núcleo Python)**: dependencia crítica. Sin el paquete el plugin
  no puede importar `mainPlugin`; el asistente sigue abriendo (arranque
  reducido) y ofrece instalarlo con el pip del Python de QGIS. Tras instalarlo
  hay que reiniciar QGIS.
- **Motor MATSim**: no duplica campos. Muestra el estado guardado
  (`run_logic.load_toolchain`) y delega la edición en `ConfigDialog`, que sigue
  siendo el único formulario de java/JAR/clase runner/memoria.
- **pt2matsim**: JAR bajo `KEY_OSM_JAR` (el MISMO ajuste que usa
  `osm_dialog.py`), instrucciones oficiales del proyecto y verificación con
  `matsimkit.osm_import.check_pt2matsim`, que ya valida java, existencia y ZIP.
  «Descargar JAR oficial» baja el `-shaded.jar` de la versión fijada desde el
  repositorio maven de MATSim en un `QgsTask` con progreso, verifica el sha1
  publicado y deja la ruta configurada; el JDK sigue siendo requisito.
- **netconvert (SUMO)**: paquete pip `eclipse-sumo` (wheel oficial con los
  binarios incluidos). Tras instalarlo, `matsimkit.osm_import.find_netconvert`
  lo localiza y la ruta se guarda bajo `KEY_OSM_NETCONVERT`, la misma clave
  que usa «Importar red desde OSM…». Es un binario: no hace falta reiniciar.
- **OSMnx (descarga de OSM)**: paquete pip `osmnx` OPCIONAL para descargar la
  red directamente de OpenStreetMap desde «Importar red desde OSM…». El
  plugin lo importa de forma perezosa dentro de la tarea, así que sin él
  carga igual; tras instalarlo se recomienda reiniciar QGIS (o reabrir el
  asistente). Arrastra geopandas/shapely/networkx: es una descarga grande.
- **Eqasim**: lanzador genérico. AQUÍ solo se guardan la carpeta del
  repositorio, el comando editable y la ruta OPCIONAL del ejecutable `uv`
  (`KEY_EQASIM_DIR`/`KEY_EQASIM_COMMAND`/`KEY_EQASIM_UV`);
  «Lanzar pipeline Eqasim (externo)…» los usa tal cual. El plugin no genera
  población ni toca el pipeline del usuario.
- **SimWrapper**: estado del paquete pip `simwrapper` e instalación asíncrona
  con el pip del Python de QGIS (`QProcess` + log en vivo + timeout). El
  paquete es para uso externo: «Abrir salida en SimWrapper» NO lo usa, sino el
  servidor HTTP propio del plugin.

La lógica pura (verificación del JAR, resumen, persistencia, detección e
interpretación de pip) vive en `toolchain_logic.py`; este módulo compone la GUI
y ejecuta pip sin bloquear el hilo de Qt.
"""

from __future__ import annotations

import os

from qgis.core import (Qgis, QgsApplication, QgsFeedback, QgsMessageLog,
                       QgsSettings)
from qgis.gui import QgsFileWidget
from qgis.PyQt.QtCore import QObject, QProcess, Qt, QTimer
from qgis.PyQt.QtGui import QGuiApplication
from qgis.PyQt.QtWidgets import (QDialog, QDialogButtonBox, QFormLayout,
                                 QGroupBox, QHBoxLayout, QLabel, QLineEdit,
                                 QPlainTextEdit, QPushButton, QScrollArea,
                                 QVBoxLayout, QWidget)

try:
    from matsimkit.osm_import import (PT2MATSIM_BUILD_INSTRUCTIONS,
                                      PT2MATSIM_RELEASE_HINT, check_pt2matsim)
except ImportError:
    # Sin núcleo el asistente debe ABRIR igual: su sección matsimkit es
    # justamente la vía de instalación. Los tres nombres quedan en None y la
    # verificación de pt2matsim se degrada a un error accionable.
    PT2MATSIM_BUILD_INSTRUCTIONS = None
    PT2MATSIM_RELEASE_HINT = None
    check_pt2matsim = None

#: Versión fijada y URL del JAR oficial. Van en un `try` aparte: un núcleo
#: antiguo (sin estas constantes) solo deshabilita la descarga, no degrada la
#: verificación de pt2matsim ni la sección matsimkit.
try:
    from matsimkit.osm_import import PT2MATSIM_JAR_URL, PT2MATSIM_RELEASE
except ImportError:
    PT2MATSIM_JAR_URL = ""
    PT2MATSIM_RELEASE = ""

from .pt2matsim_download import Pt2matsimDownloadTask

#: Detector de netconvert. Se importa PEREZOSAMENTE en `_detect_netconvert`:
#: un núcleo antiguo sin esta función no debe tumbar la verificación de
#: pt2matsim (el import perezoso falla solo para esta sección). Los tests lo
#: sustituyen en este namespace.
find_netconvert = None

from .qt_compat import (FAILED_TO_START, FRAME_NOFRAME, MAX_DIALOG_HEIGHT,
                        MERGED_CHANNELS, NOT_RUNNING, as_int)
from .run_logic import load_toolchain
from .toolchain_logic import (DEFAULT_EQASIM_COMMAND, EQASIM_NOTE,
                              EXIT_TIMEOUT, JAR_FILTER, KEY_OSM_NETCONVERT,
                              MATSIMKIT_INSTALL_SPECS, MATSIMKIT_NOTE,
                              NETCONVERT_CORE_MISSING, NETCONVERT_NOT_FOUND,
                              OSMNX_NOTE, OSMNX_PACKAGE,
                              SIMWRAPPER_EXTERNAL_NOTE,
                              SIMWRAPPER_PACKAGE, SUMO_NOTE, SUMO_PACKAGE,
                              file_storage_mode, interpret_pip_result,
                              matsimkit_available, matsimkit_state,
                              matsimkit_version, osmnx_available,
                              osmnx_state, osmnx_version,
                              pip_install_command,
                              save_eqasim_settings, save_eqasim_uv,
                              save_pt2matsim_jar,
                              simwrapper_available, simwrapper_state,
                              simwrapper_version, stored_eqasim_command,
                              stored_eqasim_dir, stored_eqasim_uv,
                              stored_pt2matsim_jar,
                              stored_pt2matsim_java, toolchain_summary)

LOG_TAG = "QGIS2MATSim"
ERROR_COLOR = "#8a4b00"
OK_COLOR = "#1b5e20"

#: Texto del help de pt2matsim cuando falta el núcleo.
MATSIMKIT_MISSING_HELP = (
    "El núcleo matsimkit no está instalado: usa «Instalar matsimkit» arriba.")

#: Error accionable de «Verificar» cuando falta el núcleo.
MATSIMKIT_MISSING_VERIFY = (
    "No se puede verificar pt2matsim: el núcleo matsimkit no está "
    "instalado. Usa «Instalar matsimkit» en la sección de arriba y reinicia "
    "QGIS.")

#: Texto de estado del log de una sección pip (clave → etiqueta).
PIP_SECTION_LABELS = {"simwrapper": "SimWrapper", "matsimkit": "matsimkit",
                      "netconvert": "netconvert", "osmnx": "OSMnx"}


def _warn_pip_survivor(process, pid):
    """Avisa si el pip en vuelo no murió tras `kill()` (QTimer, hilo GUI)."""
    try:
        alive = process.state() != NOT_RUNNING
    except RuntimeError:  # el QProcess ya se destruyó
        return
    if alive:
        QgsMessageLog.logMessage(
            f"El proceso de pip (pid {pid}) sigue vivo tras kill(); "
            "termínalo manualmente si persiste.", LOG_TAG, Qgis.Warning)


class _Pt2matsimDownloadSlots(QObject):
    """Receptor de las señales de `Pt2matsimDownloadTask` en el hilo GUI.

    Los métodos usan los nombres que espera `dialogs._detach_task`
    (``_on_task_completed/_on_task_terminated/_on_progress``): al cerrar el
    asistente se desconectan todos, no solo los tres estándar de pip.
    """

    def __init__(self, dialog):
        super().__init__()
        self._dialog = dialog

    def _on_task_completed(self):
        self._dialog._on_pt2matsim_finished()

    def _on_task_terminated(self):
        self._dialog._on_pt2matsim_finished()

    def _on_progress(self, value):
        self._dialog._on_pt2matsim_progress(value)


class ToolchainAssistantDialog(QDialog):
    """matsimkit + Motor MATSim + pt2matsim + netconvert + OSMnx + Eqasim +
    SimWrapper."""

    #: pip puede tardar en una red lenta; 5 min sin bloquear la GUI.
    PIP_TIMEOUT_MS = 300000

    #: Margen para comprobar si pip sobrevivió a `kill()` (patrón de dialogs).
    PIP_KILL_GRACE_MS = 1000

    def __init__(self, iface, parent=None, jar="", java="", settings=None):
        super().__init__(parent)
        self.setWindowTitle("Configurar herramientas")
        self.setMinimumWidth(640)
        self.setMaximumHeight(MAX_DIALOG_HEIGHT)
        self.iface = iface
        self._settings = settings if settings is not None else QgsSettings()
        self._java_hint = str(java or "").strip()
        self._engine_dialog = None
        #: Última ruta persistida por el asistente (`None` = aún no se guardó).
        self.saved_jar = None
        #: Una sola instalación pip en vuelo a la vez (compartida).
        self._pip_process = None
        self._pip_output = ""
        self._pip_line_buffer = ""
        #: Sección a la que se enrutan los eventos de pip ("simwrapper"|
        #: "matsimkit"). Guarda la última usada para poder registrar el cierre
        #: aunque el proceso ya se haya liberado.
        self._pip_section = "simwrapper"
        self._simwrapper_installed = False
        self._matsimkit_installed = False
        #: netconvert detectado (SUMO instalado o paquete pip eclipse-sumo).
        self._netconvert_found = False
        self._netconvert_path = ""
        #: True si la detección no pudo correr por faltar el núcleo matsimkit.
        self._netconvert_core_missing = False
        #: OSMnx es opcional: solo habilita la descarga directa de OSM.
        self._osmnx_installed = False
        #: Descarga del JAR de pt2matsim en vuelo (una sola, patrón pip).
        self._pt2matsim_task = None
        self._pt2matsim_feedback = None
        self._pt2matsim_slots = None
        self._pip_timer = QTimer(self)
        self._pip_timer.setSingleShot(True)
        self._pip_timer.timeout.connect(self._on_pip_timeout)
        self._build_ui()
        initial = str(jar or "").strip() or stored_pt2matsim_jar(self._settings)
        if initial:
            self.jarWidget.setFilePath(initial)
        eqasim_dir = stored_eqasim_dir(self._settings)
        if eqasim_dir:
            self.eqasimDirWidget.setFilePath(eqasim_dir)
        self.eqasimCommandEdit.setText(stored_eqasim_command(self._settings))
        eqasim_uv = stored_eqasim_uv(self._settings)
        if eqasim_uv:
            self.eqasimUvWidget.setFilePath(eqasim_uv)
        self._refresh_engine()
        self._show_result("")
        self._refresh_simwrapper()
        self._refresh_matsimkit()
        self._refresh_netconvert()
        self._refresh_osmnx()
        self._update_pt2matsim_buttons()

    # ------------------------------------------------------------- UI

    def _build_ui(self):
        # Mismo patrón que `osm_dialog`: el `buttonBox` es hijo directo del
        # diálogo (anclado abajo, fuera del scroll) y todo el contenido vive
        # en un `QScrollArea` con stretch=1. Cinco grupos con sus logs no
        # caben en una laptop; el scroll absorbe el exceso y «Cerrar» nunca
        # queda fuera de la ventana.
        main = QVBoxLayout(self)

        scroll = QScrollArea()
        scroll.setObjectName("contentScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(FRAME_NOFRAME)
        self.content = content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        scroll.setWidget(content)
        main.addWidget(scroll, 1)

        intro = QLabel(
            "Configura las herramientas externas del plugin. El motor "
            "MATSim se guarda en el perfil de QGIS y lo reutiliza «Ejecutar "
            "simulación MATSim»; el JAR de pt2matsim lo comparten la "
            "importación OSM y este asistente.")
        intro.setWordWrap(True)
        content_layout.addWidget(intro)

        matsimkit = QGroupBox("matsimkit (núcleo Python)")
        matsimkit_layout = QVBoxLayout(matsimkit)
        self.matsimkitLabel = QLabel()
        self.matsimkitLabel.setObjectName("matsimkitLabel")
        self.matsimkitLabel.setWordWrap(True)
        matsimkit_layout.addWidget(self.matsimkitLabel)

        self.matsimkitNoteLabel = QLabel(MATSIMKIT_NOTE)
        self.matsimkitNoteLabel.setObjectName("matsimkitNoteLabel")
        self.matsimkitNoteLabel.setWordWrap(True)
        matsimkit_layout.addWidget(self.matsimkitNoteLabel)

        self.matsimkitInstallButton = QPushButton("Instalar matsimkit")
        self.matsimkitInstallButton.setObjectName("matsimkitInstallButton")
        self.matsimkitInstallButton.setToolTip(
            "Instala «matsimkit lxml zstandard» con el pip del Python de "
            "QGIS (sin pyproj: QGIS ya trae PROJ). Es la "
            "dependencia crítica del plugin: sin ella QGIS2MATSim solo muestra "
            "el menú de instalación. Reinicia QGIS al terminar.")
        self.matsimkitInstallButton.clicked.connect(self._install_matsimkit)
        matsimkit_layout.addWidget(self.matsimkitInstallButton)

        self.matsimkitLog = QPlainTextEdit()
        self.matsimkitLog.setObjectName("matsimkitLog")
        self.matsimkitLog.setReadOnly(True)
        self.matsimkitLog.setMaximumBlockCount(2000)
        self.matsimkitLog.setMinimumHeight(70)
        self.matsimkitLog.setPlaceholderText(
            "La salida de pip aparecerá aquí.")
        matsimkit_layout.addWidget(self.matsimkitLog)
        content_layout.addWidget(matsimkit)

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
        content_layout.addWidget(engine)

        pt = QGroupBox("pt2matsim")
        pt_layout = QVBoxLayout(pt)
        form = QFormLayout()
        self.jarWidget = QgsFileWidget()
        self.jarWidget.setStorageMode(file_storage_mode(QgsFileWidget))
        self.jarWidget.setFilter(JAR_FILTER)
        self.jarWidget.setToolTip(
            "Ruta al .jar de pt2matsim: usa «Descargar JAR oficial» (repo "
            "maven de MATSim) o compila con `mvn clean package` (target/).")
        form.addRow("JAR de pt2matsim", self.jarWidget)
        pt_layout.addLayout(form)

        self.pt2matsimDownloadButton = QPushButton(
            self._pt2matsim_download_text())
        self.pt2matsimDownloadButton.setObjectName("pt2matsimDownloadButton")
        self.pt2matsimDownloadButton.setToolTip(
            "Descarga el -shaded oficial del repositorio maven de MATSim "
            f"(versión fijada {PT2MATSIM_RELEASE or 'actual'}), comprueba el "
            "sha1 publicado por el publisher y deja la ruta configurada. "
            "Sigue haciendo falta el JDK (paso 1 de INSTALL.md).")
        self.pt2matsimDownloadButton.clicked.connect(self._download_pt2matsim)
        self.pt2matsimDownloadButton.setEnabled(bool(PT2MATSIM_JAR_URL))
        pt_layout.addWidget(self.pt2matsimDownloadButton)

        help_text = MATSIMKIT_MISSING_HELP
        if check_pt2matsim is not None:
            help_text = (
                PT2MATSIM_BUILD_INSTRUCTIONS + " " + PT2MATSIM_RELEASE_HINT)
        self.pt2matsimHelpLabel = QLabel(help_text)
        self.pt2matsimHelpLabel.setObjectName("pt2matsimHelpLabel")
        self.pt2matsimHelpLabel.setWordWrap(True)
        pt_layout.addWidget(self.pt2matsimHelpLabel)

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

        self.pt2matsimLog = QPlainTextEdit()
        self.pt2matsimLog.setObjectName("pt2matsimLog")
        self.pt2matsimLog.setReadOnly(True)
        self.pt2matsimLog.setMaximumBlockCount(2000)
        self.pt2matsimLog.setMinimumHeight(70)
        self.pt2matsimLog.setPlaceholderText(
            "La descarga del JAR aparecerá aquí.")
        pt_layout.addWidget(self.pt2matsimLog)
        content_layout.addWidget(pt)

        netconvert = QGroupBox("netconvert (SUMO)")
        netconvert_layout = QVBoxLayout(netconvert)
        self.netconvertLabel = QLabel()
        self.netconvertLabel.setObjectName("netconvertLabel")
        self.netconvertLabel.setWordWrap(True)
        self.netconvertLabel.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        netconvert_layout.addWidget(self.netconvertLabel)

        self.netconvertNoteLabel = QLabel(SUMO_NOTE)
        self.netconvertNoteLabel.setObjectName("netconvertNoteLabel")
        self.netconvertNoteLabel.setWordWrap(True)
        netconvert_layout.addWidget(self.netconvertNoteLabel)

        self.netconvertInstallButton = QPushButton("Instalar SUMO (netconvert)")
        self.netconvertInstallButton.setObjectName("netconvertInstallButton")
        self.netconvertInstallButton.setToolTip(
            "Instala el paquete `eclipse-sumo` (wheel oficial de DLR, ~100 MB) "
            "con el pip del Python de QGIS. Incluye los binarios netconvert y "
            "sumo; la ruta detectada se guarda para «Importar red desde OSM…».")
        self.netconvertInstallButton.clicked.connect(self._install_netconvert)
        netconvert_layout.addWidget(self.netconvertInstallButton)

        self.netconvertLog = QPlainTextEdit()
        self.netconvertLog.setObjectName("netconvertLog")
        self.netconvertLog.setReadOnly(True)
        self.netconvertLog.setMaximumBlockCount(2000)
        self.netconvertLog.setMinimumHeight(70)
        self.netconvertLog.setPlaceholderText(
            "La salida de pip aparecerá aquí.")
        netconvert_layout.addWidget(self.netconvertLog)
        content_layout.addWidget(netconvert)

        osmnx = QGroupBox("Descarga de OSM (OSMnx)")
        osmnx_layout = QVBoxLayout(osmnx)
        self.osmnxLabel = QLabel()
        self.osmnxLabel.setObjectName("osmnxLabel")
        self.osmnxLabel.setWordWrap(True)
        self.osmnxLabel.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        osmnx_layout.addWidget(self.osmnxLabel)

        self.osmnxNoteLabel = QLabel(OSMNX_NOTE)
        self.osmnxNoteLabel.setObjectName("osmnxNoteLabel")
        self.osmnxNoteLabel.setWordWrap(True)
        osmnx_layout.addWidget(self.osmnxNoteLabel)

        self.osmnxInstallButton = QPushButton("Instalar OSMnx")
        self.osmnxInstallButton.setObjectName("osmnxInstallButton")
        self.osmnxInstallButton.setToolTip(
            "Instala el paquete `osmnx` con el pip del Python de QGIS. "
            "Arrastra geopandas/shapely/networkx (descarga grande) y solo lo "
            "necesita «Descargar y convertir» de «Importar red desde OSM…».")
        self.osmnxInstallButton.clicked.connect(self._install_osmnx)
        osmnx_layout.addWidget(self.osmnxInstallButton)

        self.osmnxLog = QPlainTextEdit()
        self.osmnxLog.setObjectName("osmnxLog")
        self.osmnxLog.setReadOnly(True)
        self.osmnxLog.setMaximumBlockCount(2000)
        self.osmnxLog.setMinimumHeight(70)
        self.osmnxLog.setPlaceholderText(
            "La salida de pip aparecerá aquí.")
        osmnx_layout.addWidget(self.osmnxLog)
        content_layout.addWidget(osmnx)

        eqasim = QGroupBox("Eqasim")
        eqasim_layout = QVBoxLayout(eqasim)
        eqasim_form = QFormLayout()
        self.eqasimDirWidget = QgsFileWidget()
        self.eqasimDirWidget.setObjectName("eqasimDirWidget")
        self.eqasimDirWidget.setStorageMode(
            file_storage_mode(QgsFileWidget, "GetDirectory"))
        self.eqasimDirWidget.setToolTip(
            "Carpeta del repositorio de Eqasim clonado (donde está "
            "config.yml). El pipeline y sus datos son responsabilidad del "
            "usuario; el plugin solo lo lanza y carga el resultado.")
        eqasim_form.addRow("Carpeta de Eqasim", self.eqasimDirWidget)

        self.eqasimCommandEdit = QLineEdit()
        self.eqasimCommandEdit.setObjectName("eqasimCommandEdit")
        self.eqasimCommandEdit.setPlaceholderText(DEFAULT_EQASIM_COMMAND)
        self.eqasimCommandEdit.setToolTip(
            "Comando que «Lanzar pipeline Eqasim (externo)…» ejecutará "
            "tal cual en la carpeta de Eqasim. Editable: uv run -m synpp "
            "config.yml, "
            "conda run -n eqasim python -m synpp config.yml, etc. El plugin "
            "no inyecta la carpeta de salida: si quieres que tu pipeline "
            "escriba allí, indícalo en el comando o en tu configuración.")
        eqasim_form.addRow("Comando", self.eqasimCommandEdit)

        self.eqasimUvWidget = QgsFileWidget()
        self.eqasimUvWidget.setObjectName("eqasimUvWidget")
        self.eqasimUvWidget.setStorageMode(
            file_storage_mode(QgsFileWidget, "GetFile"))
        self.eqasimUvWidget.setFilter(
            "uv (uv.exe);;Todos los archivos (*)")
        self.eqasimUvWidget.setToolTip(
            "Opcional: ejecutable de uv. Si lo indicas, se usa EN LUGAR de "
            "la búsqueda en el PATH y las rutas típicas (%USERPROFILE%"
            "\\.local\\bin del instalador oficial; %APPDATA%\\uv\\bin; "
            "~/.cargo/bin); si esa ruta deja de existir, el lanzador lo "
            "dice y no usa otra instalación. Úsalo también para forzar una "
            "instalación concreta si hay varias. Nota: el proceso hijo "
            "pierde PYTHONHOME/PYTHONPATH de QGIS a propósito (el venv de "
            "Eqasim no debe cargar módulos de QGIS).")
        eqasim_form.addRow("Ejecutable de uv", self.eqasimUvWidget)
        eqasim_layout.addLayout(eqasim_form)

        self.eqasimNoteLabel = QLabel(EQASIM_NOTE)
        self.eqasimNoteLabel.setObjectName("eqasimNoteLabel")
        self.eqasimNoteLabel.setWordWrap(True)
        eqasim_layout.addWidget(self.eqasimNoteLabel)
        content_layout.addWidget(eqasim)

        simwrapper = QGroupBox("SimWrapper")
        simwrapper_layout = QVBoxLayout(simwrapper)
        self.simwrapperLabel = QLabel()
        self.simwrapperLabel.setObjectName("simwrapperLabel")
        self.simwrapperLabel.setWordWrap(True)
        simwrapper_layout.addWidget(self.simwrapperLabel)

        self.simwrapperNoteLabel = QLabel(SIMWRAPPER_EXTERNAL_NOTE)
        self.simwrapperNoteLabel.setObjectName("simwrapperNoteLabel")
        self.simwrapperNoteLabel.setWordWrap(True)
        simwrapper_layout.addWidget(self.simwrapperNoteLabel)

        self.simwrapperInstallButton = QPushButton("Instalar SimWrapper")
        self.simwrapperInstallButton.setObjectName("simwrapperInstallButton")
        self.simwrapperInstallButton.setToolTip(
            "Instala el paquete `simwrapper` con el pip del Python de QGIS. "
            "Es para uso externo (consola/scripts): «Abrir salida en "
            "SimWrapper» usa el servidor HTTP del plugin.")
        self.simwrapperInstallButton.clicked.connect(self._install_simwrapper)
        simwrapper_layout.addWidget(self.simwrapperInstallButton)

        self.simwrapperLog = QPlainTextEdit()
        self.simwrapperLog.setObjectName("simwrapperLog")
        self.simwrapperLog.setReadOnly(True)
        self.simwrapperLog.setMaximumBlockCount(2000)
        self.simwrapperLog.setMinimumHeight(70)
        self.simwrapperLog.setPlaceholderText(
            "La salida de pip aparecerá aquí.")
        simwrapper_layout.addWidget(self.simwrapperLog)
        content_layout.addWidget(simwrapper)

        self.buttonBox = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Close)
        self.buttonBox.rejected.connect(self.reject)
        # Hijo directo del diálogo, fuera del scroll: nunca se desplaza.
        main.addWidget(self.buttonBox)

        # Alto inicial útil (el sizeHint de un `QScrollArea` es pequeño), sin
        # superar el máximo ni la pantalla disponible (laptops pequeñas).
        screen = QGuiApplication.primaryScreen()
        available = screen.availableGeometry().height() if screen else 0
        self.resize(self.minimumWidth(),
                    min(MAX_DIALOG_HEIGHT, available) if available
                    else MAX_DIALOG_HEIGHT)

    # --------------------------------------------------------- estado

    def _jar_path(self) -> str:
        return self.jarWidget.filePath().strip()

    def _persist(self, jar) -> str:
        """Guarda el JAR en `KEY_OSM_JAR` y recuerda lo escrito."""
        self.saved_jar = save_pt2matsim_jar(self._settings, jar)
        return self.saved_jar

    def _eqasim_dir(self) -> str:
        return self.eqasimDirWidget.filePath().strip()

    def _eqasim_command(self) -> str:
        return self.eqasimCommandEdit.text().strip()

    def _eqasim_uv(self) -> str:
        return self.eqasimUvWidget.filePath().strip()

    def _persist_eqasim(self):
        """Guarda carpeta, comando y la ruta opcional de uv del lanzador."""
        saved = save_eqasim_settings(
            self._settings, self._eqasim_dir(), self._eqasim_command())
        save_eqasim_uv(self._settings, self._eqasim_uv())
        return saved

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
            if check_pt2matsim is None:
                self._show_result(MATSIMKIT_MISSING_VERIFY, ok=False)
                return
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

    # ---------------------------------- JAR oficial de pt2matsim (Hito 15.5)

    def _pt2matsim_download_text(self) -> str:
        release = str(PT2MATSIM_RELEASE or "").strip()
        return (f"Descargar JAR oficial ({release})" if release
                else "Descargar JAR oficial")

    def _pt2matsim_jar_name(self) -> str:
        # Fuente única: el nombre del artefacto es el basename de la URL
        # oficial (si el núcleo cambia release/patrón, no diverge).
        name = os.path.basename(str(PT2MATSIM_JAR_URL or ""))
        return name or "pt2matsim-shaded.jar"

    def _pt2matsim_target(self) -> str:
        """Destino del JAR: carpeta del jarWidget o perfil de QGIS.

        Si el jarWidget ya trae una ruta, el JAR se descarga junto a ella (el
        usuario eligió dónde vive el suyo); si está vacío, va a una subcarpeta
        ``pt2matsim`` del perfil, que se crea aquí. Lanza `ValueError` si no
        hay carpeta determinable (perfil sin inicializar): nunca una ruta
        relativa al CWD del proceso.
        """
        current = self._jar_path()
        folder = os.path.dirname(os.path.abspath(current)) if current else ""
        if not folder:
            profile = QgsApplication.qgisSettingsDirPath()
            if not str(profile or "").strip():
                raise ValueError(
                    "No se pudo determinar la carpeta del perfil de QGIS "
                    "para descargar el JAR: elige antes una carpeta en el "
                    "campo «JAR de pt2matsim».")
            folder = os.path.join(profile, "pt2matsim")
        os.makedirs(folder, exist_ok=True)
        return os.path.join(folder, self._pt2matsim_jar_name())

    def _download_pt2matsim(self):
        """Slot del botón: nunca deja escapar una excepción a Qt."""
        try:
            self._start_pt2matsim_download()
        except Exception as exc:  # noqa: BLE001 - nunca desde un slot Qt
            message = f"No se pudo iniciar la descarga del JAR: {exc}"
            QgsMessageLog.logMessage(message, LOG_TAG, Qgis.Critical)
            self._pt2matsim_log(message)
            self._push_message("pushWarning", message)
            self._release_pt2matsim_download()

    def _start_pt2matsim_download(self):
        """Destino, aviso de «ya descargado» o lanzamiento de una sola tarea."""
        if self._pt2matsim_task is not None:
            return
        if not PT2MATSIM_JAR_URL:
            message = ("No hay URL oficial del JAR de pt2matsim: instala o "
                       "actualiza matsimkit en la sección de arriba.")
            self._pt2matsim_log(message)
            self._push_message("pushWarning", message)
            return
        target = self._pt2matsim_target()
        if os.path.exists(target):
            message = (
                f"El JAR de pt2matsim ya está descargado en '{target}': se "
                "configura esa ruta sin volver a descargarlo (bórralo a mano "
                "si quieres reemplazarlo).")
            self._pt2matsim_log(message)
            self.jarWidget.setFilePath(target)
            self._persist(target)
            self._push_message("pushWarning", message)
            return
        self._pt2matsim_log(
            f"Descargando {self._pt2matsim_jar_name()} desde "
            f"{PT2MATSIM_JAR_URL}")
        self._pt2matsim_log(f"Destino: {target}")
        self._pt2matsim_feedback = QgsFeedback()
        task = Pt2matsimDownloadTask(
            target, feedback=self._pt2matsim_feedback)
        self._pt2matsim_task = task
        self._pt2matsim_slots = _Pt2matsimDownloadSlots(self)
        task.log_line.connect(self._pt2matsim_log)
        task.progressChanged.connect(self._pt2matsim_slots._on_progress)
        task.taskCompleted.connect(self._pt2matsim_slots._on_task_completed)
        task.taskTerminated.connect(self._pt2matsim_slots._on_task_terminated)
        self._update_pt2matsim_buttons()
        QgsApplication.taskManager().addTask(task)

    def _pt2matsim_log(self, text):
        line = str(text or "").rstrip("\r")
        if line.strip():
            self.pt2matsimLog.appendPlainText(line)

    def _update_pt2matsim_buttons(self):
        """Un solo JAR en vuelo: «Descargar» y «Verificar» se apagan juntos."""
        busy = self._pt2matsim_task is not None
        self.pt2matsimDownloadButton.setText(self._pt2matsim_download_text())
        self.pt2matsimDownloadButton.setEnabled(
            not busy and bool(PT2MATSIM_JAR_URL))
        self.verifyButton.setEnabled(not busy)

    def _on_pt2matsim_progress(self, value):
        try:
            percent = int(value)
        except (TypeError, ValueError):
            return
        self.pt2matsimDownloadButton.setText(f"Descargando… {percent} %")

    def _on_pt2matsim_finished(self):
        """Hilo GUI: configura la ruta o avisa del fallo."""
        task, self._pt2matsim_task = self._pt2matsim_task, None
        self._pt2matsim_slots = None
        self._pt2matsim_feedback = None
        self._update_pt2matsim_buttons()
        if task is None:
            return
        try:
            path = str(getattr(task, "jar_path", "") or "").strip()
            if path and os.path.isfile(path):
                self.jarWidget.setFilePath(path)
                saved = self._persist(path)
                message = (
                    f"pt2matsim listo: {saved or path}. Java sigue siendo "
                    "requisito (JDK).")
                self._pt2matsim_log(message)
                self._push_message("pushSuccess", message)
                return
            error = str(getattr(task, "error_msg", "") or "").strip() or (
                "La descarga del JAR de pt2matsim falló.")
            self._pt2matsim_log(f"[error] {error}")
            self._push_message("pushWarning", error)
        except Exception as exc:  # noqa: BLE001 - nunca desde un slot Qt
            QgsMessageLog.logMessage(
                f"No se pudo configurar el JAR de pt2matsim: {exc}",
                LOG_TAG, Qgis.Critical)
            self._push_message(
                "pushWarning",
                f"No se pudo configurar el JAR de pt2matsim: {exc}")

    def _release_pt2matsim_download(self):
        """Suelta la descarga en vuelo sin matar su hilo (patrón `_detach_task`)."""
        task, self._pt2matsim_task = self._pt2matsim_task, None
        slots, self._pt2matsim_slots = self._pt2matsim_slots, None
        feedback, self._pt2matsim_feedback = self._pt2matsim_feedback, None
        if feedback is not None:
            feedback.cancel()
        self._update_pt2matsim_buttons()
        if task is None:
            return
        try:
            # El log de la tarea no lo desconecta `_detach_task`: sin esto,
            # una línea tardía escribiría en el log de un diálogo ya cerrado.
            task.log_line.disconnect(self._pt2matsim_log)
        except (TypeError, RuntimeError):
            pass
        try:
            from .dialogs import _detach_task

            if slots is not None:
                _detach_task(slots, task)
            else:
                task.cancel()
        except Exception as exc:  # noqa: BLE001 - el cierre nunca propaga
            QgsMessageLog.logMessage(
                f"No se pudo soltar la descarga del JAR de pt2matsim: {exc}",
                LOG_TAG, Qgis.Warning)

    # ---------------------------------------------- paquetes pip (Hitos 8/12)

    def _refresh_simwrapper(self):
        """Relee el estado real del paquete; nunca deja escapar una excepción."""
        try:
            available = simwrapper_available()
            version = simwrapper_version() if available else ""
        except Exception as exc:  # noqa: BLE001 - nunca desde __init__/slot
            QgsMessageLog.logMessage(
                f"No se pudo leer el estado de SimWrapper: {exc}",
                LOG_TAG, Qgis.Warning)
            available, version = False, ""
        self._simwrapper_installed = available
        self.simwrapperLabel.setText(simwrapper_state(available, version))
        self._update_pip_buttons()
        return available

    def _refresh_matsimkit(self):
        """Relee el estado real del núcleo; nunca deja escapar una excepción."""
        try:
            available = matsimkit_available()
            version = matsimkit_version() if available else ""
        except Exception as exc:  # noqa: BLE001 - nunca desde __init__/slot
            QgsMessageLog.logMessage(
                f"No se pudo leer el estado de matsimkit: {exc}",
                LOG_TAG, Qgis.Warning)
            available, version = False, ""
        self._matsimkit_installed = available
        self.matsimkitLabel.setText(matsimkit_state(available, version))
        self._update_pip_buttons()
        return available

    def _detect_netconvert(self) -> str:
        """Ruta de netconvert (SUMO o paquete pip); ``""`` si no se detecta.

        Import perezoso y protegido: sin el núcleo matsimkit (o con una
        versión anterior sin ``find_netconvert``) no hay detector
        (``_netconvert_core_missing``) y la sección lo trata como ausencia.
        """
        detector = find_netconvert
        if detector is None:
            try:
                from matsimkit.osm_import import find_netconvert as detector
            except ImportError:
                self._netconvert_core_missing = True
                return ""
        self._netconvert_core_missing = False
        try:
            # La ruta que el usuario configuró a mano manda: si está guardada
            # y existe, es la misma clave que esta sección dice gestionar y
            # no debe pisarse con la del wheel pip.
            stored = str(self._settings.value(
                KEY_OSM_NETCONVERT, "", type=str) or "").strip()
            return str(detector(stored or None) or "").strip()
        except Exception as exc:  # noqa: BLE001 - nunca desde __init__/slot
            QgsMessageLog.logMessage(
                f"No se pudo detectar netconvert: {exc}",
                LOG_TAG, Qgis.Warning)
            return ""

    def _refresh_netconvert(self):
        """Relee si hay un netconvert usable; nunca deja escapar excepciones."""
        self._netconvert_path = self._detect_netconvert()
        self._netconvert_found = bool(self._netconvert_path)
        if self._netconvert_found:
            self.netconvertLabel.setText(f"Listo: {self._netconvert_path}")
        elif self._netconvert_core_missing:
            # Sin el núcleo no hay detector: invitar a ~100 MB de wheel sería
            # inútil hasta instalar/actualizar matsimkit.
            self.netconvertLabel.setText(NETCONVERT_CORE_MISSING)
        else:
            self.netconvertLabel.setText(NETCONVERT_NOT_FOUND)
        self._update_pip_buttons()
        return self._netconvert_found

    def _refresh_osmnx(self):
        """Relee el estado real de OSMnx; nunca deja escapar una excepción."""
        try:
            available = osmnx_available()
            version = osmnx_version() if available else ""
        except Exception as exc:  # noqa: BLE001 - nunca desde __init__/slot
            QgsMessageLog.logMessage(
                f"No se pudo leer el estado de OSMnx: {exc}",
                LOG_TAG, Qgis.Warning)
            available, version = False, ""
        self._osmnx_installed = available
        self.osmnxLabel.setText(osmnx_state(available, version))
        self._update_pip_buttons()
        return available

    def _update_pip_buttons(self):
        """Instalar solo si falta y no hay ya una instalación en vuelo."""
        busy = self._pip_process is not None
        self.simwrapperInstallButton.setEnabled(
            not self._simwrapper_installed and not busy)
        self.matsimkitInstallButton.setEnabled(
            not self._matsimkit_installed and not busy)
        self.netconvertInstallButton.setEnabled(
            not self._netconvert_found and not self._netconvert_core_missing
            and not busy)
        self.osmnxInstallButton.setEnabled(
            not self._osmnx_installed and not busy)

    def _section_label(self, section) -> str:
        return PIP_SECTION_LABELS.get(section, str(section))

    def _section_spec(self, section):
        if section == "matsimkit":
            return MATSIMKIT_INSTALL_SPECS
        if section == "netconvert":
            return SUMO_PACKAGE
        if section == "osmnx":
            return OSMNX_PACKAGE
        return SIMWRAPPER_PACKAGE

    def _section_manual_spec(self, section) -> str:
        """Texto del pip para los mensajes; una tupla de paquetes se une."""
        spec = self._section_spec(section)
        return spec if isinstance(spec, str) else " ".join(spec)

    def _section_installed(self, section) -> bool:
        if section == "matsimkit":
            return self._matsimkit_installed
        if section == "netconvert":
            return self._netconvert_found
        if section == "osmnx":
            return self._osmnx_installed
        return self._simwrapper_installed

    def _section_log(self, section=None):
        active = section if section is not None else self._pip_section
        return (self.matsimkitLog if active == "matsimkit"
                else self.netconvertLog if active == "netconvert"
                else self.osmnxLog if active == "osmnx"
                else self.simwrapperLog)

    def _section_state_label(self, section):
        return (self.matsimkitLabel if section == "matsimkit"
                else self.netconvertLabel if section == "netconvert"
                else self.osmnxLabel if section == "osmnx"
                else self.simwrapperLabel)

    def _refresh_section(self, section) -> bool:
        if section == "matsimkit":
            return self._refresh_matsimkit()
        if section == "netconvert":
            return self._refresh_netconvert()
        if section == "osmnx":
            return self._refresh_osmnx()
        return self._refresh_simwrapper()

    def _install_simwrapper(self):
        """Slot del botón: nunca deja escapar una excepción a Qt."""
        self._install_guarded("simwrapper")

    def _install_matsimkit(self):
        """Slot del botón: nunca deja escapar una excepción a Qt."""
        self._install_guarded("matsimkit")

    def _install_netconvert(self):
        """Slot del botón: nunca deja escapar una excepción a Qt."""
        self._install_guarded("netconvert")

    def _install_osmnx(self):
        """Slot del botón: nunca deja escapar una excepción a Qt."""
        self._install_guarded("osmnx")

    def _install_guarded(self, section):
        label = self._section_label(section)
        try:
            self._install_package(section)
        except Exception as exc:  # noqa: BLE001 - nunca desde un slot Qt
            QgsMessageLog.logMessage(
                f"No se pudo instalar {label}: {exc}",
                LOG_TAG, Qgis.Critical)
            self._log_message(f"No se pudo iniciar pip: {exc}", section)
            self._safe_release_pip()

    def _install_package(self, section):
        """Lanza ``pip install`` de `section` con QProcess (no bloquea).

        Una sola instalación puede estar en vuelo: los eventos se enrutan con
        `_pip_section` al log y al botón de la sección que la lanzó.
        """
        if self._pip_process is not None:
            return
        label = self._section_label(section)
        if self._section_installed(section):
            self._log_message(
                f"{label} ya está instalado: no hay nada que instalar.",
                section)
            return
        argv = pip_install_command(self._section_spec(section))
        process = QProcess(self)
        process.setProcessChannelMode(MERGED_CHANNELS)
        self._pip_process = process
        self._pip_section = section
        self._pip_output = ""
        self._pip_line_buffer = ""
        process.readyReadStandardOutput.connect(self._collect_pip_output)
        process.finished.connect(self._on_pip_finished)
        process.errorOccurred.connect(self._on_pip_error)
        self._update_pip_buttons()
        self._log_message("Ejecutando: " + " ".join(argv), section)
        process.start(argv[0], argv[1:])
        self._pip_timer.start(self.PIP_TIMEOUT_MS)

    def _append_pip_log(self, text):
        """Acumula la salida cruda de pip y vuelca solo líneas completas.

        pip no garantiza un ``\\n`` por lectura: sin buffer, una línea partida
        aparecería troceada en el log.
        """
        self._pip_line_buffer += str(text or "")
        while "\n" in self._pip_line_buffer:
            line, self._pip_line_buffer = self._pip_line_buffer.split("\n", 1)
            self._append_log_line(line)

    def _flush_pip_log(self):
        """Vuelca la última línea incompleta (al terminar o cancelar pip)."""
        line, self._pip_line_buffer = self._pip_line_buffer, ""
        self._append_log_line(line)

    def _append_log_line(self, line, section=None):
        clean = str(line or "").rstrip("\r")
        if clean.strip():
            self._section_log(section).appendPlainText(clean)

    def _log_message(self, text, section=None):
        """Añade un mensaje propio (no salida cruda de pip) al log."""
        self._append_log_line(text, section)

    def _append_output_tail(self, limit=2000, section=None):
        """Copia en el log la cola de la salida de pip (depuración)."""
        text = self._pip_output.strip()
        if not text:
            return
        if len(text) > limit:
            text = "…" + text[-limit:]
        self._append_log_line("Salida de pip (cola):\n" + text, section)

    def _collect_pip_output(self):
        try:
            process = self._pip_process
            if process is None:
                return
            data = bytes(process.readAllStandardOutput())
            if not data:
                return
            text = data.decode("utf-8", "replace")
            self._pip_output += text
            self._append_pip_log(text)
        except Exception as exc:  # noqa: BLE001 - nunca desde un slot Qt
            QgsMessageLog.logMessage(
                f"No se pudo leer la salida de pip: {exc}",
                LOG_TAG, Qgis.Critical)

    def _on_pip_finished(self, exit_code, exit_status):
        try:
            process = self._pip_process
            if process is None:
                return
            section = self._pip_section
            self._collect_pip_output()
            self._flush_pip_log()
            exit_status = as_int(exit_status)
            ok, message = interpret_pip_result(
                exit_code, self._pip_output, exit_status,
                self._section_label(section),
                manual_spec=self._section_manual_spec(section))
            self._safe_release_pip()
            self._log_message(message, section)
            if ok:
                available = self._refresh_section(section)
                self._log_message(
                    "Estado: " + self._section_state_label(section).text(),
                    section)
                if available:
                    self._on_install_succeeded(section)
                else:
                    self._on_install_not_visible(section)
            else:
                self._push_message("pushWarning", message)
        except Exception as exc:  # noqa: BLE001 - nunca desde un slot Qt
            QgsMessageLog.logMessage(
                f"Error al procesar el fin de pip: {exc}",
                LOG_TAG, Qgis.Critical)
            self._safe_release_pip()

    def _on_install_succeeded(self, section):
        """Aviso final: matsimkit y OSMnx exigen reiniciar QGIS.
        OSMnx se importa en caliente a veces, pero no se puede garantizar: el
        aviso pide reiniciar (o reabrir el asistente) y el estado real se
        releyó con `osmnx_available()` antes de llamar aquí. netconvert es un
        BINARIO, no un import: no se pide reinicio. Se re-detecta (las cachés
        ya se invalidaron) y se guarda la ruta bajo `KEY_OSM_NETCONVERT`, la
        misma clave que usa «Importar red desde OSM…»."""
        if section == "matsimkit":
            notice = ("matsimkit instalado (matsimkit lxml zstandard; sin "
                      "pyproj, el PROJ lo pone QGIS). Reinicia QGIS para que "
                      "el plugin lo cargue.")
            self._log_message(notice, section)
            self._push_message("pushSuccess", notice)
            return
        if section == "netconvert":
            # `_on_pip_finished` ya refrescó (etiqueta, bandera y botones):
            # reutilizar ese estado evita una segunda detección divergente.
            if not self._netconvert_found:
                self._on_install_not_visible(section)
                return
            self._settings.setValue(
                KEY_OSM_NETCONVERT, self._netconvert_path)
            notice = ("netconvert instalado y configurado en «Importar red "
                      f"desde OSM…»: {self._netconvert_path}")
            self._log_message(notice, section)
            self._push_message("pushSuccess", notice)
            return
        if section == "osmnx":
            if not self._osmnx_installed:
                self._on_install_not_visible(section)
                return
            notice = ("OSMnx instalado. Reinicia QGIS (o vuelve a abrir el "
                      "asistente) para usar la descarga de OSM.")
            self._log_message(notice, section)
            self._push_message("pushSuccess", notice)
            return
        self._push_message("pushSuccess", "SimWrapper instalado.")

    def _on_install_not_visible(self, section):
        """pip salió 0 pero el paquete no se ve: pide reinicio o revisión."""
        label = self._section_label(section).lower()
        if section == "netconvert":
            if self._netconvert_core_missing:
                warning = (
                    "pip terminó con éxito pero no se pudo detectar el "
                    "binario netconvert: falta el núcleo matsimkit (o es una "
                    "versión anterior sin la detección de netconvert), que es "
                    "el que lo localiza en el Python de QGIS. Instálalo o "
                    "actualízalo arriba y vuelve a abrir el asistente; "
                    "también puedes indicar el ejecutable a mano en "
                    "«Importar red desde OSM…».")
            else:
                warning = (
                    "pip terminó con éxito pero no se detectó el binario "
                    "netconvert en el Python de QGIS: revisa la instalación "
                    "a mano (el paquete `eclipse-sumo` trae "
                    "sumo/bin/netconvert) o indica el ejecutable en "
                    "«Importar red desde OSM…».")
            self._log_message(warning, section)
            self._append_output_tail(section=section)
            self._push_message("pushWarning", warning)
            return
        warning = (
            "pip terminó con éxito pero el paquete no se pudo importar: QGIS "
            f"sigue sin ver «{label}». Cierra y vuelve a abrir QGIS; si "
            "persiste, revisa la instalación a mano en el registro.")
        self._log_message(warning, section)
        self._append_output_tail(section=section)
        self._push_message("pushWarning", warning)

    def _on_pip_error(self, error):
        try:
            process = self._pip_process
            if process is None:
                return
            if error != FAILED_TO_START:
                return
            message = f"No se pudo arrancar pip: {process.errorString()}"
            section = self._pip_section
            self._safe_release_pip()
            self._log_message(message, section)
            self._push_message("pushWarning", message)
        except Exception as exc:  # noqa: BLE001 - nunca desde un slot Qt
            QgsMessageLog.logMessage(
                f"Error al arrancar pip: {exc}",
                LOG_TAG, Qgis.Critical)
            self._safe_release_pip()

    def _on_pip_timeout(self):
        try:
            process = self._pip_process
            if process is None:
                return
            section = self._pip_section
            self._collect_pip_output()
            self._flush_pip_log()
            _ok, message = interpret_pip_result(
                EXIT_TIMEOUT, self._pip_output, EXIT_TIMEOUT,
                self._section_label(section),
                manual_spec=self._section_manual_spec(section))
            self._safe_release_pip()
            seconds = self.PIP_TIMEOUT_MS // 1000
            self._log_message(
                f"{message} Instalación cancelada tras {seconds} s.", section)
            self._push_message("pushWarning", message)
        except Exception as exc:  # noqa: BLE001 - nunca desde un slot Qt
            QgsMessageLog.logMessage(
                f"Error al cancelar pip: {exc}",
                LOG_TAG, Qgis.Critical)
            self._safe_release_pip()

    def _safe_release_pip(self):
        """Libera pip sin que un fallo de limpieza escape a Qt."""
        try:
            self._release_pip()
        except Exception as exc:  # noqa: BLE001 - nunca desde un slot Qt
            QgsMessageLog.logMessage(
                f"No se pudo liberar el proceso de pip: {exc}",
                LOG_TAG, Qgis.Critical)

    def _release_pip(self):
        """Mata (sin bloquear) el pip en vuelo y libera el QProcess.

        Mismo patrón que `dialogs._release_check`: `kill()` es asíncrono, así
        que se comprueba el estado tras un margen y, si el proceso sobrevive,
        se avisa con el pid sin congelar la GUI.
        """
        process, self._pip_process = self._pip_process, None
        self._pip_section = None
        self._pip_timer.stop()
        self._update_pip_buttons()
        if process is None:
            return
        if process.state() == NOT_RUNNING:
            process.deleteLater()
            return
        pid = int(process.processId() or 0)
        process.kill()
        process.finished.connect(process.deleteLater)
        QTimer.singleShot(
            self.PIP_KILL_GRACE_MS,
            lambda p=process, child_pid=pid: _warn_pip_survivor(p, child_pid))

    def _push_message(self, method, text):
        """Aviso en la barra de QGIS si el diálogo tiene `iface`."""
        iface = self.iface
        message_bar = getattr(iface, "messageBar", None) if iface else None
        if message_bar is None:
            return
        try:
            getattr(message_bar(), method)("QGIS2MATSim", text)
        except Exception as exc:  # noqa: BLE001 - la barra nunca aborta el slot
            QgsMessageLog.logMessage(
                f"No se pudo mostrar el aviso del asistente: {exc}",
                LOG_TAG, Qgis.Warning)

    # ---------------------------------------------------------- cierre

    def done(self, result):
        """Cualquier cierre (X, Esc o Cerrar) libera pip y guarda el JAR."""
        if self._pip_process is not None:
            section = self._pip_section
            self._flush_pip_log()
            label = self._section_label(section)
            self._log_message(
                f"Instalación de {label} cancelada al cerrar el asistente.",
                section)
            self._push_message(
                "pushWarning",
                f"Se canceló la instalación de {label} al cerrar el "
                "asistente.")
            self._safe_release_pip()
        self._release_pt2matsim_download()
        self._persist(self._jar_path())
        self._persist_eqasim()
        super().done(result)


__all__ = ["ToolchainAssistantDialog"]
