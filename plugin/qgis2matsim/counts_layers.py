"""Capas QGIS de conteos y calibración: puntos, join, persistencia y renderer.

`counts_logic.py` decide QUÉ pintar (puro y testeable sin QGIS); este módulo
construye las capas, las persiste como GeoPackage, une el GEH a la red y
aplica/restaura la simbología.

Decisiones F4 (revisadas tras la auditoría):

- **Persistencia**: una capa `memory` no sobrevive a reabrir el proyecto y el
  renderer sí (quedaría todo gris). La tabla de calibración y la de conteos se
  escriben como GeoPackage (`qgis2matsim_calibracion.gpkg` /
  `qgis2matsim_conteos.gpkg`) y se cargan desde ahí; el join a la capa de red
  se guarda en el proyecto. Si no se puede escribir, se conserva la capa de
  memoria y el plugin avisa.
- **Join**: `QgsVectorLayerJoinInfo` con prefijo vacío para que el renderer
  referencie ``"geh"``. El campo ``link_id`` de la tabla se crea con el tipo
  del campo de id de la red (string/integer/int8/double) y, tras `addJoin`, se
  verifica que al menos una feature resuelve ``"geh"``; si no, se quita el join
  y se devuelve fallo (nunca «éxito» con todo gris).
- **Simbología**: el renderer previo se guarda como estilo con nombre en
  `layer.styleManager()` (``qgis2matsim_prev``) y se marca la capa con
  ``qgis2matsim_geh_style``; «Restaurar simbología» lo recupera.
- Reglas por expresión con `coalesce("geh", "geh_max_hora")`: un conteo
  parcial con fuente horaria se pinta por su peor hora.
"""

import os

from qgis.core import (NULL, QgsCoordinateReferenceSystem,
                       QgsCoordinateTransform, QgsFeature,
                       QgsFeatureRequest, QgsGeometry, QgsPointXY, QgsProject,
                       QgsRectangle, QgsRuleBasedRenderer, QgsSpatialIndex,
                       QgsSymbol, QgsVectorFileWriter, QgsVectorLayer,
                       QgsVectorLayerJoinInfo, QgsWkbTypes)
from qgis.PyQt.QtGui import QColor

try:  # dentro del paquete del plugin
    from .counts_logic import (CalibrationWorkError, canonical_link_id,
                               counts_link_field, detect_counts_schema,
                               geh_map_tip_expression)
except ImportError:  # pruebas: módulo suelto con el directorio del plugin en sys.path
    from counts_logic import (CalibrationWorkError, canonical_link_id,
                              counts_link_field, detect_counts_schema,
                              geh_map_tip_expression)

#: Umbrales estándar del GEH, espejo de `matsimkit.calibration` (el plugin
#: arranca aunque matsimkit no esté instalado; los tests comprueban la igualdad).
GEH_GOOD = 5.0
GEH_ACCEPTABLE = 10.0

#: Nombres estables de las capas persistidas (se reemplazan en cada ejecución).
COUNTS_LAYER_NAME = "Conteos"
GEH_LAYER_NAME = "Calibración GEH"

#: Estilos del style manager: el original guardado, el del GEH (dedicado, para
#: no escribir nunca en el original) y el estilo normal que queda tras
#: restaurar (así recalibrar no destruye la captura original).
PREV_STYLE_NAME = "qgis2matsim_prev"
GEH_STYLE_NAME = "qgis2matsim_geh"
RESTORED_STYLE_NAME = "qgis2matsim_restored"
GEH_STYLE_PROPERTY = "qgis2matsim_geh_style"

#: Campos del punto de conteo: id de link, volumen observado, hora y modo
#: (0 = total diario; con CSV horario es la hora de la fila, 1..24). El modo
#: (``networkMode`` de counts_v2) queda vacío en fuentes sin modo.
COUNTS_FIELDS = (
    ("link_id", "string(80)"),
    ("volumen_observado", "double"),
    ("hora", "integer"),
    ("modo", "string(20)"),
)

#: Campos de la tabla de calibración que se une a la red.
GEH_FIELDS = (
    ("link_id", "string(80)"),
    ("observado", "double"),
    ("modelado", "double"),
    ("geh", "double"),
    ("geh_max_hora", "double"),
    ("modo", "string(20)"),
)

#: Campos de la red que pueden contener el id del link (mk_links usa ``id``).
NETWORK_ID_FIELDS = ("id", "link_id", "link")

#: Evidencia de que una capa es la red MATSim, no cualquier capa con ``id``.
NETWORK_EVIDENCE_FIELDS = ("capacity", "freespeed", "from_id", "to_id")

#: Nombres de capa que se prefieren al buscar la red si la activa no sirve.
NETWORK_NAME_HINTS = ("matsim links", "mk_links", "links")

#: Expresión del valor a pintar: GEH diario o, si no hay, peor GEH horario.
GEH_VALUE_EXPRESSION = 'coalesce("geh", "geh_max_hora")'

#: Reglas del mapa de calor (expresión QGIS, color). Umbrales estándar UK.
GEH_RULES = (
    (f"GEH < {GEH_GOOD:g} (bueno)",
     f'{GEH_VALUE_EXPRESSION} IS NOT NULL AND {GEH_VALUE_EXPRESSION} < {GEH_GOOD:g}',
     "#238b45"),
    (f"{GEH_GOOD:g} ≤ GEH < {GEH_ACCEPTABLE:g} (revisar)",
     f'{GEH_VALUE_EXPRESSION} >= {GEH_GOOD:g} AND '
     f'{GEH_VALUE_EXPRESSION} < {GEH_ACCEPTABLE:g}', "#f0c419"),
    (f"GEH ≥ {GEH_ACCEPTABLE:g} (malo)",
     f'{GEH_VALUE_EXPRESSION} >= {GEH_ACCEPTABLE:g}', "#cb181d"),
)

#: Regla ELSE: link sin GEH calculado (sin conteo o sin volumen simulado).
NO_DATA_LABEL = "Sin dato"
NO_DATA_COLOR = "#a0a0a0"

#: Tolerancia por defecto del snapping de estaciones a la red, en unidades del
#: CRS de la red (metros en los CRS proyectados habituales, p. ej. EPSG:32720).
SNAP_TOLERANCE_M = 25.0


# ------------------------------------------------------------------ red


def is_network_layer(layer) -> bool:
    """True si la capa es de líneas y tiene un campo de id de link."""
    if not isinstance(layer, QgsVectorLayer) or not layer.isValid():
        return False
    if QgsWkbTypes.geometryType(layer.wkbType()) != QgsWkbTypes.LineGeometry:
        return False
    return network_id_field(layer) is not None


def network_id_field(layer) -> str | None:
    """Nombre del primer campo de id de link que exista en la capa."""
    if not isinstance(layer, QgsVectorLayer):
        return None
    names = layer.fields().names()
    for candidate in NETWORK_ID_FIELDS:
        if candidate in names:
            return candidate
    return None


def has_network_evidence(layer) -> bool:
    """True si la capa tiene, además del id, campos propios de ``mk_links``."""
    names = set(layer.fields().names())
    return any(name in names for name in NETWORK_EVIDENCE_FIELDS)


def find_network_layer(iface, project=None, confirm=None):
    """Capa de red y su campo de id.

    Prioridad: capa activa (elección explícita del usuario); después capas del
    proyecto con evidencia de red MATSim (``capacity``/``freespeed``/
    ``from_id``/``to_id``), prefiriendo los nombres «MATSim links»/«mk_links»/
    «links». Una capa que solo tiene un campo ``id`` NO se repinta sin más: se
    pregunta con ``confirm(layer)`` (el plugin pasa un `QMessageBox`; en tests,
    un doble). Sin confirmación se devuelve ``(None, None)``.
    """
    project = project or QgsProject.instance()
    active = iface.activeLayer() if iface is not None else None
    if is_network_layer(active):
        return active, network_id_field(active)
    candidates = [layer for layer in project.mapLayers().values()
                  if is_network_layer(layer)]
    evidenced = [layer for layer in candidates if has_network_evidence(layer)]
    for hint in NETWORK_NAME_HINTS:
        for layer in evidenced:
            if layer.name().strip().lower() == hint:
                return layer, network_id_field(layer)
    for hint in NETWORK_NAME_HINTS:
        for layer in evidenced:
            if hint in layer.name().strip().lower():
                return layer, network_id_field(layer)
    if evidenced:
        return evidenced[0], network_id_field(evidenced[0])
    for layer in candidates:
        if confirm is not None and confirm(layer):
            return layer, network_id_field(layer)
    return None, None


def layer_midpoints(layer):
    """``link_id -> (x, y)`` en el CRS de la capa (punto medio de la línea).

    Se interpola al 50 % de la longitud: el centroide de una línea con varios
    vértices puede caer fuera del trazado. Devuelve también el campo de id.
    """
    field = network_id_field(layer)
    if field is None:
        return {}, None
    # `attributes()` es POSICIONAL: siempre devuelve la lista completa del
    # esquema (rellena con None lo no pedido por el subset), no la comprime.
    # En un GeoPackage importado el PRIMER campo es el `fid` autoincremental,
    # así que `attributes()[0]` no es el id (con subset por nombre vale None).
    # Se lee por NOMBRE de campo, que funciona igual en memory y en OGR.
    request = QgsFeatureRequest().setSubsetOfAttributes([field],
                                                        layer.fields())
    points: dict[str, tuple[float, float]] = {}
    for feature in layer.getFeatures(request):
        link_id = canonical_link_id(feature[field])
        if not link_id:
            continue
        geometry = feature.geometry()
        if geometry is None or geometry.isNull():
            continue
        point = _geometry_midpoint(geometry)
        if point is None:
            continue
        points[link_id] = (point.x(), point.y())
    return points, field


def _geometry_midpoint(geometry):
    """Punto a media longitud (o centroide si la línea mide 0)."""
    length = geometry.length()
    if length and length > 0:
        point = geometry.interpolate(length / 2.0)
        if point is not None and not point.isNull():
            return point.asPoint()
    centroid = geometry.centroid()
    if centroid is not None and not centroid.isNull():
        return centroid.asPoint()
    return None


# ------------------------------------------------------- exportar conteos


def _row_label(row, index: int) -> str:
    """Etiqueta legible de una fila para los avisos (N_Inv, fid o índice)."""
    for key in ("N_Inv", "n_inv", "N_Inv_Cruce", "cs_id", "fid"):
        value = row.get(key)
        if value is not None and str(value).strip():
            return f"{key} {value}"
    return f"fila {index}"


def snap_counts_to_network(rows, network_layer,
                           tolerance_m: float = SNAP_TOLERANCE_M,
                           source_crs=None):
    """Asigna ``link_id`` a las filas sin link por proximidad a la red.

    Mide la distancia a la GEOMETRÍA de cada link (no al punto medio) con
    `QgsSpatialIndex` para preseleccionar y `QgsGeometry.distance` para
    elegir el más cercano. ``source_crs`` es el CRS de ``x``/``y`` de las
    filas; si difiere del CRS de la red, cada punto se reproyecta antes de
    medir. ``tolerance_m`` está en unidades del CRS de la red: son metros en
    un CRS proyectado (p. ej. EPSG:32720) y GRADOS en uno geográfico (no se
    convierte, para no adivinar la escala).

    Las filas que ya traen un ``link_id`` no se tocan. Las que no encuentran
    link a ≤ tolerancia quedan sin link (la exportación no aborta) y se
    devuelven en el aviso. Las asignadas guardan ``snap_dist`` en la fila.
    """
    if network_layer is None:
        return rows, ()
    field = network_id_field(network_layer)
    if field is None:
        raise CalibrationWorkError(
            f"La capa de red «{network_layer.name()}» no tiene un campo de id "
            "de link (id, link_id o link): no se puede asignar el link más "
            "cercano a las estaciones")
    headers: list[str] = []
    for row in rows:
        for key in row:
            if key not in headers:
                headers.append(key)
    link_field = counts_link_field(headers)

    index = QgsSpatialIndex()
    geometries: dict[int, QgsGeometry] = {}
    links: dict[int, str] = {}
    for feature in network_layer.getFeatures():
        geometry = feature.geometry()
        if geometry is None or geometry.isNull() or geometry.isEmpty():
            continue
        link_id = canonical_link_id(feature[field])
        if not link_id:
            continue
        index.addFeature(feature)
        geometries[feature.id()] = geometry
        links[feature.id()] = link_id

    target_crs = network_layer.crs()
    transform = None
    if (source_crs is not None and source_crs.isValid()
            and target_crs.isValid() and source_crs != target_crs):
        transform = QgsCoordinateTransform(source_crs, target_crs,
                                           QgsProject.instance())
    tolerance = float(tolerance_m)
    unsnapped: list[str] = []
    for row_index, row in enumerate(rows, 1):
        current = row.get(link_field) if link_field else None
        if current is not None and str(current).strip():
            continue  # link ya asignado: no se re-snapea
        x, y = row.get("x"), row.get("y")
        try:
            point = QgsPointXY(float(x), float(y))
            if transform is not None:
                point = transform.transform(point)
        except Exception:  # noqa: BLE001 - sin punto no hay snapping posible
            unsnapped.append(_row_label(row, row_index))
            continue
        if tolerance < 0:
            unsnapped.append(_row_label(row, row_index))
            continue
        # Un link a ≤ tolerancia interseca el cuadrado de ese radio; el
        # índice descarta la mayoría y la distancia real decide el más cercano.
        area = QgsRectangle(point.x() - tolerance, point.y() - tolerance,
                            point.x() + tolerance, point.y() + tolerance)
        best = None
        for fid in index.intersects(area):
            geometry = geometries.get(fid)
            if geometry is None:
                continue
            distance = geometry.distance(QgsGeometry.fromPointXY(point))
            if best is None or distance < best[0]:
                best = (distance, fid)
        if best is not None and best[0] <= tolerance:
            row["link_id"] = links[best[1]]
            row["snap_dist"] = float(best[0])
        else:
            unsnapped.append(_row_label(row, row_index))

    if not unsnapped:
        return rows, ()
    sample = ", ".join(unsnapped[:3])
    rest = f" y {len(unsnapped) - 3} más" if len(unsnapped) > 3 else ""
    warning = (f"{len(unsnapped)} estación(es) sin link a ≤{tolerance:g} m; "
               f"primeras: {sample}{rest}.")
    return rows, (warning,)


def counts_hours_for_link(layer, link_id):
    """Volúmenes por hora y total diario de un link en la capa «Conteos».

    Devuelve ``(hourly, daily)``: ``hourly`` es ``{hora: volumen}`` con las
    horas 1..24 y ``daily`` el volumen de una fila ``hora=0`` (total diario),
    o ``None`` si la capa no trae esa fila. Las horas NO se suman: el total
    diario solo se toma de la fila diaria. El ``link_id`` se compara canónico
    para que ``"1.0"`` y ``"1"`` casen. Una capa sin los campos del conteo
    devuelve ``({}, None)``.
    """
    canonical = canonical_link_id(link_id)
    if (not canonical or layer is None
            or not isinstance(layer, QgsVectorLayer) or not layer.isValid()):
        return {}, None
    fields = layer.fields()
    link_field = counts_link_field(fields.names())
    if link_field is None:
        return {}, None
    if (fields.indexFromName("hora") < 0
            or fields.indexFromName("volumen_observado") < 0):
        return {}, None
    request = QgsFeatureRequest().setFlags(QgsFeatureRequest.NoGeometry)
    request.setSubsetOfAttributes(
        [link_field, "hora", "volumen_observado"], fields)
    hourly: dict[int, float] = {}
    daily = None
    for feature in layer.getFeatures(request):
        if canonical_link_id(feature[link_field]) != canonical:
            continue
        hour, volume = feature["hora"], feature["volumen_observado"]
        if volume is None or volume == NULL or str(volume).strip() == "":
            continue
        try:
            hour = int(hour)
            volume = float(volume)
        except (TypeError, ValueError):
            continue
        if hour == 0:
            daily = volume
        elif 1 <= hour <= 24:
            hourly[hour] = volume
    return hourly, daily


def counts_export_rows(layer):
    """Filas planas de una capa de puntos de conteo, para ``counts.xml``.

    Cada fila es un dict ``{campo: valor}`` con los valores NULL convertidos a
    ``None``; si la feature tiene geometría se añaden ``x``/``y`` en el CRS de
    la capa. El esquema (24 columnas horarias o par hora+volumen) lo decide
    `counts_logic.detect_counts_schema`, que lanza `CountsError` con lo que
    falta. Devuelve ``(rows, warnings)``.
    """
    from matsimkit.counts import CountsError

    if layer is None:
        raise CountsError(
            "Activa la capa de puntos de conteo (con link_id y volúmenes por "
            "hora) antes de exportar a counts.xml")
    if not isinstance(layer, QgsVectorLayer) or not layer.isValid():
        name = layer.name() if hasattr(layer, "name") else str(layer)
        raise CountsError(
            f"«{name}» no es una capa vectorial válida: activa la capa de "
            "puntos de conteo (link_id + volúmenes por hora)")
    if layer.geometryType() != QgsWkbTypes.PointGeometry:
        raise CountsError(
            f"«{layer.name()}» no es una capa de puntos: «Exportar Conteos» "
            "necesita los puntos de medida (una estación por fila)")
    names = layer.fields().names()
    detect_counts_schema(names)
    rows = []
    for feature in layer.getFeatures():
        row = {}
        for name in names:
            value = feature[name]
            row[name] = None if value is None or value == NULL else value
        geometry = feature.geometry()
        if geometry is not None and not geometry.isNull():
            centroid = geometry.centroid()
            if centroid is not None and not centroid.isEmpty():
                point = centroid.asPoint()
                row["x"] = point.x()
                row["y"] = point.y()
        rows.append(row)
    return rows, ()


# --------------------------------------------------------- capas memoria


def _remove_file_quietly(path: str) -> None:
    """Borra un temporal best-effort (un fallo no oculta el error real)."""
    try:
        os.remove(path)
    except OSError:
        pass


def _remove_layer_by_name(project, name: str) -> None:
    """Quita del proyecto las capas con ese nombre."""
    for layer in project.mapLayersByName(name):
        project.removeMapLayer(layer.id())


def _memory_uri(geometry: str, specs) -> str:
    """URI del proveedor ``memory`` con los campos indicados.

    Los campos se declaran en la URI en vez de con `QgsField`: el constructor
    tipado por `QVariant` está deprecado en QGIS 3.40 y el tipo `QMetaType` no
    existe en el mínimo soportado (3.28). El CRS NO viaja en la URI (el
    proveedor `memory` ignora definiciones WKT/PROJ personalizadas): se aplica
    después con `QgsVectorLayer.setCrs`, que sí conserva cualquier CRS válido.
    """
    uri = geometry
    for name, type_name in specs:
        uri += ("&" if "?" in uri else "?") + f"field={name}:{type_name}"
    return uri


def create_counts_layer(project, rows, crs, name: str = COUNTS_LAYER_NAME):
    """Crea/reemplaza la capa de puntos «Conteos» en el proyecto.

    ``rows`` son los dicts de `counts_logic.counts_rows` (x/y ya en ``crs``).
    Devuelve la capa o ``None`` si no hay filas. Verifica que el proveedor
    acepte las features (nunca una capa vacía en silencio).
    """
    _remove_layer_by_name(project, name)
    if not rows:
        return None
    layer = QgsVectorLayer(_memory_uri("Point", COUNTS_FIELDS), name,
                           "memory")
    if not layer.isValid():
        raise RuntimeError("no se pudo crear la capa de memoria de conteos")
    # `setCrs` conserva EPSG y CRS personalizados sin authid; sin CRS válido se
    # deja el de la capa vacío (no se hereda el EPSG:4326 por defecto).
    layer.setCrs(crs if (crs is not None and crs.isValid())
                 else QgsCoordinateReferenceSystem())
    provider = layer.dataProvider()
    features = []
    for row in rows:
        feature = QgsFeature(layer.fields())
        feature.setAttributes([
            row["link_id"],
            float(row["volumen_observado"]),
            int(row.get("hora") or 0),
            str(row.get("modo") or ""),
        ])
        feature.setGeometry(QgsGeometry.fromPointXY(
            QgsPointXY(float(row["x"]), float(row["y"]))))
        features.append(feature)
    if not provider.addFeatures(features):
        raise RuntimeError(
            "el proveedor de memoria rechazó las features de «Conteos»")
    layer.updateExtents()
    project.addMapLayer(layer)
    return layer


def link_id_spec(network_layer, target_field: str, rows):
    """Tipo y conversión de ``link_id`` para que el join case con la red.

    Si el campo de id de la red es integer/int8/double y TODOS los ids del
    conteo se pueden convertir, la tabla usa ese mismo tipo; en cualquier otro
    caso, string. Así un ``id`` numérico no queda sin join por comparar
    ``"1001"`` con ``1001``.
    """
    ids = [str(row["link_id"]).strip() for row in rows]
    field = network_layer.fields().field(target_field) if network_layer else None
    type_name = (field.typeName().lower() if field is not None else "")
    variant_type = None
    if field is not None:
        try:
            variant_type = int(field.type())
        except (TypeError, ValueError):
            variant_type = None
    integers = all(value.lstrip("+-").isdigit() for value in ids)
    # Nombres de tipo según proveedor (GPKG/OGR/memory) + fallback al enum
    # QVariant/QMetaType: Int=2, LongLong=4, Double=6.
    if integers and (type_name in ("integer", "int", "int2", "int4",
                                   "smallint", "short")
                     or variant_type == 2):
        return "integer", int
    if integers and (type_name in ("int8", "bigint", "longlong", "integer64")
                     or variant_type == 4):
        return "int8", int
    if (type_name in ("double", "real", "numeric", "decimal", "float")
            or variant_type == 6):
        try:
            [float(value) for value in ids]
        except ValueError:
            pass
        else:
            return "double", float
    return "string(80)", str


def create_geh_layer(project, rows, name: str = GEH_LAYER_NAME,
                     link_id_type: str = "string(80)", cast=str):
    """Crea/reemplaza la tabla de memoria con el GEH por link.

    Sin geometría a propósito: es la fuente del join (no se pinta) y así el
    estilo de la red no depende de duplicar geometrías.
    """
    _remove_layer_by_name(project, name)
    if not rows:
        return None
    specs = ((GEH_FIELDS[0][0], link_id_type),) + GEH_FIELDS[1:]
    layer = QgsVectorLayer(_memory_uri("None", specs), name, "memory")
    if not layer.isValid():
        raise RuntimeError("no se pudo crear la capa de memoria de calibración")
    provider = layer.dataProvider()
    features = []
    for row in rows:
        feature = QgsFeature(layer.fields())
        feature.setAttributes([
            cast(row["link_id"]),
            row.get("observado"),
            row.get("modelado"),
            row.get("geh"),
            row.get("geh_max_hora"),
            str(row.get("modo") or ""),
        ])
        features.append(feature)
    if not provider.addFeatures(features):
        raise RuntimeError(
            "el proveedor de memoria rechazó las features de calibración")
    project.addMapLayer(layer)
    return layer


def build_geh_table(project, rows, network_layer, target_field: str):
    """Crea la tabla de GEH con el tipo de ``link_id`` que casa con la red."""
    link_id_type, cast = link_id_spec(network_layer, target_field, rows)
    try:
        return create_geh_layer(project, rows, link_id_type=link_id_type,
                                cast=cast)
    except (TypeError, ValueError):
        return create_geh_layer(project, rows)


def persist_layer(project, layer, path: str, layer_name: str | None = None):
    """Persiste una capa en un GeoPackage y la recarga desde disco.

    Sustituye la capa de memoria del proyecto por la capa OGR del GPKG (misma
    ruta = el join sobrevive al guardar/reabrir el proyecto). Devuelve la capa
    persistida o ``None`` si no se pudo escribir; en ese caso la capa de
    memoria vuelve al proyecto.
    """
    name = layer_name or layer.name()
    target = os.path.abspath(path)
    directory = os.path.dirname(target)
    temp = os.path.join(directory, f".{os.path.basename(target)}.tmp.gpkg")
    try:
        os.makedirs(directory, exist_ok=True)
        if os.path.exists(target):
            os.remove(target)  # la capa vieja ya se quitó del proyecto
        if os.path.exists(temp):
            os.remove(temp)
    except OSError:
        return None
    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = "GPKG"
    options.layerName = name
    options.actionOnExistingFile = QgsVectorFileWriter.CreateOrOverwriteFile
    # Se escribe a un temporal: `project.removeMapLayer` ELIMINA el objeto
    # C++ de la capa de memoria, así que no se puede escribir después.
    result = QgsVectorFileWriter.writeAsVectorFormatV3(
        layer, temp, project.transformContext(), options)
    if result[0] != QgsVectorFileWriter.NoError:
        _remove_file_quietly(temp)
        return None
    try:
        os.replace(temp, target)
    except OSError:
        _remove_file_quietly(temp)
        return None
    persistent = QgsVectorLayer(f"{target}|layername={name}", name, "ogr")
    if not persistent.isValid():
        return None
    project.removeMapLayer(layer.id())
    project.addMapLayer(persistent)
    return persistent


# ------------------------------------------------------------------- join


def _remove_stale_joins(network_layer) -> None:
    """Quita joins previos hacia la tabla de calibración (o rotos)."""
    for info in list(network_layer.vectorJoins()):
        joined = info.joinLayer()
        if joined is None or joined.name() == GEH_LAYER_NAME:
            network_layer.removeJoin(info.joinLayerId())


def verify_geh_join(network_layer) -> bool:
    """True si al menos una feature de la red casó con la tabla de calibración.

    Se comprueba ``observado`` (un valor de la tabla unida), NO el GEH: un
    link con 0/0 es una coincidencia válida y el GEH es NULL por diseño. El
    campo de unión ``link_id`` no se expone en `QgsVectorLayer.fields()` (QGIS
    oculta la clave del join), así que ``observado`` —presente en toda
    estación— es la evidencia de que el join resolvió.
    """
    index = network_layer.fields().lookupField("observado")
    if index < 0:
        return False
    for feature in network_layer.getFeatures():
        value = feature.attributes()[index]
        if value is not None and str(value).strip().upper() != "NULL":
            return True
    return False


def join_geh_layer(network_layer, geh_layer, target_field: str) -> bool:
    """Une la tabla de GEH a la red por ``link_id`` y VERIFICA el resultado.

    El prefijo es vacío: el renderer referencia ``"geh"`` tal cual. Si no hay
    ninguna coincidencia, se quita el join y se devuelve ``False`` para que el
    plugin dé un error accionable en vez de un éxito con todo gris.
    """
    if network_layer is None or geh_layer is None or not target_field:
        return False
    _remove_stale_joins(network_layer)
    info = QgsVectorLayerJoinInfo()
    info.setJoinLayer(geh_layer)
    info.setJoinFieldName("link_id")
    info.setTargetFieldName(target_field)
    info.setPrefix("")
    info.setEditable(False)
    if not network_layer.addJoin(info):
        return False
    if not verify_geh_join(network_layer):
        network_layer.removeJoin(info.joinLayerId())
        return False
    return True


# --------------------------------------------------------------- renderer


def _symbol_for(layer, color: str):
    """Símbolo por defecto del tipo de geometría de la red, con el color dado."""
    symbol = QgsSymbol.defaultSymbol(layer.geometryType())
    if symbol is None:
        return None
    symbol.setColor(QColor(color))
    if hasattr(symbol, "setWidth"):
        symbol.setWidth(0.9)
    return symbol


def _mark_else(rule) -> None:
    """Marca una regla como ELSE (nombre SIP distinto según la versión)."""
    setter = getattr(rule, "setIsElse", None) or getattr(
        rule, "setIsElseRule", None)
    if setter is not None:
        setter(True)


def build_geh_renderer(layer):
    """Renderer por reglas con los umbrales del GEH y una regla ELSE gris."""
    root = QgsRuleBasedRenderer.Rule(None)
    for label, expression, color in GEH_RULES:
        # Firma: Rule(symbol, minScale, maxScale, filterExp, label).
        rule = QgsRuleBasedRenderer.Rule(
            _symbol_for(layer, color), 0, 0, expression, label)
        root.appendChild(rule)
    else_rule = QgsRuleBasedRenderer.Rule(
        _symbol_for(layer, NO_DATA_COLOR), 0, 0, "", NO_DATA_LABEL)
    _mark_else(else_rule)
    root.appendChild(else_rule)
    return QgsRuleBasedRenderer(root)


#: Propiedad por capa de QGIS que activa el hover (Map Tips) en el canvas.
MAP_TIPS_PROPERTY = "showMapTips"


def enable_geh_map_tips(layer) -> None:
    """Activa el tooltip nativo de QGIS con GEH/simulado/observado.

    La expresión la evalúa el canvas en cada hover sobre la capa de red con
    la tabla de calibración unida (`join_geh_layer`); usa el mismo fallback
    diario/horario que el mapa de calor y muestra «—» en links sin GEH.
    """
    layer.setDisplayExpression(geh_map_tip_expression())
    layer.setCustomProperty(MAP_TIPS_PROPERTY, True)


def disable_geh_map_tips(layer) -> None:
    """Apaga el tooltip de calibración (lo usa «Restaurar»)."""
    layer.setDisplayExpression("")
    layer.setCustomProperty(MAP_TIPS_PROPERTY, False)


def apply_geh_style(layer) -> None:
    """Aplica el mapa de calor sin pisar nunca el estilo original guardado.

    Flujo con `QgsMapLayerStyleManager` (persiste con el proyecto):

    1. Si la capa ya está calibrada (``qgis2matsim_geh_style``), solo se
       reemplaza el renderer en el estilo GEH actual.
    2. Si no, se recaptura el original en ``qgis2matsim_prev`` (es el estilo
       que ve el usuario: sirve también tras «Restaurar» o si cambió el
       estilo), se crea un estilo DEDICADO ``qgis2matsim_geh`` copiando el
       estado actual, se activa y se escribe el renderer SOLO ahí. El estilo
       original no se toca.
    """
    manager = layer.styleManager()
    if layer.customProperty(GEH_STYLE_PROPERTY):
        layer.setRenderer(build_geh_renderer(layer))
        enable_geh_map_tips(layer)
        layer.triggerRepaint()
        return
    if PREV_STYLE_NAME in manager.styles():
        manager.removeStyle(PREV_STYLE_NAME)
    manager.addStyleFromLayer(PREV_STYLE_NAME)
    if GEH_STYLE_NAME in manager.styles():
        manager.removeStyle(GEH_STYLE_NAME)
    manager.addStyleFromLayer(GEH_STYLE_NAME)
    manager.setCurrentStyle(GEH_STYLE_NAME)
    layer.setCustomProperty(GEH_STYLE_PROPERTY, True)
    layer.setRenderer(build_geh_renderer(layer))
    enable_geh_map_tips(layer)
    layer.triggerRepaint()


def restore_previous_style(layer) -> bool:
    """Restaura el estilo original y deja un estilo NORMAL como actual.

    No deja ``qgis2matsim_prev`` como actual (si lo hiciera, la siguiente
    calibración escribiría el GEH en el original, regresión detectada en la
    re-auditoría). Se copia el original a ``qgis2matsim_restored``, se activa
    ese estilo, se elimina el estilo GEH y se conserva ``qgis2matsim_prev``
    como copia de seguridad/recaptura.
    """
    manager = layer.styleManager()
    if PREV_STYLE_NAME not in manager.styles():
        return False
    if manager.currentStyle() != PREV_STYLE_NAME:
        if not manager.setCurrentStyle(PREV_STYLE_NAME):
            return False
    if RESTORED_STYLE_NAME in manager.styles():
        manager.removeStyle(RESTORED_STYLE_NAME)
    manager.addStyleFromLayer(RESTORED_STYLE_NAME)
    manager.setCurrentStyle(RESTORED_STYLE_NAME)
    if GEH_STYLE_NAME in manager.styles():
        manager.removeStyle(GEH_STYLE_NAME)
    disable_geh_map_tips(layer)
    layer.setCustomProperty(GEH_STYLE_PROPERTY, False)
    layer.triggerRepaint()
    return True


def layers_with_stale_geh_style(project) -> list[str]:
    """Capas con estilo de calibración aplicado pero SIN campo ``geh``.

    Ocurre si la tabla de calibración era una capa `memory` (no persistida) y
    se reabrió el proyecto: el renderer sigue, el join no. El plugin avisa al
    abrir el proyecto en vez de dejar todo gris en silencio.
    """
    stale = []
    for layer in project.mapLayers().values():
        if not isinstance(layer, QgsVectorLayer):
            continue
        if not layer.customProperty(GEH_STYLE_PROPERTY):
            continue
        if "geh" not in layer.fields().names():
            stale.append(layer.name())
    return stale
