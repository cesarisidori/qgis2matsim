"""Tests de `qgis2matsim/pt2matsim_download.py` sin red (urlopen falseado)."""

import hashlib

import pytest

pytest.importorskip("qgis.core", reason="requiere PyQGIS instalado")

from qgis.core import QgsFeedback  # noqa: E402
from qgis2matsim import pt2matsim_download as pd  # noqa: E402

JAR_NAME = "pt2matsim-26.12.1-shaded.jar"


class _FakeResponse:
    """Respuesta mínima de urllib: `read(size)` + `headers` + contexto."""

    def __init__(self, payload, content_length=True):
        self._payload = payload
        self._offset = 0
        self.headers = {}
        if content_length:
            self.headers["Content-Length"] = str(len(payload))

    def read(self, size=-1):
        if size is None or size < 0:
            chunk = self._payload[self._offset:]
        else:
            chunk = self._payload[self._offset:self._offset + size]
        self._offset += len(chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def _install_urlopen(monkeypatch, responses):
    """Sustituye `urllib.request.urlopen` y registra las peticiones."""
    calls = []

    def fake_urlopen(request, timeout=None):
        url = getattr(request, "full_url", str(request))
        header = request.get_header("User-agent") if hasattr(
            request, "get_header") else ""
        calls.append((url, header, timeout))
        response = responses[url]
        if isinstance(response, BaseException):
            raise response
        return response

    monkeypatch.setattr(pd.urllib.request, "urlopen", fake_urlopen)
    return calls


def _healthy(payload, content_length=True):
    digest = hashlib.sha1(payload).hexdigest()
    return {
        pd.PT2MATSIM_CHECKSUM_URL: _FakeResponse(
            f"{digest.upper()}  {JAR_NAME}\n".encode("ascii"),
            content_length=content_length),
        pd.PT2MATSIM_JAR_URL: _FakeResponse(
            payload, content_length=content_length),
    }


def _task(tmp_path, name=JAR_NAME):
    target = tmp_path / "descargas" / name
    return pd.Pt2matsimDownloadTask(str(target)), target


def _log(task):
    return "\n".join(task.log_lines)


def test_descarga_verifica_sha1_y_escribe_el_jar(qgis_app, tmp_path, monkeypatch):
    payload = b"PK\x03\x04" + b"jar-bytes-" * 120_000
    calls = _install_urlopen(monkeypatch, _healthy(payload))
    task, target = _task(tmp_path)
    try:
        assert task.run() is True, task.error_msg
        assert task.jar_path == str(target)
        assert target.read_bytes() == payload
        log = _log(task)
        assert "destino" in log.lower()
        assert "%" in log and "MB" in log
        assert log.rstrip().endswith("s).")
        # El sha1 publicado se baja ANTES del JAR.
        assert [call[0] for call in calls] == [
            pd.PT2MATSIM_CHECKSUM_URL, pd.PT2MATSIM_JAR_URL]
        assert "QGIS2MATSim" in calls[0][1]
    finally:
        task.deleteLater()


def test_descarga_sin_content_length_no_rompe(qgis_app, tmp_path, monkeypatch):
    payload = b"PK\x03\x04" + b"chunk" * 70_000
    _install_urlopen(monkeypatch, _healthy(payload, content_length=False))
    task, target = _task(tmp_path)
    try:
        assert task.run() is True, task.error_msg
        assert target.read_bytes() == payload
        assert "tamaño desconocido" in _log(task)
    finally:
        task.deleteLater()


def test_checksum_que_no_coincide_borra_el_temporal(qgis_app, tmp_path,
                                                    monkeypatch):
    payload = b"PK\x03\x04" + b"contenido" * 1000
    responses = _healthy(payload)
    responses[pd.PT2MATSIM_CHECKSUM_URL] = _FakeResponse(
        (hashlib.sha1(b"otro archivo").hexdigest() + "\n").encode("ascii"))
    _install_urlopen(monkeypatch, responses)
    task, target = _task(tmp_path)
    try:
        assert task.run() is False
        assert task.jar_path == ""
        assert not target.exists()
        assert not list(target.parent.glob("*.part"))
        assert "checksum" in task.error_msg.lower()
        assert "reintenta" in task.error_msg.lower()
    finally:
        task.deleteLater()


def test_checksum_ilegible_es_error_accionable(qgis_app, tmp_path, monkeypatch):
    payload = b"PK\x03\x04" + b"x" * 10
    responses = _healthy(payload)
    responses[pd.PT2MATSIM_CHECKSUM_URL] = _FakeResponse(b"no es un sha1\n")
    calls = _install_urlopen(monkeypatch, responses)
    task, target = _task(tmp_path)
    try:
        assert task.run() is False
        assert "sha1 válido" in task.error_msg
        assert [call[0] for call in calls] == [pd.PT2MATSIM_CHECKSUM_URL]
        assert not target.exists()
    finally:
        task.deleteLater()


def test_normaliza_el_sha1_del_formato_maven():
    digest = "A" * 40
    assert pd.normalize_sha1(f"{digest}  {JAR_NAME}\n") == digest.lower()
    assert pd.normalize_sha1(digest.lower()) == digest.lower()
    assert pd.normalize_sha1("") == ""
    assert pd.normalize_sha1("sin checksum") == ""


def test_cancelacion_con_feedback_no_escribe_nada(qgis_app, tmp_path,
                                                  monkeypatch):
    payload = b"PK\x03\x04" + b"x" * 10
    calls = _install_urlopen(monkeypatch, _healthy(payload))
    feedback = QgsFeedback()
    feedback.cancel()
    target = tmp_path / "descargas" / JAR_NAME
    task = pd.Pt2matsimDownloadTask(str(target), feedback=feedback)
    try:
        assert task.run() is False
        assert task.finished_ok is False
        assert "cancelada" in task.error_msg.lower()
        assert not target.exists()
        assert calls == []
    finally:
        task.deleteLater()


def test_error_de_red_se_clasifica(qgis_app, tmp_path, monkeypatch):
    responses = _healthy(b"PK\x03\x04")
    responses[pd.PT2MATSIM_CHECKSUM_URL] = ConnectionResetError(
        "connection reset by peer")
    _install_urlopen(monkeypatch, responses)
    task, target = _task(tmp_path)
    try:
        assert task.run() is False
        assert "Sin conexión a internet" in task.error_msg
        assert "[error]" in _log(task)
        assert not target.exists()
    finally:
        task.deleteLater()


def test_no_sobrescribe_un_jar_existente(qgis_app, tmp_path, monkeypatch):
    payload = b"PK\x03\x04" + b"nuevo"
    calls = _install_urlopen(monkeypatch, _healthy(payload))
    task, target = _task(tmp_path)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"jar previo del usuario")
    try:
        assert task.run() is False
        assert target.read_bytes() == b"jar previo del usuario"
        assert calls == []
        assert "no se sobrescribe" in task.error_msg.lower()
    finally:
        task.deleteLater()


def test_checksum_url_deriva_del_jar_fijado():
    assert pd.PT2MATSIM_JAR_URL == (
        "https://repo.matsim.org/repository/matsim/org/matsim/pt2matsim/"
        "26.12.1/pt2matsim-26.12.1-shaded.jar")
    assert pd.PT2MATSIM_CHECKSUM_URL == pd.PT2MATSIM_JAR_URL + ".sha1"


class _CancellingResponse(_FakeResponse):
    """Cancela el feedback después del primer chunk (mitad de descarga)."""

    def __init__(self, payload, feedback, cancel_after=1):
        super().__init__(payload)
        self._feedback = feedback
        self._cancel_after = cancel_after
        self._reads = 0

    def read(self, size=-1):
        chunk = super().read(size)
        self._reads += 1
        if self._reads >= self._cancel_after and self._feedback is not None:
            self._feedback.cancel()
        return chunk


class _IncompleteResponse(_FakeResponse):
    """Corta la conexión a mitad de la descarga (segundo chunk)."""

    def read(self, size=-1):
        if self._offset > 0:
            import http.client

            raise http.client.IncompleteRead(b"parcial")
        return super().read(size)


def test_cancelacion_a_mitad_borra_el_part(qgis_app, tmp_path, monkeypatch):
    payload = b"PK\x03\x04" + b"chunk-" * 400_000  # > 2 chunks de 1 MB
    feedback = QgsFeedback()
    jar_response = _CancellingResponse(payload, feedback)
    digest = hashlib.sha1(payload).hexdigest()
    responses = {
        pd.PT2MATSIM_CHECKSUM_URL: _FakeResponse(digest.encode("ascii")),
        pd.PT2MATSIM_JAR_URL: jar_response,
    }
    _install_urlopen(monkeypatch, responses)
    target = tmp_path / "descargas" / JAR_NAME
    task = pd.Pt2matsimDownloadTask(str(target), feedback=feedback)
    try:
        assert task.run() is False
        assert "cancelada" in task.error_msg.lower()
        assert not target.exists()
        assert not target.with_suffix(target.suffix + ".part").exists()
    finally:
        task.deleteLater()


def test_incomplete_read_a_mitad_borra_el_part_y_avisa(qgis_app, tmp_path,
                                                      monkeypatch):
    import http.client

    payload = b"PK\x03\x04" + b"chunk-" * 400_000
    digest = hashlib.sha1(payload).hexdigest()
    responses = {
        pd.PT2MATSIM_CHECKSUM_URL: _FakeResponse(digest.encode("ascii")),
        pd.PT2MATSIM_JAR_URL: _IncompleteResponse(payload),
    }
    _install_urlopen(monkeypatch, responses)
    task, target = _task(tmp_path)
    try:
        assert task.run() is False
        assert "falló" in task.error_msg.lower()
        assert not target.exists()
        assert not target.with_suffix(target.suffix + ".part").exists()
    finally:
        task.deleteLater()
