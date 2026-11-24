"""Legacy-path marker, degradation logs and versioned fallback outcomes."""

import base64
import datetime
import io
import json
import logging
import shutil
import sys
import tempfile
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import paperless_acl_parser.native_fallback as native_fallback
import paperless_acl_parser.parser as parser_module
from paperless_acl_parser import legacy_marker
from paperless_acl_parser.parser import AclOcrParser
from paperless_acl_parser.parser import AclUnavailableError
from paperless_acl_parser.parser import ParseError

LOGGER = "paperless.parsing.acl"


@pytest.fixture(autouse=True)
def _markers(tmp_path, monkeypatch):
    marker_dir = tmp_path / "markers"
    monkeypatch.setattr(parser_module, "_marker_dir", lambda: marker_dir)
    return marker_dir


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in (
        "PAPERLESS_ACL_URL",
        "PAPERLESS_ACL_TOKEN",
        "PAPERLESS_ACL_TIMEOUT",
        "PAPERLESS_ACL_SCORE",
        "PAPERLESS_ACL_FALLBACK",
        "PAPERLESS_ACL_OAUTH_TOKEN_URL",
        "PAPERLESS_ACL_OAUTH_CLIENT_ID",
        "PAPERLESS_ACL_OAUTH_CLIENT_SECRET",
        "PAPERLESS_ACL_OAUTH_SCOPE",
        "PAPERLESS_ACL_OAUTH_REFRESH_MARGIN_S",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PAPERLESS_ACL_URL", "http://acl:3010")
    monkeypatch.setenv("PAPERLESS_ACL_SCORE", "20")
    monkeypatch.setenv("PAPERLESS_ACL_TOKEN", "test-acl-token")


@pytest.fixture
def document(tmp_path):
    doc = tmp_path / "synthetic.pdf"
    doc.write_bytes(b"%PDF-1.4 synthetic content")
    return doc


class FakeNativeParser:
    def __init__(self, logging_group=None):
        self.logging_group = logging_group
        self._tmpdir = Path(tempfile.mkdtemp(prefix="fake-native-"))
        self._archive = self._tmpdir / "native-archive.pdf"
        self._archive.write_bytes(b"native archive")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def configure(self, context):
        pass

    def parse(self, document_path, mime_type, *, produce_archive=True):
        pass

    def get_text(self):
        return "native text"

    def get_archive_path(self):
        return self._archive

    def get_page_count(self, document_path, mime_type):
        return 3

    def get_date(self):
        return datetime.datetime(2024, 5, 6, 7, 8, 9)

    def extract_metadata(self, document_path, mime_type):
        return [{"source": "native"}]


class FailingNativeParser(FakeNativeParser):
    def parse(self, document_path, mime_type, *, produce_archive=True):
        raise RuntimeError("native parser exploded")


class _FakeResponse:
    def __init__(self, body: bytes):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _install_fake_native(monkeypatch, parser_cls=FakeNativeParser):
    created = []

    def factory(logging_group=None):
        instance = parser_cls(logging_group)
        created.append(instance)
        return instance

    monkeypatch.setattr(
        native_fallback,
        "load_native_parser_class",
        lambda: factory,
    )
    return created


def _acl_down(monkeypatch, captured=None):
    def fake_urlopen(request, timeout):
        if captured is not None:
            captured.append(request)
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)


def _acl_healthy(monkeypatch):
    payload = {
        "job_id": "job-1",
        "text": "acl text",
        "page_count": 1,
        "archive_base64": base64.b64encode(b"acl archive").decode("ascii"),
        "warnings": [],
    }

    def fake_urlopen(request, timeout):
        return _FakeResponse(json.dumps(payload).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)


def _acl_business_error(monkeypatch, status, code):
    body = json.dumps(
        {"error": {"code": code, "message": "business failure"}},
    ).encode("utf-8")

    def fake_urlopen(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url,
            status,
            "error",
            hdrs=None,
            fp=io.BytesIO(body),
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)


def _fake_task(monkeypatch, overrides):
    task = types.SimpleNamespace(
        request=types.SimpleNamespace(kwargs={"overrides": overrides}),
    )
    monkeypatch.setitem(
        sys.modules,
        "celery",
        types.SimpleNamespace(current_task=task),
    )


def _parse(document, *, produce_archive=True):
    with AclOcrParser() as parser:
        parser.parse(
            document,
            "application/pdf",
            produce_archive=produce_archive,
        )
    return parser


def _marker_path(marker_dir, document):
    checksum = legacy_marker.file_md5(document)
    return marker_dir / f"{checksum}.json"


def _degradation_records(caplog):
    return [
        record
        for record in caplog.records
        if record.name == LOGGER
        and record.levelno == logging.WARNING
        and "falling back" in record.getMessage()
    ]


def test_successful_fallback_writes_marker(_markers, document, monkeypatch):
    _install_fake_native(monkeypatch)
    _acl_down(monkeypatch)

    parser = _parse(document)

    path = _marker_path(_markers, document)
    assert path.exists()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["correlation_id"] == parser._correlation_id
    assert data["filename"] == document.name
    assert data["error_code"] == "ENGINE_UNAVAILABLE"
    assert "ACL unreachable" in data["reason"]
    assert data["parser"] == "RasterisedDocumentParser"
    assert "upload_metadata" not in data

    timestamp = datetime.datetime.fromisoformat(data["timestamp"])
    assert timestamp.tzinfo is not None
    assert timestamp.utcoffset() == datetime.timedelta(0)


def test_marker_and_log_share_acl_correlation_id(
    _markers,
    document,
    monkeypatch,
    caplog,
):
    caplog.set_level(logging.INFO, logger=LOGGER)
    _install_fake_native(monkeypatch)
    captured = []
    _acl_down(monkeypatch, captured)

    _parse(document)

    request = captured[0]
    correlation_id = request.get_header("X-correlation-id")
    data = json.loads(
        _marker_path(_markers, document).read_text(encoding="utf-8"),
    )
    assert data["correlation_id"] == correlation_id

    warnings = _degradation_records(caplog)
    assert len(warnings) == 1
    assert correlation_id in warnings[0].getMessage()


def test_healthy_parse_removes_stale_marker(_markers, document, monkeypatch):
    checksum = legacy_marker.file_md5(document)
    legacy_marker.write_marker(_markers, checksum, {"old": True})
    assert (_markers / f"{checksum}.json").exists()
    _install_fake_native(monkeypatch)
    _acl_healthy(monkeypatch)

    _parse(document)

    assert not (_markers / f"{checksum}.json").exists()
    assert list(_markers.glob("*.json")) == []


def test_no_marker_when_fallback_disabled(_markers, document, monkeypatch):
    monkeypatch.setenv("PAPERLESS_ACL_FALLBACK", "false")
    _install_fake_native(monkeypatch)
    _acl_down(monkeypatch)

    with pytest.raises(AclUnavailableError):
        _parse(document)

    assert list(_markers.glob("*.json")) == []


def test_no_marker_on_business_error(_markers, document, monkeypatch):
    created = _install_fake_native(monkeypatch)
    _acl_business_error(monkeypatch, 422, "ENCRYPTED_PDF")

    with pytest.raises(ParseError) as excinfo:
        _parse(document)

    assert not isinstance(excinfo.value, AclUnavailableError)
    assert created == []
    assert list(_markers.glob("*.json")) == []


def test_no_marker_when_native_fails(_markers, document, monkeypatch):
    _install_fake_native(monkeypatch, FailingNativeParser)
    _acl_down(monkeypatch)

    with pytest.raises(ParseError):
        _parse(document)

    assert list(_markers.glob("*.json")) == []


def test_unusable_marker_dir_does_not_break_parse(
    _markers,
    tmp_path,
    document,
    monkeypatch,
    caplog,
):
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setattr(
        parser_module,
        "_marker_dir",
        lambda: blocker / "markers",
    )
    _install_fake_native(monkeypatch)
    _acl_down(monkeypatch)

    parser = _parse(document)

    assert parser.get_text() == "native text"
    assert any(
        "Could not write the legacy-path marker" in record.getMessage()
        for record in caplog.records
        if record.name == LOGGER
    )


def test_legacy_flags_after_successful_fallback(document, monkeypatch):
    _install_fake_native(monkeypatch)
    _acl_down(monkeypatch)

    parser = _parse(document)

    assert parser.processed_by_legacy_path is True
    assert parser.degradation_reason is not None
    assert "ENGINE_UNAVAILABLE" in parser.degradation_reason


def test_flags_stay_clean_on_healthy_acl(document, monkeypatch):
    _install_fake_native(monkeypatch)
    _acl_healthy(monkeypatch)

    parser = _parse(document)

    assert parser.processed_by_legacy_path is False
    assert parser.degradation_reason is None


def test_degradation_warning_and_completion_info(
    document,
    monkeypatch,
    caplog,
):
    caplog.set_level(logging.INFO, logger=LOGGER)
    _install_fake_native(monkeypatch)
    captured = []
    _acl_down(monkeypatch, captured)

    _parse(document)

    correlation_id = captured[0].get_header("X-correlation-id")
    warnings = _degradation_records(caplog)
    assert len(warnings) == 1
    warning = warnings[0].getMessage()
    assert correlation_id in warning
    assert document.name in warning
    assert "error_code=ENGINE_UNAVAILABLE" in warning

    infos = [
        record
        for record in caplog.records
        if record.name == LOGGER and record.levelno == logging.INFO
    ]
    assert len(infos) == 1
    assert correlation_id in infos[0].getMessage()


def test_error_log_when_native_fails(document, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    _install_fake_native(monkeypatch, FailingNativeParser)
    captured = []
    _acl_down(monkeypatch, captured)

    with pytest.raises(ParseError):
        _parse(document)

    correlation_id = captured[0].get_header("X-correlation-id")
    errors = [
        record
        for record in caplog.records
        if record.name == LOGGER and record.levelno == logging.ERROR
    ]
    assert len(errors) == 1
    assert correlation_id in errors[0].getMessage()


def test_no_degradation_warning_when_disabled(
    document,
    monkeypatch,
    caplog,
):
    caplog.set_level(logging.INFO, logger=LOGGER)
    monkeypatch.setenv("PAPERLESS_ACL_FALLBACK", "false")
    _install_fake_native(monkeypatch)
    _acl_down(monkeypatch)

    with pytest.raises(AclUnavailableError):
        _parse(document)

    assert _degradation_records(caplog) == []


def test_upload_metadata_only_in_marker(
    _markers,
    document,
    monkeypatch,
    caplog,
):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    _fake_task(
        monkeypatch,
        types.SimpleNamespace(
            title="SECRET-TITLE-XYZ",
            correspondent_id=None,
            document_type_id=None,
            tag_ids=None,
            owner_id=7,
            view_users=None,
            view_groups=None,
        ),
    )
    _install_fake_native(monkeypatch)
    _acl_down(monkeypatch)

    _parse(document)

    data = json.loads(
        _marker_path(_markers, document).read_text(encoding="utf-8"),
    )
    assert data["upload_metadata"]["title"] == "SECRET-TITLE-XYZ"
    assert data["upload_metadata"]["permissions"]["owner_user_id"] == 7
    assert all(
        "SECRET-TITLE-XYZ" not in record.getMessage()
        for record in caplog.records
    )


def test_write_marker_is_atomic_and_validates_checksum(_markers):
    checksum = "a" * 32

    legacy_marker.write_marker(_markers, checksum, {"value": 1})

    assert sorted(path.name for path in _markers.iterdir()) == [
        f"{checksum}.json",
    ]
    with pytest.raises(ValueError):
        legacy_marker.write_marker(_markers, "../x", {"value": 1})
    assert sorted(path.name for path in _markers.iterdir()) == [
        f"{checksum}.json",
    ]


def test_read_and_clear_marker(_markers, document, tmp_path):
    checksum = legacy_marker.file_md5(document)
    legacy_marker.write_marker(_markers, checksum, {"hello": "world"})

    assert legacy_marker.read_marker(_markers, checksum) == {"hello": "world"}
    assert legacy_marker.clear_marker(_markers, checksum) is True
    assert legacy_marker.read_marker(_markers, checksum) is None
    assert legacy_marker.clear_marker(_markers, checksum) is False

    legacy_marker.write_marker(_markers, checksum, {"hello": "world"})
    legacy_marker.clear_marker_for_file(_markers, document)
    assert legacy_marker.read_marker(_markers, checksum) is None

    legacy_marker.clear_marker_for_file(tmp_path / "missing", document)
