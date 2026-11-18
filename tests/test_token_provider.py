"""ClientCredentialsProvider: caching, early renewal and error mapping."""

import io
import json
import urllib.error

import pytest

from paperless_acl_parser.config import AclConfig
from paperless_acl_parser.token_provider import (
    ClientCredentialsProvider,
    TokenProviderError,
    reset_provider,
    resolve_token,
)

TOKEN_URL = "http://keycloak:8080/realms/paperless-ocr/protocol/openid-connect/token"


class _FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _opener_ok(tokens, calls):
    def opener(request, timeout=None):
        calls.append(request)
        return _FakeResponse(
            {"access_token": tokens[min(len(calls), len(tokens)) - 1], "expires_in": 300}
        )

    return opener


def _provider(calls, tokens=("tok-1",), clock=None, margin=15.0):
    return ClientCredentialsProvider(
        token_url=TOKEN_URL,
        client_id="paperless-plugin",
        client_secret="secret",
        scope="acl",
        refresh_margin_s=margin,
        opener=_opener_ok(tokens, calls),
        clock=clock,
    )


def test_fetches_client_credentials_and_caches_the_token():
    calls = []
    provider = _provider(calls)

    assert provider.get_token() == "tok-1"
    assert provider.get_token() == "tok-1"
    assert len(calls) == 1

    request = calls[0]
    assert request.full_url == TOKEN_URL
    body = dict(__import__("urllib.parse").parse.parse_qsl(request.data.decode()))
    assert body["grant_type"] == "client_credentials"
    assert body["client_id"] == "paperless-plugin"
    assert body["client_secret"] == "secret"
    assert body["scope"] == "acl"


def test_renews_inside_the_refresh_margin():
    calls = []
    now = [1000.0]
    provider = _provider(
        calls,
        tokens=("tok-1", "tok-2"),
        clock=lambda: now[0],
        margin=15.0,
    )

    assert provider.get_token() == "tok-1"  # expires at t=1300
    now[0] = 1290.0  # inside the 15s margin
    assert provider.get_token() == "tok-2"
    assert len(calls) == 2


def test_missing_client_credentials_fail_closed():
    with pytest.raises(TokenProviderError):
        ClientCredentialsProvider(TOKEN_URL, "", "secret", "acl", 15.0)


def test_http_error_and_unreachable_map_to_provider_error():
    def denied(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 401, "denied", None, io.BytesIO(b""))

    provider = ClientCredentialsProvider(TOKEN_URL, "id", "s", "acl", 15.0, opener=denied)
    with pytest.raises(TokenProviderError, match="rejected"):
        provider.get_token()

    def unreachable(request, timeout=None):
        raise urllib.error.URLError("conn refused")

    provider = ClientCredentialsProvider(TOKEN_URL, "id", "s", "acl", 15.0, opener=unreachable)
    with pytest.raises(TokenProviderError, match="unreachable"):
        provider.get_token()


def test_malformed_response_maps_to_provider_error():
    def bad(request, timeout=None):
        return _FakeResponse({"unexpected": True})

    provider = ClientCredentialsProvider(TOKEN_URL, "id", "s", "acl", 15.0, opener=bad)
    with pytest.raises(TokenProviderError, match="malformed"):
        provider.get_token()


def test_resolve_token_prefers_oauth_and_falls_back_to_static(monkeypatch):
    reset_provider()
    static = AclConfig.from_env()
    assert resolve_token(static) is None

    monkeypatch.setenv("PAPERLESS_ACL_TOKEN", "legacy-token")
    assert resolve_token(AclConfig.from_env()) == "legacy-token"

    monkeypatch.setenv("PAPERLESS_ACL_OAUTH_TOKEN_URL", TOKEN_URL)
    monkeypatch.setenv("PAPERLESS_ACL_OAUTH_CLIENT_ID", "paperless-plugin")
    monkeypatch.setenv("PAPERLESS_ACL_OAUTH_CLIENT_SECRET", "secret")
    with pytest.raises(TokenProviderError):
        resolve_token(AclConfig.from_env())  # real endpoint unreachable in test

    reset_provider()
