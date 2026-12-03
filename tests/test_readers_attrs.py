"""Hito 2.2: ``attrs_json`` de readers para ``<attributes><attribute>``.

Cubre los tres formatos editables (network, facilities, transitSchedule) y el
caso sin atributos, que sigue emitiendo ``"{}"`` como antes.
"""
import json

from matsimkit import Scenario
from matsimkit.io import load_file
from matsimkit.io.readers import facilities_rows, network_rows, transit_rows

NETWORK = """<?xml version="1.0" encoding="UTF-8"?>
<network>
  <attributes>
    <attribute name="crs" class="java.lang.String">EPSG:25830</attribute>
    <attribute name="frozen" class="java.lang.Boolean">true</attribute>
  </attributes>
  <nodes>
    <node id="n1" x="0" y="0"/>
    <node id="n2" x="10" y="0"/>
  </nodes>
  <links capperiod="01:00:00">
    <link id="l1" from="n1" to="n2" length="10" freespeed="5"
          capacity="100" permlanes="1" modes="car">
      <attributes>
        <attribute name="toll" class="java.lang.Double">1.5</attribute>
      </attributes>
    </link>
    <link id="l2" from="n2" to="n1" length="10" freespeed="5"
          capacity="100" permlanes="1" modes="car"/>
  </links>
</network>
"""

FACILITIES = """<?xml version="1.0" encoding="UTF-8"?>
<facilities>
  <facility id="f1" x="1" y="2" linkId="l1">
    <attributes>
      <attribute name="type" class="java.lang.String">shop</attribute>
    </attributes>
  </facility>
  <facility id="f2" x="3" y="4" linkId="l1"/>
</facilities>
"""

TRANSIT = """<?xml version="1.0" encoding="UTF-8"?>
<transitSchedule>
  <transitStops>
    <stopFacility id="s1" x="0" y="0" name="A"/>
  </transitStops>
  <transitLine id="line1">
    <attributes>
      <attribute name="operator" class="java.lang.String">OP</attribute>
    </attributes>
    <transitRoute id="r1">
      <attributes>
        <attribute name="direction" class="java.lang.String">out</attribute>
      </attributes>
      <transportMode>bus</transportMode>
      <routeProfile/>
      <departures>
        <departure id="d1" departureTime="08:00:00"/>
      </departures>
    </transitRoute>
  </transitLine>
</transitSchedule>
"""


def _rows(tmp_path, name, content, reader):
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return list(reader(load_file(str(path))))


def test_network_attrs_json_hereda_los_de_la_raiz(tmp_path):
    rows = _rows(tmp_path, "network.xml", NETWORK, network_rows)
    by_link = {row["id"]: row for kind, row in rows if kind == "link"}
    by_node = {row["id"]: row for kind, row in rows if kind == "node"}

    # El <link> con <attributes> propio los usa en vez de los de la red.
    assert json.loads(by_link["l1"]["attrs_json"]) == {"toll": "1.5"}
    # El resto hereda los atributos de <network> (no tienen fila propia).
    assert json.loads(by_link["l2"]["attrs_json"]) == {
        "crs": "EPSG:25830", "frozen": "true"}
    assert json.loads(by_node["n1"]["attrs_json"]) == {
        "crs": "EPSG:25830", "frozen": "true"}


def test_network_sin_attributes_sigue_emitiendo_json_vacio(tmp_path):
    rows = _rows(
        tmp_path, "network.xml",
        '<?xml version="1.0"?><network><nodes>'
        '<node id="n1" x="0" y="0"/></nodes><links>'
        '<link id="l1" from="n1" to="n1" length="1" freespeed="1"'
        ' capacity="1" permlanes="1" modes="car"/></links></network>',
        network_rows)
    assert {row["attrs_json"] for _kind, row in rows} == {"{}"}


def test_facilities_attrs_json(tmp_path):
    rows = _rows(tmp_path, "facilities.xml", FACILITIES, facilities_rows)
    by_id = {row["id"]: row for kind, row in rows if kind == "facility"}
    assert json.loads(by_id["f1"]["attrs_json"]) == {"type": "shop"}
    assert by_id["f2"]["attrs_json"] == "{}"


def test_transit_attrs_json(tmp_path):
    rows = _rows(tmp_path, "transitSchedule.xml", TRANSIT, transit_rows)
    by_id = {row["id"]: row for _kind, row in rows}
    assert json.loads(by_id["line1"]["attrs_json"]) == {"operator": "OP"}
    assert json.loads(by_id["r1"]["attrs_json"]) == {"direction": "out"}
    assert by_id["s1"]["attrs_json"] == "{}"
    assert by_id["d1"]["attrs_json"] == "{}"


def test_transit_stop_link_ref_va_a_attrs_json(tmp_path):
    """El linkRefId XML del stop no se pierde al materializar mk_stops."""
    xml = ('<?xml version="1.0" encoding="UTF-8"?><transitSchedule>'
           '<transitStops><stopFacility id="s1" x="0" y="0" linkRefId="l1">'
           '<attributes><attribute name="isBlocking">false</attribute>'
           '</attributes></stopFacility></transitStops></transitSchedule>')
    rows = _rows(tmp_path, "transitSchedule.xml", xml, transit_rows)
    by_id = {row["id"]: row for _kind, row in rows}
    assert json.loads(by_id["s1"]["attrs_json"]) == {
        "isBlocking": "false", "linkRefId": "l1"}


def test_los_attrs_llegan_al_gpkg_de_sesion(tmp_path):
    """Los attrs de los readers se materializan en las tablas mk_*."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "network.xml").write_text(NETWORK, encoding="utf-8")
    (src / "facilities.xml").write_text(FACILITIES, encoding="utf-8")
    (src / "transitSchedule.xml").write_text(TRANSIT, encoding="utf-8")
    sc = Scenario.load(str(src), out_gpkg=str(tmp_path / "esc.gpkg"),
                       crs="EPSG:25830")
    try:
        def column(table):
            return {entity_id: json.loads(attrs) for entity_id, attrs in
                    sc.conn.execute(f"SELECT id, attrs_json FROM {table}")}

        assert column("mk_links")["l1"] == {"toll": "1.5"}
        assert column("mk_links")["l2"] == {"crs": "EPSG:25830",
                                            "frozen": "true"}
        assert column("mk_nodes")["n1"] == {"crs": "EPSG:25830",
                                            "frozen": "true"}
        assert column("mk_facilities")["f1"] == {"type": "shop"}
        assert column("mk_stops")["s1"] == {}
        assert column("mk_transit_lines")["line1"] == {"operator": "OP"}
        assert column("mk_transit_routes")["r1"] == {"direction": "out"}
    finally:
        sc.close()
