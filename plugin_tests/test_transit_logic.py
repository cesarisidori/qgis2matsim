"""Lógica pura del editor de transporte público (Hito 3.3), sin QGIS ni Qt.

Cubren `transit_logic`:
- `route_between_stops` con `NetworkGraph` (ruta directa, desvío más corto,
  paradas contiguas, misma parada, inalcanzable, datos planos del GPKG y
  validación de entradas);
- `make_departures` por headway con franja semiabierta, ids/vehicleRefId y
  horas > 24.

No se importa `qgis.core`: el módulo solo usa matsimkit.graph.
"""

import pytest

from matsimkit.graph import NetworkGraph
from qgis2matsim import transit_logic


def _row(link_id, a, b, length=100.0, freespeed=10.0):
    return {"id": link_id, "from": a, "to": b,
            "length": length, "freespeed": freespeed}


# ------------------------------------------------------- ruta entre paradas

def test_ruta_directa_usa_todos_los_links_recorridos():
    links = [_row("l1", "n1", "n2"), _row("l2", "n2", "n3")]
    assert transit_logic.route_between_stops(links, "l1", "l2") == ["l1", "l2"]


def test_ruta_elige_el_desvio_mas_corto():
    # La parada origen (link "a") y la destino (link "b") tienen un camino
    # directo de 10 s y un desvío d1+d2 de 2 s: gana el desvío más corto.
    links = [
        _row("a", "n1", "n2", length=1.0, freespeed=1.0),
        _row("direct", "n2", "n4", length=100.0, freespeed=10.0),
        _row("d1", "n2", "n5", length=10.0, freespeed=10.0),
        _row("d2", "n5", "n4", length=10.0, freespeed=10.0),
        _row("b", "n4", "n6", length=10.0, freespeed=10.0),
    ]
    assert transit_logic.route_between_stops(links, "a", "b") == [
        "a", "d1", "d2", "b"]


def test_misma_parada_devuelve_solo_su_link():
    links = [_row("l1", "n1", "n2"), _row("l2", "n2", "n3")]
    assert transit_logic.route_between_stops(links, "l2", "l2") == ["l2"]


def test_paradas_contiguas_no_meten_intermedios():
    links = [_row("l1", "n1", "n2"), _row("l2", "n2", "n3")]
    # to(l1) == from(l2): la ruta es exactamente las dos paradas.
    assert transit_logic.route_between_stops(links, "l1", "l2") == ["l1", "l2"]


def test_sin_ruta_lanza_con_los_extremos():
    links = [_row("l1", "n1", "n2"), _row("l2", "n5", "n6")]
    with pytest.raises(transit_logic.TransitLogicError, match="no hay ruta"):
        transit_logic.route_between_stops(links, "l1", "l2")


def test_link_desconocido_lanza_con_el_id():
    links = [_row("l1", "n1", "n2")]
    with pytest.raises(transit_logic.TransitLogicError, match="'l9'"):
        transit_logic.route_between_stops(links, "l9", "l1")
    with pytest.raises(transit_logic.TransitLogicError, match="'l9'"):
        transit_logic.route_between_stops(links, "l1", "l9")


def test_filas_del_gpkg_con_from_id_to_id():
    # mk_links usa from_id/to_id: la firma plana debe aceptarlas tal cual.
    links = [
        {"id": "l1", "from_id": "n1", "to_id": "n2",
         "length": 100, "freespeed": 10},
        {"id": "l2", "from_id": "n2", "to_id": "n3",
         "length": 100, "freespeed": 10},
    ]
    assert transit_logic.route_between_stops(links, "l1", "l2") == ["l1", "l2"]


def test_mapping_de_links_y_costes_explicitos():
    # clave = id; el valor puede ser (from, to, coste).
    links = {
        "a": ("n1", "n2", 0.1),
        "direct": ("n2", "n4", 1.0),
        "d1": ("n2", "n5", 0.1),
        "d2": ("n5", "n4", 0.1),
        "b": ("n4", "n6", 0.1),
    }
    assert transit_logic.route_between_stops(links, "a", "b") == [
        "a", "d1", "d2", "b"]


def test_tuplas_de_red_con_length_y_freespeed():
    links = [
        ("a", "n1", "n2", 1.0, 1.0),
        ("direct", "n2", "n4", 100.0, 10.0),
        ("d1", "n2", "n5", 10.0, 10.0),
        ("d2", "n5", "n4", 10.0, 10.0),
        ("b", "n4", "n6", 10.0, 10.0),
    ]
    assert transit_logic.route_between_stops(links, "a", "b") == [
        "a", "d1", "d2", "b"]


def test_link_sin_atributos_de_coste_sigue_siendo_transitable():
    links = [{"id": "l1", "from": "n1", "to": "n2"},
             {"id": "l2", "from": "n2", "to": "n3"}]
    assert transit_logic.route_between_stops(links, "l1", "l2") == ["l1", "l2"]


def test_id_repetido_lanza():
    links = [_row("l1", "n1", "n2"), _row("l1", "n2", "n3")]
    with pytest.raises(transit_logic.TransitLogicError, match="repetido"):
        transit_logic.route_between_stops(links, "l1", "l1")


def test_link_sin_extremos_lanza():
    links = [{"id": "l1", "length": 10, "freespeed": 1}]
    with pytest.raises(transit_logic.TransitLogicError, match="from/to"):
        transit_logic.route_between_stops(links, "l1", "l1")


# ------------------------------------------------------------- departures

def test_departures_por_headway_en_franja_semiabierta():
    deps = transit_logic.make_departures("06:00", 10, 8)
    assert len(deps) == 12
    assert deps[0] == {"id": "d1", "departureTime": "06:00:00"}
    assert deps[-1] == {"id": "d12", "departureTime": "07:50:00"}
    # 08:00 (fin de franja) NO se genera; ids consecutivos.
    assert [d["departureTime"] for d in deps][-2:] == ["07:40:00", "07:50:00"]
    assert [d["id"] for d in deps] == [f"d{i}" for i in range(1, 13)]


def test_fin_de_franja_exacto_no_incluye_la_salida_del_borde():
    deps = transit_logic.make_departures("06:00", 30, "07:00")
    assert [d["departureTime"] for d in deps] == ["06:00:00", "06:30:00"]
    # El mismo fin expresado en horas decimales.
    assert deps == transit_logic.make_departures("06:00", 30, 7.0)


def test_franja_vacia_devuelve_lista_vacia():
    assert transit_logic.make_departures("08:00", 10, 8) == []
    assert transit_logic.make_departures("09:00", 10, "08:00") == []


def test_headway_decimal_no_acumula_error():
    deps = transit_logic.make_departures("06:00", 7.5, "06:16")
    assert [d["departureTime"] for d in deps] == [
        "06:00:00", "06:07:30", "06:15:00"]


def test_ids_vehicle_ref_y_horas_mayores_de_24():
    deps = transit_logic.make_departures(
        "24:00", 15, "25:00", id_prefix="L1_R1_d", first_id=7,
        vehicle_ref="v1")
    assert [d["departureTime"] for d in deps] == [
        "24:00:00", "24:15:00", "24:30:00", "24:45:00"]
    assert [d["id"] for d in deps] == [
        "L1_R1_d7", "L1_R1_d8", "L1_R1_d9", "L1_R1_d10"]
    assert all(d["vehicleRefId"] == "v1" for d in deps)


def test_sin_vehicle_ref_no_escribe_la_clave():
    (dep,) = transit_logic.make_departures("06:00", 60, "06:30")
    assert "vehicleRefId" not in dep


@pytest.mark.parametrize("headway", [0, -5, "no", float("nan")])
def test_headway_invalido_lanza(headway):
    with pytest.raises(transit_logic.TransitLogicError, match="headway_min"):
        transit_logic.make_departures("06:00", headway, 8)


def test_hora_invalida_lanza():
    with pytest.raises(transit_logic.TransitLogicError, match="minutos"):
        transit_logic.make_departures("6:60", 10, 8)


def test_parse_y_format_de_hora_son_inversos():
    assert transit_logic.parse_departure_time("24:30:00") == 88200
    assert transit_logic.format_departure_time(88200) == "24:30:00"
    assert transit_logic.parse_departure_time("6:05") == 6 * 3600 + 300


def test_parse_acepta_segundos_y_minutos_de_un_digito():
    """El reloj interno del editor son segundos int; ``6:0`` es 06:00 válido."""
    assert transit_logic.parse_departure_time(0) == 0
    assert transit_logic.parse_departure_time(21600) == 21600
    assert transit_logic.parse_departure_time(90.4) == 90
    assert transit_logic.parse_departure_time("6:0") == 21600
    assert transit_logic.format_departure_time(
        transit_logic.parse_departure_time(21600)) == "06:00:00"
    with pytest.raises(transit_logic.TransitLogicError, match="negativos"):
        transit_logic.parse_departure_time(-1)
    with pytest.raises(transit_logic.TransitLogicError, match="negativos"):
        transit_logic.parse_departure_time(float("nan"))


# --------------------------------------------------------- grafo subyacente

def test_shortest_path_expone_nodos_y_links():
    graph = NetworkGraph([("e1", "A", "B", 1.0), ("e2", "B", "C", 2.0)])
    assert graph.shortest_path("A", "C") == (["A", "B", "C"], ["e1", "e2"])
    assert graph.shortest_path("B", "B") == (["B"], [])
    assert graph.shortest_path("C", "A") is None
    assert graph.shortest_path("A", "C", cutoff=3.0) == (["A", "B", "C"], ["e1", "e2"])
    assert graph.shortest_path("A", "C", cutoff=2.9) is None


# --------------------------------------------------- franjas multibanda

def test_bands_consecutivas_sin_huecos_e_ids_secuenciales():
    deps = transit_logic.make_departures_bands([
        ("06:00", "07:00", 30),
        ("07:00", "08:00", 20),
    ])
    assert [d["departureTime"] for d in deps] == [
        "06:00:00", "06:30:00", "07:00:00", "07:20:00", "07:40:00"]
    assert [d["id"] for d in deps] == [f"d{i}" for i in range(1, 6)]
    # La franja es semiabierta: 08:00 no se genera.
    assert "08:00:00" not in [d["departureTime"] for d in deps]


def test_bands_ids_continuan_con_prefijo_y_first_id():
    deps = transit_logic.make_departures_bands(
        [("06:00", "06:30", 10), ("06:30", "06:45", 5)],
        id_prefix="L1_R1_", first_id=7)
    assert [d["id"] for d in deps] == [
        "L1_R1_7", "L1_R1_8", "L1_R1_9", "L1_R1_10", "L1_R1_11",
        "L1_R1_12"]
    assert [d["departureTime"] for d in deps] == [
        "06:00:00", "06:10:00", "06:20:00", "06:30:00", "06:35:00",
        "06:40:00"]


def test_bands_vehicle_auto_genera_un_id_por_salida():
    deps = transit_logic.make_departures_bands(
        [("06:00", "06:20", 10)], id_prefix="L1_R1_",
        vehicle_id_scheme="auto")
    assert [d["vehicleRefId"] for d in deps] == [
        "veh_L1_R1_1", "veh_L1_R1_2"]


def test_bands_vehicle_fijo_es_compatible_con_vehicle_ref():
    deps = transit_logic.make_departures_bands(
        [("06:00", "06:20", 10)], vehicle_id_scheme="v1")
    assert [d["vehicleRefId"] for d in deps] == ["v1", "v1"]
    assert all("vehicleRefId" not in d for d in
               transit_logic.make_departures_bands([("06:00", "06:20", 10)]))


def test_bands_vacias_devuelven_lista_vacia():
    assert transit_logic.make_departures_bands([]) == []


def test_bands_solapadas_son_error_accionable():
    with pytest.raises(transit_logic.TransitLogicError, match="solapes"):
        transit_logic.make_departures_bands([
            ("06:00", "10:00", 10), ("09:00", "11:00", 15)])


def test_bands_retrocedidas_son_error_accionable():
    with pytest.raises(transit_logic.TransitLogicError,
                       match="antes de que termine"):
        transit_logic.make_departures_bands([
            ("10:00", "11:00", 10), ("08:00", "09:00", 10)])


def test_bands_retrocedida_dentro_de_su_franja_es_error():
    with pytest.raises(transit_logic.TransitLogicError, match="duración"):
        transit_logic.make_departures_bands([("08:00", "07:00", 10)])


@pytest.mark.parametrize("bands", [
    [("06:00", 30)],
    [("06:00", "07:00", 10), ("07:00", "08:00")],
    ["0600"],
])
def test_bands_con_forma_invalida_lanzan(bands):
    with pytest.raises(transit_logic.TransitLogicError, match="franja"):
        transit_logic.make_departures_bands(bands)


@pytest.mark.parametrize("headway", [0, -5, "no", float("nan")])
def test_bands_headway_invalido_lanza(headway):
    with pytest.raises(transit_logic.TransitLogicError, match="headway_min"):
        transit_logic.make_departures_bands([("06:00", "07:00", headway)])


def test_bands_first_id_invalido_lanza():
    with pytest.raises(transit_logic.TransitLogicError, match="first_id"):
        transit_logic.make_departures_bands(
            [("06:00", "07:00", 10)], first_id=-1)


# ------------------------------------------------- longitud y geometría

def test_longitud_total_suma_los_length_de_la_ruta():
    links = [_row("a", "n1", "n2", 100.0), _row("x", "n2", "n3", 50.0),
             _row("y", "n3", "n4", 25.5), _row("b", "n4", "n5", 100.0)]
    assert transit_logic.total_route_length(
        links, ["a", "x", "y", "b"]) == pytest.approx(275.5)
    assert transit_logic.total_route_length(links, []) == 0.0


def test_longitud_total_con_mapping_de_tuplas():
    links = {"a": ("n1", "n2", 10.0, 1.0), "b": ("n2", "n3", 20.0, 1.0)}
    assert transit_logic.total_route_length(links, ["a", "b"]) == 30.0


def test_longitud_total_link_ausente_da_error_accionable():
    links = [_row("a", "n1", "n2")]
    with pytest.raises(transit_logic.TransitLogicError, match="'z'"):
        transit_logic.total_route_length(links, ["a", "z"])


def test_longitud_total_sin_length_da_error_accionable():
    links = [{"id": "a", "from": "n1", "to": "n2"}]
    with pytest.raises(transit_logic.TransitLogicError, match="length"):
        transit_logic.total_route_length(links, ["a"])


def test_polilinea_encadena_los_extremos_sin_duplicar():
    links = [_row("a", "n1", "n2"), _row("b", "n2", "n3")]
    nodes = {"n1": (0.0, 0.0), "n2": (10.0, 0.0), "n3": (10.0, 5.0)}
    assert transit_logic.route_polyline(links, ["a", "b"], nodes) == [
        (0.0, 0.0), (10.0, 0.0), (10.0, 5.0)]


def test_polilinea_acepta_nodos_tipo_fila():
    links = [_row("a", "n1", "n2")]
    nodes = {"n1": {"x": 1, "y": 2}, "n2": {"x": 3, "y": 4}}
    assert transit_logic.route_polyline(links, ["a"], nodes) == [(1.0, 2.0),
                                                                 (3.0, 4.0)]


def test_polilinea_sin_geometria_degrada_a_vacio():
    links = [_row("a", "n1", "n2"), _row("b", "n2", "n3")]
    assert transit_logic.route_polyline(links, ["a", "b"], {"n1": (0, 0)}) == []
    assert transit_logic.route_polyline(links, ["z"], {}) == []


def test_bands_vehicle_scheme_vacio_es_error_accionable():
    """'' emitiría vehicleRefId="" (id inexistente): None es "sin refId"."""
    with pytest.raises(transit_logic.TransitLogicError, match="vehicle_id_scheme"):
        transit_logic.make_departures_bands(
            [("06:00", "06:30", 10)], vehicle_id_scheme="")


def test_make_departures_equivale_a_una_banda():
    assert transit_logic.make_departures("06:00", 10, "06:30") == \
        transit_logic.make_departures_bands([("06:00", "06:30", 10)])
