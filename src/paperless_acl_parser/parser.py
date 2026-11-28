"""AclOcrParser — thin parser plugin that forwards parsing to the OCR ACL.

Implements the Paperless-ngx ParserProtocol contract. It contains no OCR or
business logic: it only translates the synchronous parse() call into one HTTP
request against the ACL's legacy-facing endpoint (POST /acl/v1/parse) and maps
the response back into the parser state (text, archive, page count).

All translation between the legacy model and the new OCR service model
(job lifecycle, options DTO, error codes) happens inside the ACL — that is
what makes this plugin "thin" (option B in the architecture evaluation).

Every request carries a generated correlation_id (header and payload) so the
document can be traced across the ACL, the OCR service and RabbitMQ, plus an
external_reference derived from the document file name for legacy traceability.

Rollback (Strangler Fig): the parser score controls selection. Unset
PAPERLESS_ACL_URL or set PAPERLESS_ACL_SCORE=0 and score() returns None, so
the registry picks the built-in parser again — no code change needed.

Inside Paperless-ngx this module reuses the real ParseError, SCRATCH_DIR and
the shared thumbnail/metadata helpers. Outside the application (standalone
harness) it degrades to local fallbacks so it can be exercised without a
running monolith.
"""

from __future__ import annotations

import base64
import datetime
import http.client
import json
import logging
import os
import shutil
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Self

from paperless_acl_parser import legacy_marker
from paperless_acl_parser import native_fallback
from paperless_acl_parser.config import AclConfig
from paperless_acl_parser.token_provider import TokenProviderError
from paperless_acl_parser.token_provider import resolve_token
from opentelemetry.trace import SpanKind
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from .tracing import get_acl_tracer

if TYPE_CHECKING:
    from types import TracebackType

    from paperless.parsers import MetadataEntry
    from paperless.parsers import ParserContext

logger = logging.getLogger("paperless.parsing.acl")

try:
    from documents.parsers import ParseError
except ImportError:  # standalone harness (no Paperless on sys.path)
    class ParseError(Exception):  # type: ignore[no-redef]
        """Fallback matching the signature of documents.parsers.ParseError."""


class AclUnavailableError(ParseError):
    """Infrastructure failure eligible for the native-parser fallback.

    Raised when the ACL or one of its dependencies is unreachable or
    misbehaving (connection/DNS errors, timeouts, HTTP 5xx, malformed 200
    responses, token endpoint failures). Subclasses ParseError so existing
    callers and error handling keep their current behaviour.
    """

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self._message = message
        super().__init__(f"[{code}] {message}")

    def __reduce__(self):
        return (self.__class__, (self.code, self._message))


_SUPPORTED_MIME_TYPES: dict[str, str] = {
    "application/pdf": ".pdf",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/tiff": ".tiff",
    "image/bmp": ".bmp",
    "image/gif": ".gif",
    "image/webp": ".webp",
}

# Stable error codes returned by the ACL parse contract. Every code must end
# up as a ParseError so Paperless never stores a silently empty document.
_KNOWN_ERROR_CODES: frozenset[str] = frozenset({
    "UNSUPPORTED_MEDIA_TYPE",
    "FILE_TOO_LARGE",
    "ENCRYPTED_PDF",
    "OCR_TIMEOUT",
    "ENGINE_UNAVAILABLE",
    "INTERNAL",
    "INVALID_REQUEST",
})

# 1x1 white WebP — only used by the standalone fallback thumbnail.
_PLACEHOLDER_WEBP = base64.b64decode(
    "UklGRiIAAABXRUJQVlA4IBYAAAAwAQCdASoBAAEADsD+JaQAA3AAAAAA"
)


def _overrides_value(overrides: object, key: str):
    """Read a DocumentMetadataOverrides field from an object or a dict."""
    if isinstance(overrides, dict):
        return overrides.get(key)
    return getattr(overrides, key, None)


def _model_name(model: object, pk) -> str | None:
    """Resolve a legacy FK to its display name; None on any failure."""
    if pk is None:
        return None
    try:
        return (
            model.objects.filter(pk=pk)  # type: ignore[attr-defined]
            .values_list("name", flat=True)
            .first()
            or None
        )
    except Exception:
        return None


def _resolve_names(
    correspondent_id,
    document_type_id,
    tag_ids,
) -> dict:
    """Map legacy FK ids to display names; omit what cannot be resolved.

    Correspondent, DocumentType and Tag records exist before the consume
    task runs, so these lookups are safe inside parse() — unlike the
    Document itself, which is only created afterwards.
    """
    names: dict = {}
    try:
        from documents.models import Correspondent
        from documents.models import DocumentType
        from documents.models import Tag
    except Exception:
        return names
    correspondent = _model_name(Correspondent, correspondent_id)
    if correspondent:
        names["correspondent"] = correspondent
    document_type = _model_name(DocumentType, document_type_id)
    if document_type:
        names["document_type"] = document_type
    if tag_ids:
        try:
            tags = list(
                Tag.objects.filter(pk__in=tag_ids)  # type: ignore[attr-defined]
                .values_list("name", flat=True),
            )
            if tags:
                names["tags"] = tags
        except Exception:
            pass
    return names


def _overrides_permissions(overrides: object) -> dict:
    """Build the permissions block from the upload overrides."""
    permissions: dict = {}
    owner = _overrides_value(overrides, "owner_id")
    if owner is not None:
        permissions["owner_user_id"] = owner
    viewers = _overrides_value(overrides, "view_users")
    if viewers:
        permissions["viewer_user_ids"] = list(viewers)
    groups = _overrides_value(overrides, "view_groups")
    if groups:
        permissions["viewer_group_ids"] = list(groups)
    return permissions


def _scratch_dir() -> Path:
    """Paperless SCRATCH_DIR when running inside the app, else system temp."""
    try:
        from django.conf import settings

        scratch = Path(settings.SCRATCH_DIR)
        scratch.mkdir(parents=True, exist_ok=True)
        return scratch
    except Exception:
        return Path(tempfile.gettempdir())


def _marker_dir() -> Path:
    """Stable marker directory, kept outside the per-parse tempdir."""
    return _scratch_dir() / "acl-legacy-markers"


class AclOcrParser:
    """Parse documents by delegating to the OCR anti-corruption layer."""

    name: str = "ACL OCR Parser"
    version: str = "0.4.0"
    author: str = "Capstone team - group-01"
    url: str = (
        "https://gitlab.com/jala-university1/cohort-3/"
        "ES.CSSD-365.GA.T2.26.M2/SE/group-01/paperless-legacy"
    )

    uses_remote_service: bool = True

    # ------------------------------------------------------------------
    # Class methods
    # ------------------------------------------------------------------

    @classmethod
    def supported_mime_types(cls) -> dict[str, str]:
        return _SUPPORTED_MIME_TYPES

    @classmethod
    def score(
        cls,
        mime_type: str,
        filename: str,
        path: Path | None = None,
    ) -> int | None:
        """Return the configured score, or None to stay out of the registry.

        None means the built-in parsers win — this is the Strangler rollback.
        """
        config = AclConfig.from_env()
        if not config.enabled or mime_type not in _SUPPORTED_MIME_TYPES:
            return None
        return config.score

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def can_produce_archive(self) -> bool:
        return True

    @property
    def requires_pdf_rendition(self) -> bool:
        return False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def __init__(self, logging_group: object = None) -> None:
        self._tempdir = Path(
            tempfile.mkdtemp(prefix="paperless-acl-", dir=_scratch_dir()),
        )
        self._logging_group = logging_group
        self._text: str = ""
        self._archive_path: Path | None = None
        self._page_count: int | None = None
        self._job_id: str | None = None
        self._correlation_id: str | None = None
        self._context: object | None = None
        self._date: datetime.datetime | None = None
        self._metadata: list | None = None
        self._upload_meta: dict = {}
        self.processed_by_legacy_path: bool = False
        self.degradation_reason: str | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        logger.debug("Cleaning up temporary directory %s", self._tempdir)
        shutil.rmtree(self._tempdir, ignore_errors=True)

    # ------------------------------------------------------------------
    # Core parsing interface
    # ------------------------------------------------------------------

    def configure(self, context: ParserContext) -> None:
        self._context = context

    def parse(
        self,
        document_path: Path,
        mime_type: str,
        *,
        produce_archive: bool = True,
    ) -> None:
        config = AclConfig.from_env()
        if not config.enabled or config.url is None:
            raise ParseError(
                "[ENGINE_UNAVAILABLE] ACL parser is not configured "
                "(PAPERLESS_ACL_URL / PAPERLESS_ACL_SCORE)",
            )

        self._correlation_id = str(uuid.uuid4())
        payload = {
            "filename": Path(document_path).name,
            "mime_type": mime_type,
            "external_reference": Path(document_path).name,
            "correlation_id": self._correlation_id,
            "document_base64": base64.b64encode(
                Path(document_path).read_bytes(),
            ).decode("ascii"),
            "options": {
                "produce_archive": produce_archive,
                **self._legacy_ocr_options(),
            },
        }
        metadata = self._upload_metadata()
        self._upload_meta = metadata
        if metadata:
            payload["metadata"] = metadata
        acl_started = time.monotonic()
        try:
            response = self._post_parse(config, payload)
        except AclUnavailableError as acl_error:
            acl_elapsed_s = time.monotonic() - acl_started
            if not config.fallback_enabled:
                raise
            try:
                native_class = native_fallback.load_native_parser_class()
            except ImportError:
                raise acl_error
            logger.warning(
                "ACL unavailable, falling back to the native parser "
                "(correlation_id=%s, filename=%s, error_code=%s, "
                "reason=%s, acl_elapsed_s=%.3f)",
                self._correlation_id,
                Path(document_path).name,
                acl_error.code,
                str(acl_error),
                acl_elapsed_s,
            )
            try:
                native_result = native_fallback.run_native_parser(
                    native_class,
                    document_path,
                    mime_type,
                    produce_archive=produce_archive,
                    logging_group=self._logging_group,
                    context=self._context,
                    dest_dir=self._tempdir,
                )
            except Exception as native_error:
                logger.error(
                    "Native parser fallback failed (correlation_id=%s): %s",
                    self._correlation_id,
                    native_error,
                )
                raise ParseError(
                    f"[ENGINE_UNAVAILABLE] ACL failed ({acl_error}) and the "
                    f"native parser also failed ({native_error})",
                ) from native_error
            self._text = native_result.text
            self._page_count = native_result.page_count
            self._archive_path = native_result.archive_path
            self._date = native_result.date
            self._metadata = native_result.metadata
            self.processed_by_legacy_path = True
            self.degradation_reason = str(acl_error)
            marker_data = {
                "correlation_id": self._correlation_id,
                "filename": Path(document_path).name,
                "error_code": acl_error.code,
                "reason": str(acl_error),
                "timestamp": datetime.datetime.now(
                    datetime.timezone.utc,
                ).isoformat(),
                "parser": "RasterisedDocumentParser",
            }
            if self._upload_meta:
                marker_data["upload_metadata"] = self._upload_meta
            try:
                legacy_marker.write_marker(
                    _marker_dir(),
                    legacy_marker.file_md5(document_path),
                    marker_data,
                )
            except Exception:
                logger.warning(
                    "Could not write the legacy-path marker "
                    "(correlation_id=%s)",
                    self._correlation_id,
                    exc_info=True,
                )
            if os.environ.get("PAPERLESS_OCR_EVENT_OUTBOX_DIR"):
                try:
                    from paperless_acl_parser.signals import register

                    register()
                except Exception:
                    logger.exception("Could not register legacy OCR event receiver")
            logger.info(
                "Native parser fallback completed (correlation_id=%s)",
                self._correlation_id,
            )
            return

        self._job_id = response.get("job_id")
        self._text = response.get("text") or ""
        self._page_count = response.get("page_count")

        archive_b64 = response.get("archive_base64")
        if archive_b64:
            self._archive_path = self._tempdir / "archive.pdf"
            self._archive_path.write_bytes(base64.b64decode(archive_b64))

        for warning in response.get("warnings") or []:
            logger.warning("ACL warning for %s: %s", document_path, warning)

        try:
            legacy_marker.clear_marker_for_file(_marker_dir(), document_path)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # ADR-0015 upload metadata
    # ------------------------------------------------------------------

    def _upload_metadata(self) -> dict:
        """Build the opaque metadata block from the consume task overrides.

        Paperless creates the Document ORM record *after* parse() runs, so
        the only in-band source at this point is DocumentMetadataOverrides:
        the upload enqueues it as a kwarg of the bound Celery task
        consume_file. Metadata assigned later (matching, workflows, manual
        edits) arrives through the post-parse path tracked in
        paperless-legacy#4.

        Every lookup is best effort: a missing task context or a failed ORM
        query must never abort the parse.
        """
        overrides = self._task_overrides()
        if overrides is None:
            return {}
        try:
            metadata: dict = {}
            title = _overrides_value(overrides, "title")
            if title:
                metadata["title"] = title
            metadata.update(
                _resolve_names(
                    _overrides_value(overrides, "correspondent_id"),
                    _overrides_value(overrides, "document_type_id"),
                    _overrides_value(overrides, "tag_ids"),
                ),
            )
            permissions = _overrides_permissions(overrides)
            if permissions:
                metadata["permissions"] = permissions
            return metadata
        except Exception:
            logger.warning(
                "Could not build the upload metadata block; continuing "
                "without it",
                exc_info=True,
            )
            return {}

    @staticmethod
    def _task_overrides() -> object | None:
        """Return DocumentMetadataOverrides from the running consume task.

        consume_file is a bound Celery task; its request kwargs carry the
        overrides captured at upload time. Returns None outside a task
        context or when the overrides cannot be located.
        """
        try:
            from celery import current_task

            request = getattr(current_task, "request", None)
            kwargs = getattr(request, "kwargs", None) or {}
            return kwargs.get("overrides")
        except Exception:
            return None

    def _legacy_ocr_options(self) -> dict:
        """Best-effort mapping of Django OCR settings to the options DTO."""
        try:
            from django.conf import settings

            return {
                "ocr_mode": getattr(settings, "OCR_MODE", "auto"),
                "language": getattr(settings, "OCR_LANGUAGE", "spa"),
                "archive_file_generation": getattr(
                    settings,
                    "OCR_OUTPUT_TYPE",
                    "pdf",
                ),
            }
        except Exception:
            return {
                "ocr_mode": "auto",
                "language": "spa",
                "archive_file_generation": "pdf",
            }

    def _post_parse(self, config: AclConfig, payload: dict) -> dict:
        with get_acl_tracer().start_as_current_span(
            "Paperless ACL parse",
            kind=SpanKind.CLIENT,
        ) as span:
            if self._correlation_id:
                span.set_attribute("correlation_id", self._correlation_id)

            trace_headers: dict[str, str] = {}
            TraceContextTextMapPropagator().inject(trace_headers)
            result = self._send_parse(config, payload, trace_headers)
            span_context = span.get_span_context()
            logger.info(
                "event=acl_parse_completed correlation_id=%s trace_id=%s span_id=%s",
                self._correlation_id,
                f"{span_context.trace_id:032x}" if span_context.is_valid else "-",
                f"{span_context.span_id:016x}" if span_context.is_valid else "-",
            )
            return result

    def _send_parse(
        self,
        config: AclConfig,
        payload: dict,
        trace_headers: dict[str, str],
    ) -> dict:
        body = json.dumps(payload).encode("utf-8")
        try:
            token = resolve_token(config)
        except TokenProviderError as e:
            raise AclUnavailableError("ENGINE_UNAVAILABLE", str(e)) from e
        request = urllib.request.Request(
            f"{config.url}/acl/v1/parse",
            data=body,
            method="POST",
            headers={
                "content-type": "application/json",
                "x-correlation-id": self._correlation_id or "",
                **trace_headers,
                **({"authorization": f"Bearer {token}"} if token else {}),
            },
        )
        try:
            with urllib.request.urlopen(
                request,
                timeout=config.timeout_s,
            ) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as e:
            code, message = self._read_error(e)
            if e.code >= 500:
                raise AclUnavailableError(code, message) from e
            raise ParseError(f"[{code}] {message}") from e
        except urllib.error.URLError as e:
            if isinstance(e.reason, ValueError) or str(e.reason).startswith(
                "unknown url type",
            ):
                raise ParseError(
                    f"[ENGINE_UNAVAILABLE] Invalid PAPERLESS_ACL_URL "
                    f"{config.url!r}: {e.reason}",
                ) from e
            raise AclUnavailableError(
                "ENGINE_UNAVAILABLE",
                f"ACL unreachable at {config.url}: {e.reason}",
            ) from e
        except (TimeoutError, ConnectionError) as e:
            raise AclUnavailableError(
                "OCR_TIMEOUT",
                f"ACL did not respond within {config.timeout_s}s",
            ) from e
        except http.client.HTTPException as e:
            raise AclUnavailableError(
                "ENGINE_UNAVAILABLE",
                f"Malformed HTTP response from ACL ({type(e).__name__})",
            ) from e
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise AclUnavailableError(
                "INTERNAL",
                f"ACL returned a non-JSON response: {e}",
            ) from e

    @staticmethod
    def _read_error(e: urllib.error.HTTPError) -> tuple[str, str]:
        try:
            error = json.loads(e.read() or b"{}").get("error", {})
            code = str(error.get("code", "INTERNAL"))
            if code not in _KNOWN_ERROR_CODES:
                code = "INTERNAL"
            return code, str(error.get("message", str(e)))
        except Exception:
            return "INTERNAL", str(e)

    # ------------------------------------------------------------------
    # Result accessors
    # ------------------------------------------------------------------

    def get_text(self) -> str:
        return self._text

    def get_date(self) -> datetime.datetime | None:
        return self._date

    def get_archive_path(self) -> Path | None:
        return self._archive_path

    def get_page_count(
        self,
        document_path: Path,
        mime_type: str,
    ) -> int | None:
        if self._page_count is not None:
            return self._page_count
        if mime_type != "application/pdf":
            return None
        try:
            from paperless.parsers.utils import get_page_count_for_pdf

            return get_page_count_for_pdf(document_path, log=logger)
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Thumbnail and metadata
    # ------------------------------------------------------------------

    def get_thumbnail(self, document_path: Path, mime_type: str) -> Path:
        try:
            from documents.parsers import make_thumbnail_from_pdf

            return make_thumbnail_from_pdf(
                self._archive_path or document_path,
                self._tempdir,
                self._logging_group,
            )
        except ImportError:
            # Standalone harness: emit a placeholder so callers get a file.
            thumb = self._tempdir / "thumb.webp"
            thumb.write_bytes(_PLACEHOLDER_WEBP)
            return thumb

    def extract_metadata(
        self,
        document_path: Path,
        mime_type: str,
    ) -> list[MetadataEntry]:
        if self._metadata is not None:
            return self._metadata
        if mime_type != "application/pdf":
            return []
        try:
            from paperless.parsers.utils import extract_pdf_metadata

            return extract_pdf_metadata(document_path, log=logger)
        except ImportError:
            return []
