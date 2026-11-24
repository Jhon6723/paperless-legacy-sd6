"""AclOcrParser: score selection, HTTP contract and error mapping."""

import io
import json
import sys
import types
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
        "PAPERLESS_ACL_FALLBACK",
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


# ---------------------------------------------------------------------
# ADR-0015 upload metadata block
# ---------------------------------------------------------------------


def _capture_payload(enabled_env, document, monkeypatch) -> dict:
    """Run parse() against a stub ACL and return the posted payload."""
    captured = {}

    def fake_urlopen(request, timeout):
        captured["request"] = request
        return _FakeResponse(
            {
                "job_id": "job-1",
                "text": "ok",
                "page_count": 1,
                "archive_base64": None,
                "warnings": [],
            }
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with AclOcrParser() as parser:
        parser.parse(document, "application/pdf")
    return json.loads(captured["request"].data.decode("utf-8"))


def _fake_task(monkeypatch, overrides):
    """Inject a fake celery module exposing current_task.request.kwargs."""
    task = types.SimpleNamespace(
        request=types.SimpleNamespace(kwargs={"overrides": overrides}),
    )
    monkeypatch.setitem(
        sys.modules,
        "celery",
        types.SimpleNamespace(current_task=task),
    )


def _fake_models(monkeypatch, names: dict[tuple, str]):
    """Inject fake documents.models resolving pks to display names."""

    class _QS(list):
        def values_list(self, *args, **kwargs):
            return self

        def first(self):
            return self[0] if self else None

    class _Manager:
        def __init__(self, prefix: str):
            self._prefix = prefix

        def filter(self, pk=None, pk__in=None):
            if pk__in is not None:
                return _QS(
                    names[(self._prefix, i)]
                    for i in pk__in
                    if (self._prefix, i) in names
                )
            return _QS(
                names[(self._prefix, pk)]
                for _ in [0]
                if (self._prefix, pk) in names
            )

    class _Model:
        def __init__(self, prefix: str):
            self.objects = _Manager(prefix)

    monkeypatch.setitem(
        sys.modules,
        "documents",
        types.SimpleNamespace(models=None),
    )
    monkeypatch.setitem(
        sys.modules,
        "documents.models",
        types.SimpleNamespace(
            Correspondent=_Model("correspondent"),
            DocumentType=_Model("document_type"),
            Tag=_Model("tag"),
        ),
    )


def test_metadata_block_from_task_overrides(enabled_env, document, monkeypatch):
    _fake_models(
        monkeypatch,
        {("correspondent", 4): "Acme Ltda.", ("document_type", 2): "Factura"},
    )
    _fake_task(
        monkeypatch,
        types.SimpleNamespace(
            title="Factura FE-2026",
            correspondent_id=4,
            document_type_id=2,
            tag_ids=None,
            owner_id=7,
            view_users=[7, 12],
            view_groups=[3],
        ),
    )

    payload = _capture_payload(enabled_env, document, monkeypatch)

    assert payload["metadata"] == {
        "title": "Factura FE-2026",
        "correspondent": "Acme Ltda.",
        "document_type": "Factura",
        "permissions": {
            "owner_user_id": 7,
            "viewer_user_ids": [7, 12],
            "viewer_group_ids": [3],
        },
    }


def test_metadata_omitted_without_task_context(
    enabled_env,
    document,
    monkeypatch,
):
    # No celery module and no task: the payload must not carry metadata.
    monkeypatch.delitem(sys.modules, "celery", raising=False)
    monkeypatch.setitem(
        sys.modules,
        "celery",
        types.SimpleNamespace(current_task=None),
    )
    payload = _capture_payload(enabled_env, document, monkeypatch)
    assert "metadata" not in payload


def test_metadata_supports_dict_shaped_overrides(
    enabled_env,
    document,
    monkeypatch,
):
    _fake_task(
        monkeypatch,
        {"title": "Dict title", "owner_id": 3, "view_users": None},
    )
    payload = _capture_payload(enabled_env, document, monkeypatch)
    assert payload["metadata"] == {
        "title": "Dict title",
        "permissions": {"owner_user_id": 3},
    }


def test_metadata_resolves_tag_names(enabled_env, document, monkeypatch):
    _fake_models(
        monkeypatch,
        {("tag", 1): "urgente", ("tag", 2): "2026"},
    )
    _fake_task(
        monkeypatch,
        types.SimpleNamespace(
            title=None,
            correspondent_id=None,
            document_type_id=None,
            tag_ids=[1, 2, 99],
            owner_id=None,
            view_users=None,
            view_groups=None,
        ),
    )
    payload = _capture_payload(enabled_env, document, monkeypatch)
    assert payload["metadata"] == {"tags": ["urgente", "2026"]}


def test_metadata_survives_broken_overrides(enabled_env, document, monkeypatch):
    # A hostile overrides object must never abort the parse.
    class _Explodes:
        def __getattr__(self, item):
            raise RuntimeError("boom")

    _fake_task(monkeypatch, _Explodes())
    payload = _capture_payload(enabled_env, document, monkeypatch)
    assert "metadata" not in payload
