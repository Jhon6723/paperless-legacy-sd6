#!/usr/bin/env python3
"""Standalone harness for the ACL parser plugin PoC.

Simulates what Paperless-ngx does in src/documents/consumer.py, using the
same real discovery mechanism (importlib.metadata entry points) and the same
scoring rule (highest score wins; built-in parsers score 10).

Usage:
    pip install -e ./paperless-plugin        # registers the entry point
    PAPERLESS_ACL_URL=http://localhost:3010 \
    PAPERLESS_ACL_TOKEN=poc-acl-token \
        python demo/run_poc.py ../samples/multi-page-digital.pdf

Rollback demo:
    PAPERLESS_ACL_SCORE=0 python demo/run_poc.py <file>
    # -> score() returns None, built-in parser would win (score 10)
"""

from __future__ import annotations

import sys
from importlib.metadata import entry_points
from pathlib import Path

BUILTIN_SCORE = 10  # all built-in parsers (tesseract, text, tika, mail) use 10
REQUIRED_ATTRS = (
    "name",
    "version",
    "author",
    "url",
    "supported_mime_types",
    "score",
)


def discover_parsers() -> list[type]:
    """Same mechanism as ParserRegistry.discover()."""
    found = []
    for ep in entry_points(group="paperless_ngx.parsers"):
        try:
            cls = ep.load()
        except Exception as e:  # noqa: BLE001
            print(f"  [skip] entrypoint '{ep.name}' failed to load: {e}")
            continue
        missing = [a for a in REQUIRED_ATTRS if not hasattr(cls, a)]
        if missing:
            print(f"  [skip] '{ep.name}' missing attributes {missing}")
            continue
        print(
            f"  [ok] '{ep.name}' -> {cls.name} v{cls.version} by {cls.author}",
        )
        found.append(cls)
    return found


def main() -> int:
    document = Path(sys.argv[1] if len(sys.argv) > 1 else "samples/multi-page-digital.pdf")
    if not document.is_file():
        print(f"error: file not found: {document}")
        return 2
    mime_type = "application/pdf"

    print("== Entry-point discovery (paperless_ngx.parsers) ==")
    parsers = discover_parsers()
    if not parsers:
        print("no third-party parsers installed — run: pip install -e ./paperless-plugin")
        return 2

    print("\n== Parser selection (highest score wins, built-ins score 10) ==")
    best_cls, best_score = None, BUILTIN_SCORE
    for cls in parsers:
        score = cls.score(mime_type, document.name, document)
        print(f"  {cls.name}: score={score}")
        if score is not None and score > best_score:
            best_cls, best_score = cls, score

    if best_cls is None:
        print(
            "\nAll plugin scores are None or <= 10 -> the built-in "
            "RasterisedDocumentParser (Tesseract) wins. This is the "
            "rollback path: unset URL or PAPERLESS_ACL_SCORE=0 disables "
            "the plugin without touching the monolith.",
        )
        return 0

    print(f"\nWinner: {best_cls.name} (score {best_score})")

    print(f"\n== parse() -> ACL ==")
    with best_cls() as parser:
        parser.configure(context=None)
        parser.parse(document, mime_type, produce_archive=True)
        text = parser.get_text()
        archive = parser.get_archive_path()
        print(f"job text:\n{text}")
        print(f"\narchive_path: {archive}")
        print(f"page_count:   {parser.get_page_count(document, mime_type)}")
        print(f"thumbnail:    {parser.get_thumbnail(document, mime_type)}")

    print("\nPoC OK: content returned by the ACL mock reached the parser contract.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
