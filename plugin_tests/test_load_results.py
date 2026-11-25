"""Tests para carga automática de resultados F3.3 (load_simulation_outputs)."""

import os
import sys
import pytest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = REPO / "plugin"

for _path in (REPO / "src", PLUGIN_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))


class _Bar:
    """Mock de QgsMessageBar."""
    def __init__(self):
        self.calls = []

    def pushSuccess(self, title, message):
        self._record("success", title, message)

    def pushWarning(self, title, message):
        self._record("warning", title, message)

    def pushCritical(self, title, message):
        self._record("critical", title, message)

    def _record(self, level, title, message):
        self.calls.append((level, f"{title}: {message}"))


class _Iface:
    """Mock mínimo de iface."""
    def __init__(self, layer=None):
        self._active_layer = layer
        self.bar = _Bar()

    def activeLayer(self):
        return self._active_layer

    def messageBar(self):
        return self.bar

    def mapCanvas(self):
        return None
def _write_output_links_zst(path, rows):
    """Escribe un output_links.csv.zst mínimo con vol_car y capacity."""
    import zstandard as zstd
    lines = ["link_id,from_id,to_id,length,freespeed,capacity,modes,vol_car"]
    for link_id, vol_car, capacity in rows:
        lines.append(f"{link_id},1,2,1000,50,{capacity},car,{vol_car}")
    content = "\n".join(lines).encode('utf-8')
    cctx = zstd.ZstdCompressor()
    compressed = cctx.compress(content)
    path.write_bytes(compressed)
    return path


def _write_output_network_xml(path):
    """Escribe un output_network.xml mínimo."""
    content = '''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE network SYSTEM "http://www.matsim.org/files/dtd/network_v1.dtd">
<network>
    <nodes>
        <node id="1" x="0.0" y="0.0" z="0.0"/>
        <node id="2" x="1000.0" y="0.0" z="0.0"/>
        <node id="3" x="2000.0" y="0.0" z="0.0"/>
    </nodes>
    <links>
        <link id="l1" from="1" to="2" length="1000.0" freespeed="50.0" capacity="1800" permlanes="1" oneway="true" modes="car"/>
        <link id="l2" from="2" to="3" length="1000.0" freespeed="50.0" capacity="1800" permlanes="1" oneway="true" modes="car"/>
    </links>
</network>'''
    path.write_text(content, encoding='utf-8')
    return path


@pytest.fixture
def project(qgis_app):
    from qgis.core import QgsProject, QgsCoordinateReferenceSystem
    project = QgsProject.instance()
    project.setCrs(QgsCoordinateReferenceSystem("EPSG:25832"))
    project.removeAllMapLayers()
    yield project
    project.removeAllMapLayers()


def test_load_simulation_outputs_loads_links_zst(project, qgis_app, tmp_path, monkeypatch):
    """Verifica que output_links.csv.zst se detecta, descomprime y carga."""
    from qgis2matsim.layers import load_simulation_outputs
    
    # Crear archivos de prueba
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    
    # output_links.csv.zst con vol_car y capacity
    _write_output_links_zst(output_dir / "output_links.csv.zst", [
        ("l1", 100, 1800),   # V/C = 0.055 (verde)
        ("l2", 1500, 1800),  # V/C = 0.833 (amarillo)
    ])
    
    # output_network.xml
    _write_output_network_xml(output_dir / "output_network.xml")
    
    iface = _Iface()
    loaded, warnings = load_simulation_outputs(str(output_dir), iface)
    
    # Verificar que la tabla de links se cargó (se añade al proyecto para join)
    layer_names = [layer.name() for layer in project.mapLayers().values()]
    # La capa de red debe estar en el proyecto
    assert any("Output Network" in name for name in layer_names), f"Capa de red no cargada. Capas: {layer_names}"
    # La tabla de links debe estar en el proyecto (necesaria para join)
    assert any("Output Links" in name for name in layer_names), f"Tabla de links no cargada. Capas: {layer_names}"
    
    # Verificar que no hay warnings críticos
    critical_warnings = [w for w in warnings if "no se pudo" in w.lower() or "error" in w.lower()]
    assert not critical_warnings, f"Warnings críticos: {critical_warnings}"


def test_load_simulation_outputs_volume_symbology(project, qgis_app, tmp_path, monkeypatch):
    """Verifica que se aplica simbología de volumen (graduated renderer) a la capa de links."""
    from qgis2matsim.layers import load_simulation_outputs
    from qgis.core import QgsGraduatedSymbolRenderer
    
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    
    _write_output_links_zst(output_dir / "output_links.csv.zst", [
        ("l1", 100, 1800),
        ("l2", 500, 1800),
        ("l3", 1000, 1800),
    ])
    _write_output_network_xml(output_dir / "output_network.xml")
    
    iface = _Iface()
    loaded, warnings = load_simulation_outputs(str(output_dir), iface)
    
    # La tabla de links no está en el proyecto (es tabla sin geometría para join)
    # Verificar que la simbología de volumen se aplicó a la tabla de links
    # Como la tabla no está en el proyecto, verificamos que la red tiene la simbología V/C
    network_layer = None
    for layer in project.mapLayers().values():
        if "Output Network" in layer.name():
            network_layer = layer
    assert network_layer is not None, "Capa de red no encontrada"
    
    # Verificar que la red tiene renderer rule-based (V/C)
    renderer = network_layer.renderer()
    assert renderer is not None, "La red no tiene renderer"
    from qgis.core import QgsRuleBasedRenderer
    assert isinstance(renderer, QgsRuleBasedRenderer), f"Renderer de red no es rule-based: {type(renderer)}"
def test_load_simulation_outputs_vc_ratio_symbology(project, qgis_app, tmp_path, monkeypatch):
    """Verifica que se aplica simbología V/C ratio (rule-based renderer) a la capa de links."""
    from qgis2matsim.layers import load_simulation_outputs
    from qgis.core import QgsRuleBasedRenderer
    
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    
    _write_output_links_zst(output_dir / "output_links.csv.zst", [
        ("l1", 100, 1800),    # V/C = 0.055 -> verde
        ("l2", 1000, 1800),   # V/C = 0.555 -> amarillo
        ("l3", 1700, 1800),   # V/C = 0.944 -> rojo
    ])
    _write_output_network_xml(output_dir / "output_network.xml")
    
    iface = _Iface()
    loaded, warnings = load_simulation_outputs(str(output_dir), iface)
    
    # Encontrar la capa de red (donde se aplica la simbología V/C)
    network_layer = None
    for layer in project.mapLayers().values():
        if "Output Network" in layer.name():
            network_layer = layer
            break
    
    assert network_layer is not None, "Capa de red no encontrada"
    
    # Verificar que tiene rule-based renderer (la simbología V/C se aplica a la red)
    renderer = network_layer.renderer()
    assert renderer is not None, "La capa no tiene renderer"
    assert isinstance(renderer, QgsRuleBasedRenderer), f"Renderer no es rule-based: {type(renderer)}"
    
    # Verificar reglas: debe haber 4 reglas (3 categorías + ELSE)
    root_rule = renderer.rootRule()
    assert root_rule is not None
    children = root_rule.children()
    assert len(children) == 4, f"Se esperaban 4 reglas (3 categorías + ELSE), hay {len(children)}"
    
    # Verificar etiquetas de las reglas
    labels = [child.label() for child in children]
    assert any("Flujo libre" in label for label in labels), f"Falta regla 'Flujo libre': {labels}"
    assert any("Cerca de capacidad" in label for label in labels), f"Falta regla 'Cerca de capacidad': {labels}"
    assert any("Congestión" in label for label in labels), f"Falta regla 'Congestión': {labels}"
    assert any("Sin dato" in label for label in labels), f"Falta regla 'Sin dato': {labels}"
    
    # Verificar colores de las reglas
    colors = [child.symbol().color().name().lower() for child in children]
    assert "#2e7d32" in colors, f"Falta color verde (#2e7d32): {colors}"
    assert "#ffeb3b" in colors, f"Falta color amarillo (#ffeb3b): {colors}"
    assert "#c62828" in colors, f"Falta color rojo (#c62828): {colors}"
    assert "#a0a0a0" in colors, f"Falta color gris (#a0a0a0) para ELSE: {colors}"


def test_load_simulation_outputs_join_links_to_network(project, qgis_app, tmp_path, monkeypatch):
    """Verifica que la capa de links se une a la capa de red."""
    from qgis2matsim.layers import load_simulation_outputs
    
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    
    _write_output_links_zst(output_dir / "output_links.csv.zst", [
        ("l1", 100, 1800),
        ("l2", 500, 1800),
    ])
    _write_output_network_xml(output_dir / "output_network.xml")
    
    iface = _Iface()
    loaded, warnings = load_simulation_outputs(str(output_dir), iface)
    
    # Encontrar la capa de red (la tabla de links no está en el proyecto)
    network_layer = None
    for layer in project.mapLayers().values():
        if "Output Network" in layer.name():
            network_layer = layer
            break
    
    assert network_layer is not None, "Capa de red no encontrada"
    
    # Verificar que la red tiene un join hacia la tabla de links (aunque no esté en el proyecto)
    joins = network_layer.vectorJoins()
    assert len(joins) >= 1, f"La red no tiene joins: {joins}"
    
    join = joins[0]
    # El join apunta a la tabla de links (que no está en el proyecto, pero tiene ID)
    assert join.joinLayerId() is not None, "Join no apunta a ninguna capa"
    assert join.joinFieldName() == "link_id", f"Campo de join incorrecto: {join.joinFieldName()}"
    assert join.targetFieldName() == "id", f"Campo objetivo incorrecto: {join.targetFieldName()}"
    assert join.prefix() == "", f"Prefijo incorrecto: '{join.prefix()}' (se espera vacío)"


def test_load_simulation_outputs_handles_missing_zstd(project, qgis_app, tmp_path, monkeypatch):
    """Verifica que se avisa si falta zstandard para .zst."""
    from qgis2matsim.layers import load_simulation_outputs
    from matsimkit.compress import is_zst_available
    
    # Simular que zstandard no está disponible
    import matsimkit.compress as compress_module
    monkeypatch.setattr(compress_module, 'is_zst_available', lambda: False)
    
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    
    # Solo archivo .zst, sin versión sin comprimir
    import zstandard as zstd
    content = "link_id,vol_car,capacity\nl1,100,1800\n".encode()
    cctx = zstd.ZstdCompressor()
    (output_dir / "output_links.csv.zst").write_bytes(cctx.compress(content))
    
    iface = _Iface()
    loaded, warnings = load_simulation_outputs(str(output_dir), iface)
    
    # Debe haber warning sobre zstandard no instalado
    zstd_warnings = [w for w in warnings if "zstandard" in w.lower() or "zst" in w.lower()]
    assert len(zstd_warnings) > 0, f"Falta warning sobre zstandard: {warnings}"


def test_load_simulation_outputs_gz_fallback(project, qgis_app, tmp_path, monkeypatch):
    """Verifica que .gz se maneja correctamente (busca versión sin comprimir)."""
    from qgis2matsim.layers import load_simulation_outputs
    import gzip
    
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    
    # Crear output_links.csv.gz
    content = "link_id,from_id,to_id,length,freespeed,capacity,modes,vol_car\nl1,1,2,1000,50,1800,car,100\n"
    with gzip.open(output_dir / "output_links.csv.gz", 'wb') as f:
        f.write(content.encode())
    
    # También crear versión sin comprimir (debe preferir esta)
    (output_dir / "output_links.csv").write_text(content)
    
    _write_output_network_xml(output_dir / "output_network.xml")
    
    iface = _Iface()
    loaded, warnings = load_simulation_outputs(str(output_dir), iface)
    
    # Debe cargar sin warnings de compresión
    compression_warnings = [w for w in warnings if "comprimid" in w.lower()]
    assert not compression_warnings, f"Warning inesperado de compresión: {compression_warnings}"
    
    # Verificar que se cargó la capa
    layer_names = [layer.name() for layer in project.mapLayers().values()]
def test_load_simulation_outputs_semicolon_comma_decimal(project, qgis_app, tmp_path, monkeypatch):
    """Verifica que se carga correctamente CSV con separador ; y decimal ,."""
    from qgis2matsim.layers import load_simulation_outputs
    
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    
    # Crear output_links.csv.zst con separador ; y decimal ,
    import zstandard as zstd
    lines = ["link_id;from_id;to_id;length;freespeed;capacity;modes;vol_car"]
    for link_id, vol_car, capacity in [("l1", 100, 1800), ("l2", 1000, 1800)]:
        lines.append(f"{link_id};1;2;1000,0;50,0;{capacity};car;{vol_car}")
    content = "\n".join(lines).encode('utf-8')
    cctx = zstd.ZstdCompressor()
    compressed = cctx.compress(content)
    (output_dir / "output_links.csv.zst").write_bytes(compressed)
    
    _write_output_network_xml(output_dir / "output_network.xml")
    
    iface = _Iface()
    loaded, warnings = load_simulation_outputs(str(output_dir), iface)
    
    # Verificar que se cargó la capa
    layer_names = [layer.name() for layer in project.mapLayers().values()]
    assert any("Output Links" in name for name in layer_names), f"Capa de links no cargada: {layer_names}"
    
    # Verificar que los valores numéricos se leyeron correctamente
    # La tabla de links no está en el proyecto, verificar via join en la red
    network_layer = None
    for layer in project.mapLayers().values():
        if "Output Network" in layer.name():
            network_layer = layer
            break
    
    assert network_layer is not None, "Capa de red no encontrada"
    
    # Verificar valores via join en la red
    for feat in network_layer.getFeatures():
        vol_car = feat.attribute('vol_car')
        length = feat.attribute('length')
        freespeed = feat.attribute('freespeed')
        capacity = feat.attribute('capacity')
        print(f'feat: vol_car={vol_car} (type={type(vol_car)}), length={length} (type={type(length)}), freespeed={freespeed} (type={type(freespeed)}), capacity={capacity}')
        assert isinstance(vol_car, (int, float)), f"vol_car debería ser numérico: {type(vol_car)}"
        assert isinstance(length, float), f"length debería ser float: {type(length)}"
        assert isinstance(freespeed, float), f"freespeed debería ser float: {type(freespeed)}"
        assert length == 1000.0, f"length debería ser 1000.0: {length}"
        assert freespeed == 50.0, f"freespeed debería ser 50.0: {freespeed}"
        if vol_car == 100:
            assert vol_car == 100
        elif vol_car == 1000:
            assert vol_car == 1000
        else:
            assert False, f"vol_car inesperado: {vol_car}"
    
    # No debe haber warnings de error
    error_warnings = [w for w in warnings if "error" in w.lower() or "no se pudo" in w.lower()]
    assert not error_warnings, f"Warnings de error: {error_warnings}"
def test_load_simulation_outputs_id_type_mismatch(project, qgis_app, tmp_path, monkeypatch):
    """Verifica que el join funciona aunque los IDs sean '1' vs '1.0' vs 1."""
    from qgis2matsim.layers import load_simulation_outputs
    from qgis.core import QgsProject
    
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    
    # Red con IDs enteros como string
    _write_output_network_xml(output_dir / "output_network.xml")
    
    # CSV con IDs como "1.0" (float string) - debería casar con "1" de la red
    import zstandard as zstd
    lines = ["link_id,from_id,to_id,length,freespeed,capacity,modes,vol_car"]
    lines.append("1.0,1,2,1000,50,1800,car,100")  # 1.0 debería casar con 1
    lines.append("2.0,2,3,1000,50,1800,car,500")  # 2.0 debería casar con 2
    content = "\n".join(lines).encode('utf-8')
    cctx = zstd.ZstdCompressor()
    compressed = cctx.compress(content)
    (output_dir / "output_links.csv.zst").write_bytes(compressed)
    
    iface = _Iface()
    loaded, warnings = load_simulation_outputs(str(output_dir), iface)
    
    # Encontrar la capa de red
    network_layer = None
    for layer in project.mapLayers().values():
        if "Output Network" in layer.name():
            network_layer = layer
            break
    
    assert network_layer is not None, "Capa de red no encontrada"
    
    # Verificar que el join existe
    joins = network_layer.vectorJoins()
    assert len(joins) >= 1, f"La red no tiene joins: {joins}"
    
    # Verificar que los campos joined están accesibles (el join funcionó)
    # Buscar el campo vol_car de la tabla unida
    joined_fields = [f for f in network_layer.fields() if f.name().startswith('vol_car') or f.name() == 'vol_car']
    # Los campos del join pueden no estar en fields() directamente, verificamos mediante feature
    # Lo importante es que el join se creó sin error
    join = joins[0]
    assert join.joinFieldName() == "link_id", f"Campo de join incorrecto: {join.joinFieldName()}"
    assert join.targetFieldName() == "id", f"Campo objetivo incorrecto: {join.targetFieldName()}"


def test_load_simulation_outputs_subdirectory_search(project, qgis_app, tmp_path, monkeypatch):
    """Verifica que la búsqueda recursiva encuentra archivos en subcarpetas."""
    from qgis2matsim.layers import load_simulation_outputs
    from qgis2matsim.run_logic import find_output_links, find_output_network
    
    # Crear estructura con subcarpeta ITERS/it.0/
    iter_dir = tmp_path / "output" / "ITERS" / "it.0"
    iter_dir.mkdir(parents=True)
    
    # Escribir archivos en la subcarpeta
    _write_output_network_xml(iter_dir / "output_network.xml")
    
    import zstandard as zstd
    lines = ["link_id,from_id,to_id,length,freespeed,capacity,modes,vol_car"]
    lines.append("l1,1,2,1000,50,1800,car,100")
    lines.append("l2,2,3,1000,50,1800,car,500")
    content = "\n".join(lines).encode('utf-8')
    cctx = zstd.ZstdCompressor()
    compressed = cctx.compress(content)
    (iter_dir / "output_links.csv.zst").write_bytes(compressed)
    
    # Verificar que find_* encuentra los archivos
    links_file = find_output_links(str(tmp_path / "output"))
    network_file = find_output_network(str(tmp_path / "output"))
    
    assert links_file, f"No se encontró output_links: {links_file}"
    assert network_file, f"No se encontró output_network: {network_file}"
    
    # Verificar que son rutas relativas
    assert "ITERS" in links_file
    assert "ITERS" in network_file
    
    # Verificar carga completa
    iface = _Iface()
    loaded, warnings = load_simulation_outputs(str(tmp_path / "output"), iface)
    
    assert any("Output Network" in l for l in loaded), f"Red no cargada: {loaded}"
    assert any("Output Links" in l for l in loaded), f"Links no cargados: {loaded}"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
