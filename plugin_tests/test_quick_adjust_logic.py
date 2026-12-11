"""Tests puros de la lógica del Ajuste Rápido v2 (sin PyQGIS).

Cubren las conversiones/avisos y el registro del link en el journal con
``Scenario.edit_session`` sobre un GeoPackage real (fixture ``scenario_min``),
que es la mitad que el dock delega en ``quick_adjust_logic``.
"""

import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
for _path in (REPO / "src", REPO / "plugin"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from matsimkit import Scenario  # noqa: E402
from qgis2matsim import quick_adjust_logic as logic  # noqa: E402

SCENARIO = REPO / "tests" / "fixtures" / "scenario_min"


def _session_gpkg(tmp_path) -> str:
    gpkg = tmp_path / "esc.gpkg"
    Scenario.load(str(SCENARIO), out_gpkg=str(gpkg), crs="EPSG:2154").close()
    return str(gpkg)


def _journal_rows(gpkg):
    conn = sqlite3.connect(gpkg)
    try:
        return conn.execute(
            "SELECT entity_id, after_json FROM mk_journal ORDER BY gid"
        ).fetchall()
    finally:
        conn.close()


def test_quoted_escapa_comilla_y_barra():
    assert logic._quoted("BW-0'1") == "'BW-0''1'"
    assert logic._quoted("a\\b") == "'a\\\\b'"


def test_conversiones_de_velocidad_son_inversas():
    assert logic.kmh_to_ms(72.0) == pytest.approx(20.0)
    assert logic.ms_to_kmh(20.0) == pytest.approx(72.0)
    assert logic.speed_to_layer(72.0, logic.SPEED_UNIT_KMH) == pytest.approx(20.0)
    assert logic.speed_in_unit(20.0, logic.SPEED_UNIT_MS) == pytest.approx(20.0)


def test_normalize_modes_limpia_espacios_y_tokens_vacios():
    assert logic.normalize_modes("car, truck") == "car,truck"
    assert logic.normalize_modes(" car ,, bus ") == "car,bus"
    assert logic.normalize_modes(None) == ""


def test_avisos_de_capacity_permlanes_y_modes():
    assert logic.validate_capacity(0) == [
        "capacidad ≤ 0: el link no admitirá flujo"]
    assert logic.validate_permlanes(-1) == [
        "permlanes ≤ 0: sin carriles el link es inutilizable"]
    # Texto no numérico: aviso descriptivo, no ValueError.
    assert logic.validate_capacity("no-num") == [
        "capacidad no es un número válido: 'no-num'"]
    assert logic.validate_permlanes("dos") == [
        "permlanes no es un número válido: 'dos'"]
    assert logic.validate_modes("") == [
        "modes vacío: el link quedará sin modos asignados"]
    assert logic.validate_modes("car truck") == [
        "modes no admite espacios dentro de un modo"]
    assert logic.validate_modes("car,truck") == []
    assert logic.validation_warnings(1800, 2, "car") == []
    # None = campo no editable; no genera aviso falso.
    assert logic.validation_warnings(None, None, "car") == []


def test_geh_y_formato_del_tipo():
    assert logic.calculate_geh(110.0, 100.0) == pytest.approx(
        (2.0 * 100.0 / 210.0) ** 0.5)
    assert logic.calculate_geh(0.0, 0.0) == 0.0
    assert logic.calculate_geh(None, 10.0) is None
    # Signo opuesto: sin el guard, (5, -5) da división por cero.
    assert logic.calculate_geh(5.0, -5.0) is None
    assert logic.calculate_geh(0.0, 10.0) is None
    assert logic.format_link_type(None) == "—"
    assert logic.format_link_type("primary") == "primary"


@pytest.mark.parametrize(
    "percentage,factor",
    [(1, 100.0), (5, 20.0), (10, 10.0), (25, 4.0), (50, 2.0), (100, 1.0)])
def test_calculate_geh_escala_el_simulado_segun_la_muestra(
        percentage, factor):
    """La muestra escala el simulado ANTES del GEH (×100/%): un crudo de
    80 al 10 % contra un observado de 800 es el mismo link, GEH 0."""
    assert logic.sample_factor(percentage) == pytest.approx(factor)
    assert logic.scaled_simulated_volume(80.0, percentage) == pytest.approx(
        80.0 * factor)
    assert logic.calculate_geh(
        80.0, 80.0 * factor, percentage) == pytest.approx(0.0)
    if factor != 1.0:
        # Sin escalar (100 % por defecto) el mismo par NO casa.
        assert logic.calculate_geh(80.0, 80.0 * factor) > 5.0
    # Sin dato sigue siendo sin dato, con cualquier muestra.
    assert logic.calculate_geh(None, 100.0, percentage) is None


def test_calculate_geh_rechaza_porcentaje_invalido():
    with pytest.raises(ValueError):
        logic.calculate_geh(80.0, 800.0, 0)


def test_pending_link_edits_filtra_al_fid_y_rechaza_topologia():
    class _Field:
        def __init__(self, name):
            self._name = name

        def name(self):
            return self._name

    class _Fields:
        def __init__(self):
            self._names = ("id", "capacity", "permlanes", "modes", "geom")

        def count(self):
            return len(self._names)

        def at(self, index):
            return _Field(self._names[index])

    fields = _Fields()
    changed = {7: {1: 2500.0, 2: 3.0, 3: "car,truck"},
               8: {1: 1.0}}
    assert logic.pending_link_edits(changed, fields, 7, "l1") == ({
        "capacity": "2500", "permlanes": "3", "modes": "car,truck"}, "")
    assert logic.pending_link_edits(changed, fields, 8, "l2") == ({
        "capacity": "1"}, "")
    # Cambiar el id es topología: se rechaza y se devuelve el motivo.
    entries, rejected = logic.pending_link_edits(
        {7: {0: "otro"}}, fields, 7, "l1")
    assert entries == {}
    assert "id" in rejected


def test_buffer_edits_blocker_detecta_otros_links():
    assert logic.buffer_edits_blocker({1: {}}, 1) == ""
    assert "1 link" in logic.buffer_edits_blocker({1: {}, 2: {}}, 1)


def test_register_link_edits_journaliza_capacity_permlanes_y_modes(tmp_path):
    gpkg = _session_gpkg(tmp_path)

    ok, error = logic.register_link_edits(
        gpkg, "l1", {"capacity": "4200", "permlanes": "2",
                     "modes": "car,truck"})
    assert (ok, error) == (True, "")

    scenario = Scenario.edit_session(gpkg)
    try:
        link = scenario.docs["network"].links["l1"]
        assert link.node.get("capacity") == "4200"
        assert link.node.get("permlanes") == "2"
        assert link.node.get("modes") == "car,truck"
    finally:
        scenario.close()

    rows = _journal_rows(gpkg)
    assert [row[0] for row in rows] == ["l1", "l1", "l1"]
    assert "4200" in rows[0][1]


def test_register_link_edits_ignora_atributos_no_editables(tmp_path):
    gpkg = _session_gpkg(tmp_path)

    ok, error = logic.register_link_edits(
        gpkg, "l1", {"id": "otro", "from_id": "n9", "capacity": "3000"})

    assert (ok, error) == (True, "")
    rows = _journal_rows(gpkg)
    assert len(rows) == 1
    assert rows[0][1].count("otro") == 0


def test_register_link_edits_revierte_si_el_link_no_existe(tmp_path):
    gpkg = _session_gpkg(tmp_path)

    ok, error = logic.register_link_edits(
        gpkg, "no-existe", {"capacity": "1234"})

    assert ok is False
    assert "no existe" in error
    assert _journal_rows(gpkg) == []


def test_register_link_edits_sin_cambios_no_toca_el_journal(tmp_path):
    gpkg = _session_gpkg(tmp_path)

    assert logic.register_link_edits(gpkg, "l1", {}) == (True, "")
    assert _journal_rows(gpkg) == []


def test_register_link_edits_gpkg_inexistente_devuelve_error(tmp_path):
    ok, error = logic.register_link_edits(
        str(tmp_path / "falta.gpkg"), "l1", {"capacity": "1"})

    assert ok is False
    assert error
