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


def _write_output_network_xml(path, crs=None, coordinates=None):
    """Escribe un output_network.xml mínimo.

    ``crs`` se declara como lo hace MATSim/qgis2matsim, en
    ``<attributes><attribute name="coordinateReferenceSystem">``.
    ``coordinates`` permite usar coordenadas reales (p. ej. UTM 20S) para que
    el CRS declarado sea coherente con la geometría del fixture.
    """
    if coordinates is None:
        coordinates = ((0.0, 0.0), (1000.0, 0.0), (2000.0, 0.0))
    attributes = ""
    if crs:
        attributes = f"""
    <attributes>
        <attribute name="coordinateReferenceSystem" class="java.lang.String">{crs}</attribute>
    </attributes>"""
    nodes = "\n".join(
        f'        <node id="{index}" x="{x}" y="{y}" z="0.0"/>'
        for index, (x, y) in enumerate(coordinates, start=1))
    content = f'''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE network SYSTEM "http://www.matsim.org/files/dtd/network_v1.dtd">
<network>{attributes}
    <nodes>
{nodes}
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
    
    # Verificar que la red se cargó
    layer_names = [layer.name() for layer in project.mapLayers().values()]
    # La capa de red debe estar en el proyecto (ahora se llama "Resultados")
    assert any("Resultados" in name for name in layer_names), f"Capa de red no cargada. Capas: {layer_names}"
    # La tabla de links se mantiene en el proyecto (necesaria para el join dinámico)
    assert any("Output Links" in name for name in layer_names), f"Tabla de links debería estar en el proyecto para el join. Capas: {layer_names}"
    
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
        if "Resultados" in layer.name():
            network_layer = layer
    assert network_layer is not None, "Capa de red no encontrada"
    
    # Verificar que la red tiene renderer rule-based (V/C)
    renderer = network_layer.renderer()
    assert renderer is not None, "La red no tiene renderer"
    from qgis.core import QgsRuleBasedRenderer
    assert isinstance(renderer, QgsRuleBasedRenderer), f"Renderer de red no es rule-based: {type(renderer)}"
def test_load_simulation_outputs_vc_ratio_symbology(project, qgis_app, tmp_path, monkeypatch):
    """Verifica que se aplica simbología V/C ratio (rule-based renderer) a la capa de links.
    
    Este test verifica la simbología antigua (3 clases). Para la nueva clasificación HCM LOS
    ver test_load_simulation_outputs_hcm_los_symbology.
    """
    from qgis2matsim.layers import load_simulation_outputs
    from qgis.core import QgsRuleBasedRenderer
    
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    
    _write_output_links_zst(output_dir / "output_links.csv.zst", [
        ("l1", 100, 1800),    # V/C = 0.055 -> LOS A (verde oscuro)
        ("l2", 1000, 1800),   # V/C = 0.555 -> LOS B (verde)
        ("l3", 1700, 1800),   # V/C = 0.944 -> LOS E (rojo)
    ])
    _write_output_network_xml(output_dir / "output_network.xml")
    
    iface = _Iface()
    loaded, warnings = load_simulation_outputs(str(output_dir), iface)
    
    # Encontrar la capa de red (donde se aplica la simbología V/C)
    network_layer = None
    for layer in project.mapLayers().values():
        if "Resultados" in layer.name():
            network_layer = layer
            break
    
    assert network_layer is not None, "Capa de red no encontrada"
    
    # Verificar que tiene rule-based renderer (la simbología V/C se aplica a la red)
    renderer = network_layer.renderer()
    assert renderer is not None, "La capa no tiene renderer"
    assert isinstance(renderer, QgsRuleBasedRenderer), f"Renderer no es rule-based: {type(renderer)}"
    
    # Verificar reglas: debe haber 7 reglas (6 HCM LOS + ELSE)
    root_rule = renderer.rootRule()
    assert root_rule is not None
    children = root_rule.children()
    assert len(children) == 7, f"Se esperaban 7 reglas (6 HCM LOS + ELSE), hay {len(children)}"
    
    # Verificar etiquetas de las reglas (deben contener LOS A-F)
    labels = [child.label() for child in children]
    for los_letter in ['A', 'B', 'C', 'D', 'E', 'F']:
        assert any(f"LOS {los_letter}" in label for label in labels), f"Falta regla LOS {los_letter}: {labels}"
    assert any("Sin dato" in label for label in labels), f"Falta regla 'Sin dato': {labels}"
    
    # Verificar colores HCM
    colors = [child.symbol().color().name().lower() for child in children]
    assert "#1b5e20" in colors, f"Falta color verde oscuro LOS A (#1b5e20): {colors}"
    assert "#4caf50" in colors, f"Falta color verde LOS B (#4caf50): {colors}"
    assert "#ffeb3b" in colors, f"Falta color amarillo LOS C (#ffeb3b): {colors}"
    assert "#ff9800" in colors, f"Falta color naranja LOS D (#ff9800): {colors}"
    assert "#e53935" in colors, f"Falta color rojo LOS E (#e53935): {colors}"
    assert "#b71c1c" in colors, f"Falta color rojo oscuro LOS F (#b71c1c): {colors}"
    assert "#a0a0a0" in colors, f"Falta color gris ELSE (#a0a0a0): {colors}"


def test_load_simulation_outputs_join_links_to_network(project, qgis_app, tmp_path, monkeypatch):
    """Verifica que los datos de la capa de links se unen a la capa de red.
    
    Nota: La tabla de links se elimina después del join, por lo que el join
    nativo de QGIS no persiste, pero los campos se transfieren a la capa de red.
    """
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
        if "Resultados" in layer.name():
            network_layer = layer
            break
    
    assert network_layer is not None, "Capa de red no encontrada"
    
    # Verificar que la red tiene los campos transferidos del join
    field_names = [f.name() for f in network_layer.fields()]
    assert 'vol_car' in field_names, f"Falta campo vol_car en red: {field_names}"
    assert 'v_c_ratio' in field_names, f"Falta campo v_c_ratio en red: {field_names}"
    assert 'LOS' in field_names, f"Falta campo LOS en red: {field_names}"
    
    # Verificar valores transferidos
    features = list(network_layer.getFeatures())
    assert len(features) == 2, f"Se esperaban 2 features, hay {len(features)}"
    
    values = {}
    for feat in features:
        link_id = feat['id']
        values[link_id] = {
            'vol_car': feat['vol_car'],
            'v_c_ratio': feat['v_c_ratio'],
            'LOS': feat['LOS'],
        }
    
    assert abs(values['l1']['vol_car'] - 100) < 0.001
    assert abs(values['l2']['vol_car'] - 500) < 0.001
    # vol_car es DIARIO: V/C = (vol_car * k=0.1) / capacity_horaria.
    assert abs(values['l1']['v_c_ratio'] - (100 * 0.1) / 1800) < 0.0001
    assert abs(values['l2']['v_c_ratio'] - (500 * 0.1) / 1800) < 0.0001
    assert values['l1']['LOS'] == 'A'
    assert values['l2']['LOS'] == 'A'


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
    
    # Verificar que se cargó la capa de red
    layer_names = [layer.name() for layer in project.mapLayers().values()]
    assert any("Resultados" in name for name in layer_names), f"Capa de red no cargada: {layer_names}"
    # La tabla de links se mantiene en el proyecto (necesaria para el join dinámico)
    assert any("Output Links" in name for name in layer_names), f"Tabla de links debería estar en el proyecto para el join: {layer_names}"
    
    # Verificar que los valores numéricos se leyeron correctamente
    # La tabla de links no está en el proyecto, verificar via join en la red
    network_layer = None
    for layer in project.mapLayers().values():
        if "Resultados" in layer.name():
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
    
    # Red con IDs enteros como string (1, 2)
    # Crear XML personalizado con IDs 1 y 2
    import xml.etree.ElementTree as ET
    network_content = '''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE network SYSTEM "http://www.matsim.org/files/dtd/network_v1.dtd">
<network>
    <nodes>
        <node id="1" x="0.0" y="0.0" z="0.0"/>
        <node id="2" x="1000.0" y="0.0" z="0.0"/>
        <node id="3" x="2000.0" y="0.0" z="0.0"/>
    </nodes>
    <links>
        <link id="1" from="1" to="2" length="1000.0" freespeed="50.0" capacity="1800" permlanes="1" oneway="true" modes="car"/>
        <link id="2" from="2" to="3" length="1000.0" freespeed="50.0" capacity="1800" permlanes="1" oneway="true" modes="car"/>
    </links>
</network>'''
    (output_dir / "output_network.xml").write_text(network_content, encoding='utf-8')
    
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
        if "Resultados" in layer.name():
            network_layer = layer
            break
    
    assert network_layer is not None, "Capa de red no encontrada"
    
    # Verificar que la red tiene los campos transferidos (join funcionó)
    field_names = [f.name() for f in network_layer.fields()]
    assert 'vol_car' in field_names, f"Falta campo vol_car en red: {field_names}"
    
    # Verificar valores transferidos
    features = list(network_layer.getFeatures())
    assert len(features) == 2, f"Se esperaban 2 features, hay {len(features)}"
    
    values = {}
    for feat in features:
        link_id = feat['id']
        values[link_id] = feat['vol_car']
    
    assert values.get('1') == 100, f"ID '1' no tiene vol_car=100: {values}"
    assert values.get('2') == 500, f"ID '2' no tiene vol_car=500: {values}"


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
    
    assert any("Resultados" in l for l in loaded), f"Red no cargada: {loaded}"
    assert any("Output Links" in l for l in loaded), f"Links no cargados: {loaded}"


def test_load_simulation_outputs_vc_ratio_field(project, qgis_app, tmp_path, monkeypatch):
    """Verifica que la capa de red (tras el join) tiene el campo v_c_ratio calculado."""
    from qgis2matsim.layers import load_simulation_outputs
    
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    
    _write_output_links_zst(output_dir / "output_links.csv.zst", [
        ("l1", 3600, 1800),    # (3600*0.1)/1800 = 0.20
        ("l2", 10000, 1800),   # (10000*0.1)/1800 = 0.5556
    ])
    _write_output_network_xml(output_dir / "output_network.xml")
    
    iface = _Iface()
    loaded, warnings = load_simulation_outputs(str(output_dir), iface)
    
    # Encontrar la capa de red (con el join)
    network_layer = None
    for layer in project.mapLayers().values():
        if "Resultados" in layer.name():
            network_layer = layer
            break
    
    assert network_layer is not None, "Capa de red no encontrada"
    
    # Verificar que tiene el campo v_c_ratio (viene del join)
    field_names = [f.name() for f in network_layer.fields()]
    assert 'v_c_ratio' in field_names, f"Falta campo v_c_ratio en capa de red: {field_names}"
    
    # Verificar valores de v_c_ratio
    features = list(network_layer.getFeatures())
    assert len(features) == 2, f"Se esperaban 2 features, hay {len(features)}"
    
    vc_ratios = {}
    for feat in features:
        link_id = feat['id']
        vc = feat['v_c_ratio']
        vc_ratios[link_id] = vc
    
    assert abs(vc_ratios['l1'] - 0.2) < 0.001, f"l1 V/C incorrecto: {vc_ratios['l1']}"
    assert abs(vc_ratios['l2'] - 0.5556) < 0.001, f"l2 V/C incorrecto: {vc_ratios['l2']}"


def test_load_simulation_outputs_los_field(project, qgis_app, tmp_path, monkeypatch):
    """Verifica que la capa de red (tras el join) tiene el campo LOS con clasificación HCM."""
    from qgis2matsim.layers import load_simulation_outputs
    import xml.etree.ElementTree as ET
    
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    
    # vol_car DIARIO con k=0.1: (vol*0.1)/1800 da el V/C de hora pico.
    _write_output_links_zst(output_dir / "output_links.csv.zst", [
        ("l1", 3600, 1800),     # V/C = 0.20 -> LOS A
        ("l2", 9000, 1800),     # V/C = 0.50 -> LOS B
        ("l3", 11700, 1800),    # V/C = 0.65 -> LOS C
        ("l4", 14400, 1800),    # V/C = 0.80 -> LOS D
        ("l5", 17100, 1800),    # V/C = 0.95 -> LOS E
        ("l6", 21600, 1800),    # V/C = 1.20 -> LOS F
    ])
    
    # Crear XML personalizado con 6 links (l1 a l6)
    network_content = '''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE network SYSTEM "http://www.matsim.org/files/dtd/network_v1.dtd">
<network>
    <nodes>
        <node id="1" x="0.0" y="0.0" z="0.0"/>
        <node id="2" x="1000.0" y="0.0" z="0.0"/>
        <node id="3" x="2000.0" y="0.0" z="0.0"/>
        <node id="4" x="3000.0" y="0.0" z="0.0"/>
        <node id="5" x="4000.0" y="0.0" z="0.0"/>
        <node id="6" x="5000.0" y="0.0" z="0.0"/>
        <node id="7" x="6000.0" y="0.0" z="0.0"/>
    </nodes>
    <links>
        <link id="l1" from="1" to="2" length="1000.0" freespeed="50.0" capacity="1800" permlanes="1" oneway="true" modes="car"/>
        <link id="l2" from="2" to="3" length="1000.0" freespeed="50.0" capacity="1800" permlanes="1" oneway="true" modes="car"/>
        <link id="l3" from="3" to="4" length="1000.0" freespeed="50.0" capacity="1800" permlanes="1" oneway="true" modes="car"/>
        <link id="l4" from="4" to="5" length="1000.0" freespeed="50.0" capacity="1800" permlanes="1" oneway="true" modes="car"/>
        <link id="l5" from="5" to="6" length="1000.0" freespeed="50.0" capacity="1800" permlanes="1" oneway="true" modes="car"/>
        <link id="l6" from="6" to="7" length="1000.0" freespeed="50.0" capacity="1800" permlanes="1" oneway="true" modes="car"/>
    </links>
</network>'''
    (output_dir / "output_network.xml").write_text(network_content, encoding='utf-8')
    
    iface = _Iface()
    loaded, warnings = load_simulation_outputs(str(output_dir), iface)
    
    # Encontrar la capa de red (con el join)
    network_layer = None
    for layer in project.mapLayers().values():
        if "Resultados" in layer.name():
            network_layer = layer
            break
    
    assert network_layer is not None, "Capa de red no encontrada"
    
    # Verificar que tiene el campo LOS (viene del join)
    field_names = [f.name() for f in network_layer.fields()]
    assert 'LOS' in field_names, f"Falta campo LOS en capa de red: {field_names}"
    
    # Verificar valores de LOS
    features = list(network_layer.getFeatures())
    assert len(features) == 6, f"Se esperaban 6 features, hay {len(features)}"
    
    los_values = {}
    for feat in features:
        link_id = feat['id']
        los = feat['LOS']
        los_values[link_id] = los
    
    assert los_values['l1'] == 'A', f"l1 LOS incorrecto: {los_values['l1']}"
    assert los_values['l2'] == 'B', f"l2 LOS incorrecto: {los_values['l2']}"
    assert los_values['l3'] == 'C', f"l3 LOS incorrecto: {los_values['l3']}"
    assert los_values['l4'] == 'D', f"l4 LOS incorrecto: {los_values['l4']}"
    assert los_values['l5'] == 'E', f"l5 LOS incorrecto: {los_values['l5']}"
    assert los_values['l6'] == 'F', f"l6 LOS incorrecto: {los_values['l6']}"


def test_load_simulation_outputs_hcm_los_symbology(project, qgis_app, tmp_path, monkeypatch):
    """Verifica que la simbología V/C usa clasificación HCM LOS (6 clases + ELSE)."""
    from qgis2matsim.layers import load_simulation_outputs
    from qgis.core import QgsRuleBasedRenderer
    
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    
    _write_output_links_zst(output_dir / "output_links.csv.zst", [
        ("l1", 100, 1800),    # LOS A
        ("l2", 800, 1800),    # LOS B
        ("l3", 1200, 1800),   # LOS C
        ("l4", 1500, 1800),   # LOS D
        ("l5", 1700, 1800),   # LOS E
        ("l6", 2000, 1800),   # LOS F
    ])
    _write_output_network_xml(output_dir / "output_network.xml")
    
    iface = _Iface()
    loaded, warnings = load_simulation_outputs(str(output_dir), iface)
    
    # Encontrar la capa de red
    network_layer = None
    for layer in project.mapLayers().values():
        if "Resultados" in layer.name():
            network_layer = layer
            break
    
    assert network_layer is not None, "Capa de red no encontrada"
    
    # Verificar que tiene rule-based renderer
    renderer = network_layer.renderer()
    assert renderer is not None, "La capa no tiene renderer"
    assert isinstance(renderer, QgsRuleBasedRenderer), f"Renderer no es rule-based: {type(renderer)}"
    
    # Verificar que tiene 7 reglas (6 LOS + ELSE)
    root_rule = renderer.rootRule()
    assert root_rule is not None
    children = root_rule.children()
    assert len(children) == 7, f"Se esperaban 7 reglas (6 LOS + ELSE), hay {len(children)}"
    
    # Verificar etiquetas de las reglas (deben contener LOS A-F)
    labels = [child.label() for child in children]
    for los_letter in ['A', 'B', 'C', 'D', 'E', 'F']:
        assert any(f"LOS {los_letter}" in label for label in labels), f"Falta regla LOS {los_letter}: {labels}"
    assert any("Sin dato" in label for label in labels), f"Falta regla 'Sin dato': {labels}"
    
    # Verificar colores HCM
    colors = [child.symbol().color().name().lower() for child in children]
    assert "#1b5e20" in colors, f"Falta color verde oscuro LOS A (#1b5e20): {colors}"
    assert "#4caf50" in colors, f"Falta color verde LOS B (#4caf50): {colors}"
    assert "#ffeb3b" in colors, f"Falta color amarillo LOS C (#ffeb3b): {colors}"
    assert "#ff9800" in colors, f"Falta color naranja LOS D (#ff9800): {colors}"
    assert "#e53935" in colors, f"Falta color rojo LOS E (#e53935): {colors}"
    assert "#b71c1c" in colors, f"Falta color rojo oscuro LOS F (#b71c1c): {colors}"
    assert "#a0a0a0" in colors, f"Falta color gris ELSE (#a0a0a0): {colors}"


def test_load_simulation_outputs_no_duplicate_layers(project, qgis_app, tmp_path, monkeypatch):
    """Verifica que no quedan capas duplicadas vacías después de cargar."""
    from qgis2matsim.layers import load_simulation_outputs
    
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    
    _write_output_links_zst(output_dir / "output_links.csv.zst", [
        ("l1", 100, 1800),
        ("l2", 1000, 1800),
    ])
    _write_output_network_xml(output_dir / "output_network.xml")
    
    iface = _Iface()
    loaded, warnings = load_simulation_outputs(str(output_dir), iface)
    
    # Contar capas "MATSim Output Links"
    links_layers = []
    for layer in project.mapLayers().values():
        if layer.name().startswith("MATSim Output Links"):
            links_layers.append(layer)
    
    # Debe haber exactamente 1 capa de links (la tabla con v_c_ratio y LOS, mantenida para el join)
    assert len(links_layers) == 1, f"Se esperaba 1 capa 'MATSim Output Links' (tabla mantenida para join), hay {len(links_layers)}: {[l.name() for l in links_layers]}"
    
    # Verificar que la capa tiene v_c_ratio y LOS
    layer = links_layers[0]
    field_names = [f.name() for f in layer.fields()]
    assert 'v_c_ratio' in field_names, f"Falta campo v_c_ratio: {field_names}"
    assert 'LOS' in field_names, f"Falta campo LOS: {field_names}"
    assert layer.featureCount() > 0, "La capa de links no debe estar vacía"
    
    # Verificar que la capa de red tiene v_c_ratio y LOS (vienen del join)
    network_layer = None
    for layer in project.mapLayers().values():
        if "Resultados" in layer.name():
            network_layer = layer
            break
    
    assert network_layer is not None, "Capa de red no encontrada"
    field_names = [f.name() for f in network_layer.fields()]
    assert 'v_c_ratio' in field_names, f"Falta campo v_c_ratio en capa de red: {field_names}"
    assert 'LOS' in field_names, f"Falta campo LOS en capa de red: {field_names}"
    assert network_layer.featureCount() > 0, "La capa de red no debe estar vacía"

def test_load_simulation_outputs_flow_capacity_factor_scales_vc(
        project, qgis_app, tmp_path):
    """flowCapacityFactor del config escala la capacidad efectiva (y el LOS).

    Con k=0.1: (10000*0.1)/(1800*0.5) = 1.11 -> F. Además el V/C materializado
    de la red y el virtual de la tabla deben coincidir (misma fuente).
    """
    from qgis2matsim.layers import load_simulation_outputs

    output_dir = tmp_path / "output"
    output_dir.mkdir()
    _write_output_links_zst(output_dir / "output_links.csv.zst", [
        ("l1", 10000, 1800),
    ])
    _write_output_network_xml(output_dir / "output_network.xml")
    (output_dir / "output_config.xml").write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <module name="qsim">
    <param name="flowCapacityFactor" value="0.5"/>
  </module>
</config>""", encoding="utf-8")

    iface = _Iface()
    loaded, warnings = load_simulation_outputs(str(output_dir), iface)

    network_layer = next((layer for layer in project.mapLayers().values()
                          if "Resultados" in layer.name()), None)
    assert network_layer is not None, "Capa de red no encontrada"
    feature = next(f for f in network_layer.getFeatures() if f["id"] == "l1")
    assert feature["v_c_ratio"] == pytest.approx(
        10000 * 0.1 / (1800 * 0.5), rel=1e-4)
    assert feature["LOS"] == "F"
    assert network_layer.customProperty("qgis2matsim/vc_basis") == "daily"
    index = network_layer.fields().indexFromName("v_c_ratio")
    assert "pico estimada" in network_layer.fields().at(index).alias()

    links_layer = next((layer for layer in project.mapLayers().values()
                        if layer.name().startswith("MATSim Output Links")),
                       None)
    assert links_layer is not None
    table = next(f for f in links_layer.getFeatures() if f["link_id"] == "l1")
    assert table["v_c_ratio"] == pytest.approx(feature["v_c_ratio"], rel=1e-4)
    assert table["LOS"] == feature["LOS"]
    assert "pico estimada" in links_layer.fields().at(
        links_layer.fields().indexFromName("v_c_ratio")).alias()

    error_warnings = [w for w in warnings if "no se pudo" in w.lower()]
    assert not error_warnings, f"Warnings de error: {error_warnings}"


def test_load_simulation_outputs_prefers_hourly_linkstats(
        project, qgis_app, tmp_path):
    """Con linkstats, el V/C de la red es horario (directo), no diario*k."""
    from qgis2matsim.layers import load_simulation_outputs

    output_dir = tmp_path / "output"
    output_dir.mkdir()
    _write_output_links_zst(output_dir / "output_links.csv.zst", [
        ("l1", 10000, 1800),
    ])
    _write_output_network_xml(output_dir / "output_network.xml")
    iter_dir = output_dir / "ITERS" / "it.3"
    iter_dir.mkdir(parents=True)
    (iter_dir / "3.linkstats.txt").write_text(
        "LINK\tORIG_ID\tDEST_ID\tHRS0-1avg\tHRS1-2avg\tHRS0-24avg\n"
        "l1\t1\t2\t900\t100\t1000\n",
        encoding="utf-8")

    iface = _Iface()
    loaded, warnings = load_simulation_outputs(
        str(output_dir), iface, peak_hour=1)

    network_layer = next((layer for layer in project.mapLayers().values()
                          if "Resultados" in layer.name()), None)
    assert network_layer is not None, "Capa de red no encontrada"
    feature = next(f for f in network_layer.getFeatures() if f["id"] == "l1")
    assert feature["v_c_ratio"] == pytest.approx(900 / 1800)
    assert feature["LOS"] == "B"
    assert feature["vol_car"] == pytest.approx(10000)
    assert network_layer.customProperty("qgis2matsim/vc_basis") == "hourly"
    index = network_layer.fields().indexFromName("v_c_ratio")
    assert "simulada" in network_layer.fields().at(index).alias()

    error_warnings = [w for w in warnings if "no se pudo" in w.lower()]
    assert not error_warnings, f"Warnings de error: {error_warnings}"


def test_find_output_trips_prefiere_csv(tmp_path):
    """TRIPS_OUTPUT_SUFFIXES descubre CSV (comprimido o no) antes que XML."""
    from qgis2matsim.run_logic import find_output_trips

    (tmp_path / "output_trips.xml").write_text("<trips/>", encoding="utf-8")
    (tmp_path / "output_trips.csv.zst").write_bytes(b"")
    assert find_output_trips(str(tmp_path)) == "output_trips.csv.zst"

    (tmp_path / "output_trips.csv.zst").unlink()
    (tmp_path / "output_trips.csv").write_text(
        "person;trip_id\n1;1_1\n", encoding="utf-8")
    assert find_output_trips(str(tmp_path)) == "output_trips.csv"


def test_load_simulation_outputs_trips_csv(project, qgis_app, tmp_path):
    """output_trips.csv se descubre y carga como capa OD con atributos."""
    from qgis2matsim.layers import load_simulation_outputs

    output_dir = tmp_path / "output"
    output_dir.mkdir()
    (output_dir / "output_trips.csv").write_text(
        "person;trip_number;trip_id;dep_time;trav_time;wait_time;"
        "traveled_distance;euclidean_distance;main_mode;"
        "longest_distance_mode;modes;start_activity_type;"
        "end_activity_type;start_x;start_y;end_x;end_y\n"
        "1;1;1_1;06:00:00;00:10:00;00:00:00;38000;1000;car;walk;"
        "walk-car-walk;h;w;0.0;0.0;1000.0;0.0\n",
        encoding="utf-8")

    iface = _Iface()
    loaded, warnings = load_simulation_outputs(str(output_dir), iface)

    trips_layer = next((layer for layer in project.mapLayers().values()
                        if layer.name().startswith("MATSim Output Trips")),
                       None)
    assert trips_layer is not None, f"Trips no cargados: {loaded}"
    field_names = [field.name() for field in trips_layer.fields()]
    for required in ("person", "dep_time", "trav_time", "main_mode",
                     "longest_distance_mode", "traveled_distance"):
        assert required in field_names, f"Falta campo {required}: {field_names}"

    feature = next(trips_layer.getFeatures())
    assert feature["person"] == "1"
    assert feature["dep_time"] == "06:00:00"
    assert feature["trav_time"] == "00:10:00"
    assert feature["main_mode"] == "car"
    assert feature["longest_distance_mode"] == "walk"
    assert feature["traveled_distance"] == pytest.approx(38000)
    assert feature.geometry() is not None
    assert feature.geometry().length() == pytest.approx(1000.0)
    assert "Output Trips" in " ".join(loaded)
    error_warnings = [w for w in warnings if "no se pudo" in w.lower()]
    assert not error_warnings, f"Warnings de error: {error_warnings}"


def test_load_simulation_outputs_trips_xml_streaming(project, qgis_app, tmp_path):
    """Si solo hay output_trips.xml se parsea en streaming, no con OGR."""
    from qgis2matsim.layers import load_simulation_outputs

    output_dir = tmp_path / "output"
    output_dir.mkdir()
    (output_dir / "output_trips.xml").write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<trips>
  <person id="7">
    <trip id="7_1" dep_time="07:30:00" trav_time="00:05:00">
      <attributes>
        <attribute name="longest_distance_mode" class="java.lang.String">car</attribute>
        <attribute name="traveled_distance" class="java.lang.String">2500</attribute>
      </attributes>
      <act type="h" x="0.0" y="0.0"/>
      <act type="w" x="2500.0" y="0.0"/>
    </trip>
  </person>
</trips>""", encoding="utf-8")

    iface = _Iface()
    loaded, warnings = load_simulation_outputs(str(output_dir), iface)

    trips_layer = next((layer for layer in project.mapLayers().values()
                        if layer.name().startswith("MATSim Output Trips")),
                       None)
    assert trips_layer is not None, f"Trips XML no cargados: {loaded}"
    feature = next(trips_layer.getFeatures())
    assert feature["person"] == "7"
    assert feature["dep_time"] == "07:30:00"
    assert feature["main_mode"] == "car"
    assert feature["traveled_distance"] == pytest.approx(2500)
    error_warnings = [w for w in warnings if "no se pudo" in w.lower()]
    assert not error_warnings, f"Warnings de error: {error_warnings}"


def test_create_memory_layer_from_csv_none_geometry_and_sample_types(
        qgis_app):
    """Tabla sin geometría y tipos inferidos sobre una muestra, no rows[0]."""
    from qgis2matsim.layers import _create_memory_layer_from_csv
    from qgis.core import QgsWkbTypes

    rows = [
        {"codigo": "", "valor": "", "nombre": "primero"},
        {"codigo": "5", "valor": "1.5", "nombre": "segundo"},
        {"codigo": "7", "valor": "2", "nombre": "tercero"},
    ]
    layer = _create_memory_layer_from_csv(
        rows, ["codigo", "valor", "nombre"], "Tabla sin geometria")
    assert layer is not None and layer.isValid()
    assert layer.wkbType() == QgsWkbTypes.NoGeometry
    assert layer.featureCount() == 3

    types = {field.name(): field.typeName().lower()
             for field in layer.fields()}
    assert "int" in types["codigo"]
    assert "double" in types["valor"]
    assert "string" in types["nombre"]

    feature = list(layer.getFeatures())[1]
    assert feature["codigo"] == 5
    assert feature["valor"] == pytest.approx(1.5)


def test_decompress_to_temp_is_registered_and_cleaned(qgis_app, tmp_path):
    """Los temporales de descompresión se borran al terminar la carga."""
    import gzip

    from qgis2matsim.layers import _decompress_to_temp, cleanup_temp_files

    compressed = tmp_path / "output_links.csv.gz"
    with gzip.open(compressed, "wb") as handle:
        handle.write(b"link_id,vol_car\nl1,100\n")

    temp_path = _decompress_to_temp(str(compressed))
    assert temp_path and os.path.isfile(temp_path)
    assert temp_path.endswith(".csv")
    removed = cleanup_temp_files([temp_path])
    assert removed == 1
    assert not os.path.exists(temp_path)


def test_decompress_to_temp_no_duplica_extension(qgis_app, tmp_path):
    """`output_network.xml.gz` descomprime a `…_output_network.xml`, no a
    `…xml.xml`: el nombre duplicado confundió el aviso de carga real
    (rosario_test 2026-12-16)."""
    import gzip

    from qgis2matsim.layers import _decompress_to_temp, cleanup_temp_files

    temp_paths = []
    for name, content in (
            ("output_network.xml.gz", b"<network/>"),
            ("output_trips.csv.gz", b"a,b\n1,2\n"),
            ("output_plans.xml.zst", b"<population/>")):
        path = tmp_path / name
        if name.endswith(".zst"):
            pytest.importorskip("zstandard")
            import zstandard
            path.write_bytes(zstandard.compress(content))
        else:
            with gzip.open(path, "wb") as handle:
                handle.write(content)
        temp_path = _decompress_to_temp(str(path))
        assert temp_path and os.path.isfile(temp_path), name
        base = os.path.basename(temp_path)
        assert not base.endswith(".xml.xml"), (name, base)
        assert not base.endswith(".csv.csv"), (name, base)
        assert base.endswith(".xml" if ".xml" in name else ".csv"), base
        temp_paths.append(temp_path)
    assert cleanup_temp_files(temp_paths) == len(temp_paths)


#: Nodos reales en EPSG:32720 (UTM 20S, Montevideo) como los de la salida
#: capturada: easting 702 516-726 207, northing 6 337 938-6 365 716.
_UTM20S_NODES = ((702516.0, 6337938.0), (705000.0, 6340000.0),
                 (726207.0, 6365716.0))


def _write_trips_csv(path, nodes):
    """Escribe un output_trips.csv mínimo con coordenadas de ``nodes``."""
    (start_x, start_y), _mid, (end_x, end_y) = nodes
    path.write_text(
        "person;trip_number;trip_id;dep_time;trav_time;wait_time;"
        "traveled_distance;euclidean_distance;main_mode;"
        "longest_distance_mode;modes;start_activity_type;"
        "end_activity_type;start_x;start_y;end_x;end_y\n"
        f"1;1;1_1;06:00:00;00:10:00;00:00:00;38000;1000;car;walk;"
        f"walk-car-walk;h;w;{start_x};{start_y};{end_x};{end_y}\n",
        encoding="utf-8")
    return path


def test_results_layers_use_network_crs_not_project_crs(
        project, qgis_app, tmp_path):
    """La red declara EPSG:32720 (UTM 20S): red y trips usan 32720, no el proyecto."""
    from qgis2matsim.layers import load_simulation_outputs

    output_dir = tmp_path / "output"
    output_dir.mkdir()
    _write_output_network_xml(output_dir / "output_network.xml",
                              crs="EPSG:32720", coordinates=_UTM20S_NODES)
    _write_trips_csv(output_dir / "output_trips.csv", _UTM20S_NODES)

    loaded, warnings = load_simulation_outputs(str(output_dir), _Iface())

    assert project.crs().authid() == "EPSG:25832"  # fixture: distinto del dato
    network_layer = next(layer for layer in project.mapLayers().values()
                         if "Resultados" in layer.name())
    trips_layer = next(layer for layer in project.mapLayers().values()
                       if layer.name().startswith("MATSim Output Trips"))
    assert network_layer.crs().authid() == "EPSG:32720"
    assert trips_layer.crs().authid() == "EPSG:32720"
    # Simbología por main_mode: rule-based con ELSE «otros modos» y ancho
    # data-defined por traveled_distance.
    renderer = trips_layer.renderer()
    labels = [rule.label() for rule in renderer.rootRule().children()]
    assert "car" in labels and "pt" in labels and "otros modos" in labels
    car_rule = next(rule for rule in renderer.rootRule().children()
                    if rule.label() == "car")
    from qgis.core import QgsSymbolLayer
    dd = car_rule.symbol().symbolLayer(0).dataDefinedProperties()
    width_property = dd.property(QgsSymbolLayer.Property.StrokeWidth)
    assert width_property.expressionString().startswith("(0.1 + 2.1")
    first_point = next(network_layer.getFeatures()).geometry().asPolyline()[0]
    assert first_point.x() == pytest.approx(702516.0)  # UTM 20S, no lon/lat
    assert not [w for w in warnings
                if "CRS de los resultados no declarado" in w]


def test_results_layers_fallback_to_project_crs_with_warning(
        project, qgis_app, tmp_path):
    """Red sin CRS declarado: cae al CRS del proyecto y lo avisa."""
    from qgis2matsim.layers import load_simulation_outputs

    output_dir = tmp_path / "output"
    output_dir.mkdir()
    _write_output_network_xml(output_dir / "output_network.xml")

    _loaded, warnings = load_simulation_outputs(str(output_dir), _Iface())

    network_layer = next(layer for layer in project.mapLayers().values()
                         if "Resultados" in layer.name())
    assert network_layer.crs().authid() == "EPSG:25832"
    assert any("CRS de los resultados no declarado por los datos" in warning
               for warning in warnings), warnings


def test_prepare_transports_data_crs_from_network(qgis_app, tmp_path):
    """El worker resuelve el CRS del DATO y lo transporta en ``prepared``."""
    from qgis2matsim.results_layers import prepare_simulation_outputs

    output_dir = tmp_path / "output"
    output_dir.mkdir()
    _write_output_network_xml(output_dir / "output_network.xml",
                              crs="EPSG:32720", coordinates=_UTM20S_NODES)

    prepared, _warnings = prepare_simulation_outputs(
        str(output_dir), "EPSG:25832")

    assert prepared["crs_authid"] == "EPSG:32720"
    assert prepared["crs_source"] == "network"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
