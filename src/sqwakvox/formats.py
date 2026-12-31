"""Supported document formats — the single source of truth for file gates.

Every place that accepts a document source asks this module what is
allowed: the TUI file picker, ``/open``, the MCP ingest tool, the web
upload endpoint, and the ingest planner (which also turns a suffix into
the ``source_type`` label the renderers show).  Adding a format is a
one-line change here plus, if Docling cannot parse it natively, a branch
in :func:`sqwakvox.domains.swe.ingest.build_ingest_plan`.

Only formats Docling 2.138 parses out of the box are listed — the legacy
binary Office types (``.doc`` / ``.ppt`` / ``.xls``) and OpenDocument
(``.odt`` / ``.ods`` / ``.odp``, needs the optional ``odfdo`` package)
are deliberately absent, as is CHM (no Docling backend).
"""

from __future__ import annotations

import os
from pathlib import Path

#: Extension (lowercase, leading dot) -> ``source_type`` label.  The label
#: lands in ``StructuredDocument.metadata["source_type"]`` and is what the
#: TUI renderer prints as the document's source badge.
SUPPORTED_EXTENSIONS: dict[str, str] = {
    ".pdf": "pdf",
    ".epub": "epub",
    ".md": "md",
    ".markdown": "md",
    ".txt": "txt",
    ".html": "html",
    ".htm": "html",
    ".docx": "docx",
    ".pptx": "pptx",
    ".xlsx": "xlsx",
    ".csv": "csv",
    ".rtf": "rtf",
}

#: ``accept`` attribute for browser file inputs (kept in sync by tests).
FILE_INPUT_ACCEPT = ",".join(sorted(SUPPORTED_EXTENSIONS))

#: Hard cap on a single upload.  ``api_upload`` streams chunks and stops
#: as soon as the cap is crossed, so an oversized file is never fully
#: written to disk.
MAX_UPLOAD_MB = int(os.environ.get("SQWAKVOX_MAX_UPLOAD_MB", "100") or 100)
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024

_SUPPORTED_LIST = ", ".join(sorted(SUPPORTED_EXTENSIONS))


def source_type_for(source: str) -> str | None:
    """Return the ``source_type`` label for *source*.

    ``None`` means "no extension" (a URL, an extension-less path) — the
    caller keeps its own default label in that case.
    """
    suffix = Path(source).suffix.lower()
    if not suffix:
        return None
    return SUPPORTED_EXTENSIONS.get(suffix)


def is_supported(source: str) -> bool:
    """True when *source* is a URL, has no extension, or has a supported one."""
    return validate_source(source) is None


def validate_source(source: str) -> str | None:
    """Return an error message when *source* must be rejected, else ``None``.

    Deliberately narrow: only a **local path with a present but
    unsupported extension** is rejected.  URLs, crawled doc sites, and
    suffix-less paths pass through untouched, so everything that worked
    before this gate existed still works.
    """
    if source.startswith(("http://", "https://")):
        return None
    suffix = Path(source).suffix.lower()
    if not suffix or suffix in SUPPORTED_EXTENSIONS:
        return None
    return f"Unsupported file type '{suffix}'. Supported types: {_SUPPORTED_LIST}."
