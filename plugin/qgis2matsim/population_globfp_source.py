"""3D-GloBFP: índice de tiles, red endurecida, caché y resolución del .shp.

Parte de la partición de `population_logic.py` (fachada) (D-2): artículos
de figshare (`GLOBFP_ARTICLE_IDS`), descarga/parseo del índice con
validación https+host en CADA salto (`_open_url`: única fuente de la
política de redirecciones, importada por `population_actions`), caché en
disco con TTL, elección del tile por intersección con el bbox
(`validate_bbox`, `globfp_tile_for_bbox`) y `resolve_globfp_shp` (el .shp
concreto o la carpeta de la descarga). La descarga del ZIP vive en
`population_actions.py`.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import urllib.parse
import urllib.request

from .population_settings import PopulationError


# --------------------------------------------------------------------------- #
# 3D-GloBFP: índice de tiles (D-2)
# --------------------------------------------------------------------------- #

#: Artículos de figshare que contienen todos los tiles (data_links.txt del
#: Zenodo 15487037). Cada artículo expone ``files`` con nombre
#: ``<gridID>_<xmin>_<ymin>_<xmax>_<ymax>[_PAIS...].zip`` y URL de descarga.
GLOBFP_ARTICLE_IDS = (
    "28879733",  # PART I,   grid ID 0-400
    "28881749",  # PART II,  401-699
    "28882700",  # PART III, 700-899
    "28889813",  # PART IV,  900-1299
    "28890593",  # PART V,   1300-1699
    "28891631",  # PART VI,  1700-1799
    "28903454",  # PART VII, 1800-1899
    "28903853",  # PART VIII
    "28904453",  # PART IX
    "28906499",  # PART X
)
#: readme del dataset (Metadatos y licencia CC BY 4.0).
GLOBFP_README_URL = "https://zenodo.org/records/15487037"
#: Hosts permitidos para `download_url` del índice 3D-GloBFP (esquema
#: https obligatorio). Los `download_url` que devuelve la API v2 de figshare
#: son de ``ndownloader.figshare.com``; se admite además el dominio
#: ``figshare.com`` (y su alias www) pero ningún otro host.
GLOBFP_ALLOWED_HOSTS = ("figshare.com", "www.figshare.com",
                        "ndownloader.figshare.com")
#: Sufijos de host a los que la descarga puede ser redirigida. Verificado
#: en vivo (2026-12-19): ``ndownloader.figshare.com`` responde 302 a un S3
#: de figshare, ``s3-eu-west-1.amazonaws.com`` (el subdominio exacto varía
#: por bucket/región; el dominio ``amazonaws.com`` no). Cualquier otro
#: destino se rechaza (también ``http://`` y hosts loopback/privados: no
#: están en la allowlist).
GLOBFP_REDIRECT_HOST_SUFFIXES = (".amazonaws.com",)
FIGSHARE_API = "https://api.figshare.com/v2/articles/{aid}/files?limit=1000"
GLOBFP_USER_AGENT = "qgis2matsim-plugin/1.0"


def validate_globfp_redirect_url(new_url) -> str:
    """Valida el destino de UN salto de redirección de la descarga GloBFP.

    ``ndownloader.figshare.com`` responde 302 hacia su S3
    (``*.amazonaws.com``): se exige ``https://`` en cada salto (sin
    degradar a ``http://``) y un host de la allowlist (figshare o su S3);
    loopback/privados u otro host ⇒ `PopulationError` accionable, nunca se
    sigue el salto. Devuelve la URL original si es válida.
    """
    raw = str(new_url or "").strip()
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError as exc:
        raise PopulationError(
            f"Redirección de descarga 3D-GloBFP inválida ({raw!r}): "
            f"{exc}.") from exc
    if parsed.scheme.lower() != "https":
        raise PopulationError(
            f"Redirección de descarga 3D-GloBFP no segura ({raw!r}): se "
            "exige https:// en cada salto.")
    host = (parsed.hostname or "").lower()
    if not host:
        raise PopulationError(
            f"Redirección de descarga 3D-GloBFP sin host ({raw!r}).")
    if host in GLOBFP_ALLOWED_HOSTS or \
            host.endswith(GLOBFP_REDIRECT_HOST_SUFFIXES):
        return raw
    raise PopulationError(
        f"Redirección de descarga 3D-GloBFP a host no permitido ({host}): "
        f"solo se admite {', '.join(GLOBFP_ALLOWED_HOSTS)} y el S3 de "
        "figshare (*amazonaws.com), siempre por https://.")


class _GlobfpRedirectHandler(urllib.request.HTTPRedirectHandler):
    """`HTTPRedirectHandler` que valida CADA salto antes de seguirlo.

    Sin esto, `urllib` seguiría sin examen una cadena que degrade a
    ``http://`` o salte a un host arbitrario: la URL inicial se valida
    (`validate_globfp_download_url`) pero los saltos intermedios no.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_globfp_redirect_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_url(request, timeout):
    """Abre una descarga GloBFP con redirecciones endurecidas.

    `build_opener` reemplaza el `HTTPRedirectHandler` default por el
    nuestro (es su subclase); el resto de handlers default queda intacto.
    La usan `fetch_globfp_index` (índice) y `_download` del ZIP
    (`population_actions` importa este opener: única fuente de la política
    de redirecciones).
    """
    opener = urllib.request.build_opener(_GlobfpRedirectHandler())
    return opener.open(request, timeout=timeout)


#: TTL del caché del índice en disco (24 h): evita 10 pedidos a figshare en
#: cada descarga de tile. ``refresh=True`` lo invalida.
GLOBFP_CACHE_TTL_S = 24 * 3600


def globfp_cache_path(cache_dir=None) -> str:
    """Ruta del JSON de caché del índice (junto a los settings del usuario)."""
    directory = cache_dir or os.path.join(
        os.path.expanduser("~"), ".qgis2matsim")
    return os.path.join(directory, "globfp_index.json")


def cached_globfp_index(cache_dir=None, *, max_age_s=GLOBFP_CACHE_TTL_S,
                        refresh=False, should_cancel=None, timeout=60.0):
    """Índice de tiles con caché en disco (TTL 24 h).

    Si el caché existe y está fresco (o ``refresh`` es False y existe) se
    lee del disco; si no, baja de figshare (con `should_cancel` consultado
    ENTRE artículos) y lo escribe atómicamente. ``should_cancel`` → ``None``
    si la tarea fue cancelada (el llamante decide qué hacer).
    """
    cache_path = globfp_cache_path(cache_dir)
    fresh = False
    if not refresh and os.path.isfile(cache_path):
        try:
            fresh = (time.time() - os.path.getmtime(cache_path)) < max_age_s
        except OSError:
            fresh = False
    if fresh:
        try:
            with open(cache_path, encoding="utf-8") as fh:
                cached_raw = json.load(fh)
        except (OSError, ValueError):
            cached_raw = None  # caché corrupto: se re-descarga
        if cached_raw is not None:
            # Una URL inválida en la caché local también se valida (no se
            # traga como "caché corrupto"): PopulationError sale accionable.
            return parse_globfp_index(cached_raw)
    raw = []
    for aid in GLOBFP_ARTICLE_IDS:
        if should_cancel is not None and should_cancel():
            return None
        raw.extend(fetch_globfp_index((aid,), timeout=timeout))
    if should_cancel is not None and should_cancel():
        return None
    # Validar/parsear ANTES de escribir la caché: un índice remoto con una
    # URL inválida falla accionable y no queda cacheado (los reintentos no
    # quedan atrapados en la caché inválida hasta que expire el TTL).
    index = parse_globfp_index(raw)
    tmp = ""
    try:
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(suffix=".json",
                                   dir=os.path.dirname(cache_path))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(raw, fh)
        os.replace(tmp, cache_path)
        tmp = ""
    except OSError:
        pass  # sin caché: la descarga funciona igual
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return index


def validate_bbox(bbox) -> tuple[float, float, float, float]:
    """Bbox WGS 84 válido: 4 floats, xmin<xmax, ymin<ymax, rangos geográficos.

    Se valida ANTES de cualquier pedido de red (CRS-001 aplicado al bbox).
    """
    try:
        xmin, ymin, xmax, ymax = (float(v) for v in bbox)
    except (TypeError, ValueError) as exc:
        raise PopulationError(
            f"Bbox inválido ({bbox!r}): 4 números en WGS 84 "
            "(xmin, ymin, xmax, ymax).") from exc
    if not (-180.0 <= xmin < xmax <= 180.0 and -90.0 <= ymin < ymax <= 90.0):
        raise PopulationError(
            f"Bbox fuera de rango WGS 84 ({xmin}, {ymin}, {xmax}, {ymax}): "
            "requiere xmin < xmax en [-180, 180] e ymin < ymax en "
            "[-90, 90].")
    return (xmin, ymin, xmax, ymax)


def fetch_globfp_index(article_ids=GLOBFP_ARTICLE_IDS, *, timeout=60.0):
    """Descarga (red) el índice crudo de tiles de los artículos de figshare.

    Devuelve la lista JSON cruda concatenada de ``{name, download_url,
    size}``; la interpretación pura vive en `parse_globfp_index`. Levanta
    ``OSError``/``urllib.error`` con mensaje accionable si la red falla.
    CADA redirección del pedido se valida (`_GlobfpRedirectHandler`: https
    + host permitido; ver `_open_url`).
    """
    index = []
    for aid in article_ids:
        url = FIGSHARE_API.format(aid=aid)
        request = urllib.request.Request(
            url, headers={"User-Agent": GLOBFP_USER_AGENT})
        with _open_url(request, timeout) as response:
            data = json.loads(response.read(64 * 1024 * 1024).decode("utf-8"))
        if isinstance(data, list):
            index.extend(data)
    return index


def validate_globfp_download_url(url) -> str:
    """Valida la URL de descarga de un tile 3D-GloBFP antes de tocar la red.

    Exige esquema ``https://`` y un host de `GLOBFP_ALLOWED_HOSTS` (figshare /
    ndownloader.figshare.com). Se aplica al parsear el índice (remoto o caché
    local) y otra vez en `GlobfpDownloadTask._download` (defensa en
    profundidad). Devuelve la URL original (sin recortes) si es válida.
    """
    raw = str(url or "").strip()
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError as exc:
        raise PopulationError(
            f"URL de descarga 3D-GloBFP inválida ({raw!r}): {exc}.") from exc
    if parsed.scheme.lower() != "https":
        raise PopulationError(
            f"URL de descarga 3D-GloBFP inválida ({raw!r}): se exige "
            "esquema https://.")
    host = (parsed.hostname or "").lower()
    if host not in GLOBFP_ALLOWED_HOSTS:
        raise PopulationError(
            f"URL de descarga 3D-GloBFP con host no permitido ({host or raw!r}): "
            f"solo se admite {', '.join(GLOBFP_ALLOWED_HOSTS)} por https://.")
    return raw


def parse_globfp_index(raw_files):
    """Lista cruda de figshare → {nombre_zip: {"bbox", "url", "size"}}.

    Los nombres válidos son ``<gridID>_<xmin>_<ymin>_<xmax>_<ymax>...zip``;
    las entradas que no matchean (world_grid.zip, readme.txt) se descartan.
    La ``download_url`` de cada tile se valida con
    `validate_globfp_download_url` (https + host permitido): una URL
    inválida en el índice remoto o en el caché local corta con
    `PopulationError` accionable, nunca se descarga.
    """
    out = {}
    for entry in raw_files or ():
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "")
        if not name.endswith(".zip"):
            continue
        parts = name[:-4].split("_")
        if len(parts) < 5:
            continue
        try:
            grid_id = int(parts[0])
            xmin, ymin, xmax, ymax = (float(p) for p in parts[1:5])
        except ValueError:
            continue  # world_grid, readme, etc.
        url = validate_globfp_download_url(
            str(entry.get("download_url") or ""))
        out[name] = {
            "grid_id": grid_id,
            "bbox": (xmin, ymin, xmax, ymax),
            "url": url,
            "size": int(entry.get("size") or 0),
        }
    return out


def _overlap(a, b) -> float:
    return max(0.0, min(a[2], b[2]) - max(a[0], b[0])) * \
        max(0.0, min(a[3], b[3]) - max(a[1], b[1]))


def globfp_tiles_for_bbox(bbox, index):
    """Tiles 3D-GloBFP que intersectan ``bbox`` (xmin, ymin, xmax, ymax).

    ``index`` = salida de `parse_globfp_index`. Devuelve
    ``[(nombre_zip, info)]`` ordenados por solapamiento DESCENDENTE.
    """
    bbox = tuple(float(v) for v in bbox)
    hits = [(name, info) for name, info in (index or {}).items()
            if _overlap(bbox, info["bbox"]) > 0.0]
    hits.sort(key=lambda t: (-_overlap(bbox, t[1]["bbox"]),
                             t[1]["grid_id"], t[0]))
    return hits


def globfp_tile_for_bbox(bbox, index):
    """Mejor tile para ``bbox`` → ``(grid_id, url)``.

    El mejor = mayor solapamiento (empate: grid_id menor). Sin índice o sin
    intersección → `PopulationError` accionable (el índice viene de la red:
    `fetch_globfp_index` + `parse_globfp_index` en el worker).
    """
    hits = globfp_tiles_for_bbox(bbox, index)
    if not hits:
        raise PopulationError(
            "Ningún tile 3D-GloBFP intersecta el bbox indicado; descargá el "
            "índice (acción «Descargar alturas 3D-GloBFP») y revisá las "
            f"coordenadas {tuple(round(v, 3) for v in bbox)}.")
    name, info = hits[0]
    if not info.get("url"):
        raise PopulationError(
            f"El tile '{name}' no tiene URL de descarga en el índice de "
            "figshare: actualizá el índice (GLOBFP_ARTICLE_IDS).")
    return info["grid_id"], info["url"]


# --------------------------------------------------------------------------- #
# 3D-GloBFP: resolución del tile, reproyección y preparación (puro, worker)
# --------------------------------------------------------------------------- #


#: Cota defensiva del escaneo de carpetas al resolver el tile (protege la
#: apertura del diálogo contra carpetas gigantes; el layout real de la
#: descarga es `<destino>/tile_<grid_id>/*.shp`).
GLOBFP_MAX_SCAN_DIRS = 200


def _globfp_shp_candidates(folder: str) -> list[str]:
    """`.shp` DIRECTOS de `folder` + directos de cada subcarpeta `tile_*`.

    SIN walk recursivo: el layout de la descarga tiene un solo nivel bajo
    `tile_<grid_id>/`; escanear recursivamente carpetas enormes (un `last_dir`
    de usuario puede ser cualquier cosa) frenaría la apertura del diálogo.
    """
    found: list[str] = []
    try:
        entries = sorted(os.listdir(folder))
    except OSError as exc:
        raise PopulationError(
            f"3D-GloBFP: no se pudo leer la carpeta '{folder}' ({exc}).") \
            from exc
    found.extend(os.path.join(folder, name) for name in entries
                 if name.lower().endswith(".shp")
                 and os.path.isfile(os.path.join(folder, name)))
    scanned = 0
    for name in entries:
        sub = os.path.join(folder, name)
        if not name.startswith("tile_") or not os.path.isdir(sub):
            continue
        scanned += 1
        if scanned > GLOBFP_MAX_SCAN_DIRS:
            break
        try:
            inner_entries = sorted(os.listdir(sub))
        except OSError:
            continue
        for inner in inner_entries:
            candidate = os.path.join(sub, inner)
            if inner.lower().endswith(".shp") and os.path.isfile(candidate):
                found.append(candidate)
    return found


def resolve_globfp_shp(path) -> str:
    """Ruta del .shp del tile 3D-GloBFP; acepta el .shp o una CARPETA.

    La descarga (`GlobfpDownloadTask`) extrae a ``<destino>/tile_<grid_id>/``:
    si `path` es carpeta, se miran los ``*.shp`` DIRECTOS y los directos de
    cada subcarpeta ``tile_*`` (ver `_globfp_shp_candidates`), y:

    - exactamente 1 → ese;
    - varios → si solo UNO vive en una subcarpeta ``tile_<grid_id>`` → ese
      (el resto suelen ser .shp sueltos de otras fuentes);
    - 0 o ambiguo → `PopulationError` accionable.

    Un archivo que NO termina en ``.shp`` también es error accionable (el
    lector exige el par .shp/.dbf).
    """
    p = str(path or "").strip()
    if not p:
        return None
    if os.path.isfile(p):
        if not p.lower().endswith(".shp"):
            raise PopulationError(
                f"3D-GloBFP: '{p}' no es un .shp de tile: elegí el .shp "
                "descargado (la descarga lo deja en "
                "tile_<grid_id>/, junto a su .dbf).")
        return p
    if not os.path.isdir(p):
        raise PopulationError(
            f"3D-GloBFP: no existe el .shp o la carpeta '{p}'. Descargá el "
            "tile con el diálogo «Descargar alturas 3D-GloBFP» o elegí el "
            ".shp del tile.")
    found = _globfp_shp_candidates(p)
    if len(found) == 1:
        return found[0]
    if not found:
        raise PopulationError(
            f"3D-GloBFP: la carpeta '{p}' no contiene un .shp de tile. "
            "Descargá el tile con el diálogo «Descargar alturas "
            "3D-GloBFP» o elegí el .shp del tile.")
    named = [
        s for s in found
        if os.path.basename(os.path.dirname(s)).startswith("tile_")]
    if len(named) == 1:
        return named[0]
    raise PopulationError(
        f"3D-GloBFP: la carpeta '{p}' contiene {len(found)} .shp y no se "
        "puede elegir uno solo: pasá el .shp del tile concreto "
        "(la descarga lo deja en tile_<grid_id>/).")
