"""I/O de los CSV/TSV de resultados MATSim y temporales de descompresión.

Módulo sin objetos QGIS en su superficie: detección de separador, inferencia
y coerción de tipos, la tabla de memoria desde filas CSV y los temporales que
deja `_decompress_to_temp`. Cada `prepare_simulation_outputs` acumula SUS
rutas temporales y `apply_simulation_outputs` limpia solo esas: una carga
concurrente no borra los temporales de otra.
"""

import atexit
import os
import re

from .text_values import _to_float


def _read_csv_with_detection(csv_path: str) -> tuple[list[dict], list[str]]:
    """Lee un CSV detectando separador y convirtiendo decimales con coma a punto.
    
    Returns:
        (rows, fieldnames): lista de diccionarios y lista de nombres de campo
    """
    import csv

    # Leer primeras líneas para detectar dialecto
    with open(csv_path, 'r', encoding='utf-8', errors='replace') as f:
        sample = f.read(8192)
        f.seek(0)
        
        try:
            sniffer = csv.Sniffer()
            dialect = sniffer.sniff(sample, delimiters=',;\t')
        except csv.Error:
            # Fallback: asumir coma
            dialect = csv.get_dialect('excel')
    
    # Leer CSV con el dialecto detectado
    rows = []
    fieldnames = []
    numeric_fields = {'length', 'freespeed', 'capacity', 'vol_car', 'from_id', 'to_id', 'permlanes'}
    
    with open(csv_path, 'r', encoding='utf-8', errors='replace') as f:
        reader = csv.DictReader(f, dialect=dialect)
        fieldnames = reader.fieldnames or []
        
        for row in reader:
            # Convertir campos numéricos: reemplazar coma decimal por punto
            converted_row = {}
            for key, value in row.items():
                if value is None:
                    converted_row[key] = None
                elif key in numeric_fields and isinstance(value, str):
                    # Intentar convertir: reemplazar ',' por '.' y parsear
                    try:
                        converted_row[key] = float(value.replace(',', '.'))
                    except ValueError:
                        converted_row[key] = value  # Mantener original si falla
                else:
                    converted_row[key] = value
            rows.append(converted_row)
    
    return rows, fieldnames


#: Patrones de inferencia para CSV sin esquema (solo valores de muestra).
_INT_TEXT = re.compile(r"^[+-]?(?:0|[1-9]\d*)$")
_FLOAT_TEXT = re.compile(
    r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
#: Booleanos textuales (case-insensitive) que el campo se exporta como bool.
_BOOL_TEXT = frozenset(("true", "false"))
#: Filas no vacías que se escanean por campo al inferir el tipo.
_TYPE_SAMPLE_ROWS = 100
#: Rango del campo ``integer`` del proveedor de memoria de QGIS (int32). Un
#: valor fuera de rango hace que ``addFeatures`` RECHACE el feature (devuelve
#: False sin excepción) y la capa queda vacía: los node-ids de MATSim
#: (11 dígitos) lo desbordan. En la URI del provider el 64-bit se llama
#: ``long`` ( typeName ``int8``): ``longlong``/``bigint`` NO existen y el
#: provider los acepta en silencio creando un STRING.
_INT32_MIN, _INT32_MAX = -(2**31), 2**31 - 1


def _sample_values(rows, field_name, limit=_TYPE_SAMPLE_ROWS):
    """Primeros ``limit`` valores no vacíos de un campo (``None`` = todos)."""
    values = []
    for row in rows:
        value = row.get(field_name)
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        values.append(value)
        if limit is not None and len(values) >= limit:
            break
    return values


def _int32_overflow(values) -> bool:
    """¿Alguno de los valores enteros-texto excede el rango de ``int32``?"""
    for value in values:
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            if not (_INT32_MIN <= value <= _INT32_MAX):
                return True
            continue
        text = str(value).strip()
        if _INT_TEXT.fullmatch(text) \
                and not (_INT32_MIN <= int(text) <= _INT32_MAX):
            return True
    return False


def _int_like(values) -> bool:
    """¿Todos los valores son enteros textuales (``_INT_TEXT`` o ``int``)?"""
    for value in values:
        if isinstance(value, bool):
            return False
        if isinstance(value, int):
            continue
        if not _INT_TEXT.fullmatch(str(value).strip()):
            return False
    return True


def _infer_field_type(values) -> str:
    """Tipo QGIS (``bool``/``integer``/``double``/``string``) de una muestra.

    Se escanean varias filas, no solo la primera: un CSV donde la primera fila
    trae vacío un campo numérico no debe convertirlo en texto. Un valor no
    numérico (o un id con ceros a la izquierda) fuerza ``string``.
    """
    kinds = set()
    for value in values:
        if isinstance(value, bool):
            kinds.add("bool")
        elif isinstance(value, int):
            kinds.add("int")
        elif isinstance(value, float):
            kinds.add("double")
        else:
            text = str(value).strip()
            if text.lower() in _BOOL_TEXT:
                kinds.add("bool")
            elif _INT_TEXT.fullmatch(text):
                kinds.add("int")
            elif _FLOAT_TEXT.fullmatch(text):
                kinds.add("double")
            else:
                return "string"
    if not kinds:
        return "string"
    if kinds == {"bool"}:
        return "bool"
    if kinds == {"int"}:
        return "long" if _int32_overflow(values) else "integer"
    if kinds <= {"int", "double"}:
        return "double"
    return "string"


def _coerce_field_value(value, field_type):
    """Convierte un valor CSV al tipo inferido (``None`` si no encaja)."""
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
    if field_type == "bool":
        if isinstance(value, bool):
            return value
        lowered = str(value).lower()
        if lowered in ("true", "1", "yes", "si", "sí"):
            return True
        if lowered in ("false", "0", "no"):
            return False
        return None
    if field_type in ("integer", "long"):
        number = _to_float(value)
        return None if number is None else int(number)
    if field_type == "double":
        return _to_float(value)
    return str(value)


def _create_memory_layer_from_csv(rows, fieldnames, layer_name):
    """Crea una TABLA de memoria (sin geometría) desde filas CSV parseadas.

    ``output_links.csv``/``output_trips.csv`` no traen geometría: la URI es
    ``None?...`` (no ``LineString``), para que QGIS no invente features con
    geometría vacía y para que la tabla pueda vivir sola en el proyecto.
    Los tipos se infieren sobre una muestra de filas no vacías por campo
    (ver `_infer_field_type`); los ``integer`` se re-verifican sobre TODAS
    las filas porque la muestra de 100 filas puede no ver lo que rompe al
    provider: un node-id fuera de int32 hace que ``addFeatures`` rechace el
    feature (capa vacía, sin excepción) y ids compuestos ``49729_100731``
    o prefijados ``s40152`` exigen ``string``, no ``integer``.
    """
    from qgis.core import QgsVectorLayer, QgsFeature

    field_types = {}
    field_defs = []
    for field_name in fieldnames:
        field_type = _infer_field_type(_sample_values(rows, field_name))
        if field_type == "integer":
            all_values = _sample_values(rows, field_name, limit=None)
            if not _int_like(all_values):
                field_type = "string"
            elif _int32_overflow(all_values):
                field_type = "long"
        field_types[field_name] = field_type
        field_defs.append(f"field={field_name}:{field_type}")

    uri_mem = "None?" + "&".join(field_defs)
    layer = QgsVectorLayer(uri_mem, layer_name, "memory")

    if not layer.isValid():
        return None

    provider = layer.dataProvider()
    features = []
    for row in rows:
        feat = QgsFeature(layer.fields())
        for field_name in fieldnames:
            feat.setAttribute(
                field_name,
                _coerce_field_value(row.get(field_name),
                                    field_types[field_name]))
        features.append(feat)

    if features:
        provider.addFeatures(features)
        layer.updateExtents()

    return layer


#: Slot de los temporales vivos de `_decompress_to_temp` (cada carga borra
#: los suyos con `cleanup_temp_files(prepared["temp_files"])` tras copiarlos a
#: capas de memoria; al cerrar el intérprete se barren todos).
_TEMP_FILES: set[str] = set()


def _register_temp(path: str) -> str:
    _TEMP_FILES.add(path)
    return path


def cleanup_temp_files(paths=None) -> int:
    """Borra los temporales de descompresión registrados.

    Devuelve cuántos archivos se eliminaron. ``paths`` permite limpiar una
    lista concreta (p. ej. la de una carga) sin tocar la de otra.
    """
    targets = list(_TEMP_FILES if paths is None else paths)
    removed = 0
    for path in targets:
        try:
            os.remove(path)
            removed += 1
        except OSError:
            pass
        _TEMP_FILES.discard(path)
    return removed


atexit.register(cleanup_temp_files)


def _decompress_to_temp(compressed_path: str) -> str | None:
    """Descomprime un archivo .gz o .zst a un temporal registrado.

    El sufijo conserva el formato REAL (``.csv``/``.xml``): el loader de
    trips decide por él si parsea CSV o XML. El archivo queda en
    `_TEMP_FILES` y `cleanup_temp_files` lo borra cuando los datos ya están
    en una capa de memoria.

    Returns:
        Ruta al archivo temporal descomprimido, o None si falla.
    """
    import tempfile
    from matsimkit.compress import open_binary, is_zst_available

    try:
        with open_binary(compressed_path) as f_in:
            content = f_in.read()
        base = os.path.basename(compressed_path)
        lowered = base.lower()
        if lowered.endswith(".zst"):
            base_no_zst = base[:-4]
        elif lowered.endswith(".gz"):
            base_no_zst = base[:-3]
        else:
            base_no_zst = base

        lowered_base = base_no_zst.lower()
        if lowered_base.endswith(".csv"):
            suffix = ".csv"
        elif lowered_base.endswith(".xml"):
            suffix = ".xml"
        elif "network" in lowered_base:
            suffix = ".xml"
        elif "trip" in lowered_base:
            suffix = ".xml"
        else:
            suffix = ".csv"

        # base_no_zst ya conserva su extensión real (.xml/.csv): solo se
        # añade el sufijo genérico cuando el nombre no trae ninguna.
        if lowered_base.endswith((".csv", ".xml")):
            temp_suffix = f"_{base_no_zst}"
        else:
            temp_suffix = f"_{base_no_zst}{suffix}"
        with tempfile.NamedTemporaryFile(mode="wb", suffix=temp_suffix,
                                         delete=False) as f_out:
            f_out.write(content)
            return _register_temp(f_out.name)
    except Exception as exc:  # noqa: BLE001 - compress abre formatos varios
        if "zstandard" in str(exc).lower() or "zst" in str(exc).lower():
            if not is_zst_available():
                return None  # zstd no disponible
        return None


