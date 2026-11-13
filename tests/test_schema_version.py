"""K1: export reemite la misma versión declarada por el input; nunca actualiza.

Por formato y versión: network_v1/v2, population_v5/v6, facilities_v1/v2,
transitSchedule_v1/v2, config_v1/v2. Para poder exportar "reserialized" se
edita una entidad y se verifica el DOCTYPE del resultado.
"""
import pytest

from matsimkit import Scenario

CASES = [
    ("network_v1.xml", "network_v1", ("network", "l1", "length", "123.0")),
    ("network_v2.xml", "network_v2", ("network", "l1", "length", "123.0")),
    ("population_v5.xml", "population_v5", ("population", "p1", "sex", "f")),
    ("population_v6.xml", "population_v6", ("population", "p1", "sex", "f")),
    ("facilities_v1.xml", "facilities_v1", ("facilities", "f1", "name", "hogar")),
    ("facilities_v2.xml", "facilities_v2", ("facilities", "f1", "name", "hogar")),
    ("transitSchedule_v1.xml", "transitSchedule_v1", ("transitSchedule", "s1", "name", "parada 1")),
    ("transitSchedule_v2.xml", "transitSchedule_v2", ("transitSchedule", "s1", "name", "parada 1")),
    ("config_v1.xml", "config_v1", ("config", "qsim", "param:endTime", "31:00:00")),
    ("config_v2.xml", "config_v2", ("config", "qsim", "param:endTime", "31:00:00")),
]


@pytest.mark.parametrize("fname,expected_version,edit", CASES)
def test_version_preservada(tmp_path, fx, fname, expected_version, edit):
    sc = Scenario.load(str(fx / fname), crs="EPSG:2154")
    fmt, eid, attr, value = edit
    assert sc.edit_attr(fmt, eid, attr, value)
    out = tmp_path / "export"
    sc.export(str(out))
    from matsimkit.io.xmlmini import parse_file

    tree = parse_file(str(out / fname))
    assert tree.schema_version() == expected_version


def test_version_por_defecto_ultima_soportada(tmp_path, fx):
    """Archivo NUEVO → última versión soportada (K1)."""
    from matsimkit.io.writers import make_doc
    from matsimkit.io.xmlmini import serialize_doc

    doc = make_doc("network", "nuevo.xml", crs="EPSG:2154")
    data = serialize_doc(doc.tree)
    assert b"network_v2.dtd" in data
    from matsimkit.model import LAST_VERSIONS

    assert LAST_VERSIONS["population"] == "population_v6"


def test_doctype_capturado_del_input(fx):
    from matsimkit.io.xmlmini import parse_file

    tree = parse_file(str(fx / "network_v1.xml"))
    assert tree.schema_version() == "network_v1"
    assert tree.schema_url.endswith("network_v1.dtd")
