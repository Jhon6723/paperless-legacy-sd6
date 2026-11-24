"""Runtime configuration for the ACL parser plugin.

Everything comes from environment variables so the same installed package
can be switched on, tuned, or switched off (rollback) without code changes:

- PAPERLESS_ACL_URL: base URL of the ACL service, e.g. http://acl:3010.
  Unset -> the plugin declines every file (score() returns None) and the
  built-in Tesseract parser takes over. This is the Strangler rollback knob.
- PAPERLESS_ACL_TOKEN: static bearer token expected by the ACL. Local/dev
  fallback only: when the OAuth2 variables below are set, the plugin gets
  real JWTs from Keycloak instead (ADR-0012).
- PAPERLESS_ACL_OAUTH_TOKEN_URL / _CLIENT_ID / _CLIENT_SECRET / _SCOPE:
  OAuth2 Client Credentials against Keycloak. The token carries scope "acl"
  for POST /acl/v1/parse, is cached in memory per worker process and is
  renewed PAPERLESS_ACL_OAUTH_REFRESH_MARGIN_S seconds before expiry.
- PAPERLESS_ACL_TIMEOUT: seconds to wait for the synchronous parse response.
  The ACL itself polls the OCR service with its own bounded timeout; this
  value should be larger than ACL_TIMEOUT_MS.
- PAPERLESS_ACL_SCORE: parser score, default 20 (beats the built-in 10).
  Set to 0, 'none' or 'off' to disable the plugin without uninstalling it,
  or to a lower value to control rollout.
- PAPERLESS_ACL_FALLBACK: when enabled (the default), a failing ACL/OCR call
  falls back to the native Paperless-ngx parser instead of aborting the
  consume. The values 0, 'false', 'off', 'no' and 'none' (case-insensitive)
  disable it and restore the fail-fast behaviour.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class AclConfig:
    url: str | None
    token: str | None
    timeout_s: float
    score: int | None
    oauth_token_url: str | None
    oauth_client_id: str | None
    oauth_client_secret: str | None
    oauth_scope: str
    oauth_refresh_margin_s: float
    fallback_enabled: bool = True

    @property
    def enabled(self) -> bool:
        return self.url is not None and self.score is not None and self.score > 0

    @property
    def oauth_configured(self) -> bool:
        return self.oauth_token_url is not None

    @classmethod
    def from_env(cls) -> "AclConfig":
        raw_score = os.environ.get("PAPERLESS_ACL_SCORE", "20").strip().lower()
        score = (
            None
            if raw_score in ("none", "off", "0")
            else int(raw_score)
        )
        raw_fallback = os.environ.get("PAPERLESS_ACL_FALLBACK", "").strip().lower()
        fallback_enabled = raw_fallback not in ("0", "false", "off", "no", "none")
        return cls(
            url=(os.environ.get("PAPERLESS_ACL_URL") or "").rstrip("/") or None,
            token=os.environ.get("PAPERLESS_ACL_TOKEN") or None,
            timeout_s=float(os.environ.get("PAPERLESS_ACL_TIMEOUT", "60")),
            score=score,
            oauth_token_url=(
                os.environ.get("PAPERLESS_ACL_OAUTH_TOKEN_URL") or ""
            ).rstrip("/")
            or None,
            oauth_client_id=os.environ.get("PAPERLESS_ACL_OAUTH_CLIENT_ID")
            or None,
            oauth_client_secret=os.environ.get("PAPERLESS_ACL_OAUTH_CLIENT_SECRET")
            or None,
            oauth_scope=os.environ.get("PAPERLESS_ACL_OAUTH_SCOPE", "acl"),
            oauth_refresh_margin_s=float(
                os.environ.get("PAPERLESS_ACL_OAUTH_REFRESH_MARGIN_S", "15")
            ),
            fallback_enabled=fallback_enabled,
        )
