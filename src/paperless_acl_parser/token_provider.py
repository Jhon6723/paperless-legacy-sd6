"""OAuth2 Client Credentials token provider for the ACL surface (ADR-0012).

The plugin calls the ACL as the confidential client ``paperless-plugin``
(scope ``acl``, audience ``acl-api``). Tokens are cached in memory per
worker process — fine under Celery prefork — and renewed
``oauth_refresh_margin_s`` seconds before the declared expiry so an
in-flight parse never presents a token about to die.

When the OAuth2 variables are not configured the plugin falls back to the
static ``PAPERLESS_ACL_TOKEN`` (local/dev only). A token endpoint failure
raises ``TokenProviderError``; the parser maps it to
``[ENGINE_UNAVAILABLE]`` so Paperless retries the document later.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from paperless_acl_parser.config import AclConfig


class TokenProviderError(Exception):
    """The OAuth2 token endpoint rejected or could not be reached."""


class ClientCredentialsProvider:
    """Fetches and caches client-credentials access tokens."""

    def __init__(
        self,
        token_url: str,
        client_id: str,
        client_secret: str,
        scope: str,
        refresh_margin_s: float,
        *,
        opener: Callable | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if not client_id or not client_secret:
            raise TokenProviderError(
                "PAPERLESS_ACL_OAUTH_CLIENT_ID and "
                "PAPERLESS_ACL_OAUTH_CLIENT_SECRET are required when "
                "PAPERLESS_ACL_OAUTH_TOKEN_URL is set",
            )
        self._token_url = token_url
        self._client_id = client_id
        self._client_secret = client_secret
        self._scope = scope
        self._refresh_margin_s = refresh_margin_s
        self._opener = opener or urllib.request.urlopen
        self._clock = clock or time.monotonic
        self._cached_token: str | None = None
        self._expires_at: float = 0.0

    def get_token(self) -> str:
        if (
            self._cached_token is not None
            and self._clock() < self._expires_at - self._refresh_margin_s
        ):
            return self._cached_token

        body = urllib.parse.urlencode(
            {
                "grant_type": "client_credentials",
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "scope": self._scope,
            }
        ).encode("utf-8")
        request = urllib.request.Request(
            self._token_url,
            data=body,
            method="POST",
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
        try:
            with self._opener(request, timeout=30) as response:
                data = json.loads(response.read())
        except urllib.error.HTTPError as e:
            raise TokenProviderError(
                f"token endpoint rejected the credentials (HTTP {e.code})"
            ) from e
        except (urllib.error.URLError, OSError) as e:
            raise TokenProviderError(
                "token endpoint is unreachable"
            ) from e

        token = data.get("access_token")
        if not isinstance(token, str) or not token:
            raise TokenProviderError(
                "token endpoint returned a malformed response"
            )

        expires_in = data.get("expires_in")
        lifetime = float(expires_in) if isinstance(expires_in, (int, float)) and expires_in > 0 else 60.0
        self._cached_token = token
        self._expires_at = self._clock() + lifetime
        return token


_provider: ClientCredentialsProvider | None = None


def reset_provider() -> None:
    """Drop the cached provider — used by tests."""
    global _provider
    _provider = None


def resolve_token(config: AclConfig) -> str | None:
    """Return the bearer token for the ACL: OAuth2 when configured, else the
    static PAPERLESS_ACL_TOKEN fallback (or None)."""
    global _provider

    if not config.oauth_configured:
        return config.token

    if _provider is None:
        _provider = ClientCredentialsProvider(
            token_url=config.oauth_token_url or "",
            client_id=config.oauth_client_id or "",
            client_secret=config.oauth_client_secret or "",
            scope=config.oauth_scope,
            refresh_margin_s=config.oauth_refresh_margin_s,
        )
    return _provider.get_token()
