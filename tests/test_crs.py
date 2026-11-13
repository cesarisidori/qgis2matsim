"""crs.py: backend opcional; el import de parse_epsg es intra-paquete."""
from matsimkit.crs import PyprojBackend


def test_epsg_of_sin_pyproj_no_rompe_por_import_relativo():
    # __init__ requiere pyproj (extra `fast`); epsg_of no debe importar más allá
    # del paquete al resolver EPSG directos (auditoría F1, import crs.py:57)
    backend = object.__new__(PyprojBackend)
    assert backend.epsg_of("EPSG:2154") == 2154
    assert backend.epsg_of("2154") == 2154
    assert backend.epsg_of("urn:ogc:def:crs:EPSG::4326") == 4326
