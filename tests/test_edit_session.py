"""Sesión de edición sobre un GPKG existente (F5.2: `Scenario.edit_session`).

Cubren el ciclo plugin: import → `edit_session` (parse lazy del network +
replay del journal de red) → `edit_attr` journaliza en el mismo GPKG →
`export --gpkg` aplica las ediciones. Las entradas de otros formatos quedan
diferidas (no se pierden: el export las reaplica), y un GPKG ajeno, sin red
registrada o con la red movida da un error accionable.
"""

import shutil

import pytest

from matsimkit import Scenario
from matsimkit.cli import main
from matsimkit.storage import (get_meta, init_gpkg, journal_append,
                               open_gpkg, set_meta)


def _gpkg(tmp_path, fx) -> str:
    """GPKG de sesión importado desde el fixture mínimo."""
    gpkg = tmp_path / "esc.gpkg"
    sc = Scenario.load(str(fx / "scenario_min"), out_gpkg=str(gpkg),
                       crs="EPSG:2154")
    sc.close()
    return str(gpkg)


def test_edit_session_replay_y_export_aplica(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)

    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.journal_report == {"applied": 0, "deferred": 0}
        assert sc.edit_attr("network", "l1", "capacity", "3000")
        sc.conn.commit()
    finally:
        sc.close()

    # una segunda sesión ve el replay de la primera y edita ENCIMA
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.journal_report == {"applied": 1, "deferred": 0}
        assert sc.docs["network"].links["l1"].get("capacity") == "3000"
        assert sc.edit_attr("network", "l1", "capacity", "3500")
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    network = (out / "network.xml").read_text(encoding="utf-8")
    assert 'capacity="3500"' in network
    assert 'capacity="3000"' not in network
    # R2: solo l1 cambió; el resto de links conserva su capacidad
    assert 'id="l2" from="n2" to="n3" length="200.0" freespeed="13.888888888888889" capacity="3600"' in network
    # el resto de atributos del link sobrevive al replay encadenado
    assert 'freespeed="13.888888888888889"' in network


def test_edit_session_defiere_entradas_de_otros_formatos(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    conn = open_gpkg(gpkg)
    journal_append(conn, "edit", "module", "qsim", None,
                   {"name": "endTime", "value": "31:45:00"})
    conn.commit()
    conn.close()

    sc = Scenario.edit_session(gpkg)
    try:
        # la entrada de config no se toca aquí (su doc no está cargado),
        # pero el export la sigue aplicando
        assert sc.journal_report == {"applied": 0, "deferred": 1}
        assert "config" not in sc.docs
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    assert 'value="31:45:00"' in (out / "config.xml").read_text(encoding="utf-8")


def test_edit_session_solo_parsea_el_network(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert list(sc.docs) == ["network"]
        assert sc.gpkg_path == gpkg
        assert sc.conn is not None
    finally:
        sc.close()


def test_edit_session_gpkg_ajeno(tmp_path):
    ajeno = tmp_path / "ajeno.gpkg"
    conn = open_gpkg(str(ajeno)) if ajeno.exists() else None
    if conn is None:  # sqlite crea el archivo al conectar
        import sqlite3

        conn = sqlite3.connect(str(ajeno))
    conn.execute("CREATE TABLE otra (id INTEGER)")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="no es un GeoPackage de matsimkit"):
        Scenario.edit_session(str(ajeno))


def test_edit_session_sin_red_registrada(tmp_path):
    gpkg = tmp_path / "vacio.gpkg"
    conn = init_gpkg(str(gpkg))
    set_meta(conn, "scenario:src", "")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="network"):
        Scenario.edit_session(str(gpkg))


def test_edit_session_red_movida_da_error_accionable(tmp_path, fx):
    escenario = tmp_path / "escenario"
    shutil.copytree(fx / "scenario_min", escenario)
    gpkg = tmp_path / "esc.gpkg"
    sc = Scenario.load(str(escenario), out_gpkg=str(gpkg), crs="EPSG:2154")
    sc.close()
    (escenario / "network.xml").unlink()

    with pytest.raises(ValueError, match="reimporta"):
        Scenario.edit_session(str(gpkg))


def test_edit_session_source_y_meta_del_gpkg(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    conn = open_gpkg(gpkg)
    try:
        assert get_meta(conn, "scenario:src").endswith("scenario_min")
    finally:
        conn.close()
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.src.endswith("scenario_min")
    finally:
        sc.close()
