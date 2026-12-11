"""Acción «Nuevo Proyecto QGIS2MATSim…» (Hito 6.1).

La lógica de creación vive en `matsimkit.project_setup` (sin Qt). Este módulo
aporta la UI y la carga de capas:

- `NewProjectDialog`: pide nombre, carpeta destino y CRS (por defecto el CRS
  del proyecto QGIS activo), valida con `validate_project_request` ANTES de
  cerrar, avisa/pide confirmación si el CRS no es proyectado (matsimkit lo
  permite; la importación OSM lo bloquea) y confirma la sobrescritura si la
  carpeta ya tiene contenido. Al confirmar, las capas del GPKG destino se
  quitan del proyecto antes de reemplazarlo (en Windows OGR lo mantiene
  abierto y `os.replace` fallaría con WinError 32).
- `ProjectSetupActions._new_project`: abre el diálogo, crea el proyecto y
  deja cargadas las capas «MATSim nodes»/«MATSim links» con el mismo
  mecanismo que la importación (`session_layers.add_gpkg_layers`, que aplica
  los defaults de digitalización). No abre una sesión de edición: el flujo de
  importación tampoco lo hace; el usuario activa «Conmutar edición».

La creación es I/O local pequeña (esquema SQLite + un config de ~1 KB), así
que corre en el hilo GUI. Lanzarla en un `QgsTask` solo añadiría un viaje de
ida y vuelta de señales para una operación de milisegundos.

Las importaciones de PyQGIS/PyQt son perezosas (dentro de cada función) para
que `plugin_tests` pueda importar este módulo sin QGIS y probar la parte pura
(`action_specs`, `ProjectRequest`).
"""
from __future__ import annotations

import os
from dataclasses import dataclass

from .import_logic import MISSING_DEPENDENCY_MSG

LOG_TAG = "QGIS2MATSim"

#: objectName de la QAction (lo usa `MENU_GROUPS` del plugin).
NEW_PROJECT_ACTION = "qgis2matsimNewProject"
#: Título exacto del menú «Datos».
NEW_PROJECT_TITLE = "Nuevo Proyecto QGIS2MATSim…"

#: Atributos de diálogo que `unload()` debe soltar. El diálogo no retiene
#: procesos ni timers, así que no necesita `shutdown()`.
DIALOG_ATTRS = ("new_project_dialog",)

#: objectName de la QAction «Cargar escenario de demostración…».
DEMO_ACTION = "qgis2matsimLoadDemo"
#: Título exacto de la acción en el menú «Datos».
DEMO_TITLE = "Cargar escenario de demostración…"
#: Carpeta del escenario demo, dentro del directorio del plugin (viaja en el
#: ZIP empaquetado; ver `scripts/package_plugin.py`). En un checkout de
#: desarrollo existe porque el árbol del plugin la incluye.
DEMO_DIR_NAME = "demo_berlin"

#: objectName de la QAction «Abrir proyecto…» (modo proyecto persistente).
OPEN_PROJECT_ACTION = "qgis2matsimOpenProject"
#: Título exacto de la acción en el menú «Datos».
OPEN_PROJECT_TITLE = "Abrir proyecto…"


def demo_scenario_dir(plugin_dir: str | None = None) -> str:
    """Ruta absoluta del escenario demo incluido con el plugin.

    `plugin_dir` es ``MatsimPlugin.plugin_dir``; si no llega (mixin instanciado
    suelto en tests), cae al directorio de este módulo, que vive en el plugin.
    """
    base = plugin_dir or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, DEMO_DIR_NAME)


DEFAULT_PROJECT_NAME = "Proyecto MATSim"
LAST_PROJECT_DIR_SETTING = "QGIS2MATSim/lastProjectDir"


def _crs_is_projected(crs) -> bool:
    """True si el CRS es proyectado, con el API disponible.

    `isProjected()` no existe en `QgsCoordinateReferenceSystem`;
    `type()` es QGIS 3.30+ y en versiones anteriores `isGeographic()` es la
    aproximación disponible (un CRS ni geográfico ni marcado se trata como
    proyectado: el aviso no bloquea, no hace falta ser exhaustivos).
    """
    type_fn = getattr(crs, "type", None)
    if type_fn is None:
        return not crs.isGeographic()
    try:
        from qgis.core import Qgis

        return type_fn() == Qgis.CrsType.Projected
    except Exception:  # noqa: BLE001 - deriva de API: aproximación segura
        return not crs.isGeographic()


@dataclass(frozen=True)
class ProjectRequest:
    """Valores ya validados que el diálogo entrega al slot."""

    name: str
    dest_dir: str
    crs: str
    crs_wkt: str | None = None
    overwrite: bool = False


# ------------------------------------------------------------------- diálogo

def default_project_crs(iface=None):
    """CRS por defecto: el del proyecto QGIS activo (o el del canvas).

    Sin CRS válido en el proyecto/canvas cae a WGS 84, que es también el CRS
    de un proyecto QGIS recién abierto.
    """
    from qgis.core import QgsCoordinateReferenceSystem, QgsProject

    crs = QgsProject.instance().crs()
    if crs.isValid():
        return crs
    canvas = iface.mapCanvas() if iface is not None else None
    if canvas is not None:
        candidate = canvas.mapSettings().destinationCrs()
        if candidate.isValid():
            return candidate
    return QgsCoordinateReferenceSystem("EPSG:4326")


def _default_project_dest() -> str:
    """Última carpeta usada para proyectos o Documentos/inicio del usuario."""
    from qgis.core import QgsSettings
    from qgis.PyQt.QtCore import QStandardPaths

    value = QgsSettings().value(LAST_PROJECT_DIR_SETTING, "", type=str)
    if value and os.path.isdir(value):
        return value
    documents = QStandardPaths.writableLocation(
        QStandardPaths.StandardLocation.DocumentsLocation)
    return documents or os.path.expanduser("~")


def create_new_project_dialog(iface, parent=None, dest_dir: str = "", crs=None):
    """Devuelve un `NewProjectDialog` listo para `exec()`.

    Se define dentro de la función para no importar `qgis.gui`/Qt al cargar el
    módulo en `plugin_tests` sin QGIS.
    """
    from qgis.PyQt.QtWidgets import (QDialog, QDialogButtonBox, QFileDialog,
                                     QFormLayout, QHBoxLayout, QLabel,
                                     QLineEdit, QMessageBox, QPushButton,
                                     QVBoxLayout, QWidget)
    from qgis.gui import QgsProjectionSelectionWidget

    if crs is None or not crs.isValid():
        crs = default_project_crs(iface)

    class NewProjectDialog(QDialog):
        """Formulario modal de creación; no escribe en disco."""

        def __init__(self, dialog_parent, initial_dest, initial_crs):
            super().__init__(dialog_parent)
            self.setObjectName("newProjectDialog")
            self.setWindowTitle("Nuevo Proyecto QGIS2MATSim")
            self.setMinimumWidth(560)
            self._request: ProjectRequest | None = None
            self._initial_dest = initial_dest

            layout = QVBoxLayout(self)
            form = QFormLayout()
            form.setFieldGrowthPolicy(
                QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)

            self.nameEdit = QLineEdit(self)
            self.nameEdit.setObjectName("projectNameEdit")
            self.nameEdit.setPlaceholderText(DEFAULT_PROJECT_NAME)
            form.addRow("Nombre del proyecto:", self.nameEdit)

            dest_row = QWidget(self)
            dest_layout = QHBoxLayout(dest_row)
            dest_layout.setContentsMargins(0, 0, 0, 0)
            self.destEdit = QLineEdit(dest_row)
            self.destEdit.setObjectName("projectDestEdit")
            self.destEdit.setPlaceholderText("Carpeta donde se creará el proyecto")
            self.browseButton = QPushButton("Examinar…", dest_row)
            self.browseButton.setObjectName("projectBrowseButton")
            self.browseButton.clicked.connect(self._browse)
            dest_layout.addWidget(self.destEdit, 1)
            dest_layout.addWidget(self.browseButton)
            form.addRow("Carpeta destino:", dest_row)

            self.crsWidget = QgsProjectionSelectionWidget(self)
            self.crsWidget.setObjectName("projectCrsWidget")
            form.addRow("CRS del proyecto:", self.crsWidget)
            layout.addLayout(form)

            info = QLabel(
                "Se creará una carpeta con el GeoPackage del proyecto "
                "(«MATSim nodes» y «MATSim links», esquema completo), "
                "config.xml y una red/población vacías (network.xml y "
                "plans.xml) para empezar a dibujar. Las capas se cargarán al "
                "terminar.", self)
            info.setWordWrap(True)
            layout.addWidget(info)

            buttons = QDialogButtonBox(
                QDialogButtonBox.StandardButton.Ok
                | QDialogButtonBox.StandardButton.Cancel, self)
            buttons.button(QDialogButtonBox.StandardButton.Ok).setText(
                "Crear proyecto")
            buttons.accepted.connect(self.accept)
            buttons.rejected.connect(self.reject)
            layout.addWidget(buttons)

            self.reset(initial_dest, initial_crs)

        # ---------------------------------------------------------- datos

        def reset(self, dest_dir: str = "", crs=None):
            """Reaplica los valores por defecto al reutilizar el diálogo."""
            self._request = None
            self._initial_dest = dest_dir or self._initial_dest
            self.destEdit.setText(dest_dir or "")
            if not self.nameEdit.text().strip():
                self.nameEdit.setText(DEFAULT_PROJECT_NAME)
            if crs is not None and crs.isValid():
                self.crsWidget.setCrs(crs)
            self.nameEdit.setFocus()
            self.nameEdit.selectAll()

        def _browse(self):
            start = self.destEdit.text().strip() or self._initial_dest or ""
            folder = QFileDialog.getExistingDirectory(
                self, "Seleccionar carpeta destino del proyecto", start,
                QFileDialog.Option.ShowDirsOnly
                | QFileDialog.Option.DontResolveSymlinks)
            if folder:
                self.destEdit.setText(folder)

        def _current_crs(self):
            crs = self.crsWidget.crs()
            if crs is None or not crs.isValid():
                return None
            return crs

        def request(self) -> ProjectRequest:
            """Valores actuales; tras `accept()` son los ya validados."""
            if self._request is not None:
                return self._request
            crs = self._current_crs()
            return ProjectRequest(
                name=self.nameEdit.text().strip(),
                dest_dir=self.destEdit.text().strip(),
                crs=crs.authid() if crs is not None else "",
                crs_wkt=(crs.toWkt() or None) if crs is not None else None,
                overwrite=False,
            )

        # -------------------------------------------------------- validar

        def accept(self):  # noqa: D401 - API de QDialog
            try:
                from matsimkit.project_setup import (
                    existing_project_entries, validate_project_request)

                crs = self._current_crs()
                if crs is None:
                    raise ValueError(
                        "Selecciona un CRS válido para el proyecto.")
                authid = crs.authid()
                if not authid:
                    raise ValueError(
                        "El CRS seleccionado no declara un código EPSG; "
                        "elige uno del catálogo EPSG.")
                wkt = crs.toWkt() or None
                paths = validate_project_request(
                    self.destEdit.text(), self.nameEdit.text(), authid,
                    crs_wkt=wkt)
                # CRS proyectado: matsimkit lo permite (y marca el CRS como
                # confirmado), la importación OSM lo bloquea porque netconvert
                # necesita metros. Aquí se avisa y se pide insistir.
                if not _crs_is_projected(crs):
                    kind = ("geográfico (lat/lon en grados)"
                            if crs.isGeographic() else "no proyectado")
                    warning = (
                        f"El CRS '{paths.crs}' es {kind}: las longitudes y "
                        "áreas de la red se calcularán en esas unidades, no en "
                        "metros. La importación OSM rechaza este tipo de CRS "
                        "(netconvert necesita una proyección en metros); aquí "
                        "se permite, pero se recomienda un CRS proyectado "
                        "(p. ej. EPSG:2154 o un UTM EPSG:326xx/327xx).")
                    from qgis.core import Qgis, QgsMessageLog

                    QgsMessageLog.logMessage(warning, LOG_TAG, Qgis.Warning)
                    if iface is not None:
                        try:
                            iface.messageBar().pushWarning(LOG_TAG, warning)
                        except Exception:  # noqa: BLE001 - iface mínimo en tests
                            pass
                    answer = QMessageBox.warning(
                        self, "CRS no proyectado",
                        warning + "\n\n¿Crear el proyecto con este CRS?",
                        QMessageBox.StandardButton.Yes
                        | QMessageBox.StandardButton.No,
                        QMessageBox.StandardButton.No)
                    if answer != QMessageBox.StandardButton.Yes:
                        return
                entries = existing_project_entries(paths.project_dir)
                overwrite = False
                if entries:
                    shown = ", ".join(entries[:6])
                    if len(entries) > 6:
                        shown += ", …"
                    answer = QMessageBox.question(
                        self, "Proyecto existente",
                        f"La carpeta '{paths.project_dir}' ya contiene: "
                        f"{shown}.\n\nSe reemplazarán "
                        f"'{os.path.basename(paths.gpkg_path)}' y los XML del "
                        "andamiaje (config.xml, network.xml, plans.xml); el "
                        "resto de archivos se conserva. "
                        "Las ediciones no exportadas del GeoPackage se "
                        "perderán. ¿Crear el proyecto igualmente?",
                        QMessageBox.StandardButton.Yes
                        | QMessageBox.StandardButton.No,
                        QMessageBox.StandardButton.No)
                    if answer != QMessageBox.StandardButton.Yes:
                        return
                    overwrite = True
                self.nameEdit.setText(paths.name)
                self.destEdit.setText(os.path.dirname(paths.project_dir))
                self._request = ProjectRequest(
                    name=paths.name,
                    dest_dir=os.path.dirname(paths.project_dir),
                    crs=paths.crs,
                    crs_wkt=paths.crs_wkt,
                    overwrite=overwrite,
                )
                super().accept()
            except Exception as exc:  # noqa: BLE001 - un diálogo no tumba QGIS
                QMessageBox.warning(self, "No se puede crear el proyecto",
                                    str(exc))

    return NewProjectDialog(parent, dest_dir, crs)


# --------------------------------------------------------------- carga/capas

def load_project_layers(paths):
    """Carga en QGIS las capas espaciales del proyecto recién creado.

    Reutiliza `session_layers.add_gpkg_layers`, el mismo camino que la
    importación: aplica los defaults de `mk_links` y el autollenado de la
    digitalización. No activa edición (la importación tampoco lo hace).

    Returns:
        ``(cargadas, ausentes)``, los dos nombres de tabla.
    """
    from .session_layers import add_gpkg_layers

    return add_gpkg_layers(paths.gpkg_path, paths.layers)


def release_project_gpkg(paths) -> int:
    """Quita de QGIS las capas que mantienen abierto el GPKG destino.

    En Windows OGR conserva el archivo abierto mientras una capa lo use y el
    `os.replace` de `create_project` falla con WinError 32. Es el mismo patrón
    que la importación con «Reemplazar» (ver `dialogs.py`: liberar el dataset
    OGR antes de borrar/reemplazar el GeoPackage).

    Returns:
        Número de capas quitadas del proyecto (0 si no había ninguna).
    """
    from .session_layers import remove_gpkg_layers

    return remove_gpkg_layers(paths.gpkg_path)


# ------------------------------------------------------------ abrir proyecto

def select_project_location(parent=None, start_dir: str = "") -> str:
    """Pregunta la CARPETA del proyecto (donde viven GPKG y project.json).

    La lógica de apertura (`matsimkit.project_session.discover_project`)
    también acepta el propio ``project.json`` o un ``.gpkg`` si la ruta
    llega por otra vía; el diálogo nativo de carpetas es el camino fiable
    en Windows para pedir la carpeta. Devuelve ``""`` si se cancela.
    """
    from qgis.PyQt.QtWidgets import QFileDialog

    options = QFileDialog.Option.ShowDirsOnly
    return QFileDialog.getExistingDirectory(
        parent, "Abrir proyecto QGIS2MATSim", start_dir or "", None, options) or ""


def restore_project_crs(crs) -> None:
    """Restaura el CRS confirmado del proyecto como CRS del proyecto QGIS."""
    from qgis.core import QgsCoordinateReferenceSystem, QgsProject

    reference = QgsCoordinateReferenceSystem(str(crs))
    if not reference.isValid():
        raise ValueError(f"CRS no válido: {crs!r}")
    QgsProject.instance().setCrs(reference)


def load_opened_project_layers(opened):
    """Carga las capas espaciales del GPKG del proyecto abierto.

    Reutiliza `session_layers.add_gpkg_layers` (defaults de `mk_links` y
    autollenado, como en la importación). Sin capas espaciales conocidas
    cae a las dos del andamiaje de proyecto nuevo.
    """
    from .session_layers import add_gpkg_layers

    layers = tuple(opened.spatial_layers) or ("mk_nodes", "mk_links")
    return add_gpkg_layers(opened.gpkg_path, layers)


def pin_opened_gpkg_keys(gpkg_path: str) -> None:
    """Fija las claves de sesión de GPKG al proyecto recién abierto.

    Los diálogos de importar/exportar y el panel de validación recuerdan
    su GeoPackage en QgsSettings; abrir un proyecto los apunta a ESTE
    GPKG para que el flujo habitual (editar → exportar/validar) no
    dependa de teclear la ruta otra vez. Import perezoso: este módulo se
    importa sin QGIS en pytest estándar.
    """
    from qgis.core import QgsSettings

    from .dialogs import KEY_EXPORT_GPKG, KEY_GPKG_PATH
    from .panel import KEY_VALIDATE_GPKG

    settings = QgsSettings()
    for key in (KEY_GPKG_PATH, KEY_EXPORT_GPKG, KEY_VALIDATE_GPKG):
        settings.setValue(key, gpkg_path)


def other_project_layer_names(gpkg_path: str) -> list[str]:
    """Capas de sesión de OTRO GeoPackage ya cargadas en el proyecto.

    Solo aviso: no se descargan (el usuario puede estar comparando dos
    proyectos), pero se nombra el problema para que no se edite el
    proyecto equivocado por accidente.
    """
    from qgis.core import QgsProject

    from .session_layers import LAYER_TITLES

    target = os.path.normpath(os.path.abspath(gpkg_path))
    titles = set(LAYER_TITLES.values())
    names: list[str] = []
    for layer in QgsProject.instance().mapLayers().values():
        source = layer.source() or ""
        dataset = source.split("|")[0]
        if not dataset.lower().endswith(".gpkg"):
            continue
        if os.path.normpath(os.path.abspath(dataset)) == target:
            continue
        if layer.name() in titles or "mk_" in source:
            names.append(layer.name())
    return names


# ---------------------------------------------------------------- acciones

class ProjectSetupActions:
    """Mixin de `MatsimPlugin` con el slot «Nuevo Proyecto QGIS2MATSim…»."""

    #: El diálogo se crea perezosamente y se reutiliza; `unload()` puede
    #: soltarlo vía `DIALOG_ATTRS` sin un `__init__` en el mixin.
    new_project_dialog = None

    def _notify_project(self, message: str, level=None):
        """Log + messageBar (si hay GUI); nunca propaga."""
        from qgis.core import Qgis, QgsMessageLog

        if level is None:
            level = Qgis.Info
        QgsMessageLog.logMessage(message, LOG_TAG, level)
        iface = getattr(self, "iface", None)
        if iface is None:
            return
        try:
            bar = iface.messageBar()
        except Exception:  # noqa: BLE001 - un iface mínimo no debe romper
            return
        if bar is None:
            return
        if level == Qgis.Critical:
            bar.pushCritical(LOG_TAG, message)
        elif level == Qgis.Warning:
            bar.pushWarning(LOG_TAG, message)
        elif level == Qgis.Success:
            bar.pushSuccess(LOG_TAG, message)
        else:
            bar.pushInfo(LOG_TAG, message)

    def _free_project_gpkg(self, request) -> int:
        """Suelta las capas del GPKG destino antes de reemplazarlo.

        `validate_project_request` es puro (no toca disco) y da la ruta final
        sin esperar a `create_project`; si la petición no valida, el error real
        lo reportará la creación.
        """
        from matsimkit.project_setup import validate_project_request

        try:
            paths = validate_project_request(
                request.dest_dir, request.name, request.crs,
                crs_wkt=request.crs_wkt)
        except Exception:  # noqa: BLE001 - create_project dará el error real
            return 0
        try:
            removed = release_project_gpkg(paths)
        except Exception as exc:  # noqa: BLE001
            from qgis.core import Qgis

            self._notify_project(
                f"No se pudieron quitar las capas cargadas de "
                f"'{os.path.basename(paths.gpkg_path)}' antes de "
                f"reemplazarlo: {exc}", Qgis.Warning)
            return 0
        if removed:
            self._notify_project(
                f"GeoPackage ya cargado: se quitaron {removed} capa(s) de "
                "QGIS para poder reemplazarlo; se recargarán al terminar.")
        return removed

    def _confirm_project_overwrite(self, parent, message: str) -> bool:
        from qgis.PyQt.QtWidgets import QMessageBox

        answer = QMessageBox.question(
            parent, "Proyecto existente", message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        return answer == QMessageBox.StandardButton.Yes

    def _new_project(self, _checked=False):
        """«Nuevo Proyecto QGIS2MATSim…»: diálogo, creación y capas."""
        try:
            from qgis.core import Qgis
            from matsimkit.project_setup import create_project
        except ImportError as exc:
            self._notify_project(f"{MISSING_DEPENDENCY_MSG} ({exc})", None)
            return

        iface = getattr(self, "iface", None)
        try:
            parent = None
            if iface is not None:
                try:
                    parent = iface.mainWindow()
                except Exception:  # noqa: BLE001 - iface mínimo en tests
                    parent = None
            crs = default_project_crs(iface)
            dest = _default_project_dest()

            dialog = getattr(self, "new_project_dialog", None)
            if dialog is None:
                dialog = create_new_project_dialog(
                    iface, parent=parent, dest_dir=dest, crs=crs)
                self.new_project_dialog = dialog
            else:
                dialog.reset(dest_dir=dest, crs=crs)
            from qgis.PyQt.QtWidgets import QDialog
            # Import diferido: qt_compat necesita qgis.PyQt y este módulo se
            # importa sin QGIS en pytest estándar (contrato de qt_compat).
            from .qt_compat import ACCEPTED

            if dialog.exec() != ACCEPTED:
                return
            request = dialog.request()
        except Exception as exc:  # noqa: BLE001 - el diálogo no debe romper
            self._notify_project(
                f"No se pudo abrir el diálogo de nuevo proyecto: {exc}",
                Qgis.Critical)
            return

        try:
            if request.overwrite:
                # Windows: OGR mantiene el GPKG abierto mientras QGIS tenga
                # capas suyas y el `os.replace` de create_project fallaría.
                self._free_project_gpkg(request)
            paths = create_project(
                request.dest_dir, request.name, request.crs,
                crs_wkt=request.crs_wkt, overwrite=request.overwrite)
        except FileExistsError as exc:
            # Carrera entre el diálogo y la creación (u otro proceso creó la
            # carpeta): se confirma aquí y se reintenta con overwrite.
            if not self._confirm_project_overwrite(parent, str(exc)):
                return
            try:
                self._free_project_gpkg(request)
                paths = create_project(
                    request.dest_dir, request.name, request.crs,
                    crs_wkt=request.crs_wkt, overwrite=True)
            except Exception as retry_exc:  # noqa: BLE001
                self._notify_project(
                    f"No se pudo crear el proyecto: {retry_exc}",
                    Qgis.Critical)
                return
        except Exception as exc:  # noqa: BLE001 - ValueError/OSError/sqlite
            self._notify_project(f"No se pudo crear el proyecto: {exc}",
                                 Qgis.Critical)
            return

        try:
            from qgis.core import QgsSettings

            QgsSettings().setValue(LAST_PROJECT_DIR_SETTING, request.dest_dir)
        except Exception:  # noqa: BLE001 - preferencia, no bloquea el alta
            pass

        try:
            loaded, missing = load_project_layers(paths)
        except Exception as exc:  # noqa: BLE001
            self._notify_project(
                f"Proyecto '{paths.name}' creado en '{paths.project_dir}', "
                f"pero no se pudieron cargar sus capas: {exc}", Qgis.Critical)
            return

        message = (f"Proyecto '{paths.name}' creado en '{paths.project_dir}' "
                   f"({os.path.basename(paths.gpkg_path)} y "
                   f"{os.path.basename(paths.config_path)}).")
        if loaded:
            message += f" Capas cargadas: {', '.join(loaded)}."
        if missing:
            message += f" No se pudieron abrir: {', '.join(missing)}."
        level = Qgis.Success if loaded and not missing else Qgis.Warning
        self._notify_project(message, level)

    def _load_demo_scenario(self, _checked=False):
        """«Cargar escenario de demostración…»: abre la importación pre-cargada.

        Resuelve la carpeta ``demo_berlin/`` incluida con el plugin y lanza el
        MISMO camino que la importación manual (`_open_import_dialog`), con el
        campo del escenario ya relleno: el usuario ve el formulario de siempre
        (GPKG destino, CRS, límite de población) y confirma con OK. Si la
        carpeta no existe (instalación sin los datos del demo) avisa y no
        crashea.
        """
        demo_dir = demo_scenario_dir(
            getattr(self, "plugin_dir", None))
        if not os.path.isdir(demo_dir):
            from qgis.core import Qgis

            self._notify_project(
                f"No se encontró el escenario de demostración: falta la "
                f"carpeta '{demo_dir}'. Reinstala el plugin desde el ZIP "
                "oficial (scripts/package_plugin.py) para tenerla.",
                Qgis.Warning)
            return
        opener = getattr(self, "_open_import_dialog", None)
        if opener is None:  # pragma: no cover - MatsimPlugin siempre la tiene
            from qgis.core import Qgis

            self._notify_project(
                "No se pudo abrir la importación del escenario de "
                "demostración.", Qgis.Critical)
            return
        opener(scenario_dir=demo_dir)

    def _confirm_project_migration(self, parent, gpkg_path: str) -> bool:
        """Migración: ¿crear el project.json desde la meta del GPKG? (Yes/No)."""
        from qgis.PyQt.QtWidgets import QMessageBox

        answer = QMessageBox.question(
            parent, "Crear project.json",
            f"La carpeta trae '{os.path.basename(gpkg_path)}' pero no su "
            "project.json. ¿Lo creo ahora desde los metadatos del "
            "GeoPackage (rutas de los XML, CRS)?\n\n"
            "Si los XML fuente ya no están donde apunta el GeoPackage, "
            "el proyecto abrirá en modo solo-journal (aviso al abrir): "
            "las capas y el journal quedan legibles, pero editar y "
            "exportar exigirán recolocar los XML o reimportar.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes)
        return answer == QMessageBox.StandardButton.Yes

    def _open_project(self, _checked=False):
        """«Abrir proyecto…»: reabre un proyecto persistente SIN reimportar.

        Pide la carpeta (o llega un ``project.json``/``.gpkg``), carga su
        GeoPackage como capas de sesión con `add_gpkg_layers`, restaura
        el CRS confirmado y muestra el estado del journal
        (applied/deferred de `Scenario.edit_session`, que es la base de
        la apertura). Si la carpeta trae GPKG sin JSON, ofrece crearlo
        (migración, Yes/No). El export sigue siendo MANUAL con la acción
        «Exportar» existente: abrir no regenera ningún XML.
        """
        try:
            from qgis.core import Qgis
        except ImportError as exc:  # pragma: no cover - solo sin QGIS
            self._notify_project(f"{MISSING_DEPENDENCY_MSG} ({exc})", None)
            return

        iface = getattr(self, "iface", None)
        parent = None
        if iface is not None:
            try:
                parent = iface.mainWindow()
            except Exception:  # noqa: BLE001 - iface mínimo en tests
                parent = None
        start_dir = ""
        try:
            from qgis.core import QgsSettings

            settings = QgsSettings()
            last = settings.value(LAST_PROJECT_DIR_SETTING, "", type=str)
            start_dir = last or _default_project_dest()
        except Exception:  # noqa: BLE001 - preferencia, no bloquea el alta
            start_dir = _default_project_dest()
        try:
            selection = select_project_location(parent, start_dir)
        except Exception as exc:  # noqa: BLE001 - el diálogo no debe romper
            self._notify_project(
                f"No se pudo pedir la carpeta del proyecto: {exc}",
                Qgis.Critical)
            return
        if not selection:
            return

        try:
            from matsimkit.project_session import (discover_project,
                                                   open_project)

            found = discover_project(selection)
        except Exception as exc:  # noqa: BLE001 - error accionable ya viene
            self._notify_project(str(exc), Qgis.Critical)
            return
        if found.session is None and not found.gpkg_path:
            self._notify_project(
                f"En '{found.directory}' no hay project.json ni ningún "
                ".gpkg de sesión: elige la carpeta del proyecto o importa "
                "el escenario primero («Importar MATSim»).", Qgis.Critical)
            return
        migrate = False
        if found.session is None:
            migrate = self._confirm_project_migration(
                parent, found.gpkg_path)
        # La apertura parsea la red (journal_status → edit_session):
        # trabajo puro en segundo plano vía TaskHost._run_background;
        # CRS, capas y mensajes quedan en el hilo GUI (done). Sin
        # TaskHost (tests headless mínimos) se ejecuta inline.
        def _work(task=None):
            if task is not None:
                task.setProgress(10)
            result = open_project(selection, migrate=migrate)
            if task is not None:
                task.setProgress(90)
            return result

        def _fail(error):
            self._notify_project(
                str(error) if error is not None else "No se pudo abrir el proyecto.",
                Qgis.Critical)

        def _done(opened):
            extra_warnings: list[str] = []
            try:
                foreign = other_project_layer_names(opened.gpkg_path)
            except Exception:  # noqa: BLE001 - el aviso nunca bloquea la apertura
                foreign = []
            if foreign:
                extra_warnings.append(
                    f"hay capas de sesión de otro proyecto ya cargadas "
                    f"({', '.join(foreign)}); no se han descargado: "
                    "revisa cuál editas.")
            if opened.crs:
                try:
                    restore_project_crs(opened.crs)
                except Exception as exc:  # noqa: BLE001 - las capas igual cargan
                    extra_warnings.append(
                        f"no se pudo restaurar el CRS ('{opened.crs}'): {exc}")
            try:
                pin_opened_gpkg_keys(opened.gpkg_path)
            except Exception as exc:  # noqa: BLE001 - preferencia, no bloquea
                extra_warnings.append(
                    f"no se pudieron fijar las rutas de sesión: {exc}")
            try:
                loaded, missing = load_opened_project_layers(opened)
            except Exception as exc:  # noqa: BLE001
                self._notify_project(
                    f"Proyecto abierto ('{opened.gpkg_path}'), pero no se "
                    f"pudieron cargar sus capas: {exc}", Qgis.Critical)
                return
            try:
                from qgis.core import QgsSettings

                QgsSettings().setValue(
                    LAST_PROJECT_DIR_SETTING,
                    os.path.dirname(opened.gpkg_path))
            except Exception:  # noqa: BLE001 - preferencia, no bloquea el alta
                pass

            report = opened.journal_report
            message = (
                f"Proyecto abierto en '{os.path.dirname(opened.gpkg_path)}' "
                f"({os.path.basename(opened.gpkg_path)}); journal: "
                f"applied={report.get('applied', 0)}, "
                f"deferred={report.get('deferred', 0)}"
                + (f", ignored={len(report.get('ignored', []))}"
                   if report.get("ignored") else "")
                + ". El export sigue siendo manual («Exportar MATSim»).")
            if opened.migrated:
                message += " Se creó el project.json (migración)."
            if loaded:
                message += f" Capas cargadas: {', '.join(loaded)}."
            if missing:
                message += f" No se pudieron abrir: {', '.join(missing)}."
            all_warnings = list(opened.warnings) + extra_warnings
            for warning in all_warnings:
                message += f" Aviso: {warning}"
            level = (Qgis.Success
                     if loaded and not missing and not opened.journal_only
                     and not all_warnings and not report.get("warning")
                     else Qgis.Warning)
            self._notify_project(message, level)

        runner = getattr(self, "_run_background", None)
        if runner is not None:
            runner("Abrir proyecto QGIS2MATSim", _work, _done, _fail)
        else:  # sin TaskHost (tests mínimos): inline, mismo contrato
            try:
                opened = _work()
            except Exception as exc:  # noqa: BLE001 - error accionable ya viene
                _fail(exc)
                return
            _done(opened)


def action_specs(plugin) -> list[dict]:
    """Especificaciones de acción para que `mainPlugin` cree la QAction.

    `slot` es el bound method (listo para `action.triggered.connect`); el
    dueño del menú decide icono y agrupación. En «Datos» van «Nuevo
    Proyecto» primera y «Abrir proyecto…» segunda (ver `MENU_GROUPS`);
    la demo queda justo antes de la importación manual.
    """
    return [{
        "title": NEW_PROJECT_TITLE,
        "object_name": NEW_PROJECT_ACTION,
        "slot": plugin._new_project,
        "checkable": False,
    }, {
        "title": DEMO_TITLE,
        "object_name": DEMO_ACTION,
        "slot": plugin._load_demo_scenario,
        "checkable": False,
    }, {
        "title": OPEN_PROJECT_TITLE,
        "object_name": OPEN_PROJECT_ACTION,
        "slot": plugin._open_project,
        "checkable": False,
    }]
