#!/usr/bin/env python3
r"""Carga headless del ZIP empaquetado del plugin QGIS2MATSim (F2.4).

Descomprime ``dist/qgis2matsim-<version>.zip`` en un temporal, apunta
``QGIS_PLUGINPATH`` a su directorio padre y comprueba lo mismo que haría QGIS
al activar el plugin:

1. ``qgis2matsim`` importa desde el árbol extraído y expone ``classFactory``.
2. ``metadata.txt`` parsea y la versión del ZIP coincide con el nombre.
3. ``classFactory(iface)`` construye ``MatsimPlugin``, ``initGui()`` registra
   las 7 acciones, el menú ``&MATSim`` y los iconos de toolbar; la acción del
   panel crea el dock de validación y la de ejecución el dock de simulación
   (2 docks con sus objectName) y ``unload()`` lo deja todo limpio (sin
   excepciones y sin elementos huérfanos, incluidos ambos docks).
4. Un segundo ``unload()`` es inocuo (QGIS puede desactivar dos veces).

Requiere el Python de QGIS/PyQt. Ejemplo en Windows/PowerShell (QGIS 3.40.10)

    $env:QT_QPA_PLATFORM = "offscreen"
    $env:PYTHONPATH = "C:\Program Files\QGIS 3.40.10\apps\qgis-ltr\python"
    & "C:\Program Files\QGIS 3.40.10\apps\Python312\python.exe" scripts\verify_plugin_zip.py

No necesita GUI real: usa un ``iface`` mínimo (ventana, menú, toolbar, docks y
message bar) y ``QT_QPA_PLATFORM=offscreen``. Devuelve 0 si todo carga, 1 si
alguna comprobación falla y 2 si no puede importar QGIS.
"""

from __future__ import annotations

import argparse
import configparser
import importlib
import os
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

PLUGIN_FOLDER = "qgis2matsim"
DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PLUGIN_DIR = DEFAULT_REPO_ROOT / "plugin" / PLUGIN_FOLDER
DEFAULT_DIST_DIR = DEFAULT_REPO_ROOT / "dist"


def _read_version(metadata_path: Path) -> str:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.read_string(metadata_path.read_text(encoding="utf-8-sig"))
    if not parser.has_section("general"):
        raise ValueError("metadata.txt sin sección [general]")
    return parser.get("general", "version", fallback="").strip()


def _qgis_prefix() -> str:
    import qgis

    candidate = Path(qgis.__file__).resolve().parents[2]
    if (candidate / "resources").is_dir():
        return str(candidate)
    return ""


class _MessageBar:
    """Message bar mínima: registra lo que el plugin empujaría."""

    def __init__(self):
        self.messages = []

    def _record(self, level, title, message, *args, **kwargs):
        self.messages.append((level, title, message))

    def pushInfo(self, title, message, *args, **kwargs):
        self._record("info", title, message)

    def pushWarning(self, title, message, *args, **kwargs):
        self._record("warning", title, message)

    def pushCritical(self, title, message, *args, **kwargs):
        self._record("critical", title, message)

    def pushSuccess(self, title, message, *args, **kwargs):
        self._record("success", title, message)

    def pushMessage(self, title, message, *args, **kwargs):
        self._record("message", title, message)


class _IfaceStub:
    """`QgisInterface` mínimo para ejercitar el ciclo de vida del plugin."""

    def __init__(self, window):
        self._window = window
        self._message_bar = _MessageBar()
        self.menu_actions = []
        self.toolbar_actions = []
        self.docks = []

    def mainWindow(self):
        return self._window

    def messageBar(self):
        return self._message_bar

    def addPluginToMenu(self, menu_name, action):
        self.menu_actions.append((menu_name, action))

    def removePluginMenu(self, menu_name, action):
        self.menu_actions = [
            item for item in self.menu_actions if item[1] is not action
        ]

    def addToolBarIcon(self, action):
        self.toolbar_actions.append(action)

    def removeToolBarIcon(self, action):
        self.toolbar_actions = [
            item for item in self.toolbar_actions if item is not action
        ]

    def addDockWidget(self, area, dock):
        self.docks.append(dock)

    def removeDockWidget(self, dock):
        self.docks = [item for item in self.docks if item is not dock]

    def activeLayer(self):
        return None

    def mapCanvas(self):
        return None


def _fail(message: str) -> int:
    print(f"ERROR: {message}", file=sys.stderr)
    return 1


def verify(zip_path: Path) -> int:
    if not zip_path.is_file():
        return _fail(f"no existe el ZIP: {zip_path}")
    if not zipfile.is_zipfile(zip_path):
        return _fail(f"no es un ZIP válido: {zip_path}")

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    try:
        from qgis.core import QgsApplication
        from qgis.PyQt.QtWidgets import QApplication, QMainWindow
    except ImportError as exc:
        print(
            "ERROR: este script necesita el Python de QGIS/PyQt "
            f"(PYTHONPATH a apps/qgis-ltr/python): {exc}",
            file=sys.stderr,
        )
        return 2

    try:
        version = _read_version(DEFAULT_PLUGIN_DIR / "metadata.txt")
    except (OSError, ValueError, configparser.Error) as exc:
        return _fail(f"no se puede leer la versión del árbol: {exc}")
    expected_name = f"{PLUGIN_FOLDER}-{version}.zip"
    if zip_path.name != expected_name:
        return _fail(
            f"el ZIP se llama {zip_path.name!r}; se espera {expected_name!r}"
        )

    temp_root = Path(tempfile.mkdtemp(prefix="qgis2matsim_verify_"))
    try:
        with zipfile.ZipFile(zip_path) as archive:
            names = archive.namelist()
            prefix = PLUGIN_FOLDER + "/"
            if prefix not in names:
                return _fail(f"falta {prefix!r} en la raíz del ZIP")
            for name in names:
                parts = [part for part in name.split("/") if part]
                if (
                    not name.startswith(prefix)
                    or "\\" in name
                    or any(part in (".", "..") for part in parts)
                ):
                    return _fail(f"entrada insegura en el ZIP: {name!r}")
            archive.extractall(temp_root)

        plugin_root = temp_root / PLUGIN_FOLDER
        metadata_path = plugin_root / "metadata.txt"
        try:
            packaged_version = _read_version(metadata_path)
        except (OSError, ValueError, configparser.Error) as exc:
            return _fail(f"metadata.txt del ZIP no parsea: {exc}")
        if packaged_version != version:
            return _fail(
                f"metadata.txt del ZIP declara {packaged_version}, se espera {version}"
            )
        print(f"OK metadata: {PLUGIN_FOLDER} {packaged_version}")

        os.environ["QGIS_PLUGINPATH"] = str(temp_root)
        sys.path.insert(0, str(temp_root))

        existing = QApplication.instance()
        app = existing
        if app is None:
            prefix_path = _qgis_prefix()
            if prefix_path:
                QgsApplication.setPrefixPath(prefix_path, True)
            app = QgsApplication([], True)
            app.initQgis()
        try:
            try:
                module = importlib.import_module(PLUGIN_FOLDER)
            except Exception as exc:  # noqa: BLE001 - se reporta como fallo
                return _fail(
                    f"import de {PLUGIN_FOLDER} falló: "
                    f"{type(exc).__name__}: {exc}"
                )
            module_path = Path(module.__file__).resolve()
            if not module_path.is_relative_to(plugin_root.resolve()):
                return _fail(
                    f"se importó {module_path}, fuera del ZIP extraído "
                    f"({plugin_root})"
                )
            class_factory = getattr(module, "classFactory", None)
            if not callable(class_factory):
                return _fail("el módulo no expone classFactory()")
            print(f"OK import: {module_path}")

            window = QMainWindow()
            iface = _IfaceStub(window)
            plugin = class_factory(iface)
            if plugin is None:
                return _fail("classFactory(iface) devolvió None")
            print(f"OK classFactory: {type(plugin).__name__}")

            try:
                plugin.initGui()
            except Exception as exc:  # noqa: BLE001 - se reporta como fallo
                return _fail(f"initGui() lanzó {type(exc).__name__}: {exc}")
            actions = list(getattr(plugin, "actions", []))
            object_names = {action.objectName() for action in actions}
            # TODAS las acciones de initGui (el inventario crece con cada
            # hito: se valida que no falte ninguna de las declaradas en
            # MENU_GROUPS más las de acción propia).
            from importlib import import_module
            try:
                main_module = import_module("qgis2matsim.mainPlugin")
            except Exception as exc:  # noqa: BLE001
                return _fail(f"no se pudo importar mainPlugin: {exc}")
            expected_actions = {
                name for _title, names in main_module.MENU_GROUPS
                for name in names
            } | {main_module.PANEL_ACTION}
            unexpected = {getattr(main_module, n, n) for n in (
                "PROJECT_ACTION", "DEMO_ACTION", "IMPORT_OSM_ACTION",
                "EQASIM_ACTION")}
            expected_actions |= {getattr(main_module, n) for n in unexpected
                                 if hasattr(main_module, n)}
            if object_names != expected_actions:
                return _fail(
                    "initGui() no registró las acciones esperadas: "
                    f"{sorted(object_names)}"
                )
            # toolbar limpia: solo el icono del panel de control
            toolbar_names = [action.objectName()
                             for action in iface.toolbar_actions]
            if toolbar_names != ["qgis2matsimPanel"]:
                return _fail(
                    "la toolbar debe tener UN solo icono "
                    f"(qgis2matsimPanel); tiene {toolbar_names}")
            # menú propio con 4 submenús (el plugin ya no usa
            # addPluginToMenu: el inventario vive en plugin.menu_groups)
            group_titles = {submenu.title() for submenu in plugin.menu_groups}
            if len(plugin.menu_groups) != 4 or group_titles != {
                    "Datos", "Análisis", "Simulación", "Edición"}:
                return _fail(
                    "initGui() debe registrar 4 submenús (Datos, Análisis, "
                    f"Simulación, Edición); registró "
                    f"{len(plugin.menu_groups)}: "
                    f"{sorted(t if isinstance(t, str) else t.toString() for t in group_titles)}")
            # proveedor de Processing
            registry = QgsApplication.processingRegistry()
            provider = registry.providerById("qgis2matsim")
            if provider is None:
                return _fail("initGui() no registró el proveedor qgis2matsim")
            alg_ids = {alg.id() for alg in provider.algorithms()}
            if alg_ids != {"qgis2matsim:import_scenario",
                           "qgis2matsim:export_scenario",
                           "qgis2matsim:validate_scenario",
                           "qgis2matsim:compare_scenarios"}:
                return _fail(f"algoritmos inesperados: {sorted(alg_ids)}")
            print(f"OK initGui: {len(actions)} acciones, 4 submenús, "
                  "1 icono de toolbar y 4 algoritmos de Processing")

            validate_action = next(
                (action for action in actions
                 if action.objectName() == "qgis2matsimValidate"),
                None,
            )
            panel_action = next(
                (action for action in actions
                 if action.objectName() == "qgis2matsimPanel"),
                None,
            )
            try:
                validate_action.trigger()
                panel_action.trigger()
            except Exception as exc:  # noqa: BLE001 - se reporta como fallo
                return _fail(
                    "una acción de dock lanzó "
                    f"{type(exc).__name__}: {exc}"
                )
            if len(iface.docks) != 2:
                return _fail(
                    "las acciones de dock crearon "
                    f"{len(iface.docks)} docks; se esperaban 2"
                )
            docks = {dock.objectName(): dock for dock in iface.docks}
            if set(docks) != {"qgis2matsimValidationDock",
                              "qgis2matsimRunDock"}:
                return _fail(
                    f"objectName de docks inesperados: {sorted(docks)}"
                )
            if getattr(plugin, "validation_dock", None) is not docks[
                    "qgis2matsimValidationDock"]:
                return _fail("el plugin no retiene el dock de validación")
            if getattr(plugin, "run_dock", None) is not docks[
                    "qgis2matsimRunDock"]:
                return _fail("el plugin no retiene el dock de ejecución")
            if docks["qgis2matsimRunDock"].windowTitle() != \
                    "Panel de Control MATSim":
                return _fail(
                    "el dock de ejecución debe titularse "
                    f"«Panel de Control MATSim»; es "
                    f"«{docks['qgis2matsimRunDock'].windowTitle()}»")
            print("OK docks: panel de control y validación creados y retenidos")

            try:
                plugin.unload()
            except Exception as exc:  # noqa: BLE001 - se reporta como fallo
                return _fail(f"unload() lanzó {type(exc).__name__}: {exc}")
            app.processEvents()
            if actions and getattr(plugin, "actions", []):
                return _fail("unload() dejó acciones colgadas")
            if iface.menu_actions:
                return _fail(
                    f"unload() dejó {len(iface.menu_actions)} entradas de menú"
                )
            if iface.toolbar_actions:
                return _fail(
                    f"unload() dejó {len(iface.toolbar_actions)} iconos de toolbar"
                )
            if iface.docks:
                return _fail(f"unload() dejó {len(iface.docks)} docks abiertos")
            if plugin.menu_groups:
                return _fail(
                    f"unload() dejó {len(plugin.menu_groups)} submenús")
            if plugin.matsim_menu is not None:
                return _fail("unload() dejó el menú &MATSim registrado")
            if QgsApplication.processingRegistry().providerById(
                    "qgis2matsim") is not None:
                return _fail("unload() dejó el proveedor qgis2matsim")
            print("OK unload: sin acciones, menú, iconos, docks ni provider")

            plugin.unload()
            app.processEvents()
            print("OK unload idempotente")
            window.deleteLater()
            app.processEvents()
        finally:
            if existing is None and app is not None:
                app.exitQgis()
        return 0
    finally:
        try:
            sys.path.remove(str(temp_root))
        except ValueError:
            pass
        shutil.rmtree(temp_root, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verifica la carga headless del ZIP del plugin QGIS2MATSim"
    )
    parser.add_argument(
        "zip",
        nargs="?",
        type=Path,
        help="ZIP a verificar (por defecto dist/qgis2matsim-<version>.zip)",
    )
    args = parser.parse_args(argv)
    if args.zip is not None:
        zip_path = args.zip
    else:
        try:
            version = _read_version(DEFAULT_PLUGIN_DIR / "metadata.txt")
        except (OSError, ValueError, configparser.Error) as exc:
            print(f"ERROR: no se puede leer la versión del árbol: {exc}",
                  file=sys.stderr)
            return 2
        zip_path = DEFAULT_DIST_DIR / f"{PLUGIN_FOLDER}-{version}.zip"
    return verify(zip_path)


if __name__ == "__main__":
    raise SystemExit(main())
