"""Modelo del editor de transporte público (Hito 3.3), sin QGIS ni Qt.

Cubren `transit_panel.TransitPanel`:
- paradas consecutivas → ruta mínima con `transit_logic.route_between_stops`;
- ``routeProfile`` con offsets acumulados o explícitos;
- salidas por franja/headway con `make_departures`;
- plan de datos PLANOS alineado con `matsimkit.io.readers.transit_rows`.
"""

import pathlib

import pytest

from qgis2matsim import transit_panel
from qgis2matsim.transit_panel import TransitPanel, TransitPanelError

REPO = pathlib.Path(__file__).resolve().parents[1]


def _link(link_id, a, b, length=100.0, freespeed=10.0):
    return {"id": link_id, "from": a, "to": b,
            "length": length, "freespeed": freespeed}


def _links():
    """a→x→y→b (coste 20 s) contra el atajo directo (100 s)."""
    return [
        _link("a", "n1", "n2", 100, 10),      # coste 10
        _link("x", "n2", "n3", 50, 10),       # coste 5
        _link("y", "n3", "n4", 50, 10),       # coste 5
        _link("b", "n4", "n5", 100, 10),      # coste 10
        _link("direct", "n2", "n4", 1000, 10),  # coste 100
    ]


def _panel():
    return TransitPanel(
        _links(),
        {"s1": {"linkRefId": "a"}, "s2": {"linkRefId": "b"},
         "s3": {"linkRefId": "y"}})


def test_ruta_entre_paradas_usa_el_camino_minimo():
    panel = _panel()
    assert panel.set_stops(["s1", "s2"]) == ["a", "x", "y", "b"]
    assert panel.route_links == ["a", "x", "y", "b"]


def test_route_profile_acumula_costes_entre_paradas():
    panel = _panel()
    panel.set_stops(["s1", "s2"])
    assert panel.route_profile == [
        {"refId": "s1", "departureOffset": "00:00:00"},
        {"refId": "s2", "departureOffset": "00:00:20",
         "arrivalOffset": "00:00:20"},
    ]


def test_route_profile_ultima_parada_con_arrival_offset():
    """MATSim exige arrivalOffset en la ÚLTIMA parada del routeProfile: el
    validador oficial marca «The last stop does not contain any arrival
    offset» y el schedule no es válido para simulación sin él."""
    panel = _panel()
    panel.set_stops(["s1", "s2"])
    assert panel.route_profile[-1]["arrivalOffset"] == "00:00:20"
    assert panel.route_profile[0].get("arrivalOffset") is None

    panel2 = _panel()
    panel2.set_stops(["s1", "s2"], offsets=["00:00:00", "00:01:30"])
    assert panel2.route_profile[-1]["arrivalOffset"] == "00:01:30"


def test_offsets_explicitos_y_formato_de_hora():
    panel = _panel()
    panel.set_stops(["s1", "s2"], offsets=["00:00:00", "00:01:30"])
    assert panel.route_profile == [
        {"refId": "s1", "departureOffset": "00:00:00"},
        {"refId": "s2", "departureOffset": "00:01:30",
         "arrivalOffset": "00:01:30"},
    ]


def test_offsets_en_segundos_enteros():
    """La UI puede pasar el reloj interno (segundos) sin formatear horas."""
    panel = _panel()
    panel.set_stops(["s1", "s2"], offsets=[0, 120])
    assert panel.route_profile == [
        {"refId": "s1", "departureOffset": "00:00:00"},
        {"refId": "s2", "departureOffset": "00:02:00",
         "arrivalOffset": "00:02:00"},
    ]


def test_una_sola_parada_y_paradas_sobre_el_mismo_link():
    panel = _panel()
    assert panel.set_stops(["s1"]) == ["a"]
    assert panel.route_profile == [{"refId": "s1",
                                    "departureOffset": "00:00:00",
                                    "arrivalOffset": "00:00:00"}]
    # s1 y s3 comparten secuencia parcial: se deduplica el empalme
    assert panel.set_stops(["s1", "s3"]) == ["a", "x", "y"]


def test_departures_por_franja_y_plan_plano():
    panel = _panel()
    panel.set_stops(["s1", "s2"])
    first = panel.add_departures("06:00", 30, 7)
    assert [d["departureTime"] for d in first] == ["06:00:00", "06:30:00"]
    second = panel.add_departures("07:00", 30, 8, vehicle_ref="v1")
    assert [d["departureTime"] for d in second] == ["07:00:00", "07:30:00"]
    assert second[0]["vehicleRefId"] == "v1"

    plan = panel.plan("L1", "R1", line_name="linea 1", mode="pt")
    assert plan["transit_line"] == {"id": "L1", "name": "linea 1",
                                    "attrs_json": "{}"}
    assert plan["transit_route"] == {"id": "R1", "line_id": "L1",
                                     "mode": "pt", "attrs_json": "{}"}
    assert plan["route_links"] == ["a", "x", "y", "b"]
    assert [entry["refId"] for entry in plan["route_profile"]] == [
        "s1", "s2"]

    departures = plan["departures"]
    assert [row["departure_time"] for row in departures] == [
        "06:00:00", "06:30:00", "07:00:00", "07:30:00"]
    assert all(row["route_id"] == "R1" and row["line_id"] == "L1"
               for row in departures)
    assert departures[2]["vehicleRefId"] == "v1"
    # atributos XML intactos para volcarlos a <departure>
    assert plan["departure_attributes"][0] == {
        "id": "d1", "departureTime": "06:00:00"}


def test_departures_ids_con_prefijo_y_sin_duplicados():
    panel = _panel()
    panel.set_stops(["s1", "s2"])
    deps = panel.add_departures("06:00", 30, 7, id_prefix="L1_R1_d",
                                first_id=7)
    assert [d["id"] for d in deps] == ["L1_R1_d7", "L1_R1_d8"]
    # la siguiente franja continúa la numeración aunque no se repita prefijo
    deps = panel.add_departures("07:00", 30, 8)
    assert [d["id"] for d in deps] == ["d9", "d10"]


def test_franja_fuera_de_orden_o_solapada_lanza():
    panel = _panel()
    panel.set_stops(["s1", "s2"])
    panel.add_departures("07:00", 30, 8)
    with pytest.raises(TransitPanelError, match="cronológico"):
        panel.add_departures("06:00", 30, 7)


def test_lista_de_franjas_vacia_no_anade_nada():
    panel = _panel()
    panel.set_stops(["s1", "s2"])
    assert panel.add_departures_bands([]) == []
    assert panel.departures == []


def test_franja_retrocedida_es_error_accionable():
    panel = _panel()
    panel.set_stops(["s1", "s2"])
    with pytest.raises(transit_panel.TransitLogicError, match="duración"):
        panel.add_departures("08:00", 30, 7)
    assert panel.departures == []


def test_parada_desconocida_y_sin_link_lanzan():
    panel = _panel()
    with pytest.raises(TransitPanelError, match="'sX'"):
        panel.set_stops(["s1", "sX"])

    with pytest.raises(TransitPanelError, match="linkRefId"):
        TransitPanel(_links(), {"s1": {"id": "s1", "x": 0, "y": 0}})


def test_ruta_inalcanzable_lanza_sin_dejar_el_panel_a_medias():
    links = [_link("a", "n1", "n2"), _link("b", "n8", "n9")]
    panel = TransitPanel(links, {"s1": {"linkRefId": "a"},
                                 "s2": {"linkRefId": "b"}})
    with pytest.raises(transit_panel.TransitLogicError, match="no hay ruta"):
        panel.set_stops(["s1", "s2"])
    assert panel.stop_ids == [] and panel.route_links == []


def test_departures_sin_ruta_lanza():
    panel = _panel()
    with pytest.raises(TransitPanelError, match="paradas"):
        panel.add_departures("06:00", 30, 7)


def test_plan_sin_ruta_o_sin_ids_lanza():
    panel = _panel()
    with pytest.raises(TransitPanelError, match="set_stops"):
        panel.plan("L1", "R1")
    panel.set_stops(["s1"])
    with pytest.raises(TransitPanelError, match="id"):
        panel.plan("", "R1")


def test_offsets_con_longitud_incorrecta_lanzan():
    panel = _panel()
    with pytest.raises(TransitPanelError, match="offsets"):
        panel.set_stops(["s1", "s2"], offsets=["00:00:00"])


def test_from_schedule_del_fixture():
    from matsimkit.io import load_file

    network = load_file(str(REPO / "tests" / "fixtures" / "scenario_min"
                            / "network.xml"))
    schedule = load_file(str(REPO / "tests" / "fixtures" / "scenario_min"
                             / "transit_schedule.xml"))
    links = {
        link_id: {"from": entity.get("from"), "to": entity.get("to"),
                  "length": entity.get("length"),
                  "freespeed": entity.get("freespeed")}
        for link_id, entity in network.links.items()
    }
    panel = TransitPanel.from_schedule(schedule, links)
    assert panel.set_stops(["s1", "s2", "s3"]) == ["l1", "l2", "l3"]
    assert [entry["refId"] for entry in panel.route_profile] == [
        "s1", "s2", "s3"]
    assert panel.route_profile[0]["departureOffset"] == "00:00:00"


def test_add_departures_bands_varias_franjas_y_clear_route():
    panel = _panel()
    panel.set_stops(["s1", "s2"])
    deps = panel.add_departures_bands([
        ("06:00", "07:00", 30), ("07:00", "08:00", 20)])
    assert [d["departureTime"] for d in deps] == [
        "06:00:00", "06:30:00", "07:00:00", "07:20:00", "07:40:00"]
    assert [d["id"] for d in deps] == [f"d{i}" for i in range(1, 6)]

    panel.clear_route()
    assert panel.stop_ids == [] and panel.route_links == []
    assert panel.route_profile == []
    # Las salidas ya generadas se conservan hasta que se limpien.
    assert len(panel.departures) == 5
    with pytest.raises(TransitPanelError, match="paradas"):
        panel.add_departures_bands([("08:00", "09:00", 10)])


def test_add_departures_bands_vehicle_auto_usa_el_prefijo():
    panel = _panel()
    panel.set_stops(["s1", "s2"])
    deps = panel.add_departures_bands(
        [("06:00", "06:20", 10)], id_prefix="L1_R1_",
        vehicle_id_scheme="auto")
    assert [d["vehicleRefId"] for d in deps] == [
        "veh_L1_R1_1", "veh_L1_R1_2"]
    plan = panel.plan("L1", "R1")
    assert plan["departures"][0]["vehicleRefId"] == "veh_L1_R1_1"


def test_add_departures_bands_no_repite_tiempos_con_lo_ya_anadido():
    panel = _panel()
    panel.set_stops(["s1", "s2"])
    panel.add_departures("07:00", 30, 8)
    with pytest.raises(TransitPanelError, match="cronológico"):
        panel.add_departures_bands([("06:00", "07:00", 30)])


def test_replace_departures_bands_es_atomico():
    panel = _panel()
    panel.set_stops(["s1", "s2"])
    panel.add_departures("06:00", 30, "07:00")
    previous = panel.departures

    with pytest.raises(transit_panel.TransitLogicError, match="duración"):
        panel.replace_departures_bands([("08:00", "07:00", 10)])
    assert panel.departures == previous

    replaced = panel.replace_departures_bands([("06:00", "07:00", 30)])
    assert [d["id"] for d in replaced] == ["d1", "d2"]
    assert panel.departures == replaced
