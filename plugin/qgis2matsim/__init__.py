"""Plugin QGIS2MATSim: importación, validación y exportación de MATSim."""

import importlib.util


def _matsimkit_present() -> bool:
    """True si el núcleo `matsimkit` es importable en este Python.

    Sin el paquete, importar `mainPlugin` (y los módulos que cuelgan de él)
    termina en ``ModuleNotFoundError`` y QGIS marca el plugin como roto. La
    comprobación se hace ANTES de importar nada pesado y se trata cualquier
    fallo de `find_spec` (p. ej. un padre inexistente) como ausencia. El
    nombre viene de `toolchain_logic` (fuente única) con import perezoso: este
    módulo se ejecuta antes de saber si hay núcleo y `toolchain_logic` es puro
    (no importa `matsimkit` a nivel de módulo).
    """
    try:
        from .toolchain_logic import MATSIMKIT_PACKAGE

        return importlib.util.find_spec(MATSIMKIT_PACKAGE) is not None
    except (ImportError, ValueError):
        return False


def classFactory(iface):
    """Devuelve la instancia del plugin; QGIS la crea al activarlo."""
    if not _matsimkit_present():
        from .install_bootstrap import MatsimkitBootstrap

        return MatsimkitBootstrap(iface)

    from .mainPlugin import MatsimPlugin

    return MatsimPlugin(iface)
