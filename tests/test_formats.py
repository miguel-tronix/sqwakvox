"""Tests for the shared format allowlist (``sqwakvox.formats``) and its gates."""

from __future__ import annotations

from pathlib import Path

from sqwakvox.domains.swe.ingest import build_ingest_plan
from sqwakvox.formats import (
    FILE_INPUT_ACCEPT,
    MAX_UPLOAD_BYTES,
    SUPPORTED_EXTENSIONS,
    is_supported,
    source_type_for,
    validate_source,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_every_supported_extension_is_labelled() -> None:
    assert SUPPORTED_EXTENSIONS
    for ext, label in SUPPORTED_EXTENSIONS.items():
        assert ext.startswith("."), ext
        assert label, ext
        assert source_type_for(f"/tmp/report{ext}") == label


def test_ingest_plan_labels_every_supported_format() -> None:
    """Each allowlisted suffix reaches Docling with a real source_type badge."""
    for ext, label in SUPPORTED_EXTENSIONS.items():
        plan = build_ingest_plan(f"/tmp/report{ext}")
        # .epub keeps its dedicated multi-chapter kind; the rest are single-shot.
        assert plan.kind == ("epub" if ext == ".epub" else "single")
        assert plan.metadata["source_type"] == label


def test_case_insensitive_extension_matching() -> None:
    assert source_type_for("/tmp/REPORT.DOCX") == "docx"
    assert validate_source("/tmp/Report.XLSX") is None


def test_unsupported_extensions_are_rejected() -> None:
    for bad in ("/tmp/archive.zip", "/tmp/tool.exe", "/tmp/malware.bat"):
        message = validate_source(bad)
        assert message is not None, bad
        assert not is_supported(bad)


def test_error_message_names_the_supported_types() -> None:
    message = validate_source("/tmp/archive.zip") or ""
    assert ".zip" in message
    assert ".docx" in message
    assert ".pdf" in message


def test_urls_and_extensionless_paths_pass() -> None:
    """The gate only rejects *local* paths — URLs keep working untouched."""
    assert validate_source("https://docs.example.com/guide") is None
    assert validate_source("https://example.com/page.zip") is None
    assert validate_source("some_directory") is None
    assert validate_source("/tmp/data") is None


def test_supported_local_paths_pass() -> None:
    for ext in SUPPORTED_EXTENSIONS:
        assert validate_source(f"/tmp/report{ext}") is None, ext


def test_web_ui_accept_attribute_matches_the_allowlist() -> None:
    """The browser file picker must offer exactly the supported formats."""
    html = (REPO_ROOT / "src" / "sqwakvox" / "web_ui" / "index.html").read_text()
    assert f'accept="{FILE_INPUT_ACCEPT}"' in html


def test_upload_size_cap_is_sane() -> None:
    assert MAX_UPLOAD_BYTES > 0
    assert MAX_UPLOAD_BYTES % (1024 * 1024) == 0
