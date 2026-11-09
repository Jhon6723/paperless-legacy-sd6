"""Runtime configuration for the ACL parser plugin.

Everything comes from environment variables so the same installed package
can be switched on, tuned, or switched off (rollback) without code changes:

- PAPERLESS_ACL_URL: base URL of the ACL service, e.g. http://acl:3010.
  Unset -> the plugin declines every file (score() returns None) and the
  built-in Tesseract parser takes over. This is the Strangler rollback knob.
- PAPERLESS_ACL_TOKEN: bearer token expected by the ACL. Until Keycloak is
  wired in (oauth2 client credentials, scope "acl"), this carries the
  static bearer token shared with the ACL service.
- PAPERLESS_ACL_TIMEOUT: seconds to wait for the synchronous parse response.
  The ACL itself polls the OCR service with its own bounded timeout; this
  value should be larger than ACL_TIMEOUT_MS.
- PAPERLESS_ACL_SCORE: parser score, default 20 (beats the built-in 10).
  Set to 0, 'none' or 'off' to disable the plugin without uninstalling it,
  or to a lower value to control rollout.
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

    @property
    def enabled(self) -> bool:
        return self.url is not None and self.score is not None and self.score > 0

    @classmethod
    def from_env(cls) -> "AclConfig":
        raw_score = os.environ.get("PAPERLESS_ACL_SCORE", "20").strip().lower()
        score = (
            None
            if raw_score in ("none", "off", "0")
            else int(raw_score)
        )
        return cls(
            url=(os.environ.get("PAPERLESS_ACL_URL") or "").rstrip("/") or None,
            token=os.environ.get("PAPERLESS_ACL_TOKEN") or None,
            timeout_s=float(os.environ.get("PAPERLESS_ACL_TIMEOUT", "60")),
            score=score,
        )
