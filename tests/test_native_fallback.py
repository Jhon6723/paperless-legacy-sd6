"""Native parser fallback enabled by PAPERLESS_ACL_FALLBACK."""

import base64
import datetime
import io
import json
import shutil
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import paperless_acl_parser.native_fallback as native_fallback
from paperless_acl_parser.parser import AclOcrParser
from paperless_acl_parser.parser import AclUnavailableError
from paperless_acl_parser.parser import ParseError

NATIVE_DATE = datetime.datetime(2024, 5, 6, 7, 8, 9)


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


class _FakeResponse:
    def __init__(self, body: bytes):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeNativeParser:
    def __init__(self, logging_group=None):
        self.logging_group = logging_group
        self._tmpdir = Path(tempfile.mkdtemp(prefix="fake-native-"))
        self._archive = self._tmpdir / "native-archive.pdf"
        self._archive.write_bytes(b"native archive")
        self.configure_calls = 0
        self.configured_with = None
        self.parse_calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def configure(self, context):
        self.configure_calls += 1
        self.configured_with = context

    def parse(self, document_path, mime_type, *, produce_archive=True):
        self.parse_calls.append((document_path, mime_type, produce_archive))

    def get_text(self):
        return "native text"

    def get_archive_path(self):
        return self._archive

    def get_page_count(self, document_path, mime_type):
        return 3

    def get_date(self):
        return NATIVE_DATE

    def extract_metadata(self, document_path, mime_type):
        return [{"source": "native"}]


class FailingNativeParser(FakeNativeParser):
    def parse(self, document_path, mime_type, *, produce_archive=True):
        raise RuntimeError("native parser exploded")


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


def _acl_down(monkeypatch):
    def fake_urlopen(request, timeout):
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


def _parse(document, *, produce_archive=True):
    with AclOcrParser() as parser:
        parser.parse(
            document,
            "application/pdf",
            produce_archive=produce_archive,
        )


def test_fallback_copies_native_results_and_archive(
    document,
    monkeypatch,
):
    created = _install_fake_native(monkeypatch)
    _acl_down(monkeypatch)

    with AclOcrParser() as parser:
        parser.parse(document, "application/pdf")

        assert parser.get_text() == "native text"
        assert parser.get_page_count(document, "application/pdf") == 3
        assert parser.get_date() == NATIVE_DATE
        assert parser.extract_metadata(
            document,
            "application/pdf",
        ) == [{"source": "native"}]

        archive = parser.get_archive_path()
        assert archive == parser._tempdir / "archive.pdf"
        assert archive is not None
        assert archive.exists()
        assert archive.read_bytes() == b"native archive"

    assert len(created) == 1
    assert not created[0]._tmpdir.exists()


def test_fallback_disabled_raises_and_does_not_instantiate(
    document,
    monkeypatch,
):
    monkeypatch.setenv("PAPERLESS_ACL_FALLBACK", "false")
    created = _install_fake_native(monkeypatch)
    _acl_down(monkeypatch)

    with pytest.raises(AclUnavailableError) as excinfo:
        _parse(document)

    assert excinfo.value.code == "ENGINE_UNAVAILABLE"
    assert created == []


def test_business_4xx_does_not_fallback(document, monkeypatch):
    created = _install_fake_native(monkeypatch)
    _acl_business_error(monkeypatch, 422, "ENCRYPTED_PDF")

    with pytest.raises(ParseError) as excinfo:
        _parse(document)

    assert not isinstance(excinfo.value, AclUnavailableError)
    assert "[ENCRYPTED_PDF]" in str(excinfo.value)
    assert created == []


def test_malformed_url_does_not_fallback(document, monkeypatch):
    monkeypatch.setenv("PAPERLESS_ACL_URL", "acl:3010")
    created = _install_fake_native(monkeypatch)

    with pytest.raises(ParseError) as excinfo:
        _parse(document)

    assert not isinstance(excinfo.value, AclUnavailableError)
    assert created == []


def test_healthy_acl_does_not_instantiate_native(document, monkeypatch):
    created = _install_fake_native(monkeypatch)
    _acl_healthy(monkeypatch)

    with AclOcrParser() as parser:
        parser.parse(document, "application/pdf")

        assert parser.get_text() == "acl text"
        archive = parser.get_archive_path()
        assert archive is not None
        assert archive.read_bytes() == b"acl archive"

    assert created == []


def test_native_failure_wraps_both_causes(document, monkeypatch):
    _install_fake_native(monkeypatch, FailingNativeParser)
    _acl_down(monkeypatch)

    with pytest.raises(ParseError) as excinfo:
        _parse(document)

    assert not isinstance(excinfo.value, AclUnavailableError)
    message = str(excinfo.value)
    assert "ACL failed" in message
    assert "native parser exploded" in message
    assert isinstance(excinfo.value.__cause__, RuntimeError)


def test_import_error_rethrows_original_acl_error(document, monkeypatch):
    def boom():
        raise ImportError("paperless is not installed")

    monkeypatch.setattr(native_fallback, "load_native_parser_class", boom)
    _acl_down(monkeypatch)

    with pytest.raises(AclUnavailableError) as excinfo:
        _parse(document)

    assert excinfo.value.code == "ENGINE_UNAVAILABLE"
    assert "ACL unreachable" in str(excinfo.value)


def test_produce_archive_is_forwarded(document, monkeypatch):
    created = _install_fake_native(monkeypatch)
    _acl_down(monkeypatch)

    _parse(document, produce_archive=False)

    assert created[0].parse_calls[0][2] is False


def test_context_is_forwarded_only_when_configured(document, monkeypatch):
    created = _install_fake_native(monkeypatch)
    _acl_down(monkeypatch)
    context = object()

    with AclOcrParser() as parser:
        parser.configure(context)
        parser.parse(document, "application/pdf")

    assert created[0].configured_with is context

    with AclOcrParser() as parser:
        parser.parse(document, "application/pdf")

    assert created[1].configure_calls == 0
