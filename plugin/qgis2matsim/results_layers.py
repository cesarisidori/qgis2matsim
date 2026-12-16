"""Carga de los resultados de una simulación MATSim como capas de QGIS.

Este módulo orquesta la carga (`prepare_*` + `apply_*` + `load_*`) y crea las
capas; la lectura de CSV/TSV y los temporales de descompresión viven en
`csv_layers`, que se re-exporta aquí para la fachada `layers`.
"""

import gzip
import json
import os
import xml.etree.ElementTree as ET

from qgis.core import (QgsFeature, QgsGeometry, QgsPointXY, QgsProject,
                       QgsVectorLayer)

from . import vc_logic
from .csv_layers import (_FLOAT_TEXT, _INT_TEXT, _TEMP_FILES,  # noqa: F401
                         _TYPE_SAMPLE_ROWS, _coerce_field_value,
                         _create_memory_layer_from_csv, _decompress_to_temp,
                         _infer_field_type, _read_csv_with_detection,
                         _register_temp, _sample_values,
                         cleanup_temp_files)
from .symbology import (_add_vc_ratio_and_los_fields,
                        _apply_vc_ratio_symbology, _apply_volume_symbology,
                        _document_vc_fields)
from .trips_layers import _is_csv_trips, _iter_trip_rows_from_xml, _to_float


def _transfer_volumes_to_network(
        links_by_canon: dict, network_layer, *,
        basis=vc_logic.BASIS_DAILY,
        k_factor=vc_logic.DEFAULT_K_FACTOR,
        flow_capacity_factor=vc_logic.DEFAULT_FLOW_CAPACITY_FACTOR,
        sample_scale=vc_logic.DEFAULT_SAMPLE_SCALE,
        sample_percentage=None,
        capacity_period_s=vc_logic.DEFAULT_CAPACITY_PERIOD_S,
        hourly_volumes: dict | None = None,
        capacity_by_canon: dict | None = None) -> int:
    """Transfiere volúmenes, V/C y LOS a la capa de red (IDs canónicos).

    Usa `vc_logic.vc_ratio`/`los_class`: la MISMA fórmula y los MISMOS
    umbrales que los campos virtuales de la tabla, pero con la escala de
    MATSim. ``hourly_volumes`` (linkstats canonizado) tiene prioridad sobre
    ``row['vol_car']`` y cambia la base a ``hourly``: un volumen por hora no se
    multiplica por ``k_factor``.

    Args:
        links_by_canon: ``{canonical_id: row_dict}`` del ``output_links.csv``.
        network_layer: capa de red (geometría + capacity).
        hourly_volumes: ``{canonical_id: volumen_hora}`` o ``None``.
        capacity_by_canon: capacidad de respaldo si la fila no trae ``capacity``.

    Returns:
        Número de links actualizados (0 si el provider rechaza el commit).
    """
    from qgis.core import QgsField
    from .field_types import FIELD_DOUBLE, FIELD_STRING
    from matsimkit.calibration import canonical_link_id

    field_names = [f.name() for f in network_layer.fields()]
    network_layer.startEditing()
    try:
        if "vol_car" not in field_names:
            field = QgsField("vol_car", FIELD_DOUBLE)
            field.setAlias("Volumen diario simulado (24 h)")
            network_layer.addAttribute(field)
        if "v_c_ratio" not in field_names:
            field = QgsField("v_c_ratio", FIELD_DOUBLE, len=10, prec=4)
            field.setAlias(vc_logic.vc_field_alias(basis, k_factor))
            field.setComment(vc_logic.vc_field_comment(
                basis, k_factor=k_factor,
                flow_capacity_factor=flow_capacity_factor,
                sample_scale=sample_scale, sample_percentage=sample_percentage,
                capacity_period_s=capacity_period_s))
            network_layer.addAttribute(field)
        if "LOS" not in field_names:
            field = QgsField("LOS", FIELD_STRING, len=1)
            field.setAlias(vc_logic.los_field_alias(basis))
            field.setComment("Nivel de servicio HCM A-F calculado con el V/C.")
            network_layer.addAttribute(field)
        if not network_layer.commitChanges():
            network_layer.rollback()
            return 0
    except Exception:  # noqa: BLE001 - un provider sin edición no debe tumbar la carga
        network_layer.rollback()
        return 0

    vol_car_idx = network_layer.fields().indexFromName("vol_car")
    vc_ratio_idx = network_layer.fields().indexFromName("v_c_ratio")
    los_idx = network_layer.fields().indexFromName("LOS")
    id_field = None
    for fname in ("id", "link_id", "link"):
        if network_layer.fields().indexFromName(fname) >= 0:
            id_field = fname
            break
    if not id_field:
        return 0

    capacity_by_canon = capacity_by_canon or {}
    network_layer.startEditing()
    # Agrupar TODAS las escrituras en UN comando de edición: sin el grupo,
    # cada changeAttributeValue encarece el push del undo conforme crece el
    # buffer (cuadrático; 56k links se congela varios minutos en QGIS 3.44).
    network_layer.beginEditCommand("volúmenes y V/C de la red")
    updated = 0
    for feat in network_layer.getFeatures():
        canon = canonical_link_id(feat[id_field])
        if not canon or canon not in links_by_canon:
            continue
        row = links_by_canon[canon]
        daily_volume = row.get("vol_car")
        capacity = row.get("capacity")
        if capacity is None:
            capacity = capacity_by_canon.get(canon)
        if capacity is None and network_layer.fields().indexFromName(
                "capacity") >= 0:
            capacity = feat["capacity"]

        if daily_volume is not None:
            network_layer.changeAttributeValue(
                feat.id(), vol_car_idx, _to_float(daily_volume))

        if hourly_volumes is not None:
            volume = hourly_volumes.get(canon)
        else:
            volume = daily_volume
        ratio = vc_logic.vc_ratio(
            volume, capacity, basis=basis, k_factor=k_factor,
            flow_capacity_factor=flow_capacity_factor,
            sample_scale=sample_scale, sample_percentage=sample_percentage,
            capacity_period_s=capacity_period_s)
        network_layer.changeAttributeValue(feat.id(), vc_ratio_idx, ratio)
        network_layer.changeAttributeValue(
            feat.id(), los_idx, vc_logic.los_class(ratio))
        updated += 1

    network_layer.endEditCommand()
    if not network_layer.commitChanges():
        network_layer.rollback()
        return 0
    _document_vc_fields(
        network_layer, basis=basis, k_factor=k_factor,
        flow_capacity_factor=flow_capacity_factor,
        sample_scale=sample_scale, sample_percentage=sample_percentage,
        capacity_period_s=capacity_period_s)
    return updated


#: Nombres (en minúsculas) con los que MATSim y qgis2matsim declaran el CRS
#: de los DATOS: atributo del root de la red o `global.coordinateSystem`.
_CRS_KEYS = ("coordinatereferencesystem", "coordinatesystem", "crs")


def _normalize_crs_authid(value):
    """``"EPSG:32720"`` (o ``"32720"``/URN mínimo) → ``"EPSG:32720"``.

    ``None`` si el valor no identifica un código EPSG (p. ej. el placeholder
    ``"Atlantis"`` de algunos configs de prueba): un CRS desconocido no debe
    llegar a una capa como ``crs=Atlantis``.
    """
    from matsimkit.model import parse_epsg

    code = parse_epsg(value)
    return f"EPSG:{code}" if code is not None else None


def _crs_from_attributes_elem(attributes):
    """CRS declarado en un ``<attributes>`` de MATSim, como ``EPSG:XXXX``."""
    if attributes is None:
        return None
    elems = getattr(attributes, "elems", None)
    children = elems() if callable(elems) else attributes.findall("attribute")
    for attribute in children:
        name = (attribute.get("name") or "").strip().lower()
        if name not in _CRS_KEYS:
            continue
        authid = _normalize_crs_authid(attribute.text)
        if authid:
            return authid
    return None


def _crs_from_network_root(root):
    """CRS declarado en una red MATSim: atributo del root o ``<attributes>``."""
    if root is None:
        return None
    for name in ("crs", "coordinateSystem", "coordinateReferenceSystem"):
        authid = _normalize_crs_authid(root.get(name))
        if authid:
            return authid
    return _crs_from_attributes_elem(root.find("attributes"))


def _crs_from_network_file(path):
    """CRS del root/``<attributes>`` de una red, sin parsear ``nodes``/``links``."""
    if not path or not os.path.isfile(path):
        return None
    opener = gzip.open if path.lower().endswith(".gz") else open
    try:
        with opener(path, "rb") as handle:
            for event, elem in ET.iterparse(handle, events=("start", "end")):
                if elem.tag == "network":
                    authid = _crs_from_network_root(elem)
                    if authid:
                        return authid
                    if event == "end":
                        return None
                elif elem.tag == "attributes":
                    if event == "end":
                        return _crs_from_attributes_elem(elem)
                elif elem.tag in ("nodes", "links"):
                    # El CRS solo puede estar en el root o su `<attributes>`
                    # inicial; el resto de la red no se lee.
                    return None
    except (OSError, ET.ParseError):
        return None
    return None


def _crs_from_config(config_path):
    """``global.coordinateSystem`` del config de la corrida (vía matsimkit)."""
    if not config_path or not os.path.isfile(config_path):
        return None
    try:
        from matsimkit.io import load_file

        doc = load_file(config_path)
        if getattr(doc, "format", "") != "config":
            return None
        return _normalize_crs_authid(doc.param("global", "coordinateSystem"))
    except Exception:  # noqa: BLE001 - un config roto no impide cargar capas
        return None


def _crs_from_export_json(output_dir):
    """``crs`` del ``export.json`` que matsimkit deja al exportar el escenario."""
    if not output_dir:
        return None
    try:
        with open(os.path.join(output_dir, "export.json"),
                  encoding="utf-8") as handle:
            payload = json.load(handle)
        return _normalize_crs_authid(payload.get("crs"))
    except (OSError, ValueError, AttributeError):
        return None


def _resolve_data_crs(output_dir, network_path=None, config_path=None):
    """``(authid, fuente)`` del CRS DECLARADO por los datos, o ``(None, None)``.

    Prioridad: red de salida (root/``<attributes>``) → ``export.json`` del
    escenario → ``global.coordinateSystem`` del config. Las tres son
    declaraciones del DATO; el CRS del proyecto no participa aquí.
    """
    if output_dir and network_path is None:
        from .run_logic import find_output_network

        name = find_output_network(output_dir)
        if name:
            network_path = os.path.join(output_dir, name)
    authid = _crs_from_network_file(network_path)
    if authid:
        return authid, "network"
    authid = _crs_from_export_json(output_dir)
    if authid:
        return authid, "export.json"
    if config_path is None and output_dir:
        config_path = vc_logic.find_output_config(output_dir)
    authid = _crs_from_config(config_path)
    if authid:
        return authid, "config"
    return None, None


def _simulation_crs(iface=None, output_dir=None):
    """CRS de las capas de resultados: DATO → proyecto → canvas → EPSG:4326.

    ``output_dir`` permite resolver el CRS que declara la propia salida
    (red/``export.json``/config). El CRS del proyecto NO es una inferencia
    válida del dato: solo es el último recurso, y
    `apply_simulation_outputs` avisa en el log cuando se llega a él.
    """
    from qgis.core import QgsCoordinateReferenceSystem, QgsProject

    if output_dir:
        authid, _source = _resolve_data_crs(output_dir)
        if authid:
            return QgsCoordinateReferenceSystem(authid)
    crs = QgsProject.instance().crs()
    if not crs.isValid() and iface is not None:
        canvas = iface.mapCanvas()
        if canvas is not None:
            crs = canvas.mapSettings().destinationCrs()
    if not crs.isValid():
        crs = QgsCoordinateReferenceSystem("EPSG:4326")
    return crs


def _file_key(path):
    """Clave de comparación de rutas (absoluta, symlinks resueltos)."""
    try:
        return os.path.normcase(os.path.realpath(path))
    except OSError:
        return os.path.normcase(os.path.abspath(path))


def _project_network_crs(prepared):
    """CRS de la capa del proyecto que carga el MISMO ``network.xml``.

    Respaldo cuando el archivo no declara CRS: la red ya cargada (p. ej.
    «MATSim links») conserva el CRS real con el que se abrió. No se usa el
    CRS del proyecto a secas, solo una capa cuyo ``source`` apunta al mismo
    archivo de red de esta salida.
    """
    network = prepared.get("network") or {}
    targets = {_file_key(path) for path in
               (network.get("path"), network.get("source")) if path}
    if not targets:
        return None
    for layer in QgsProject.instance().mapLayers().values():
        if not isinstance(layer, QgsVectorLayer) or not layer.isValid():
            continue
        source = (layer.source() or "").split("|", 1)[0]
        if not source or _file_key(source) not in targets:
            continue
        crs = layer.crs()
        if crs.isValid():
            return crs.authid()
    return None


def _trips_layer_from_rows(rows, layer_name, crs_authid):
    """Capa de trips desde filas YA leídas, en lotes de 5000 features.

    Misma construcción que `trips_layers._create_trips_layer_from_xml` (que
    solo puede leer en el hilo que llama) pero sobre las filas que preparó el
    worker: acota el pico de memoria de una salida de trips grande.
    """
    from .trips_layers import (_apply_trips_symbology, _new_trips_layer,
                               _trip_feature)

    layer = _new_trips_layer(layer_name, crs_authid)
    if layer is None:
        return None
    fields = layer.fields()
    provider = layer.dataProvider()
    batch = []
    for row in rows:
        batch.append(_trip_feature(fields, row))
        if len(batch) >= 5000:
            provider.addFeatures(batch)
            batch = []
    if batch:
        provider.addFeatures(batch)
    layer.updateExtents()
    _apply_trips_symbology(layer)
    return layer


def prepare_simulation_outputs(output_dir, crs_authid, *, k_factor=None,
                               peak_hour=None,
                               sample_percentage=None) -> tuple[dict, list[str]]:
    """Lee y parsea los ``output_*`` y devuelve datos PLANOS (sin objetos QGIS).

    Es la mitad pesada de `load_simulation_outputs` y está pensada para el
    hilo de un ``QgsTask``: aquí solo hay I/O de archivos, descompresión a
    temporales y cálculo puro. Ninguna capa se crea ni se registra en el
    proyecto; de eso se encarga `apply_simulation_outputs` en el hilo GUI.

    ``crs_authid`` es el CRS de **último recurso** (proyecto/canvas): si la
    red de salida, el ``export.json`` o el config declaran CRS, ese gana y
    queda en ``prepared["crs_authid"]`` junto con ``prepared["crs_source"]``
    (``"network"``/``"export.json"``/``"config"``/``"fallback"``).

    Returns:
        ``(prepared, avisos)``: dict con filas/tuplas y configuración de la
        corrida (lo consume `apply_simulation_outputs`) y los avisos de lectura.
        ``prepared["temp_files"]`` son los temporales de descompresión de ESTA
        lectura: `apply_simulation_outputs` borra solo esos.
    """
    from .run_logic import (find_output_links, find_output_lz4_network,
                            find_output_network, find_output_trips)
    from matsimkit.calibration import canonical_link_id
    from matsimkit.compress import is_zst_available

    warnings: list[str] = []
    k_factor = (vc_logic.DEFAULT_K_FACTOR if k_factor is None
                else float(k_factor))

    # Config de la corrida: flowCapacityFactor y (si existe) sampleSize.
    config_path = vc_logic.find_output_config(output_dir)
    flow_capacity_factor = vc_logic.read_flow_capacity_factor(config_path)
    config_sample = vc_logic.read_sample_size(config_path)
    sample_scale = vc_logic.DEFAULT_SAMPLE_SCALE
    effective_percentage = vc_logic.DEFAULT_SAMPLE_PERCENTAGE
    if (config_sample is not None and config_sample > 0
            and abs(flow_capacity_factor - 1.0) < 1e-9):
        # La muestra solo se aplica aparte si el config NO la plegó ya en
        # flowCapacityFactor (evita escalar dos veces). El ``sampleSize``
        # del config manda sobre el porcentaje persistido del llamador.
        sample_scale = config_sample
        effective_percentage = config_sample * 100.0
    elif (sample_percentage is not None
            and abs(flow_capacity_factor - 1.0) < 1e-9):
        # Sin muestra en el config: el porcentaje elegido en la UI escala
        # el volumen diario (×100/%) vía la fracción equivalente, igual que
        # ``sampleSize``. Un porcentaje inválido lanza `ValueError`.
        sample_scale = vc_logic.sample_scale_from_percentage(sample_percentage)
        effective_percentage = float(sample_percentage)

    temp_files: list[str] = []
    prepared: dict = {
        "output_dir": output_dir,
        "crs_authid": crs_authid,
        "crs_source": "fallback",
        "k_factor": k_factor,
        "flow_capacity_factor": flow_capacity_factor,
        "sample_scale": sample_scale,
        "sample_percentage": effective_percentage,
        "capacity_period_s": vc_logic.DEFAULT_CAPACITY_PERIOD_S,
        "capacity_by_canon": {},
        "network": None,
        "links": None,
        "trips": None,
        "temp_files": temp_files,
        "warnings": warnings,
    }

    def _use_uncompressed_or_temp(path, name):
        """Ruta legible por Qt/matsimkit y nombre visible, o ``(None, name)``."""
        lowered = name.lower()
        if not lowered.endswith((".gz", ".zst")):
            return path, name
        suffixes = ((".zst",), (".gz",))
        base = name
        for (suffix,) in suffixes:
            if lowered.endswith(suffix):
                base = name[:-len(suffix)]
                break
        sibling = os.path.join(os.path.dirname(path), base)
        if os.path.isfile(sibling):
            return sibling, base
        if lowered.endswith(".zst") and not is_zst_available():
            warnings.append(
                f"Archivo comprimido en .zst ({name}): zstandard no está "
                "instalado. Descomprímalo manualmente.")
            return None, base
        temp_path = _decompress_to_temp(path)
        if temp_path:
            temp_files.append(temp_path)
            return temp_path, os.path.basename(temp_path)
        warnings.append(f"No se pudo descomprimir: {name}")
        return None, base

    # 1. Red de salida: filas planas (id + atributos + extremos), sin capa.
    declared_network_crs = None
    network_file = find_output_network(output_dir)
    if not network_file:
        lz4_network = find_output_lz4_network(output_dir)
        if lz4_network:
            warnings.append(
                f"La red de salida usa compresión lz4 ({lz4_network}): el "
                "plugin solo descomprime .gz/.zst. Cambia compressionType a "
                "gzip en el config o descomprímela a mano.")
    if network_file:
        original_network_file = network_file
        network_path = os.path.join(output_dir, network_file)
        network_path, network_file = _use_uncompressed_or_temp(
            network_path, network_file)
        if network_file and network_path:
            try:
                from matsimkit.io import load_file
                doc = load_file(network_path)
                declared_network_crs = _crs_from_network_root(doc.root)
                if (getattr(doc, "format", "") == "network"
                        and doc.links and doc.nodes):
                    links_elem = doc.root.find("links")
                    if links_elem is not None:
                        prepared["capacity_period_s"] = \
                            vc_logic.capacity_period_seconds(
                                links_elem.get("capperiod"))
                    node_coords = {}
                    for node_id, entity in doc.nodes.items():
                        n = entity.node
                        node_coords[node_id] = (float(n.get('x', 0)),
                                                float(n.get('y', 0)))
                    links = []
                    for link_id, entity in doc.links.items():
                        l = entity.node
                        from_id = l.get('from', '')
                        to_id = l.get('to', '')
                        if from_id not in node_coords or to_id not in node_coords:
                            continue
                        capacity = float(l.get('capacity', 0) or 0)
                        canon = canonical_link_id(link_id)
                        if canon:
                            prepared["capacity_by_canon"][canon] = capacity
                        links.append((
                            link_id,
                            capacity,
                            float(l.get('freespeed', 0)),
                            float(l.get('length', 0)),
                            int(float(l.get('permlanes', 1))),
                            l.get('modes', ''),
                            from_id,
                            to_id,
                            node_coords[from_id],
                            node_coords[to_id],
                        ))
                    if links:
                        prepared["network"] = {
                            "name": original_network_file,
                            "file": network_file,
                            "path": os.path.abspath(network_path),
                            "source": os.path.abspath(
                                os.path.join(output_dir,
                                             original_network_file)),
                            "links": links,
                        }
                    else:
                        warnings.append(
                            "La red no tiene links con geometría válida: "
                            f"{network_file}")
                elif getattr(doc, "format", "") == "network":
                    warnings.append(
                        "La red de salida no tiene links/nodos (¿corrida sin "
                        "agentes?): " + network_file)
                else:
                    warnings.append(
                        "El archivo no es una red MATSim válida: "
                        f"{network_file}")
            except Exception as e:
                warnings.append(
                    f"No se pudo cargar la red: {network_file} ({e})")

    # El CRS de las capas es el que declara el DATO: red → export.json →
    # config. El `crs_authid` que llega de la GUI (proyecto/canvas) solo vale
    # si ninguna de las tres fuentes lo declara; el aviso y el log se emiten
    # en `apply_simulation_outputs`, donde se conoce el último respaldo
    # (una capa del proyecto sobre la misma red).
    data_crs, crs_source = declared_network_crs, "network"
    if not data_crs:
        data_crs = _crs_from_export_json(output_dir)
        crs_source = "export.json" if data_crs else None
    if not data_crs:
        data_crs = _crs_from_config(config_path)
        crs_source = "config" if data_crs else None
    if data_crs:
        prepared["crs_authid"] = data_crs
        prepared["crs_source"] = crs_source

    # 2. Volúmenes de links: CSV/TSV + linkstats (si hay).
    links_file = find_output_links(output_dir)
    if links_file:
        original_links_file = links_file
        links_path, links_file = _use_uncompressed_or_temp(
            os.path.join(output_dir, links_file), links_file)
        if links_file and links_path:
            try:
                rows, fieldnames = _read_csv_with_detection(links_path)

                links_by_canon = {}
                links_id_field = None
                for fname in ('link', 'link_id'):
                    if fname in fieldnames:
                        links_id_field = fname
                        break
                if not links_id_field:
                    warnings.append(
                        "No se encontró campo 'link' ni 'link_id' en el CSV "
                        "de links")
                else:
                    for row in rows:
                        canon = canonical_link_id(row[links_id_field])
                        if canon:
                            links_by_canon[canon] = row

                # Fuente horaria preferente: linkstats de la iteración más alta.
                hourly_volumes = None
                selected_hour = None
                linkstats = vc_logic.find_linkstats(output_dir)
                if linkstats:
                    try:
                        from matsimkit.calibration import read_link_volumes
                        volumes = read_link_volumes(linkstats)
                        hour_map, selected_hour = vc_logic.volumes_for_hour(
                            volumes.hourly, peak_hour)
                        hourly_volumes = {
                            canon: volume
                            for link_id, volume in hour_map.items()
                            if (canon := canonical_link_id(link_id))}
                        if not hourly_volumes:
                            hourly_volumes = None
                    except Exception as exc:  # noqa: BLE001 - cae a diario
                        warnings.append(
                            f"No se pudo leer linkstats para el V/C horario "
                            f"({os.path.basename(linkstats)}): {exc}")

                prepared["links"] = {
                    "name": original_links_file,
                    "rows": rows,
                    "fieldnames": fieldnames,
                    "links_by_canon": links_by_canon,
                    "hourly_volumes": hourly_volumes,
                    "selected_hour": selected_hour,
                    "basis": (vc_logic.BASIS_HOURLY if hourly_volumes
                              else vc_logic.BASIS_DAILY),
                }
            except Exception as e:
                warnings.append(
                    f"No se pudo cargar volúmenes de links: "
                    f"{original_links_file} ({e})")

    # 3. Trips (CSV/TSV; XML solo como respaldo, en streaming).
    trips_file = find_output_trips(output_dir)
    if trips_file:
        original_trips_file = trips_file
        trips_path, trips_file = _use_uncompressed_or_temp(
            os.path.join(output_dir, trips_file), trips_file)
        if trips_file and trips_path:
            try:
                if _is_csv_trips(trips_path):
                    rows, fieldnames = _read_csv_with_detection(trips_path)
                    if fieldnames:
                        prepared["trips"] = {"name": original_trips_file,
                                             "rows": rows}
                else:
                    prepared["trips"] = {
                        "name": original_trips_file,
                        "rows": list(_iter_trip_rows_from_xml(trips_path)),
                    }
                if prepared["trips"] is None:
                    warnings.append(
                        f"No se pudo cargar trips: {original_trips_file}")
            except Exception as e:  # noqa: BLE001 - un trips roto no tumba el resto
                warnings.append(
                    f"No se pudo cargar trips: {original_trips_file} ({e})")

    return prepared, warnings


def apply_simulation_outputs(prepared, iface=None) -> tuple[list[str], list[str]]:
    """Crea las capas de `prepare_simulation_outputs` en el hilo GUI.

    Único punto que construye ``QgsVectorLayer``, aplica simbología y registra
    capas en el proyecto: se ejecuta desde ``taskCompleted`` (o desde la ruta
    síncrona `load_simulation_outputs`), nunca desde ``QgsTask.run``. Al
    terminar borra solo los temporales de descompresión de ese ``prepared``.
    """
    loaded: list[str] = []
    warnings = list(prepared.get("warnings") or [])
    network_layer = None
    k_factor = prepared["k_factor"]
    crs_authid = prepared["crs_authid"]
    if prepared.get("crs_source") == "fallback":
        # Último respaldo antes del aviso: una capa del proyecto que ya carga
        # ESTA misma red trae el CRS real con el que se abrió.
        project_authid = _project_network_crs(prepared)
        if project_authid:
            crs_authid = project_authid
        else:
            from qgis.core import Qgis, QgsMessageLog

            message = (
                "CRS de los resultados no declarado por los datos "
                "(red/config/export.json); se usa el CRS del proyecto "
                f"{crs_authid}. No se infiere el CRS del dato.")
            warnings.append(message)
            QgsMessageLog.logMessage(message, "QGIS2MATSim", Qgis.Warning)
    flow_capacity_factor = prepared["flow_capacity_factor"]
    sample_scale = prepared["sample_scale"]
    sample_percentage = prepared.get("sample_percentage")
    capacity_period_s = prepared["capacity_period_s"]
    capacity_by_canon = prepared["capacity_by_canon"]

    # 1. Red de salida
    net = prepared.get("network")
    if net:
        layer = QgsVectorLayer(
            f'LineString?crs={crs_authid}'
            '&field=id:string(20)'
            '&field=capacity:double'
            '&field=freespeed:double'
            '&field=length:double'
            '&field=permlanes:integer'
            '&field=modes:string(50)'
            '&field=from_id:string(20)'
            '&field=to_id:string(20)'
            '&field=vol_car:double'
            '&field=v_c_ratio:double'
            '&field=LOS:string(1)',
            "Resultados",
            "memory"
        )
        if layer.isValid():
            provider = layer.dataProvider()
            features = []
            for (link_id, capacity, freespeed, length, permlanes, modes,
                 from_id, to_id, start, end) in net["links"]:
                feat = QgsFeature(layer.fields())
                feat.setAttributes([
                    link_id,
                    capacity,
                    freespeed,
                    length,
                    permlanes,
                    modes,
                    from_id,
                    to_id,
                    0.0,  # vol_car placeholder
                    0.0,  # v_c_ratio placeholder
                    '',   # LOS placeholder
                ])
                feat.setGeometry(QgsGeometry.fromPolylineXY(
                    [QgsPointXY(*start), QgsPointXY(*end)]))
                features.append(feat)
            if features:
                provider.addFeatures(features)
                layer.updateExtents()
                QgsProject.instance().addMapLayer(layer)
                network_layer = layer
                loaded.append(f"Resultados ({net['name']})")
                if iface:
                    iface.messageBar().pushSuccess(
                        "QGIS2MATSim",
                        f"Cargada red de resultados: {net['name']}")
            else:
                warnings.append(
                    f"La red no tiene links con geometría válida: "
                    f"{net['file']}")
        else:
            warnings.append(
                f"No se pudo crear capa de memoria para la red: {net['file']}")

    # 2. Volúmenes de links
    links = prepared.get("links")
    if links:
        rows = links["rows"]
        fieldnames = links["fieldnames"]
        original_links_file = links["name"]
        layer = _create_memory_layer_from_csv(
            rows, fieldnames,
            f"MATSim Output Links ({original_links_file})"
        )
        if layer is not None and layer.isValid():
            QgsProject.instance().addMapLayer(layer)
            loaded.append(f"Output Links (table): {original_links_file}")
            if iface:
                iface.messageBar().pushSuccess(
                    "QGIS2MATSim",
                    f"Cargados volúmenes de links: {original_links_file}")
            _apply_volume_symbology(layer)

            # Tabla: siempre volumen diario -> V/C de hora pico estimada.
            _add_vc_ratio_and_los_fields(
                layer, basis=vc_logic.BASIS_DAILY,
                k_factor=k_factor,
                flow_capacity_factor=flow_capacity_factor,
                sample_scale=sample_scale, sample_percentage=sample_percentage,
                capacity_period_s=capacity_period_s)

            if network_layer:
                _transfer_volumes_to_network(
                    links["links_by_canon"], network_layer,
                    basis=links["basis"], k_factor=k_factor,
                    flow_capacity_factor=flow_capacity_factor,
                    sample_scale=sample_scale,
                    sample_percentage=sample_percentage,
                    capacity_period_s=capacity_period_s,
                    hourly_volumes=links["hourly_volumes"],
                    capacity_by_canon=capacity_by_canon)
                _apply_vc_ratio_symbology(network_layer)
                if links["hourly_volumes"] is not None:
                    if iface:
                        iface.messageBar().pushSuccess(
                            "QGIS2MATSim",
                            "V/C de hora simulada "
                            f"(hora {links['selected_hour']})")
                elif iface:
                    iface.messageBar().pushSuccess(
                        "QGIS2MATSim",
                        f"V/C de hora pico estimada (k={k_factor:.3g})")
        else:
            warnings.append(
                f"No se pudo crear capa de memoria para volúmenes: "
                f"{original_links_file}")

    # 3. Trips
    trips = prepared.get("trips")
    if trips:
        original_trips_file = trips["name"]
        try:
            layer = _trips_layer_from_rows(
                trips["rows"],
                f"MATSim Output Trips ({original_trips_file})",
                crs_authid)
            if layer is not None and layer.isValid():
                QgsProject.instance().addMapLayer(layer)
                loaded.append(f"Output Trips: {original_trips_file}")
                if iface:
                    iface.messageBar().pushSuccess(
                        "QGIS2MATSim",
                        f"Cargados trips: {original_trips_file}")
            else:
                warnings.append(
                    f"No se pudo cargar trips: {original_trips_file}")
        except Exception as e:  # noqa: BLE001 - un trips roto no tumba el resto
            warnings.append(
                f"No se pudo cargar trips: {original_trips_file} ({e})")

    # Los datos ya están en capas de memoria: se borran SOLO los temporales de
    # esta preparación, para no pisar una carga concurrente (las rutas se
    # exponen en `prepared["temp_files"]`; el atexit global queda de red).
    cleanup_temp_files(prepared.get("temp_files", []))

    if not loaded:
        warnings.append(
            "No se encontraron archivos de salida de MATSim en el directorio")

    return loaded, warnings


def load_simulation_outputs(output_dir, iface=None, *, k_factor=None,
                            peak_hour=None) -> tuple[list[str], list[str]]:
    """Carga los resultados de una simulación MATSim como capas en QGIS.

    Busca y carga (en este orden, si existen):
    1. ``output_network.xml*`` → capa vectorial de red (QgsVectorLayer)
    2. ``output_links.csv*`` → capa vectorial de volúmenes (QgsVectorLayer, joinable a la red)
    3. ``output_trips.csv*`` (o ``.xml*`` si solo hay XML) → capa de líneas OD

    Ruta síncrona para tests/llamadas directas: `prepare_simulation_outputs`
    (lectura) + `apply_simulation_outputs` (capas). El plugin usa las dos
    mitades por separado dentro de un ``QgsTask``.

    Returns:
        ``(cargadas, avisos)``: nombres de capas cargadas y mensajes de aviso.
    """
    if not output_dir or not os.path.isdir(output_dir):
        return [], ["Directorio de salida no existe o no es válido"]
    prepared, _warnings = prepare_simulation_outputs(
        output_dir, _simulation_crs(iface, output_dir).authid(),
        k_factor=k_factor, peak_hour=peak_hour)
    return apply_simulation_outputs(prepared, iface)
