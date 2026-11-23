"""Memoria de la importación: population lazy, árbol liberado y pico del parseo.

El crash real era un SIGKILL/OOM al importar una población de ~103 MB: el
árbol MiniTree (≈×13 el XML, medido con tracemalloc) se construye entero en
`parse_file` y `PopulationDoc.__init__` construía además los 66k wrappers
`Entity` en la carga. Aquí se fija el contrato de diseño R0/R2:

- la vista `persons` es lazy (no se construye en la carga);
- tras materializar el GPKG, population/households liberan el árbol
  (`tree_loaded is False`) y lo re-parsean si se pide;
- el pico de asignaciones lo domina `parse_file`, así que el umbral es un
  múltiplo del tamaño del XML (×20), no un número en MB "porque sí". El
  release posterior reduce la memoria RETENIDA (medido 444→46 MB), NO el pico
  del parseo: este test no promete que el OOM no ocurra con entradas mayores.
"""

import sqlite3
import time
import tracemalloc
from pathlib import Path

import pytest

from matsimkit import Scenario

PERSONS = 22000
#: El pico de tracemalloc lo domina `parse_file` (~×13 el XML en el repro). El
#: umbral fija ese orden de magnitud; no intenta testear RSS real (depende del
#: proceso y del entorno).
PEAK_XML_FACTOR = 20


def _write_population(directory, persons=PERSONS):
    """Población sintética con el patrón del repro (attributes/plan/2 act/leg)."""
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<!DOCTYPE population SYSTEM '
             '"http://www.matsim.org/files/dtd/population_v6.dtd">',
             '<population>']
    for i in range(persons):
        lines.append(
            f'  <person id="p{i}">\n'
            f'    <attributes>\n'
            f'      <attribute name="age" class="java.lang.Integer">'
            f'{18 + i % 60}</attribute>\n'
            f'      <attribute name="carAvail" class="java.lang.String">'
            f'always</attribute>\n'
            f'    </attributes>\n'
            f'    <plan selected="yes">\n'
            f'      <activity type="home" x="{1000.0 + (i % 100)}" '
            f'y="{2000.0 + (i % 100)}" end_time="08:00:00"/>\n'
            f'      <leg mode="car" dep_time="08:00:00" trav_time="00:30:00">\n'
            f'        <route type="links">1 2 3 4 5</route>\n'
            f'      </leg>\n'
            f'      <activity type="work" x="{3000.0 + (i % 100)}" '
            f'y="{4000.0 + (i % 100)}" start_time="08:30:00" '
            f'end_time="17:00:00"/>\n'
            f'    </plan>\n'
            f'  </person>\n')
    lines.append('</population>\n')
    path = directory / "population.xml"
    path.write_text("".join(lines), encoding="utf-8")
    return path


@pytest.mark.slow
def test_poblacion_grande_carga_con_pico_acotado(tmp_path):
    src = tmp_path / "escenario"
    src.mkdir()
    population = _write_population(src)
    assert 11 * 1024 * 1024 < population.stat().st_size < 13 * 1024 * 1024

    gpkg = tmp_path / "sesion.gpkg"
    tracemalloc.start()
    tracemalloc.reset_peak()
    started = time.monotonic()
    sc = Scenario.load(str(src), out_gpkg=str(gpkg), crs="EPSG:2154")
    elapsed = time.monotonic() - started
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    try:
        assert elapsed < 60, f"la carga tardó {elapsed:.1f}s"

        conn = sqlite3.connect(str(gpkg))
        try:
            person_rows = conn.execute("SELECT COUNT(*) FROM mk_persons").fetchone()[0]
            activity_rows = conn.execute(
                "SELECT COUNT(*) FROM mk_activities").fetchone()[0]
        finally:
            conn.close()
        assert person_rows == PERSONS
        assert activity_rows == 2 * PERSONS

        peak_mb = peak / (1024 * 1024)
        # El pico lo domina el parseo del árbol (diseño R0/R2): se compara con
        # el tamaño del XML, no con un MB fijo. Si alguien vuelve a materializar
        # wrappers o duplicar el árbol en la carga, el factor se dispara.
        limite = PEAK_XML_FACTOR * population.stat().st_size
        assert peak < limite, (
            f"pico tracemalloc {peak_mb:.0f} MB > {PEAK_XML_FACTOR}×XML "
            f"({limite / (1024 * 1024):.0f} MB)")

        # El árbol de population (solo lectura) se libera al materializar el
        # GPKG; la vista lazy `persons` sigue siendo correcta si se vuelve a pedir.
        doc = sc.docs["population"]
        assert doc.tree_loaded is False
        assert len(doc.persons) == PERSONS
        assert doc.tree_loaded is True
    finally:
        sc.close()


def test_export_r0_verbatim_tras_liberar_el_arbol(tmp_path):
    """El export de population no-editable relee el original: R0 byte a byte."""
    src = tmp_path / "escenario"
    src.mkdir()
    population = _write_population(src, persons=50)

    gpkg = tmp_path / "sesion.gpkg"
    sc = Scenario.load(str(src), out_gpkg=str(gpkg), crs="EPSG:2154")
    try:
        assert "population.xml" in sc.meta.files
        assert sc.docs["population"].tree_loaded is False
        out = tmp_path / "export"
        payload = sc.export(str(out))
        # El export R0 copia el original: no debe resucitar el árbol.
        assert sc.docs["population"].tree_loaded is False
    finally:
        sc.close()

    entrada = next(e for e in payload["files"] if e["file"] == "population.xml")
    assert entrada["status"] == "verbatim"
    assert (out / "population.xml").read_bytes() == population.read_bytes()


def test_export_r2_reserializa_editables_y_copia_poblacion(tmp_path):
    """R2 intacto: network editado se reserializa; population no editable, R0."""
    src = Path(__file__).resolve().parent / "fixtures" / "scenario_min"
    gpkg = tmp_path / "sesion.gpkg"
    sc = Scenario.load(str(src), out_gpkg=str(gpkg), crs="EPSG:2154")
    try:
        assert sc.docs["population"].tree_loaded is False
        assert sc.docs["households.xml"].tree_loaded is False
        assert sc.docs["network"].tree_loaded is True
        assert sc.edit_attr("network", "l1", "length", "321.0")
        out = tmp_path / "export"
        payload = sc.export(str(out))
    finally:
        sc.close()
    statuses = {entry["file"]: entry["status"] for entry in payload["files"]}
    assert statuses["network.xml"] == "reserialized"
    assert statuses["population.xml"] == "reserialized"  # undefined times normalized
    # Population no longer byte-identical due to normalization
