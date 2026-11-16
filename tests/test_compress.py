"""Compresión transparente: streaming `.zst`, multiframe y errores claros.

`.zst` ya no se carga entero a `BytesIO`: `open_binary` devuelve un
`io.BufferedReader` sobre el descompresor, cruza frames concatenadas y traduce
`ZstdError` a `OSError` con la ruta.
"""

import pytest

from matsimkit.compress import detect_kind, iter_binary, open_binary


def _require_zstd():
    return pytest.importorskip("zstandard")


def test_detect_kind_zstd(tmp_path):
    path = tmp_path / "x.zstd"
    path.write_bytes(b"\x28\xb5\x2f\xfd")
    assert detect_kind(str(path)) == "zst"


def test_zst_multiframe_no_se_trunca(tmp_path):
    zstandard = _require_zstd()
    data = b"link,vol_car\n" + b"".join(
        f"l{i},{i}\n".encode() for i in range(2000))
    compressor = zstandard.ZstdCompressor()
    path = tmp_path / "multi.csv.zst"
    path.write_bytes(compressor.compress(data[:100])
                     + compressor.compress(data[100:]))
    with open_binary(str(path)) as fh:
        assert fh.read() == data


def test_zst_corrupto_es_oserror_con_mensaje(tmp_path):
    _require_zstd()
    path = tmp_path / "roto.csv.zst"
    path.write_bytes(b"\x28\xb5\x2f\xfdno-es-un-frame")
    with pytest.raises(OSError) as info:
        with open_binary(str(path)) as fh:
            fh.read()
    assert "No se pudo descomprimir" in str(info.value)


def test_iter_binary_gz(tmp_path):
    import gzip

    path = tmp_path / "x.txt.gz"
    with gzip.open(path, "wb") as fh:
        fh.write(b"a" * 5000)
    assert b"".join(iter_binary(str(path), chunk=1024)) == b"a" * 5000
