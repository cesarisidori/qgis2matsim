"""Compresión de archivos de escenario: .gz, .bz2, .zst.

Detección por extensión y, como respaldo, magic bytes (IOUtils.java de matsim-libs
acepta .gz/.bz2/.zst; eqasim emite output_events.xml.zst).
- .gz y .bz2: stdlib.
- .zst: requiere `zstandard` (extra `fast`); sin él, error con mensaje claro.
  La lectura es STREAMING (`io.BufferedReader` sobre el descompresor) y cruza
  frames concatenadas (`read_across_frames=True`): un `cat a.zst b.zst` no se
  trunca. Los errores de descompresión se traducen a `OSError` con el archivo
  en el mensaje (un .zst corrupto no llega como excepción de `zstandard`).
Hard deps = stdlib: este módulo nunca debe importar nada no-stdlib en el import.
"""
from __future__ import annotations

import bz2
import gzip
import io
import os
from typing import BinaryIO, ContextManager, Iterator

GZ_MAGIC = b"\x1f\x8b"
BZ2_MAGIC = b"BZh"
ZST_MAGIC = b"\x28\xb5\x2f\xfd"


class CompressUnavailable(RuntimeError):
    """La compresión solicitada (.zst) no tiene backend instalado."""


def detect_kind(path: str, peek: bytes | None = None) -> str | None:
    """Devuelve 'gz' | 'bz2' | 'zst' | None para un archivo."""
    low = path.lower()
    if low.endswith(".gz"):
        return "gz"
    if low.endswith(".bz2"):
        return "bz2"
    if low.endswith(".zst") or low.endswith(".zstd"):
        return "zst"
    if os.path.exists(path):
        head = peek if peek is not None else _peek_magic(path)
    else:
        head = peek if peek is not None else b""
    if head.startswith(GZ_MAGIC):
        return "gz"
    if head.startswith(BZ2_MAGIC):
        return "bz2"
    if head.startswith(ZST_MAGIC):
        return "zst"
    return None


def _peek_magic(path: str, n: int = 8) -> bytes:
    with open(path, "rb") as fh:
        return fh.read(n)


class _ZstdStream(io.RawIOBase):
    """Stream binario de un `.zst` que traduce los errores de zstandard.

    `readinto` es lo único que necesita `io.BufferedReader`; cualquier
    `ZstdError` (frame corrupta, truncada, parámetros no soportados) se
    convierte en `OSError` con la ruta, de modo que la capa de arriba muestre
    un error accionable y no «Error inesperado».
    """

    def __init__(self, fh: BinaryIO, path: str) -> None:
        self._fh = fh
        self._path = path
        try:
            import zstandard  # type: ignore
        except ImportError:  # pragma: no cover - cubierto por test aparte
            self._fh.close()
            raise CompressUnavailable(
                "Compresión .zst requiere el paquete 'zstandard' "
                "(pip install matsimkit[fast]).")
        self._zstd_error = zstandard.ZstdError
        try:
            self._reader = zstandard.ZstdDecompressor().stream_reader(
                fh, read_across_frames=True)
        except TypeError:  # zstandard antiguo sin el parámetro
            self._reader = zstandard.ZstdDecompressor().stream_reader(fh)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        try:
            data = self._reader.read(len(buffer))
        except self._zstd_error as exc:
            raise OSError(
                f"No se pudo descomprimir {self._path}: {exc}") from exc
        count = len(data)
        buffer[:count] = data
        return count

    def close(self) -> None:
        try:
            self._reader.close()
        except Exception:  # noqa: BLE001 - cerrar nunca debe enmascarar el flujo
            pass
        finally:
            self._fh.close()
            super().close()


def open_binary(path: str) -> ContextManager[BinaryIO]:
    """Abre un archivo de escenario para lectura binaria transparente.

    `.zst` devuelve un `io.BufferedReader` real (streaming, no `BytesIO`).
    """
    kind = detect_kind(path)
    if kind == "gz":
        return gzip.open(path, "rb")
    if kind == "bz2":
        return bz2.open(path, "rb")
    if kind == "zst":
        raw = open(path, "rb")
        try:
            stream = _ZstdStream(raw, path)
        except Exception:
            raw.close()
            raise
        return io.BufferedReader(stream)
    return open(path, "rb")


def iter_binary(path: str, chunk: int = 1 << 20) -> Iterator[bytes]:
    """Itera bloques descomprimidos de un archivo de escenario."""
    with open_binary(path) as fh:
        while True:
            block = fh.read(chunk)
            if not block:
                return
            yield block


def write_bytes(path: str, data: bytes) -> None:
    """Escribe bytes respetando la compresión indicada por la extensión."""
    kind = detect_kind(path)
    if kind == "gz":
        with gzip.open(path, "wb", compresslevel=6) as fh:
            fh.write(data)
        return
    if kind == "bz2":
        with bz2.open(path, "wb") as fh:
            fh.write(data)
        return
    if kind == "zst":
        try:
            import zstandard  # type: ignore
        except ImportError as exc:
            raise CompressUnavailable(
                "Escritura .zst requiere el paquete 'zstandard' (matsimkit[fast])."
            ) from exc
        cctx = zstandard.ZstdCompressor()
        with open(path, "wb") as fh:
            fh.write(cctx.compress(data))
        return
    with open(path, "wb") as fh:
        fh.write(data)


def copy_verbatim(src: str, dst: str) -> None:
    """Copia bytes idénticos (passthrough R0), conservando compresión."""
    import shutil

    shutil.copyfile(src, dst)


def strip_ext(path: str) -> str:
    """Quita sufijos de compresión (.gz/.bz2/.zst/.zstd) de un nombre de archivo."""
    low = path.lower()
    for suf in (".gz", ".bz2", ".zst", ".zstd"):
        if low.endswith(suf):
            return path[: -len(suf)]
    return path


def is_zst_available() -> bool:
    try:
        import zstandard  # type: ignore # noqa: F401
        return True
    except ImportError:
        return False
