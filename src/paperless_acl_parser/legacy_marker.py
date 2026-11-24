"""Persistent markers for documents served by the legacy fallback path.

The marker lives under a stable scratch directory (not the per-parse tempdir)
so a later compatibility event can read it after the parse finishes. It only
records short metadata; document content never goes here.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

_CHECKSUM_RE = re.compile(r"^[0-9a-f]{32}$")
_BLOCK_SIZE = 65536


def file_md5(path) -> str:
    """Return the hexadecimal MD5 of a file, read in blocks."""
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(_BLOCK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _marker_path(base_dir, checksum: str) -> Path:
    if not _CHECKSUM_RE.fullmatch(checksum):
        raise ValueError(f"invalid checksum: {checksum!r}")
    return Path(base_dir) / f"{checksum}.json"


def write_marker(base_dir, checksum: str, data: dict) -> Path:
    """Atomically write <base_dir>/<checksum>.json and return its path."""
    path = _marker_path(base_dir, checksum)
    base = Path(base_dir)
    base.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{checksum}.",
        suffix=".tmp",
        dir=base,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    return path


def read_marker(base_dir, checksum: str) -> dict | None:
    path = _marker_path(base_dir, checksum)
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return None


def clear_marker(base_dir, checksum: str) -> bool:
    path = _marker_path(base_dir, checksum)
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def clear_marker_for_file(base_dir, document_path) -> None:
    """Best-effort removal of the marker for a document; never raises."""
    try:
        base = Path(base_dir)
        if not base.exists():
            return
        clear_marker(base, file_md5(document_path))
    except Exception:
        return
