"""Plugin QGIS2MATSim: importación, validación y exportación de MATSim."""


def classFactory(iface):
    """Devuelve la instancia del plugin; QGIS la crea al activarlo."""
    from .mainPlugin import MatsimPlugin

    return MatsimPlugin(iface)
