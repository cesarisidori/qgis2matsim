"""Diálogo «Importar red desde OSM…» (Hito 6.2).

Construido en código (sin .ui) para no añadir formularios ni tocar
`dialog_import.ui`: el diálogo solo orquesta opciones, muestra el log en vivo
y la cancelación. La conversión corre en `osm_actions.OsmConvertTask`; al
terminar con éxito, `import_target` indica al mixin la carpeta y el CRS, y
`auto_import` (casilla «Importar la red convertida al terminar», marcada por
defecto) decide si importa la red directamente o abre el `ImportDialog`
existente precargado.

Comprobación de dependencias al abrir y en cada cambio: `matsimkit.osm_import`
decide si java+jar (pt2matsim) o netconvert (SUMO) están disponibles; si
faltan, el mensaje de instalación se muestra y «Convertir» queda deshabilitado.
"""

from __future__ import annotations

import os

from qgis.core import (Qgis, QgsApplication, QgsCoordinateReferenceSystem,
                       QgsCoordinateTransform, QgsDistanceArea,
                       QgsFeatureRequest, QgsFeedback, QgsGeometry,
                       QgsMessageLog, QgsProject, QgsSettings,
                       QgsVectorLayer)
from qgis.gui import QgsFileWidget, QgsProjectionSelectionWidget
from qgis.PyQt.QtCore import QObject
from qgis.PyQt.QtGui import QGuiApplication
from qgis.PyQt.QtWidgets import (QCheckBox, QComboBox, QDialog,
                                 QDialogButtonBox, QFormLayout, QGroupBox,
                                 QLabel, QLineEdit, QPlainTextEdit,
                                 QProgressBar, QPushButton, QScrollArea,
                                 QVBoxLayout, QWidget)

from .osm_actions import LOG_TAG, OsmConvertTask
from .osm_download import (OsmDownloadTask, SOURCE_BBOX, SOURCE_PLACE,
                           SOURCE_POLYGON)
from .osm_download_logic import DOWNLOAD_PREFIX, slugify_source
from .qt_compat import (FRAME_NOFRAME, GEOMETRY_POLYGON,
                        MAX_DIALOG_HEIGHT, as_int)
from .run_logic import load_toolchain
from .toolchain_logic import (JAR_FILTER, KEY_OSM_JAR, KEY_OSM_JAVA,
                              KEY_OSM_NETCONVERT, file_storage_mode,
                              save_pt2matsim_jar)

#: Tipo de geometría que puede descargarse (polígono o multipolígono).
#: Resuelto por `qt_compat` (regla 7: una sola fuente para enums Qt).
POLYGON_GEOMETRY = GEOMETRY_POLYGON

#: CRS de trabajo de OSMnx (lat/lon). Nunca se usa el CRS del proyecto para
#: la descarga: la GUI transforma antes de guardar bbox/WKT.
WGS84_AUTHID = "EPSG:4326"

#: Claves QgsSettings del dominio OSM (mismo patrón que `runner.py`).
#: `KEY_OSM_NETCONVERT` vive en `toolchain_logic`: la guarda el asistente tras
#: instalar `eclipse-sumo` y aquí solo se lee/escribe.
KEY_OSM_TOOL = "QGIS2MATSim/osm/tool"
KEY_OSM_FILE = "QGIS2MATSim/osm/osm_file"
KEY_OSM_OUT_DIR = "QGIS2MATSim/osm/out_dir"
KEY_OSM_GTFS = "QGIS2MATSim/osm/gtfs"
KEY_OSM_CRS = "QGIS2MATSim/osm/crs"
KEY_OSM_AUTO_IMPORT = "QGIS2MATSim/osm/auto_import"

_OSM_FILTER = ("OpenStreetMap (*.osm *.osm.xml *.xml *.osm.gz *.pbf);;"
               "Todos los archivos (*)")
_GTFS_FILTER = ("GTFS (*.zip);;Carpeta GTFS (*);;Todos los archivos (*)")
_EXE_FILTER = "Todos los archivos (*)"


def _file_widget(mode, filter_text):
    widget = QgsFileWidget()
    widget.setStorageMode(file_storage_mode(QgsFileWidget, mode))
    widget.setFilter(filter_text)
    return widget


class _DownloadSlots(QObject):
    """Receptor de las señales de `OsmDownloadTask` en el hilo GUI.

    Los métodos usan los nombres que espera `dialogs._detach_task`
    (``_on_task_completed/_on_task_terminated/_on_progress``): al cerrar el
    diálogo o descargar el plugin se desconectan todos, no solo los tres
    estándar de la conversión.
    """

    def __init__(self, dialog):
        super().__init__()
        self._dialog = dialog

    def _on_task_completed(self):
        self._dialog._on_download_finished()

    def _on_task_terminated(self):
        self._dialog._on_download_finished()

    def _on_progress(self, value):
        self._dialog._on_progress(value)


class OsmImportDialog(QDialog):
    """Opciones + log + cancelación de la conversión OSM."""

    #: Descarga en vuelo. Como `OsmImportActions.osm_auto_import_task`, se
    #: libera con `dialogs._detach_task` al descargar el plugin (nunca se
    #: destruye un `QgsTask` en ejecución). Sus señales viajan por
    #: `_download_slots` (receptor con los nombres que `_detach_task` espera).
    osm_download_task = None

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Importar red desde OSM")
        self.setMinimumWidth(760)
        self.setMaximumHeight(MAX_DIALOG_HEIGHT)
        self.iface = iface
        self._settings = QgsSettings()
        self._task = None
        self._feedback = None
        self._last_crs = ""
        #: ``(west, south, east, north)`` en EPSG:4326 capturado del canvas.
        self._download_bbox = None
        #: WKT de (Multi)Polygon en EPSG:4326 capturado de la capa.
        self._download_polygon_wkt = ""
        self._download_polygon_label = ""
        #: True si el cierre pidió cancelar la descarga en vuelo.
        self._download_cancel_requested = False
        self._download_slots = None
        #: ``(carpeta_de_escenario, crs)`` cuando la conversión terminó bien.
        self.import_target = None
        #: ``True`` si el usuario pidió importar la red al terminar. El mixin
        #: lee ``getattr(dialog, "auto_import", False)`` para no romper fakes.
        self.auto_import = False
        self._build_ui()
        self._refresh_polygon_layers()
        self._restore_settings()
        self._connect_signals()
        self._set_download_source_visibility()
        self._refresh_download_info()
        self._refresh()

    # ------------------------------------------------------------- UI

    def _build_ui(self):
        # Layout: `buttonBox` es hijo directo del diálogo y queda SIEMPRE
        # anclado abajo; el resto del contenido vive en un `QScrollArea` con
        # `stretch=1`. Esta es la forma elegida (sin spacer Expanding en el
        # contenido): el scroll absorbe toda la altura sobrante y, cuando el
        # contenido no cabe, aparece la barra vertical en lugar de empujar
        # «Convertir»/«Cancelar» fuera de la ventana.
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
            "Convierte un archivo de OpenStreetMap a una red MATSim con "
            "pt2matsim (Java + jar) o netconvert (SUMO). El log se actualiza "
            "en vivo y la conversión se puede cancelar. Con «Importar la red "
            "convertida al terminar» la red se importa directamente al "
            "escenario; si no, se abre la importación precargada con la "
            "carpeta y el CRS elegidos.")
        intro.setWordWrap(True)
        content_layout.addWidget(intro)

        form = QFormLayout()
        self.osmWidget = _file_widget("GetFile", _OSM_FILTER)
        self.osmWidget.setToolTip(
            "Archivo .osm/.osm.xml/.osm.gz de OpenStreetMap. netconvert y "
            "pt2matsim leen XML: un .pbf debe convertirse antes con osmium.")
        form.addRow("Archivo OSM", self.osmWidget)

        self.toolCombo = QComboBox()
        self.toolCombo.addItem("pt2matsim (jar de Java)", "pt2matsim")
        self.toolCombo.addItem("netconvert (SUMO)", "netconvert")
        form.addRow("Herramienta", self.toolCombo)

        self.gtfsLabel = QLabel("GTFS (opcional: .zip o carpeta)")
        self.gtfsWidget = _file_widget("GetFile", _GTFS_FILTER)
        self.gtfsWidget.setToolTip(
            "GTFS opcional: un .zip (se extrae a la carpeta de trabajo) o la "
            "ruta de una carpeta ya descomprimida (agency.txt, stops.txt, "
            "routes.txt, trips.txt, stop_times.txt y calendar.txt o "
            "calendar_dates.txt). El botón abre el selector de archivos; para "
            "una carpeta, escribe o pega su ruta. Solo con pt2matsim; el "
            "horario queda sin mapear.")
        form.addRow(self.gtfsLabel, self.gtfsWidget)

        self.outWidget = _file_widget("GetDirectory", "")
        self.outWidget.setToolTip(
            "Carpeta donde se escriben network.xml y, si hay GTFS, "
            "transitSchedule.xml.")
        form.addRow("Carpeta de salida", self.outWidget)

        self.autoImportCheck = QCheckBox(
            "Importar la red convertida al terminar")
        self.autoImportCheck.setToolTip(
            "Marcado: al terminar la conversión, la red se importa "
            "directamente al escenario (GeoPackage y capas), sin abrir el "
            "diálogo de importación. Si el GeoPackage ya existe o el escenario "
            "es grande, se abre el diálogo para que decidas. Desmarcado: se "
            "abre el diálogo de importación con la carpeta y el CRS "
            "precargados.")
        form.addRow("", self.autoImportCheck)

        self.crsWidget = QgsProjectionSelectionWidget()
        self.crsWidget.setToolTip(
            "CRS proyectado de la red (metros). Con netconvert se traduce a "
            "proj4; con pt2matsim se pasa como outputCoordinateSystem.")
        form.addRow("CRS de la red", self.crsWidget)

        self.javaWidget = _file_widget("GetFile", _EXE_FILTER)
        self.javaWidget.setToolTip(
            "Ejecutable de java para pt2matsim. Vacío = PATH/JAVA_HOME.")
        form.addRow("Java (pt2matsim)", self.javaWidget)

        self.jarWidget = _file_widget("GetFile", JAR_FILTER)
        self.jarWidget.setToolTip(
            "Ruta al -shaded.jar de pt2matsim (repositorio maven oficial de "
            "MATSim; el asistente puede descargarlo).")
        form.addRow("Jar de pt2matsim", self.jarWidget)

        self.assistantButton = QPushButton(
            "Abrir asistente de configuración…")
        self.assistantButton.setToolTip(
            "Configura el motor MATSim y el JAR de pt2matsim en un solo "
            "sitio; al volver se revalidan las dependencias de este diálogo.")
        form.addRow("", self.assistantButton)

        self.netconvertWidget = _file_widget("GetFile", _EXE_FILTER)
        self.netconvertWidget.setToolTip(
            "Ejecutable de netconvert. Vacío = PATH/SUMO_HOME.")
        form.addRow("netconvert (SUMO)", self.netconvertWidget)
        content_layout.addLayout(form)

        self.downloadGroup = QGroupBox("Descargar de OSM")
        download_layout = QVBoxLayout(self.downloadGroup)
        download_form = QFormLayout()
        self._download_form = download_form
        self.downloadSourceCombo = QComboBox()
        self.downloadSourceCombo.setObjectName("downloadSourceCombo")
        self.downloadSourceCombo.addItem("Por nombre de lugar", SOURCE_PLACE)
        self.downloadSourceCombo.addItem("Por extensión del mapa", SOURCE_BBOX)
        self.downloadSourceCombo.addItem("Por capa de polígono",
                                         SOURCE_POLYGON)
        self.downloadSourceCombo.setToolTip(
            "OSMnx descarga la red vial de OpenStreetMap. Elige el área por "
            "nombre de lugar, por la extensión actual del mapa o por el "
            "polígono de una capa del proyecto (con su selección si hay).")
        download_form.addRow("Fuente", self.downloadSourceCombo)

        self.placeEdit = QLineEdit()
        self.placeEdit.setObjectName("placeEdit")
        self.placeEdit.setPlaceholderText("Rosario, Santa Fe, Argentina")
        self.placeEdit.setToolTip(
            "Nombre que entiende el geocodificador de OpenStreetMap "
            "(Nominatim). Cuanto más específico, mejor: ciudad, provincia, "
            "país.")
        download_form.addRow("Lugar", self.placeEdit)

        self.bboxRow = QWidget()
        bbox_layout = QVBoxLayout(self.bboxRow)
        bbox_layout.setContentsMargins(0, 0, 0, 0)
        self.canvasExtentButton = QPushButton("Usar extensión del mapa")
        self.canvasExtentButton.setObjectName("canvasExtentButton")
        self.canvasExtentButton.setToolTip(
            "Captura la extensión visible del lienzo y la convierte a "
            "EPSG:4326 para la consulta a OSMnx.")
        bbox_layout.addWidget(self.canvasExtentButton)
        download_form.addRow("Extensión", self.bboxRow)

        self.polygonRow = QWidget()
        polygon_layout = QVBoxLayout(self.polygonRow)
        polygon_layout.setContentsMargins(0, 0, 0, 0)
        self.polygonLayerCombo = QComboBox()
        self.polygonLayerCombo.setObjectName("polygonLayerCombo")
        self.polygonLayerCombo.setToolTip(
            "Capas de polígono del proyecto. La descarga usa la unión de los "
            "features seleccionados o, si no hay selección, la capa completa.")
        polygon_layout.addWidget(self.polygonLayerCombo)
        self.useSelectionButton = QPushButton("Usar polígono seleccionado")
        self.useSelectionButton.setObjectName("useSelectionButton")
        self.useSelectionButton.setToolTip(
            "Toma la selección de la capa elegida (o toda la capa si no hay "
            "selección) y la convierte a EPSG:4326.")
        polygon_layout.addWidget(self.useSelectionButton)
        download_form.addRow("Polígono", self.polygonRow)
        download_layout.addLayout(download_form)

        self.downloadInfoLabel = QLabel()
        self.downloadInfoLabel.setObjectName("downloadInfoLabel")
        self.downloadInfoLabel.setWordWrap(True)
        download_layout.addWidget(self.downloadInfoLabel)

        self.downloadConvertButton = QPushButton("Descargar y convertir")
        self.downloadConvertButton.setObjectName("downloadConvertButton")
        self.downloadConvertButton.setToolTip(
            "Descarga el área elegida con OSMnx a un .osm.xml dentro de la "
            "carpeta de salida y, al terminar, lanza la misma conversión de "
            "«Convertir» (con la auto-importación configurada). OSMnx se "
            "instala desde «Configurar herramientas…».")
        download_layout.addWidget(self.downloadConvertButton)
        content_layout.addWidget(self.downloadGroup)

        self.statusLabel = QLabel()
        self.statusLabel.setObjectName("statusLabel")
        self.statusLabel.setWordWrap(True)
        self.statusLabel.setStyleSheet("color: #8a4b00;")
        content_layout.addWidget(self.statusLabel)

        self.logEdit = QPlainTextEdit()
        self.logEdit.setObjectName("logEdit")
        self.logEdit.setReadOnly(True)
        self.logEdit.setMaximumBlockCount(5000)
        self.logEdit.setMinimumHeight(140)
        self.logEdit.setPlaceholderText(
            "La salida de pt2matsim/netconvert aparecerá aquí.")
        content_layout.addWidget(self.logEdit)

        self.progressBar = QProgressBar()
        self.progressBar.setVisible(False)
        content_layout.addWidget(self.progressBar)

        self.buttonBox = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel)
        ok = self.buttonBox.button(QDialogButtonBox.StandardButton.Ok)
        ok.setText("Convertir")
        self.buttonBox.accepted.connect(self._start)
        self.buttonBox.rejected.connect(self.reject)
        # Hijo directo del diálogo, fuera del scroll: nunca se desplaza.
        main.addWidget(self.buttonBox)

        # Alto inicial útil: el sizeHint de un `QScrollArea` es pequeño y, sin
        # esto, el diálogo abriría en una franja mínima. No supera el máximo
        # ni la pantalla disponible (laptops pequeñas).
        screen = QGuiApplication.primaryScreen()
        available = screen.availableGeometry().height() if screen else 0
        self.resize(self.minimumWidth(),
                    min(MAX_DIALOG_HEIGHT, available) if available
                    else MAX_DIALOG_HEIGHT)

    def _connect_signals(self):
        self.osmWidget.fileChanged.connect(self._on_osm_changed)
        self.toolCombo.currentIndexChanged.connect(self._refresh)
        self.gtfsWidget.fileChanged.connect(self._refresh)
        self.outWidget.fileChanged.connect(self._refresh)
        self.crsWidget.crsChanged.connect(self._refresh)
        self.javaWidget.fileChanged.connect(self._refresh)
        self.jarWidget.fileChanged.connect(self._refresh)
        self.assistantButton.clicked.connect(self._open_toolchain_assistant)
        self.netconvertWidget.fileChanged.connect(self._refresh)
        self.downloadSourceCombo.currentIndexChanged.connect(
            self._on_download_source_changed)
        self.polygonLayerCombo.currentIndexChanged.connect(
            self._on_polygon_layer_changed)
        self.canvasExtentButton.clicked.connect(self._capture_canvas_extent)
        self.useSelectionButton.clicked.connect(self._use_polygon_selection)
        self.downloadConvertButton.clicked.connect(self._download_and_convert)

    # ------------------------------------------------------- settings

    def _restore_settings(self):
        # Primera vez (sin preferencia guardada): netconvert, la vía que no
        # exige Java ni el JAR de pt2matsim. Quien ya eligió, conserva su
        # elección; el combo mantiene su orden.
        tool = (self._settings.value(KEY_OSM_TOOL, "netconvert", type=str)
                or "netconvert")
        index = self.toolCombo.findData(tool)
        self.toolCombo.setCurrentIndex(index if index >= 0 else 0)
        for widget, key in (
                (self.osmWidget, KEY_OSM_FILE),
                (self.outWidget, KEY_OSM_OUT_DIR),
                (self.gtfsWidget, KEY_OSM_GTFS),
                (self.netconvertWidget, KEY_OSM_NETCONVERT)):
            value = self._settings.value(key, "", type=str)
            if value:
                widget.setFilePath(value)
        toolchain = load_toolchain(self._settings)
        java = self._settings.value(KEY_OSM_JAVA, "", type=str) or toolchain.java
        if java:
            self.javaWidget.setFilePath(java)
        jar = self._settings.value(KEY_OSM_JAR, "", type=str)
        if jar:
            self.jarWidget.setFilePath(jar)
        self.autoImportCheck.setChecked(
            self._settings.value(KEY_OSM_AUTO_IMPORT, True, type=bool))
        self.crsWidget.setCrs(QgsCoordinateReferenceSystem(
            self._restore_crs()))

    def _restore_crs(self):
        stored = self._settings.value(KEY_OSM_CRS, "", type=str)
        if stored:
            crs = QgsCoordinateReferenceSystem(stored)
            if crs.isValid() and not crs.isGeographic():
                return crs.authid() or stored
        project = QgsProject.instance()
        if project is not None:
            crs = project.crs()
            if crs.isValid() and not crs.isGeographic() and crs.authid():
                return crs.authid()
        from matsimkit.osm_import import DEFAULT_OSM_CRS

        return DEFAULT_OSM_CRS

    def _save_settings(self):
        self._settings.setValue(KEY_OSM_TOOL, self._tool())
        self._settings.setValue(KEY_OSM_FILE,
                                self.osmWidget.filePath().strip())
        self._settings.setValue(KEY_OSM_OUT_DIR,
                                self.outWidget.filePath().strip())
        self._settings.setValue(KEY_OSM_GTFS,
                                self.gtfsWidget.filePath().strip())
        crs = self.crsWidget.crs()
        self._settings.setValue(KEY_OSM_CRS,
                                crs.authid() if crs.isValid() else "")
        save_pt2matsim_jar(self._settings, self.jarWidget.filePath().strip())
        self._settings.setValue(KEY_OSM_JAVA,
                                self.javaWidget.filePath().strip())
        self._settings.setValue(KEY_OSM_NETCONVERT,
                                self.netconvertWidget.filePath().strip())
        self._settings.setValue(KEY_OSM_AUTO_IMPORT,
                                self.autoImportCheck.isChecked())

    # ---------------------------------------------------------- estado

    def _tool(self):
        value = self.toolCombo.currentData()
        return str(value or "pt2matsim")

    def _options(self):
        from matsimkit.osm_import import OsmConversionOptions

        crs = self.crsWidget.crs()
        return OsmConversionOptions(
            tool=self._tool(),
            osm_path=self.osmWidget.filePath().strip(),
            out_dir=self.outWidget.filePath().strip(),
            jar_path=self.jarWidget.filePath().strip(),
            java_exe=self.javaWidget.filePath().strip(),
            gtfs_path=self.gtfsWidget.filePath().strip(),
            crs=(crs.authid() if crs.isValid() else ""),
            netconvert_exe=self.netconvertWidget.filePath().strip())

    def _show_status(self, text):
        self.statusLabel.setText(text)
        self.statusLabel.setVisible(bool(text))

    def _on_osm_changed(self, _path=None):
        """Sugiere una carpeta de salida la primera vez que se elige el OSM."""
        if not self.outWidget.filePath().strip():
            osm = self.osmWidget.filePath().strip()
            if osm:
                self.outWidget.setFilePath(
                    os.path.join(os.path.dirname(os.path.abspath(osm)),
                                 "osm2matsim"))
        self._refresh()

    # ------------------------------------------------- descarga de OSM

    def _download_source(self):
        """Fuente activa del combo (``place``/``bbox``/``polygon``)."""
        value = self.downloadSourceCombo.currentData()
        return str(value or SOURCE_PLACE)

    def _download_source_label(self):
        return {SOURCE_PLACE: "por nombre de lugar",
                SOURCE_BBOX: "por extensión del mapa",
                SOURCE_POLYGON: "por capa de polígono"}.get(
                    self._download_source(), "por nombre de lugar")

    def _canvas(self):
        """Lienzo del iface (``None`` en tests o sin ventana principal)."""
        iface = self.iface
        if iface is None:
            return None
        try:
            return iface.mapCanvas()
        except Exception:  # noqa: BLE001 - un fake incompleto no rompe la UI
            return None

    def _download_info(self, text):
        self.downloadInfoLabel.setText(str(text or ""))
        self.downloadInfoLabel.setVisible(bool(text))

    def _set_download_source_visibility(self):
        """Muestra solo los campos de la fuente activa (con su etiqueta)."""
        source = self._download_source()
        for widget, visible in ((self.placeEdit, source == SOURCE_PLACE),
                                (self.bboxRow, source == SOURCE_BBOX),
                                (self.polygonRow, source == SOURCE_POLYGON)):
            widget.setVisible(visible)
            label = self._download_form.labelForField(widget)
            if label is not None:
                label.setVisible(visible)

    def _on_download_source_changed(self, _index=None):
        if self._download_source() == SOURCE_POLYGON:
            self._refresh_polygon_layers()
        self._set_download_source_visibility()
        self._refresh_download_info()
        self._update_download_controls()

    def _on_polygon_layer_changed(self, _index=None):
        """Cambiar de capa invalida el polígono capturado de la anterior.

        Sin esto, la descarga usaría el WKT de la capa A con el nombre de
        archivo de la capa B (y descargaría la zona equivocada).
        """
        self._download_polygon_wkt = ""
        self._download_polygon_label = ""
        self._refresh_download_info()

    def _refresh_download_info(self):
        source = self._download_source()
        if source == SOURCE_BBOX and self._download_bbox:
            self._download_info(self._bbox_summary(self._download_bbox))
        elif source == SOURCE_POLYGON and self._download_polygon_wkt:
            self._download_info(self._download_polygon_label)
        else:
            self._download_info("")

    def _refresh_polygon_layers(self):
        """Rellena el combo con las capas de polígono del proyecto."""
        combo = self.polygonLayerCombo
        previous = combo.currentData()
        combo.blockSignals(True)
        try:
            combo.clear()
            layers = list(QgsProject.instance().mapLayers().values())
            for layer in layers:
                if not isinstance(layer, QgsVectorLayer):
                    continue
                try:
                    if layer.geometryType() != POLYGON_GEOMETRY:
                        continue
                except Exception:  # noqa: BLE001 - capa inválida
                    continue
                combo.addItem(layer.name(), layer.id())
            if previous:
                index = combo.findData(previous)
                if index >= 0:
                    combo.setCurrentIndex(index)
        finally:
            combo.blockSignals(False)
        self._update_download_controls()

    def _selected_polygon_layer(self):
        layer_id = self.polygonLayerCombo.currentData()
        if not layer_id:
            return None
        layer = QgsProject.instance().mapLayer(str(layer_id))
        return layer if isinstance(layer, QgsVectorLayer) else None

    def _update_download_controls(self):
        """Deshabilita todo el grupo mientras haya descarga o conversión."""
        busy = self._task is not None or self.osm_download_task is not None
        self.downloadGroup.setEnabled(not busy)
        if busy:
            return
        self.canvasExtentButton.setEnabled(self._canvas() is not None)
        has_layers = self.polygonLayerCombo.count() > 0
        self.polygonLayerCombo.setEnabled(has_layers)
        self.useSelectionButton.setEnabled(has_layers)
        self.downloadConvertButton.setEnabled(True)

    @staticmethod
    def _bbox_summary(bbox):
        west, south, east, north = bbox
        return ("Extensión capturada: "
                f"{west:.5f}, {south:.5f} → {east:.5f}, {north:.5f} "
                f"({WGS84_AUTHID})")

    def _transform_to_wgs84(self, geometry_or_extent, source_crs,
                            bounding_box=False):
        """Transforma al CRS de OSMnx en el HILO GUI (nunca en el worker).

        Devuelve ``None`` si el CRS de origen no es válido o la transformación
        falla: guardar geometría sin transformar como «EPSG:4326» descargaría
        una zona equivocada.
        """
        dest = QgsCoordinateReferenceSystem(WGS84_AUTHID)
        try:
            same = (source_crs.isValid()
                    and str(source_crs.authid()).upper()
                    == WGS84_AUTHID)
        except Exception:  # noqa: BLE001 - CRS sin authid legible
            same = False
        if same:
            return geometry_or_extent
        if not source_crs.isValid():
            return None
        transform = QgsCoordinateTransform(
            source_crs, dest, QgsProject.instance())
        if bounding_box:
            # transformBoundingBox lanza QgsCsException ante un CRS roto.
            return transform.transformBoundingBox(geometry_or_extent)
        result = geometry_or_extent.transform(transform)
        if as_int(result) != as_int(Qgis.GeometryOperationResult.Success):
            return None
        return geometry_or_extent

    def _capture_canvas_extent(self):
        """Captura el extent del lienzo y lo guarda en EPSG:4326."""
        canvas = self._canvas()
        if canvas is None:
            message = "No hay lienzo de mapa disponible: no se puede capturar la extensión."
            self._download_info(message)
            self._report("warning", message)
            return
        try:
            extent = canvas.extent()
            if extent is None or extent.isNull():
                raise ValueError("el lienzo no tiene una extensión válida.")
            source_crs = canvas.mapSettings().destinationCrs()
            extent = self._transform_to_wgs84(
                extent, source_crs, bounding_box=True)
            if extent is None:
                raise ValueError(
                    "el CRS del proyecto no se pudo transformar a "
                    "EPSG:4326: revisa la proyección del lienzo.")
            self._download_bbox = (float(extent.xMinimum()),
                                   float(extent.yMinimum()),
                                   float(extent.xMaximum()),
                                   float(extent.yMaximum()))
            self._download_info(self._bbox_summary(self._download_bbox))
        except Exception as exc:  # noqa: BLE001 - nunca desde un slot Qt
            message = (f"No se pudo capturar la extensión del mapa: {exc}")
            self._download_info(message)
            self._report("warning", message)

    def _use_polygon_selection(self):
        """Guarda el WKT (EPSG:4326) de la selección o de la capa completa."""
        layer = self._selected_polygon_layer()
        if layer is None:
            message = ("Elige una capa de polígono del proyecto antes de "
                       "capturar el área.")
            self._download_info(message)
            self._report("warning", message)
            return
        try:
            selected = list(layer.selectedFeatureIds())
            if selected:
                fids = selected
                note = f"selección de {len(fids)} feature(s)"
                request = QgsFeatureRequest().setFilterFids(fids)
            else:
                fids = []
                note = "sin selección: se usa la capa completa"
                request = QgsFeatureRequest()
            geometries = []
            # Una sola pasada: feature.geometry() ya devuelve una copia.
            for feature in layer.getFeatures(request):
                geometry = feature.geometry()
                if geometry is None or geometry.isEmpty():
                    continue
                geometries.append(geometry)
            if not geometries:
                raise ValueError("los features elegidos no tienen geometría.")
            union = QgsGeometry.unaryUnion(geometries)
            if union is None or union.isEmpty():
                raise ValueError("la unión de las geometrías quedó vacía.")
            layer_crs = layer.crs()
            area_text = ""
            if layer_crs.isValid():
                try:
                    measure = QgsDistanceArea()
                    measure.setSourceCrs(
                        layer_crs, QgsProject.instance().transformContext())
                    measure.setEllipsoid("WGS84")
                    area_km2 = measure.measureArea(union) / 1_000_000.0
                    area_text = f", área ~{area_km2:.1f} km²"
                except Exception:  # noqa: BLE001 - la etiqueta es informativa
                    area_text = ""
            union = self._transform_to_wgs84(union, layer_crs)
            if union is None:
                raise ValueError(
                    "el CRS de la capa no se pudo transformar a EPSG:4326: "
                    "revisa la proyección de la capa.")
            self._download_polygon_wkt = union.asWkt()
            self._download_polygon_label = (
                f"Polígono capturado: {len(fids) or len(geometries)} "
                f"feature(s) ({note}){area_text}.")
            self._download_info(self._download_polygon_label)
        except Exception as exc:  # noqa: BLE001 - nunca desde un slot Qt
            message = f"No se pudo capturar el polígono: {exc}"
            self._download_info(message)
            self._report("warning", message)

    def _download_slug(self):
        source = self._download_source()
        if source == SOURCE_PLACE:
            return slugify_source(self.placeEdit.text())
        if source == SOURCE_BBOX:
            return slugify_source("extension_mapa")
        layer = self._selected_polygon_layer()
        return slugify_source(layer.name() if layer is not None else "poligono")

    def _download_target_path(self):
        """``<salida>/osm_descargado_<slug>.osm.xml``, con sufijo si existe."""
        folder = self.outWidget.filePath().strip()
        base = f"{DOWNLOAD_PREFIX}{self._download_slug()}"
        candidate = os.path.join(folder, base + ".osm.xml")
        counter = 2
        while os.path.exists(candidate):
            candidate = os.path.join(folder, f"{base}-{counter}.osm.xml")
            counter += 1
        return candidate

    def _validate_download(self, source):
        if not self.outWidget.filePath().strip():
            return ("Elige la carpeta de salida: el .osm.xml descargado se "
                    "guarda allí.")
        if source == SOURCE_PLACE and not self.placeEdit.text().strip():
            return ("Escribe un nombre de lugar (p. ej. «Rosario, Santa Fe, "
                    "Argentina»).")
        if source == SOURCE_BBOX and not self._download_bbox:
            return ("Captura primero la extensión del mapa con «Usar "
                    "extensión del mapa».")
        if source == SOURCE_POLYGON and not self._download_polygon_wkt:
            return ("Elige una capa de polígono y pulsa «Usar polígono "
                    "seleccionado».")
        return ""

    def _download_and_convert(self):
        """Descarga con OSMnx y encadena la conversión existente."""
        if self._task is not None or self.osm_download_task is not None:
            return
        source = self._download_source()
        error = self._validate_download(source)
        if error:
            self._download_info(error)
            self._show_status(error)
            self._report("warning", error)
            return
        folder = self.outWidget.filePath().strip()
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as exc:
            message = f"No se pudo crear la carpeta de salida: {exc}"
            self._download_info(message)
            self._show_status(message)
            self._report("critical", message)
            return
        target = self._download_target_path()
        try:
            self._save_settings()
            self._download_cancel_requested = False
            self.logEdit.clear()
            self.progressBar.setValue(0)
            self.progressBar.setRange(0, 100)
            self.progressBar.setVisible(True)
            self._feedback = QgsFeedback()
            task = OsmDownloadTask(
                source,
                place=self.placeEdit.text().strip(),
                bbox=self._download_bbox,
                polygon_wkt=self._download_polygon_wkt,
                target_path=target,
                feedback=self._feedback)
            self.osm_download_task = task
            self._download_slots = _DownloadSlots(self)
            task.log_line.connect(self._append_log)
            task.progressChanged.connect(self._download_slots._on_progress)
            task.taskCompleted.connect(self._download_slots._on_task_completed)
            task.taskTerminated.connect(
                self._download_slots._on_task_terminated)
            self._append_log(
                f"Descargando de OSM ({self._download_source_label()}) → "
                f"{target}")
            self._refresh()
            QgsApplication.taskManager().addTask(task)
        except Exception as exc:  # noqa: BLE001 - nunca desde un slot Qt
            self.osm_download_task = None
            self._feedback = None
            self.progressBar.setVisible(False)
            self._refresh()
            self._report("critical",
                         f"No se pudo iniciar la descarga de OSM: {exc}")

    def _on_download_finished(self):
        """Hilo GUI: entrega el XML al flujo de conversión o reporta el fallo."""
        task, self.osm_download_task = self.osm_download_task, None
        self._download_slots = None
        if task is None:
            return
        self._feedback = None
        self.progressBar.setVisible(False)
        cancelled = self._download_cancel_requested
        self._download_cancel_requested = False
        path = str(getattr(task, "osm_path", "") or "").strip()
        try:
            if path and not cancelled:
                self._append_log(f"Archivo descargado: {path}")
                self._download_info(f"Archivo descargado: {path}")
                self.osmWidget.setFilePath(path)
                self._refresh()
                # Mismo encadenado que «Convertir»: la tarea de conversión y
                # la auto-importación no cambian. El log de la descarga se
                # conserva (clear_log=False).
                self._start(clear_log=False)
                return
            if cancelled:
                # Cancelada antes de arrancar: no es un fallo.
                message = "Descarga cancelada por el usuario."
                self._append_log(message)
                self._show_status(message)
                self._report("info", message)
                return
            message = (str(getattr(task, "error_msg", "") or "").strip()
                       or "La descarga de OSM falló.")
            self._append_log(message)
            self._show_status(message)
            self._report("warning", message)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot
            QgsMessageLog.logMessage(
                f"Error al procesar la descarga de OSM: {exc}",
                LOG_TAG, Qgis.Critical)
        finally:
            self._refresh()
            if cancelled:
                self.reject()

    # ---------------------------------------------------- asistente

    def _open_toolchain_assistant(self):
        """Abre el asistente compartido y sincroniza el JAR al volver (Hito 7).

        El campo se precarga con lo que el usuario escribió aquí; el asistente
        persiste en `KEY_OSM_JAR` (mismo ajuste) y, al cerrar, se revalidan las
        dependencias con `_refresh()`.
        """
        from .toolchain_assistant import ToolchainAssistantDialog

        dialog = None
        try:
            dialog = ToolchainAssistantDialog(
                self.iface, self,
                jar=self.jarWidget.filePath().strip(),
                java=self.javaWidget.filePath().strip(),
                settings=self._settings)
            dialog.exec()
            if dialog.saved_jar is not None:
                self.jarWidget.setFilePath(dialog.saved_jar)
            # El asistente puede haber guardado KEY_OSM_NETCONVERT (botón
            # «Instalar SUMO (netconvert)»): reflejarlo aquí, o _save_settings
            # pisaría la ruta recién guardada con el campo aún vacío.
            netconvert = self._settings.value(
                KEY_OSM_NETCONVERT, "", type=str)
            if str(netconvert or "").strip():
                self.netconvertWidget.setFilePath(str(netconvert).strip())
            if not self.javaWidget.filePath().strip():
                java = load_toolchain(self._settings).java
                if java:
                    self.javaWidget.setFilePath(java)
        except Exception as exc:  # noqa: BLE001 - nunca desde un slot Qt
            QgsMessageLog.logMessage(
                f"No se pudo abrir el asistente de herramientas: {exc}",
                LOG_TAG, Qgis.Critical)
        finally:
            if dialog is not None:
                dialog.deleteLater()
            self._refresh()

    def _refresh(self):
        """Habilita según herramienta y muestra errores de dependencias."""
        from matsimkit.osm_import import (OsmImportError, check_gtfs_input,
                                          check_netconvert, check_osm_input,
                                          check_pt2matsim, proj4_for_crs)

        running = self._task is not None
        downloading = self.osm_download_task is not None
        pt = self._tool() == "pt2matsim"
        for widget in (self.osmWidget, self.toolCombo, self.outWidget,
                       self.crsWidget, self.autoImportCheck):
            widget.setEnabled(not running and not downloading)
        for widget in (self.gtfsWidget, self.javaWidget, self.jarWidget):
            widget.setEnabled(not running and pt)
        self.netconvertWidget.setEnabled(not running and not pt)
        # El asistente no depende de la herramienta: es la puerta de
        # instalación de netconvert y de OSMnx (el mensaje «Instalar OSMnx»
        # remite a él aunque la herramienta elegida sea netconvert).
        self.assistantButton.setEnabled(not running and not downloading)

        errors = []
        osm = self.osmWidget.filePath().strip()
        osm_error = check_osm_input(osm, self._tool()) if osm else None
        if osm_error:
            errors.append(osm_error)
        if not self.outWidget.filePath().strip():
            errors.append("Elige la carpeta de salida de la conversión.")
        crs = self.crsWidget.crs()
        if not crs.isValid():
            errors.append("Elige un CRS proyectado para la red.")
        elif crs.isGeographic():
            errors.append(
                f"La red necesita un CRS proyectado: '{crs.authid()}' es "
                "geográfico (lat/lon). Elige p. ej. EPSG:2154 o un UTM.")
        elif not crs.authid():
            errors.append(
                "El CRS elegido no tiene identificador (authid); usa un "
                "EPSG proyectado (p. ej. EPSG:2154).")
        if pt:
            gtfs = self.gtfsWidget.filePath().strip()
            if gtfs:
                error = check_gtfs_input(gtfs)
                if error:
                    errors.append(error)
            error = check_pt2matsim(self.jarWidget.filePath().strip(),
                                    self.javaWidget.filePath().strip())
            if error:
                errors.append(error)
        else:
            error = check_netconvert(self.netconvertWidget.filePath().strip())
            if error:
                errors.append(error)
            elif crs.isValid() and not crs.isGeographic() and crs.authid():
                # netconvert necesita proj4 (`--proj`). Un EPSG que no está en
                # `_KNOWN_PROJ4`/UTM y sin backend de CRS fallaría ya en el
                # task: se detecta aquí, antes de habilitar «Convertir».
                try:
                    proj4_for_crs(crs.authid())
                except OsmImportError as exc:
                    errors.append(str(exc))

        if running:
            self._show_status("Convirtiendo… puedes cancelar con el botón "
                              "Cancelar.")
        elif downloading:
            self._show_status("Descargando de OSM… puedes cancelar con el "
                              "botón Cancelar.")
        elif errors:
            self._show_status("\n".join(errors))
        else:
            target = ("netconvert" if not pt
                      else "pt2matsim" + (" + GTFS" if self.gtfsWidget.filePath().strip() else ""))
            self._show_status(f"Listo para convertir con {target}.")

        ok = self.buttonBox.button(QDialogButtonBox.StandardButton.Ok)
        ok.setEnabled(not running and not downloading and not errors)
        cancel = self.buttonBox.button(QDialogButtonBox.StandardButton.Cancel)
        cancel.setEnabled(True)
        self._update_download_controls()

    # ------------------------------------------------------- ejecución

    def _start(self, clear_log=True):
        if self._task is not None or self.osm_download_task is not None:
            return
        self._refresh()
        ok = self.buttonBox.button(QDialogButtonBox.StandardButton.Ok)
        if not ok.isEnabled():
            return
        self._save_settings()
        try:
            options = self._options()
            self._last_crs = options.crs
            self.import_target = None
            self.auto_import = False
            if clear_log:
                # La descarga directa conserva sus líneas: `_start` se llama
                # justo después y el usuario debe ver qué se descargó.
                self.logEdit.clear()
            self.progressBar.setValue(0)
            self.progressBar.setRange(0, 100)
            self.progressBar.setVisible(True)
            self._feedback = QgsFeedback()
            task = OsmConvertTask(options, feedback=self._feedback)
            self._task = task
            task.progressChanged.connect(self._on_progress)
            task.taskCompleted.connect(self._on_task_completed)
            task.taskTerminated.connect(self._on_task_terminated)
            task.log_line.connect(self._append_log)
            self._refresh()
            QgsApplication.taskManager().addTask(task)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot
            self._task = None
            self._feedback = None
            self.progressBar.setVisible(False)
            self._refresh()
            self._report("critical",
                         f"No se pudo iniciar la conversión: {exc}")

    def _append_log(self, line):
        self.logEdit.appendPlainText(str(line))

    def _on_progress(self, value):
        self.progressBar.setValue(int(value))

    def _on_task_completed(self):
        self._handle_finished()

    def _on_task_terminated(self):
        self._handle_finished()

    def _handle_finished(self):
        """Vuelve al hilo GUI con el resultado real de `run()`."""
        task = self._task
        if task is None:
            return
        self._task = None
        self._feedback = None
        self.progressBar.setVisible(False)
        self._refresh()
        if task.finished_ok is None:
            self._report("warning", "Conversión cancelada antes de arrancar.")
            self._show_status("Conversión cancelada antes de arrancar.")
            self.reject()
            return
        if task.finished_ok:
            out_dir = (task.outputs.out_dir if task.outputs is not None
                       else self.outWidget.filePath().strip())
            self.import_target = (out_dir, self._last_crs or None)
            self.auto_import = self.autoImportCheck.isChecked()
            message = f"Red MATSim creada en '{out_dir}'."
            if task.outputs is not None and task.outputs.transit_schedule:
                message += " También se generó transitSchedule.xml."
            self._report("success", message)
            self._show_status(message)
            self.accept()
            return
        message = task.error_msg or "La conversión OSM falló."
        killed = bool(getattr(task, "killed", False))
        self._report("warning" if killed else "critical", message)
        self._show_status(message)
        if killed:
            # El estado de cancelación ya avisó de que el diálogo se cerraría
            # al terminar el proceso: no exigir una segunda pulsación.
            self.reject()

    def _report(self, kind, message):
        level = {"success": Qgis.Success, "warning": Qgis.Warning,
                 "critical": Qgis.Critical}.get(kind, Qgis.Info)
        QgsMessageLog.logMessage(message, LOG_TAG, level)
        try:
            if self.iface is None:
                return
            bar = self.iface.messageBar()
            if kind == "success":
                bar.pushSuccess(LOG_TAG, message)
            elif kind == "warning":
                bar.pushWarning(LOG_TAG, message)
            elif kind == "critical":
                bar.pushCritical(LOG_TAG, message)
            else:
                bar.pushInfo(LOG_TAG, message)
        except Exception:  # noqa: BLE001 - la barra nunca tumba el diálogo
            pass

    # ---------------------------------------------------------- cierre

    def reject(self):
        """Cancelar/cerrar durante la conversión o la descarga pide cancelar."""
        if self.osm_download_task is not None:
            self._download_cancel_requested = True
            if self._feedback is not None:
                self._feedback.cancel()
            self.osm_download_task.cancel()
            if self.osm_download_task is None:
                # `cancel()` de una tarea aún no arrancada emite
                # `taskTerminated` de forma síncrona y ya se cerró el diálogo.
                return
            cancel = self.buttonBox.button(
                QDialogButtonBox.StandardButton.Cancel)
            cancel.setEnabled(False)
            self._show_status("Cancelación solicitada: la descarga termina "
                              "en cuanto responda el servidor y el diálogo "
                              "se cerrará al acabar.")
            return
        if self._task is not None:
            if self._feedback is not None:
                self._feedback.cancel()
            self._task.cancel()
            if self._task is None:
                # `cancel()` de una tarea aún no arrancada emite
                # `taskTerminated` de forma síncrona y ya se cerró el diálogo.
                return
            cancel = self.buttonBox.button(
                QDialogButtonBox.StandardButton.Cancel)
            cancel.setEnabled(False)
            self._show_status("Cancelación solicitada: se termina el proceso "
                              "en curso; el diálogo se cerrará al acabar.")
            return
        super().reject()

    def closeEvent(self, event):
        if self._task is not None or self.osm_download_task is not None:
            self.reject()
            # `cancel()` de una tarea aún no arrancada emite la señal de fin de
            # forma síncrona y `reject()` ya cerró el diálogo: en ese caso se
            # acepta el cierre en vez de ignorarlo.
            if self._task is None and self.osm_download_task is None:
                super().closeEvent(event)
            else:
                event.ignore()
            return
        super().closeEvent(event)

    def shutdown(self):
        """Suelta las tareas en curso sin matar sus hilos (plugin descargado)."""
        download, self.osm_download_task = self.osm_download_task, None
        slots, self._download_slots = self._download_slots, None
        if download is not None:
            if self._feedback is not None:
                self._feedback.cancel()
            try:
                from .dialogs import _detach_task

                if slots is not None:
                    _detach_task(slots, download)
                else:
                    download.cancel()
            except Exception:  # noqa: BLE001 - unload nunca propaga
                pass
        task, self._task = self._task, None
        if task is not None:
            try:
                from .dialogs import _detach_task

                _detach_task(self, task)
            except Exception:  # noqa: BLE001 - unload nunca propaga
                pass
        if self._feedback is not None:
            self._feedback.cancel()
        self._feedback = None
        self.close()
