"""R0: export sin edición ⇒ sha256 idénticos para todos los archivos (incl .gz/.zst)."""
import hashlib
import json
import os

from matsimkit import Scenario


def sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def test_r0_scenario_min(tmp_path, fx):
    src = fx / "scenario_min"
    sc = Scenario.load(str(src), crs="EPSG:2154")
    out = tmp_path / "export"
    payload = sc.export(str(out))
    for info in sc.meta.files.values():
        assert sha(str(src / os.path.basename(info.path))) == sha(str(out / os.path.basename(info.path))), info.name
    entry = {e["file"]: e for e in payload["files"]}
    for name in entry:
        assert entry[name]["status"] == "verbatim", name
    assert entry["counts.xml"]["format"] == "counts"


def test_r0_comprimido_gz_zst(tmp_path, fx):
    src = fx / "scenario_min_gz"
    sc = Scenario.load(str(src), crs="EPSG:2154")
    out = tmp_path / "export_gz"
    payload = sc.export(str(out))
    for info in sc.meta.files.values():
        assert sha(info.path) == sha(str(out / os.path.basename(info.path))), info.name
    statuses = {e["file"]: e["status"] for e in payload["files"]}
    assert statuses["population.xml.zst"] == "verbatim"
    assert statuses["network.xml.gz"] == "verbatim"
    # export.json describe verbatim para todo
    ej = json.loads((out / "export.json").read_text())
    assert ej["crs_confirmed"] is True
    assert all(e["status"] == "verbatim" for e in ej["files"])


def test_r0_bytes_identicos_gz_no_recomprime(tmp_path, fx):
    """El passthrough copia bytes: el .gz de salida es bit a bit el del input."""
    src = fx / "scenario_min_gz"
    sc = Scenario.load(str(src), crs="EPSG:2154")
    out = tmp_path / "export_bit"
    sc.export(str(out))
    assert (out / "population.xml.gz").read_bytes() == (src / "population.xml.gz").read_bytes()
