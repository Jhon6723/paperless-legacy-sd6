"""Native Paperless-ngx parser fallback.

When the ACL/OCR call fails for infrastructure reasons and the fallback is
enabled, the thin plugin delegates the document to Paperless' own rasterised
parser so the consume does not die. This module stays free of imports from
``parser.py`` to avoid a circular dependency.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path


@dataclass
class NativeResult:
    text: str
    archive_path: Path | None
    page_count: int | None
    date: object | None
    metadata: list


def load_native_parser_class():
    """Lazily import the built-in rasterised parser from Paperless-ngx.

    Raises ImportError when the package is not available (standalone harness).
    """
    from paperless.parsers.tesseract import RasterisedDocumentParser

    return RasterisedDocumentParser


def run_native_parser(
    parser_class,
    document_path: Path,
    mime_type: str,
    *,
    produce_archive: bool,
    logging_group: object | None,
    context: object | None,
    dest_dir: Path,
) -> NativeResult:
    """Run the native parser and copy its outputs before its tempdir is gone."""
    native = parser_class(logging_group)
    with native:
        if context is not None:
            native.configure(context)
        native.parse(
            document_path,
            mime_type,
            produce_archive=produce_archive,
        )

        text = native.get_text()
        page_count = native.get_page_count(document_path, mime_type)
        get_date = getattr(native, "get_date", None)
        date = get_date() if callable(get_date) else None
        try:
            metadata = native.extract_metadata(document_path, mime_type)
        except Exception:
            metadata = []

        archive_path = None
        native_archive = native.get_archive_path()
        if native_archive is not None:
            archive_path = Path(dest_dir) / "archive.pdf"
            shutil.copy2(native_archive, archive_path)

        return NativeResult(
            text=text,
            archive_path=archive_path,
            page_count=page_count,
            date=date,
            metadata=metadata,
        )
