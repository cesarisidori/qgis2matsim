"""K3: isócronas — tiempos de cruce por modo y alcanzables por presupuesto."""
import math

import pytest

from matsimkit.isochrones import (
    MODE_SPEEDS,
    IsochroneError,
    build_isochrone_graph,
    isochrone_costs,
    isochrone_reachable,
)

LINEAL = [
    ("l1", "A", "B", 600.0, 10.0),
    ("l2", "B", "C", 600.0, 10.0),
]


def test_isochrone_costs_por_modo():
    assert isochrone_costs(("l", "A", "B", 600.0, 10.0), "car") == 60.0
    assert isochrone_costs(("l", "A", "B", 600.0, 0.0), "walk") == pytest.approx(
        600.0 / 1.1)
    assert MODE_SPEEDS["car"] is None


def test_car_freespeed_invalido_devuelve_inf():
    for fs in (0.0, -5.0, float("inf"), float("nan")):
        assert isochrone_costs(("l", "A", "B", 600.0, fs), "car") == math.inf


def test_modo_desconocido_lanza_isochroneerror():
    with pytest.raises(IsochroneError) as err:
        isochrone_costs(("l", "A", "B", 600.0, 10.0), "teleport")
    assert "teleport" in str(err.value)
    assert "bike" in str(err.value) and "walk" in str(err.value)


def test_reachable_lineal_60s():
    assert isochrone_reachable(LINEAL, "A", 60.0) == {"A": 0.0, "B": 60.0}


def test_reachable_lineal_120s():
    assert isochrone_reachable(LINEAL, "A", 120.0) == {
        "A": 0.0, "B": 60.0, "C": 120.0}


def test_reachable_lineal_119s_no_alcanza_c():
    assert isochrone_reachable(LINEAL, "A", 119.0) == {"A": 0.0, "B": 60.0}


def test_reachable_bike_velocidad_fija():
    r = isochrone_reachable(LINEAL, "A", 600.0, mode="bike")
    assert r["A"] == 0.0
    assert r["B"] == pytest.approx(600.0 / 4.2, abs=1e-9)
    assert r["C"] == pytest.approx(1200.0 / 4.2, abs=1e-9)


def test_car_freespeed_cero_excluye_arista():
    links = [("l1", "A", "B", 600.0, 0.0), ("l2", "B", "C", 600.0, 10.0)]
    r = isochrone_reachable(links, "A", 9999.0)
    assert r == {"A": 0.0}  # B inalcanzable, por tanto C también
    g = build_isochrone_graph(links, "car")
    assert g.nodes == {"A", "B", "C"}
    assert g.adj["A"] == []


def test_origen_inexistente_y_modo_desconocido():
    with pytest.raises(IsochroneError) as err:
        isochrone_reachable(LINEAL, "Z", 60.0)
    assert "Z" in str(err.value)
    with pytest.raises(IsochroneError):
        isochrone_reachable(LINEAL, "A", 60.0, mode="submarino")


def test_origen_aislado_entra_con_0():
    # «C» existe en la red (es to-node de l1) pero no tiene aristas salientes:
    # entra con 0.0. Un origen que NO existe en la red es IsochroneError.
    links = [("l1", "B", "C", 600.0, 10.0)]
    assert isochrone_reachable(links, "C", 60.0) == {"C": 0.0}


def test_determinismo():
    a = isochrone_reachable(LINEAL, "A", 120.0)
    b = isochrone_reachable(LINEAL, "A", 120.0)
    assert a == b
    assert list(a) == list(b)


def test_desempate_mismo_coste_tiempo_unico():
    # Dos rutas de coste idéntico A→B (directa y vía C): B entra una sola
    # vez en el dict, con el tiempo mínimo.
    rombo = [
        ("l1", "A", "B", 100.0, 10.0),   # A→B: 10 s
        ("l2", "A", "C", 100.0, 10.0),   # A→C: 10 s
        ("l3", "C", "B", 100.0, 10.0),   # C→B: 10 s
    ]
    r = isochrone_reachable(rombo, "A", 60.0)
    assert r == {"A": 0.0, "B": 10.0, "C": 10.0}
