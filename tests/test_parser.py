"""AclOcrParser: score selection, HTTP contract and error mapping."""

import io
import json
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import pytest

from paperless_acl_parser.parser import AclOcrParser, ParseError


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in (
        "PAPERLESS_ACL_URL",
        "PAPERLESS_ACL_TOKEN",
        "PAPERLESS_ACL_TIMEOUT",
        "PAPERLESS_ACL_SCORE",
        "PAPERLESS_ACL_OAUTH_TOKEN_URL",
        "PAPERLESS_ACL_OAUTH_CLIENT_ID",
        "PAPERLESS_ACL_OAUTH_CLIENT_SECRET",
        "PAPERLESS_ACL_OAUTH_SCOPE",
        "PAPERLESS_ACL_OAUTH_REFRESH_MARGIN_S",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def enabled_env(monkeypatch):
    monkeypatch.setenv("PAPERLESS_ACL_URL", "http://acl:3010")
    monkeypatch.setenv("PAPERLESS_ACL_TOKEN", "test-acl-token")
    monkeypatch.setenv("PAPERLESS_ACL_SCORE", "20")


@pytest.fixture
def document(tmp_path):
    doc = tmp_path / "factura_2024_0042.pdf"
    doc.write_bytes(b"%PDF-1.4 fake content")
    return doc


class _FakeResponse:
    def __init__(self, payload: dict):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


# ---------------------------------------------------------------------
# Score / Strangler rollback
# ---------------------------------------------------------------------


def test_score_returns_none_without_url():
    assert AclOcrParser.score("application/pdf", "doc.pdf") is None


def test_score_returns_none_when_score_zero(monkeypatch):
    monkeypatch.setenv("PAPERLESS_ACL_URL", "http://acl:3010")
    monkeypatch.setenv("PAPERLESS_ACL_SCORE", "0")
    assert AclOcrParser.score("application/pdf", "doc.pdf") is None


def test_score_returns_configured_value_when_enabled(enabled_env):
    assert AclOcrParser.score("application/pdf", "doc.pdf") == 20


def test_score_ignores_unsupported_mime(enabled_env):
    assert AclOcrParser.score("text/plain", "doc.txt") is None


# ---------------------------------------------------------------------
# parse() HTTP contract
# ---------------------------------------------------------------------


def test_parse_posts_payload_and_headers(enabled_env, document, monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout):
        captured["request"] = request
        captured["timeout"] = timeout
        return _FakeResponse(
            {
                "job_id": "job-123",
                "text": "texto extraido",
                "page_count": 2,
                "archive_base64": "cGRmLWFyY2hpdmU=",
                "warnings": [],
            }
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    with AclOcrParser() as parser:
        parser.parse(document, "application/pdf")

        request = captured["request"]
        assert request.full_url == "http://acl:3010/acl/v1/parse"
        assert request.get_method() == "POST"
        assert request.get_header("Authorization") == "Bearer test-acl-token"
        assert request.get_header("Content-type") == "application/json"

        correlation = request.get_header("X-correlation-id")
        uuid.UUID(correlation)  # raises if not a valid UUID

        payload = json.loads(request.data.decode("utf-8"))
        assert payload["filename"] == "factura_2024_0042.pdf"
        assert payload["external_reference"] == "factura_2024_0042.pdf"
        assert payload["correlation_id"] == correlation
        assert payload["mime_type"] == "application/pdf"
        assert payload["document_base64"]
        assert payload["options"]["language"] == "spa"

        assert parser.get_text() == "texto extraido"
        assert parser._page_count == 2
        assert parser.get_archive_path().read_bytes() == b"pdf-archive"


def test_parse_raises_engine_unavailable_when_not_configured(document):
    with AclOcrParser() as parser:
        with pytest.raises(ParseError, match=r"\[ENGINE_UNAVAILABLE\]"):
            parser.parse(document, "application/pdf")


def test_parse_maps_acl_error_code_to_parse_error(
    enabled_env,
    document,
    monkeypatch,
):
    body = json.dumps(
        {"error": {"code": "ENCRYPTED_PDF", "message": "documento cifrado"}},
    ).encode("utf-8")

    def fake_urlopen(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url,
            422,
            "Unprocessable Entity",
            hdrs=None,
            fp=io.BytesIO(body),
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    with AclOcrParser() as parser:
        with pytest.raises(ParseError, match=r"\[ENCRYPTED_PDF\]"):
            parser.parse(document, "application/pdf")


def test_parse_maps_unknown_error_code_to_internal(
    enabled_env,
    document,
    monkeypatch,
):
    body = json.dumps({"error": {"code": "WEIRD", "message": "?"}},).encode()

    def fake_urlopen(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url, 500, "err", hdrs=None, fp=io.BytesIO(body),
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    with AclOcrParser() as parser:
        with pytest.raises(ParseError, match=r"\[INTERNAL\]"):
            parser.parse(document, "application/pdf")


def test_parse_maps_network_failure_to_engine_unavailable(
    enabled_env,
    document,
    monkeypatch,
):
    def fake_urlopen(request, timeout):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    with AclOcrParser() as parser:
        with pytest.raises(ParseError, match=r"\[ENGINE_UNAVAILABLE\]"):
            parser.parse(document, "application/pdf")


def test_parse_maps_timeout_to_ocr_timeout(
    enabled_env,
    document,
    monkeypatch,
):
    def fake_urlopen(request, timeout):
        raise TimeoutError("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    with AclOcrParser() as parser:
        with pytest.raises(ParseError, match=r"\[OCR_TIMEOUT\]"):
            parser.parse(document, "application/pdf")
