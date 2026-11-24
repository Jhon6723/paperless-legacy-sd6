"""Failure classification: infrastructure vs. business ACL errors.

Infrastructure failures are eligible for the native-parser fallback and are
raised as AclUnavailableError. Business failures (deterministic document or
request errors) keep raising a plain ParseError.
"""

import http.client
import io
import json
import pickle
import urllib.error
import urllib.request

import pytest

import paperless_acl_parser.parser as parser_module
from paperless_acl_parser.parser import AclOcrParser
from paperless_acl_parser.parser import AclUnavailableError
from paperless_acl_parser.parser import ParseError
from paperless_acl_parser.token_provider import TokenProviderError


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


def _http_error(url: str, status: int, payload: dict) -> urllib.error.HTTPError:
    body = json.dumps(payload).encode("utf-8")
    return urllib.error.HTTPError(
        url,
        status,
        "error",
        hdrs=None,
        fp=io.BytesIO(body),
    )


def _parse(document):
    with AclOcrParser() as parser:
        return parser.parse(document, "application/pdf")


def test_url_error_is_unavailable(document, monkeypatch):
    def fake_urlopen(request, timeout):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(AclUnavailableError) as excinfo:
        _parse(document)

    assert excinfo.value.code == "ENGINE_UNAVAILABLE"
    assert str(excinfo.value).startswith("[ENGINE_UNAVAILABLE]")


def test_timeout_error_is_unavailable(document, monkeypatch):
    def fake_urlopen(request, timeout):
        raise TimeoutError("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(AclUnavailableError) as excinfo:
        _parse(document)

    assert excinfo.value.code == "OCR_TIMEOUT"


@pytest.mark.parametrize(
    ("status", "code"),
    [(503, "ENGINE_UNAVAILABLE"), (500, "INTERNAL")],
)
def test_http_5xx_with_acl_code_is_unavailable(
    document,
    monkeypatch,
    status,
    code,
):
    def fake_urlopen(request, timeout):
        raise _http_error(
            request.full_url,
            status,
            {"error": {"code": code, "message": "infrastructure failure"}},
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(AclUnavailableError) as excinfo:
        _parse(document)

    assert excinfo.value.code == code


def test_token_provider_failure_is_unavailable(document, monkeypatch):
    def fake_resolve_token(config):
        raise TokenProviderError("token endpoint is unreachable")

    monkeypatch.setattr(parser_module, "resolve_token", fake_resolve_token)

    with pytest.raises(AclUnavailableError) as excinfo:
        _parse(document)

    assert excinfo.value.code == "ENGINE_UNAVAILABLE"


def test_non_json_success_body_is_unavailable(document, monkeypatch):
    def fake_urlopen(request, timeout):
        return _FakeResponse(b"not a json body")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(AclUnavailableError) as excinfo:
        _parse(document)

    assert excinfo.value.code == "INTERNAL"


def test_http_422_encrypted_pdf_is_not_eligible(document, monkeypatch):
    def fake_urlopen(request, timeout):
        raise _http_error(
            request.full_url,
            422,
            {"error": {"code": "ENCRYPTED_PDF", "message": "cifrado"}},
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(ParseError) as excinfo:
        _parse(document)

    assert not isinstance(excinfo.value, AclUnavailableError)
    assert "[ENCRYPTED_PDF]" in str(excinfo.value)


def test_http_400_invalid_request_is_not_eligible(document, monkeypatch):
    def fake_urlopen(request, timeout):
        raise _http_error(
            request.full_url,
            400,
            {"error": {"code": "INVALID_REQUEST", "message": "bad request"}},
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(ParseError) as excinfo:
        _parse(document)

    assert not isinstance(excinfo.value, AclUnavailableError)
    assert "[INVALID_REQUEST]" in str(excinfo.value)


def test_incomplete_read_is_unavailable_without_body(document, monkeypatch):
    def fake_urlopen(request, timeout):
        raise http.client.IncompleteRead(b"sensitive-partial-body")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(AclUnavailableError) as excinfo:
        _parse(document)

    assert excinfo.value.code == "ENGINE_UNAVAILABLE"
    assert "sensitive-partial-body" not in str(excinfo.value)


def test_invalid_utf8_success_body_is_unavailable(document, monkeypatch):
    def fake_urlopen(request, timeout):
        return _FakeResponse(b"\xff\xfe\x00")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(AclUnavailableError) as excinfo:
        _parse(document)

    assert excinfo.value.code == "INTERNAL"


def test_unavailable_error_survives_pickle_roundtrip():
    original = AclUnavailableError("ENGINE_UNAVAILABLE", "ACL unreachable")

    restored = pickle.loads(pickle.dumps(original))

    assert type(restored) is AclUnavailableError
    assert restored.code == original.code
    assert str(restored) == str(original)


def test_malformed_url_is_not_unavailable(document, monkeypatch):
    monkeypatch.setenv("PAPERLESS_ACL_URL", "acl:3010")

    with pytest.raises((ParseError, ValueError)) as excinfo:
        _parse(document)

    assert not isinstance(excinfo.value, AclUnavailableError)
