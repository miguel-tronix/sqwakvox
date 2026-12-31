"""Tests for the web presenter: MCP bridge, auth, and the event stream."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.testclient import TestClient
from test_doc_session import FakePresenter

from sqwakvox.doc_session import DocSession, SessionEvent, set_session
from sqwakvox.web_presenter import WebPresenter, _structured, _text_of


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DocSession:
    monkeypatch.setenv("SQWAKVOX_MANAGED_WORKERS", "0")
    session = DocSession(presenter=FakePresenter(), chat_log_dir=tmp_path)
    set_session(session)
    yield session
    set_session(None)
    session.close()


@pytest.fixture
def client(session: DocSession) -> Any:
    presenter = WebPresenter(session=session, allow_remote=True)
    with TestClient(presenter.app) as client:
        yield client


def _call(client: Any, tool: str, **arguments: Any) -> dict[str, Any]:
    response = client.post("/api/call", json={"tool": tool, "arguments": arguments})
    body = response.json()
    assert response.status_code == 200
    return dict(body["data"])


# ------------------------------------------------------------------- serving


def test_index_and_assets_are_served(client: Any) -> None:
    assert client.get("/").status_code == 200
    for asset in ("/static/app.js", "/static/styles.css"):
        assert client.get(asset).status_code == 200


def test_healthz(client: Any) -> None:
    body = client.get("/healthz").json()
    assert body == {
        "ok": True,
        "documents": 0,
        "active": "",
        "auth_required": False,
    }


# ------------------------------------------------------------------ mcp bridge


def test_tools_endpoint_publishes_schemas(client: Any) -> None:
    body = client.get("/api/tools").json()
    assert body["ok"] is True
    names = {t["name"] for t in body["tools"]}
    assert "sqwakvox_presenter_open_document" in names
    open_tool = next(t for t in body["tools"] if t["name"] == "sqwakvox_presenter_open_document")
    assert "source" in open_tool["input_schema"]["properties"]
    assert body["session"]["documents"] == []


def test_call_routes_through_mcp(client: Any) -> None:
    opened = _call(client, "sqwakvox_presenter_open_document_sync", source="/tmp/report.pdf")
    assert opened["ok"] is True
    assert _call(client, "sqwakvox_presenter_document")["document"]["file_name"] == "report.pdf"


def test_a_failing_tool_reports_ok_false(client: Any) -> None:
    body = client.post("/api/call", json={"tool": "sqwakvox_presenter_document"}).json()
    assert body["ok"] is True  # the bridge succeeded
    assert body["data"]["ok"] is False  # the tool did not


def test_seek_page_returns_the_requested_window(client: Any, tmp_path: Path) -> None:
    pdf = tmp_path / "big.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    opened = _call(client, "sqwakvox_presenter_open_document_sync", source=str(pdf))
    assert opened["ok"] is True

    payload = _call(client, "sqwakvox_presenter_seek_page", source=str(pdf), page=12)
    assert payload["ok"] is True
    assert payload["page_range"]["start_page"] == 12
    assert payload["page_range"]["end_page"] == 21
    assert payload["page_range"]["has_previous"] is True

    prev = _call(client, "sqwakvox_presenter_load_more", source=str(pdf), direction="up")
    assert prev["ok"] is True
    assert prev["page_range"]["start_page"] == 2
    assert prev["page_range"]["end_page"] == 21


def test_unknown_tool_is_reported_not_raised(client: Any) -> None:
    body = client.post("/api/call", json={"tool": "nope"}).json()
    assert body["ok"] is False
    assert "error" in body


def test_malformed_call_bodies_are_rejected(client: Any) -> None:
    assert client.post("/api/call", json={"arguments": {}}).status_code == 400
    assert client.post("/api/call", json={"tool": "t", "arguments": "oops"}).status_code == 400
    assert (
        client.post(
            "/api/call", content="not json", headers={"Content-Type": "application/json"}
        ).status_code
        == 400
    )


# ------------------------------------------------------------------ security


def test_a_token_is_required_when_configured(session: DocSession) -> None:
    presenter = WebPresenter(session=session, token="secret", allow_remote=True)
    with TestClient(presenter.app) as client:
        assert client.get("/api/tools").status_code == 401
        assert (
            client.get("/api/tools", headers={"Authorization": "Bearer wrong"}).status_code == 401
        )
        assert (
            client.get("/api/tools", headers={"Authorization": "Bearer secret"}).status_code == 200
        )
        # SSE accepts the token as a query parameter (EventSource cannot set headers).
        assert client.get("/api/events", params={"token": "wrong"}).status_code == 401
        assert (
            client.post("/api/upload", files={"file": ("report.pdf", b"pdf data")}).status_code
            == 401
        )
        assert (
            client.post(
                "/api/upload",
                files={"file": ("report.pdf", b"pdf data")},
                headers={"Authorization": "Bearer secret"},
            ).status_code
            == 200
        )
        assert client.get("/healthz").status_code == 200  # probe stays open


def test_upload_file_succeeds(client: Any) -> None:
    response = client.post(
        "/api/upload",
        files={"file": ("annual_report.pdf", b"%PDF-1.4 dummy content")},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["file_name"] == "annual_report.pdf"
    target_path = Path(body["path"])
    assert target_path.is_file()
    assert target_path.read_bytes() == b"%PDF-1.4 dummy content"


def test_upload_without_file_fails(client: Any) -> None:
    assert client.post("/api/upload", data={"other": "value"}).status_code == 400


def test_upload_rejects_unsupported_extension(client: Any) -> None:
    response = client.post("/api/upload", files={"file": ("malware.exe", b"MZ\x90")})
    assert response.status_code == 400
    body = response.json()
    assert body["ok"] is False
    assert ".exe" in body["error"]
    assert ".docx" in body["error"]  # tells the user what is allowed


def test_upload_accepts_new_formats(
    client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqwakvox import storage

    monkeypatch.setenv("SQWAKVOX_UPLOADS_DIR", str(tmp_path))
    for name in ("report.docx", "sheet.xlsx", "deck.pptx", "data.csv", "memo.rtf"):
        response = client.post("/api/upload", files={"file": (name, b"dummy")})
        assert response.status_code == 200, name
        assert response.json()["file_name"] == name
        assert (storage.uploads_dir() / name).is_file()


def test_upload_rejects_files_over_the_size_cap(
    client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqwakvox import formats, storage

    monkeypatch.setenv("SQWAKVOX_UPLOADS_DIR", str(tmp_path))
    monkeypatch.setattr(formats, "MAX_UPLOAD_BYTES", 1024)
    response = client.post("/api/upload", files={"file": ("big.docx", b"x" * 4096)})
    assert response.status_code == 413
    assert "upload limit" in response.json()["error"]
    # The oversized file must not be left behind on disk.
    assert not (storage.uploads_dir() / "big.docx").exists()


def test_non_local_hosts_are_refused(session: DocSession) -> None:
    presenter = WebPresenter(session=session, allow_remote=False)
    with TestClient(presenter.app) as client:
        assert client.get("/healthz", headers={"Host": "attacker.example"}).status_code == 403
        assert client.get("/healthz", headers={"Host": "127.0.0.1:8760"}).status_code == 200
        assert client.get("/healthz", headers={"Host": "localhost:8760"}).status_code == 200
        assert client.get("/healthz", headers={"Host": "[::1]:8760"}).status_code == 200
        assert client.get("/healthz", headers={"Host": "[::1]"}).status_code == 200
        assert client.get("/healthz", headers={"Host": ""}).status_code == 403


def test_lifespan_closes_session() -> None:
    test_session = DocSession(presenter=FakePresenter())
    presenter = WebPresenter(session=test_session, allow_remote=True)
    assert not test_session._closed
    with TestClient(presenter.app):
        assert not test_session._closed
    assert test_session._closed


# --------------------------------------------------------------------- events


@pytest.mark.asyncio
async def test_event_stream_replays_and_streams(session: DocSession) -> None:
    session.open_document_and_wait("/tmp/report.pdf")
    presenter = WebPresenter(session=session, allow_remote=True)

    # Resume from the session's cursor: only live events should arrive.
    cursor = session.snapshot()["seq"]
    stream = presenter._event_stream(cursor)
    hello = await stream.__anext__()
    assert hello.startswith("event: hello")
    assert json.loads(hello.split("data: ", 1)[1])["backlog"] == 0

    session.append_chat("/tmp/report.pdf", "user", "over the stream")
    frame = await asyncio.wait_for(stream.__anext__(), timeout=5)
    assert frame.startswith("event: chat")
    assert "over the stream" in frame
    await stream.aclose()


@pytest.mark.asyncio
async def test_event_stream_handles_a_disconnected_client(session: DocSession) -> None:
    presenter = WebPresenter(session=session, allow_remote=True)
    stream = presenter._event_stream(0)
    await stream.__anext__()
    await stream.aclose()
    # No subscriber may be left behind after the generator is closed.
    assert session._sinks == []


@pytest.mark.asyncio
async def test_event_stream_replays_a_backlog(session: DocSession) -> None:
    session.open_document_and_wait("/tmp/report.pdf")
    presenter = WebPresenter(session=session, allow_remote=True)

    stream = presenter._event_stream(0)
    hello = await stream.__anext__()
    assert json.loads(hello.split("data: ", 1)[1])["backlog"] > 0

    replayed = await stream.__anext__()
    assert replayed.startswith("event: ")
    await stream.aclose()


def test_sinks_receive_session_events(session: DocSession) -> None:
    seen: list[SessionEvent] = []
    unsubscribe = session.subscribe(seen.append)
    session._emit("log", {"message": "hello"})
    unsubscribe()
    assert [e.kind for e in seen] == ["log"]


# ------------------------------------------------------------------- helpers


def test_structured_parses_the_json_text_payload() -> None:
    class _Item:
        text = '{"ok": true, "answer": "42"}'

    result = SimpleNamespace(content=[_Item()])
    assert _structured(result) == {"ok": True, "answer": "42"}
    assert _text_of(result) == '{"ok": true, "answer": "42"}'


def test_structured_falls_back_to_a_result_wrapper() -> None:
    class _Item:
        text = "plain text answer"

    result = SimpleNamespace(content=[_Item()])
    assert _structured(result) == {"result": "plain text answer"}


def test_document_detail_exposes_raw_html_and_joins_slices(session: DocSession) -> None:
    from sqwakvox.doc_session import _join_html_slices
    from sqwakvox.models import StructuredDocument

    doc = StructuredDocument(
        file_name="report.pdf",
        raw_markdown="# Revenue",
        raw_html="<html><body><h1>Revenue</h1></body></html>",
    )
    session._register_document("report.pdf", doc, "financial")
    session.activate("report.pdf")

    detail = session.document_detail("report.pdf", include_text=True)
    assert detail["html"] == "<html><body><h1>Revenue</h1></body></html>"

    joined = _join_html_slices(
        "<html><body><p>Page 1</p></body></html>",
        "<html><body><p>Page 2</p></body></html>",
    )
    assert "<p>Page 1</p>" in joined
    assert "<p>Page 2</p>" in joined
    assert "<hr />" in joined


def test_htmx_asset_and_jinja_partials(client: Any, session: DocSession) -> None:
    from sqwakvox.models import StructuredDocument

    assert client.get("/static/htmx.min.js").status_code == 200
    assert client.get("/static/vendor/tabulator.min.js").status_code == 200
    assert client.get("/static/vendor/tabulator.min.css").status_code == 200
    home_html = client.get("/").text
    assert 'id="btn-collapse-sidebar"' in home_html
    assert 'id="grid-view"' in home_html

    doc = StructuredDocument(
        file_name="guide.pdf",
        raw_markdown="# Guide",
        raw_html="<article class='pdf-page'><p>Page 1</p></article>",
        metadata={
            "page_range": (1, 5),
            "total_pages": 20,
            "pages_in_batch": 5,
        },
    )
    session._register_document("guide.pdf", doc, "swe")
    session.activate("guide.pdf")

    docs_resp = client.get("/partials/documents")
    assert docs_resp.status_code == 200
    assert "guide.pdf" in docs_resp.text

    tabs_resp = client.get("/partials/tabs")
    assert tabs_resp.status_code == 200
    assert "tab active" in tabs_resp.text

    pager_resp = client.get("/partials/pager")
    assert pager_resp.status_code == 200
    assert "pages 1\u20135 of 20" in pager_resp.text
    assert 'hx-post="/partials/pager"' in pager_resp.text

    theme_resp = client.post("/partials/theme", data={"theme": "sqwakoxui-light"})
    assert theme_resp.status_code == 204
    assert "sqwakvox_theme=sqwakoxui-light" in theme_resp.headers.get("set-cookie", "")

    md_resp = client.post(
        "/partials/render-markdown",
        data={"text": "## Summary\n\nUse **bold** and `code` and <script>alert(1)</script>."},
    )
    assert md_resp.status_code == 200
    assert "<h2>Summary</h2>" in md_resp.text
    assert "<strong>bold</strong>" in md_resp.text
    assert "<code>code</code>" in md_resp.text
    assert "<script>" not in md_resp.text
