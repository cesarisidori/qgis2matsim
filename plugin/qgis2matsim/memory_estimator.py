"""Estimación de memoria del escenario y avisos previos al lanzamiento.

`estimate_scenario_gb` cuenta agentes del `plans` en streaming (tope de bytes
descomprimidos, extrapolación y caché por firma), `available_ram_mb` lee la RAM
libre con la stdlib (sin psutil) y `memory_warnings` convierte ambos datos en
avisos. La estimación es una heurística declarada (90 KB por agente + 1 GB
base, cota inferior: solo mira agentes del plans), no una medida.

El módulo es parte de la división del Hito 2.1b; `run_logic` re-exporta estos
nombres.
"""

from __future__ import annotations

import bz2
import gzip
import math
import os
import re
import xml.etree.ElementTree as ElementTree

try:  # dentro del paquete del plugin
    from .import_logic import compression_kind, estimated_xml_bytes
except ImportError:  # pruebas: módulo suelto con el directorio del plugin en sys.path
    from import_logic import compression_kind, estimated_xml_bytes

# ------------------------------------------------------------------ memoria
#
# Heurística DECLARADA, no exacta: sirve para avisar antes de lanzar, no para
# prometer nada. `available_ram_mb` evita psutil (no está en el Python de QGIS)
# y no lanza nunca: sin dato, el chequeo de RAM libre simplemente se omite.

#: Memoria por agente de la heurística (KB). Sale de la corrida real de
#: Hannover 1%: ~66k agentes con `-Xmx6g` agotaron el heap en el mobsim.
AGENT_MEMORY_KB = 90

#: Base fija del proceso MATSim (JVM, Controler, escritura de salida), en MB.
BASE_MEMORY_MB = 1024

#: Bytes de 1 MB y 1 GB (1024**2 y 1024**3 en un solo sitio).
MEGABYTE_BYTES = 1024 ** 2
GIGABYTE_BYTES = 1024 ** 3

#: Bloque de lectura al contar agentes (el plans se recorre en streaming).
COUNT_CHUNK_BYTES = 1 << 20

#: Tope de bytes DESCOMPRIMIDOS que se recorren contando agentes. Un plans de
#: varios GB recorrido entero en el hilo de UI congelaría QGIS decenas de
#: segundos; al llegar al tope los agentes se extrapolan por tamaño de archivo.
MAX_COUNT_BYTES = 256 * MEGABYTE_BYTES

#: Tag de persona del plans. El patrón exige el byte de frontera para no contar
#: `<personAttributes>` como si fuera un agente.
_PERSON_TAG = b"<person"
_PERSON_PATTERN = re.compile(rb"<person[\s/>]")

#: Bytes que se retienen entre bloques: el patrón mide 8 bytes (tag + frontera)
#: y 7 es su longitud menos uno, así ningún match cabe entero en el solape.
_PERSON_OVERLAP = len(_PERSON_TAG)

#: Caché de estimaciones por firma (ruta, tamaño, mtime) de config y plans:
#: relanzar el mismo escenario no vuelve a recorrer el plans.
_ESTIMATE_CACHE = {}
_ESTIMATE_CACHE_MAX = 8

#: Nombre legible de cada compresión en los mensajes de error.
_DECOMPRESSOR_NAMES = {
    "gz": "gzip", "bz2": "bz2", "zst": "zstandard", "lz4": "lz4"}


class PlansCompressionError(RuntimeError):
    """El plans está comprimido y esta instalación no tiene el descompresor."""

    def __init__(self, path, kind):
        self.path = str(path)
        self.kind = kind
        name = _DECOMPRESSOR_NAMES.get(kind, kind)
        super().__init__(f"{self.path} requiere el descompresor {name}")


def available_ram_mb() -> int | None:
    """RAM disponible del sistema en MB, o ``None`` si no se puede saber.

    Fuentes (sin psutil, que no está disponible en el Python de QGIS):

    - Linux: ``MemAvailable`` de ``/proc/meminfo``.
    - Windows: ``GlobalMemoryStatusEx`` (``ullAvailPhys``) vía ctypes.
    - Otra plataforma (o lectura fallida): ``None``; el llamador omite el
      chequeo en vez de fallar.

    Nunca lanza: cualquier error de lectura/ctypes se traduce a ``None``.
    """
    if os.name == "nt":
        try:
            import ctypes

            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = _MemoryStatusEx()
            status.dwLength = ctypes.sizeof(_MemoryStatusEx)
            kernel32 = ctypes.windll.kernel32
            kernel32.GlobalMemoryStatusEx.argtypes = [
                ctypes.POINTER(_MemoryStatusEx)]
            kernel32.GlobalMemoryStatusEx.restype = ctypes.c_int
            if not kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return None
            return int(status.ullAvailPhys // (1024 * 1024))
        except Exception:  # noqa: BLE001 - sin dato no hay aviso, no hay error
            return None
    try:
        with open("/proc/meminfo", "r", encoding="ascii",
                  errors="replace") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def _plans_compression(path) -> str | None:
    """Tipo de compresión del plans (``"gz"``/``"bz2"``/``"zst"``/``"lz4"``).

    Prefiere la MAGIA de `matsimkit.compress.detect_kind` (no depende de la
    extensión, así también detecta un XML comprimido sin sufijo); sin
    matsimkit cae al sufijo (`compression_kind`). `.lz4` (eventos de MATSim)
    se reconoce solo por sufijo: el plugin no tiene descompresor lz4.
    """
    try:
        from matsimkit.compress import detect_kind
    except ImportError:
        detect_kind = None
    if detect_kind is not None:
        try:
            kind = detect_kind(path)
        except Exception:  # noqa: BLE001 - la detección no puede bloquear
            kind = None
        if kind:
            return kind
    kind = compression_kind(path)
    if kind:
        return kind
    return "lz4" if str(path).lower().endswith(".lz4") else None


def _open_scenario_binary(path):
    """Abre un XML de escenario descomprimiendo si hace falta.

    Usa `matsimkit.compress.open_binary` (única fuente del plugin) cuando hay
    compresión; si no está disponible cae a gzip/bz2 de la stdlib. Una
    compresión sin descompresor (`.zst` sin zstandard, `.lz4`) lanza
    `PlansCompressionError`: abrirla en crudo contaría basura y reportaría un
    falso «el plans no contiene agentes».
    """
    kind = _plans_compression(path)
    if kind is None:
        return open(path, "rb")
    # `matsimkit.compress` abre en crudo lo que no sabe descomprimir: se corta
    # aquí para no contar basura de un `.lz4` (eventos de MATSim).
    if kind not in ("gz", "bz2", "zst"):
        raise PlansCompressionError(path, kind)
    try:
        from matsimkit.compress import open_binary
    except ImportError:
        open_binary = None
    if open_binary is not None:
        try:
            return open_binary(path)
        except Exception:  # noqa: BLE001 - p. ej. CompressUnavailable
            pass
    if kind == "gz":
        return gzip.open(path, "rb")
    if kind == "bz2":
        return bz2.open(path, "rb")
    raise PlansCompressionError(path, kind)


def _count_plans_agents(plans_path, max_bytes=None):
    """Cuenta agentes del plans en streaming.

    Devuelve ``(agentes, bytes_leídos, truncado)``. Se lee por bloques y se
    cuenta el patrón ``<person`` + byte de frontera (así `<personAttributes>`
    no cuenta como agente). `max_bytes` limita los bytes DESCOMPRIMIDOS
    leídos: al agotarse, `truncado` es True y el llamador extrapola. Puede
    lanzar `PlansCompressionError` u `OSError`.
    """
    limit = MAX_COUNT_BYTES if max_bytes is None else int(max_bytes)
    count = 0
    read_bytes = 0
    truncated = False
    tail = b""
    with _open_scenario_binary(plans_path) as handle:
        while True:
            block = handle.read(min(COUNT_CHUNK_BYTES, limit - read_bytes))
            if not block:
                break
            data = tail + block
            count += sum(1 for _ in _PERSON_PATTERN.finditer(data))
            read_bytes += len(block)
            tail = data[-_PERSON_OVERLAP:]
            if read_bytes >= limit:
                truncated = bool(handle.read(1))
                break
    return count, read_bytes, truncated


def _file_signature(path):
    """``(ruta normalizada, tamaño, mtime_ns)`` o ``None`` si no se puede leer."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (os.path.normcase(os.path.abspath(path)), stat.st_size,
            stat.st_mtime_ns)


def _expected_plans_bytes(path) -> int:
    """Tamaño DESCOMPRIMIDO estimado del plans (para extrapolar el conteo).

    Sin compresión es el tamaño real. Con compresión aplica el factor ×10 de
    `import_logic.estimated_xml_bytes` (misma convención que el aviso de
    importación: el XML de MATSim comprime ~8×, así que sobreestima algo).
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return 0
    return estimated_xml_bytes(os.path.basename(path), size)


def _config_input_path(config_path, module, param) -> str:
    """Valor de `<module name="module"><param name="param">` del config.

    Devuelve ``""`` si el módulo o el param no existen. Lanza `OSError` o
    `ElementTree.ParseError` si el config no se puede leer; el llamador lo
    traduce a un motivo.
    """
    tree = ElementTree.parse(config_path)
    for node in tree.iter("module"):
        if node.get("name") != module:
            continue
        for param_node in node.iter("param"):
            if param_node.get("name") == param:
                value = param_node.get("value")
                if value is None:
                    value = param_node.text or ""
                return value.strip()
    return ""


def _resolve_input(config_dir, value):
    """Ruta absoluta del input del config (relativas contra el dir del config)."""
    if not value:
        return ""
    if not os.path.isabs(value):
        value = os.path.join(config_dir, value)
    return os.path.abspath(value)


def estimate_scenario_gb(config_path):
    """Estima la memoria recomendada del escenario. Devuelve ``(gb, texto)``.

    Heurística declarada, NO una medida: cuenta agentes del ``plans`` en
    streaming y aplica ``agentes × AGENT_MEMORY_KB`` + 1 GB base; el tamaño
    comprimido de la red se suma por completitud, pero es despreciable. El
    texto lo declara cota inferior porque solo mira agentes del plans (ni
    facilities, ni eventos, ni rutas).

    MATSim resuelve los inputs del config contra el directorio del config
    (`ConfigReader`), no contra el cwd: las rutas relativas se resuelven ahí.
    Verificado en la corrida Hannover del 18/11 (en los logs la red relativa
    cargó desde el directorio del config).

    Se leen como máximo `MAX_COUNT_BYTES` DESCOMPRIMIDOS y, si el plans es
    mayor, los agentes se extrapolan por tamaño de archivo: el hilo de UI
    nunca se congela decenas de segundos. El resultado se cachea por firma
    (ruta, tamaño, mtime) de config y plans.

    Devuelve ``(gb_estimados, "N agentes, ~X GB recomendados (estimación; …)")``
    o ``(None, motivo)`` si no se puede estimar (config ilegible, sin
    ``inputPlansFile``, plans ausente, compresión sin descompresor o sin
    agentes). Nunca lanza.
    """
    try:
        config_path = str(config_path or "").strip()
        if not config_path:
            return None, "No hay config.xml del escenario."
        config_dir = os.path.dirname(os.path.abspath(config_path))
        plans_value = _config_input_path(config_path, "plans", "inputPlansFile")
        if not plans_value:
            return None, ("El config no declara "
                          "plans/inputPlansFile; no se puede estimar.")
        plans_path = _resolve_input(config_dir, plans_value)
        if not os.path.isfile(plans_path):
            return None, f"No se encontró el plans del config: {plans_path}"
        network_value = _config_input_path(
            config_path, "network", "inputNetworkFile")
        network_path = _resolve_input(config_dir, network_value)
        network_bytes = 0
        if network_path and os.path.isfile(network_path):
            try:
                network_bytes = os.path.getsize(network_path)
            except OSError:
                network_bytes = 0
        key = (_file_signature(config_path), _file_signature(plans_path),
               network_path, _file_signature(network_path))
        cached = _ESTIMATE_CACHE.get(key)
        if cached is not None:
            return cached
        agents, read_bytes, truncated = _count_plans_agents(plans_path)
        if agents <= 0:
            return None, f"El plans no contiene agentes: {plans_path}"
        if truncated:
            expected = _expected_plans_bytes(plans_path)
            if expected > read_bytes:
                agents = max(1, int(round(agents * expected / read_bytes)))
        total_bytes = (agents * AGENT_MEMORY_KB * 1024
                       + BASE_MEMORY_MB * MEGABYTE_BYTES + network_bytes)
        gb = round(total_bytes / GIGABYTE_BYTES, 2)
        agents_text = f"{agents} agentes"
        if truncated:
            agents_text += " (extrapolado)"
        result = (gb, f"{agents_text}, ~{gb:.1f} GB recomendados (estimación; "
                      "cota inferior: solo agentes del plans)")
        if len(_ESTIMATE_CACHE) >= _ESTIMATE_CACHE_MAX:
            _ESTIMATE_CACHE.pop(next(iter(_ESTIMATE_CACHE)), None)
        _ESTIMATE_CACHE[key] = result
        return result
    except PlansCompressionError as exc:
        return None, f"No se puede estimar la memoria: {exc}."
    except OSError as exc:
        return None, f"No se pudo leer el plans ({type(exc).__name__})."
    except Exception as exc:  # noqa: BLE001 - la estimación nunca bloquea
        return None, ("No se pudo estimar la memoria del escenario "
                      f"({type(exc).__name__}).")


def memory_warnings(memory_gb, estimated_gb=None, avail_mb=None) -> list[str]:
    """Avisos de memoria antes de lanzar; lista vacía si todo encaja.

    - ``memory_gb < estimated_gb``: la JVM podría quedarse corta (recomienda
      ``ceil(estimated_gb)``).
    - ``memory_gb * 1024 > avail_mb``: se asigna más RAM de la libre; conviene
      cerrar aplicaciones o bajar ``-Xmx``.

    ``estimated_gb``/``avail_mb`` en ``None`` desactivan su chequeo (dato no
    disponible: no se inventa un aviso).
    """
    try:
        memory = float(memory_gb)
    except (TypeError, ValueError):
        return []
    avisos = []
    if estimated_gb is not None:
        try:
            estimated = float(estimated_gb)
        except (TypeError, ValueError):
            estimated = None
        if estimated is not None and estimated > 0 and memory < estimated:
            recommended = math.ceil(estimated)
            avisos.append(
                f"La memoria configurada para la JVM ({memory:g} GB) es menor "
                f"que la estimada para el escenario (~{estimated:.1f} GB); se "
                f"recomiendan al menos {recommended} GB.")
    if avail_mb is not None:
        try:
            available = float(avail_mb)
        except (TypeError, ValueError):
            available = None
        if available is not None and memory * 1024 > available:
            avisos.append(
                f"Se asignan {memory:g} GB a la JVM pero la RAM libre del "
                f"sistema es de {available:.0f} MB: cierra otras aplicaciones "
                "o reduce la memoria del motor antes de lanzar.")
    return avisos
