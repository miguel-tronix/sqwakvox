"""Unit and protocol tests for :mod:`sqwakvox.acp_presenter`."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import Any

import pytest
from acp import RequestError
from acp.schema import (
    AgentMessageChunk,
    AgentThoughtChunk,
    AvailableCommandsUpdate,
    ConfigOptionUpdate,
    CurrentModeUpdate,
    EnvVariable,
    ImageContentBlock,
    Implementation,
    McpServerStdio,
    ResourceContentBlock,
    SessionConfigOptionSelect,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
    UserMessageChunk,
)

from sqwakvox.acp_presenter import SqwakvoxACPAgent, _resolve_source
from sqwakvox.doc_session import DocSession
from sqwakvox.models import AgentResult, StructuredDocument, TableData
from sqwakvox.presenter import TaskStatus


class _RecordingClient:
    """In-memory stand-in for :class:`acp.Client` capturing all session updates."""

    def __init__(self) -> None:
        self.updates: list[tuple[str, Any]] = []

    async def session_update(self, session_id: str, update: Any, **_kwargs: Any) -> None:
        self.updates.append((session_id, update))

    def agent_texts(self, session_id: str | None = None) -> list[str]:
        out: list[str] = []
        for sid, upd in self.updates:
            if session_id is not None and sid != session_id:
                continue
            if isinstance(upd, AgentMessageChunk) and isinstance(upd.content, TextContentBlock):
                out.append(upd.content.text)
        return out

    def agent_images(self, session_id: str | None = None) -> list[ImageContentBlock]:
        out: list[ImageContentBlock] = []
        for sid, upd in self.updates:
            if session_id is not None and sid != session_id:
                continue
            if isinstance(upd, AgentMessageChunk) and isinstance(upd.content, ImageContentBlock):
                out.append(upd.content)
        return out

    def thoughts(self, session_id: str | None = None) -> list[str]:
        out: list[str] = []
        for sid, upd in self.updates:
            if session_id is not None and sid != session_id:
                continue
            if isinstance(upd, AgentThoughtChunk) and isinstance(upd.content, TextContentBlock):
                out.append(upd.content.text)
        return out

    def tool_updates(self, session_id: str | None = None) -> list[ToolCallStart | ToolCallProgress]:
        return [
            upd
            for sid, upd in self.updates
            if (session_id is None or sid == session_id)
            and isinstance(upd, ToolCallStart | ToolCallProgress)
        ]


class _FakePresenter:
    """Fast in-memory Presenter double for deterministic DocSession tests."""

    def __init__(self, *, slow_agent: bool = False) -> None:
        self.slow_agent = slow_agent
        self.cancelled: list[str] = []
        self.last_execute: dict[str, Any] = {}
        self.parse_calls: list[tuple[str, str, tuple[int, int] | None]] = []

    async def parse_document(
        self,
        source: str,
        *,
        domain_id: str = "financial",
        page_range: tuple[int, int] | None = None,
        on_progress: Any = None,
        on_complete: Any = None,
        **_kwargs: Any,
    ) -> Any:
        if on_progress is not None:
            on_progress(TaskStatus.STARTED, None)
        self.parse_calls.append((source, domain_id, page_range))
        start, end = page_range if page_range else (1, 10)
        is_pdf = source.lower().endswith(".pdf")
        meta: dict[str, Any] = {"domain_id": domain_id}
        if is_pdf:
            meta.update(
                {
                    "page_range": [start, end],
                    "pages_in_batch": end - start + 1,
                    "total_pages": 30,
                }
            )
        doc = StructuredDocument(
            file_name=Path(source).name,
            raw_markdown=f"# {Path(source).name} pages {start}-{end}",
            tables=[TableData(headers=["Item", "Amount"], rows=[["A", "$10"], ["Total", "$10"]])],
            metadata=meta,
        )
        if on_complete is not None:
            on_complete(TaskStatus.SUCCESS, doc)
        return _DoneHandle(doc)

    async def postprocess_document(self, **_kwargs: Any) -> Any:
        return _DoneHandle({"data_store": {"Total": "$10"}})

    async def cross_validate(self, *, on_complete: Any = None, **_kwargs: Any) -> Any:
        rows = [("Amount", 10.0, 10.0, True)]
        if on_complete is not None:
            on_complete(TaskStatus.SUCCESS, rows)
        return _DoneHandle(rows)

    async def execute_agent(
        self,
        *,
        user_query: str,
        on_progress: Any = None,
        on_complete: Any = None,
        **kwargs: Any,
    ) -> Any:
        self.last_execute = {"user_query": user_query, **kwargs}
        if on_progress is not None:
            on_progress(TaskStatus.STARTED, None)
        if self.slow_agent:
            await asyncio.sleep(5.0)
        result = AgentResult(
            response=f"Answered: {user_query}",
            success=True,
            pii_redacted_query="ssn" in user_query.lower(),
        )
        if on_complete is not None:
            on_complete(TaskStatus.SUCCESS, result)
        return _DoneHandle(result)

    async def cancel_task(self, task_id: str) -> bool:
        self.cancelled.append(task_id)
        return True

    async def close(self) -> None:
        return None


class _DoneHandle:
    def __init__(self, result: Any) -> None:
        self.task_id = "fake-task"
        self.status = TaskStatus.SUCCESS
        self.result = result
        self.error = None

    async def wait(self, _timeout: float | None = None) -> TaskStatus:
        return self.status


class _NoOpWorkerManager:
    def __init__(self) -> None:
        self.queues: list[str] = []

    def ensure_worker(self, _queue: str) -> bool:
        return False

    def ensure_docling_worker(self) -> bool:
        return False

    def stop_all(self) -> None:
        return None


@pytest.fixture
def acp_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Build a ``(SqwakvoxACPAgent, _RecordingClient, DocSession)`` harness."""
    monkeypatch.setenv("SQWAKVOX_MANAGED_WORKERS", "0")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-acp-key-123456")

    def _make(*, slow_agent: bool = False) -> tuple[SqwakvoxACPAgent, _RecordingClient, DocSession]:
        session = DocSession(
            presenter=_FakePresenter(slow_agent=slow_agent),  # type: ignore[arg-type]
            worker_manager=_NoOpWorkerManager(),  # type: ignore[arg-type]
            chat_log_dir=tmp_path / "chats",
        )
        client = _RecordingClient()
        agent = SqwakvoxACPAgent(session=session)
        agent.on_connect(client)  # type: ignore[arg-type]
        return agent, client, session

    created: list[DocSession] = []

    def _factory(
        *, slow_agent: bool = False
    ) -> tuple[SqwakvoxACPAgent, _RecordingClient, DocSession]:
        agent, client, session = _make(slow_agent=slow_agent)
        created.append(session)
        return agent, client, session

    yield _factory
    for sess in created:
        sess.close()


@pytest.mark.asyncio
async def test_initialize_and_new_session_expose_modes_models_and_commands(
    acp_harness: Any, tmp_path: Path
) -> None:
    agent, client, _session = acp_harness()

    init = await agent.initialize(protocol_version=1)
    assert init.protocol_version == 1
    assert init.agent_info is not None
    assert init.agent_info.name == "sqwakvox"
    assert init.agent_capabilities is not None
    assert init.agent_capabilities.load_session is True
    assert init.agent_capabilities.prompt_capabilities is not None
    assert init.agent_capabilities.prompt_capabilities.embedded_context is True

    created = await agent.new_session(cwd=str(tmp_path))
    assert created.session_id.startswith("sqwakvox-")
    assert created.modes is not None
    assert created.modes.current_mode_id == "financial"
    assert {m.id for m in created.modes.available_modes} >= {"financial", "swe"}
    assert created.config_options is not None
    by_id = {
        opt.id: opt for opt in created.config_options if isinstance(opt, SessionConfigOptionSelect)
    }
    assert by_id["mode"].category == "mode"
    assert by_id["model"].category == "model"

    # Let the scheduled available_commands_update task deliver.
    await asyncio.sleep(0)
    cmd_updates = [u for _sid, u in client.updates if isinstance(u, AvailableCommandsUpdate)]
    assert len(cmd_updates) == 1
    names = {c.name for c in cmd_updates[0].available_commands}
    expected = {
        "open",
        "show",
        "docs",
        "switch",
        "close",
        "page",
        "more",
        "validate",
        "search",
        "skills",
        "clear",
        "status",
    }
    assert expected <= names


@pytest.mark.asyncio
async def test_set_mode_and_config_option_updates_state(acp_harness: Any, tmp_path: Path) -> None:
    agent, client, session = acp_harness()
    created = await agent.new_session(cwd=str(tmp_path))
    sid = created.session_id

    await agent.set_session_mode(session_id=sid, mode_id="swe")
    assert any(
        isinstance(u, CurrentModeUpdate) and u.current_mode_id == "swe" for _, u in client.updates
    )

    resp = await agent.set_config_option(
        config_id="model", session_id=sid, value="anthropic:claude-4.6"
    )
    assert session.model_id == "anthropic:claude-4.6"
    assert any(isinstance(u, ConfigOptionUpdate) for _, u in client.updates)
    assert any(
        isinstance(o, SessionConfigOptionSelect)
        and o.id == "model"
        and o.current_value == "anthropic:claude-4.6"
        for o in resp.config_options
    )

    with pytest.raises(RequestError):
        await agent.set_session_mode(session_id=sid, mode_id="nonexistent")
    with pytest.raises(RequestError):
        await agent.set_config_option(config_id="unknown", session_id=sid, value="x")


@pytest.mark.asyncio
async def test_model_and_key_slash_commands(acp_harness: Any, tmp_path: Path) -> None:
    agent, client, session = acp_harness()
    doc = tmp_path / "notes.md"
    doc.write_text("# Notes\nhello", encoding="utf-8")
    created = await agent.new_session(cwd=str(tmp_path))
    sid = created.session_id
    await agent.prompt(sid, [TextContentBlock(text="/open notes.md")])

    # `/model` without arguments lists selectable models.
    client.updates.clear()
    await agent.prompt(sid, [TextContentBlock(text="/model")])
    listing = "".join(client.agent_texts(sid))
    assert "Available Models" in listing
    assert "openai:gpt-5.5-high" in listing

    # `/model <id>` updates the session picker and config options.
    client.updates.clear()
    await agent.prompt(sid, [TextContentBlock(text="/model anthropic:claude-4.6")])
    config_updates = [u for _sid, u in client.updates if isinstance(u, ConfigOptionUpdate)]
    assert config_updates
    assert any(
        isinstance(opt, SessionConfigOptionSelect)
        and opt.id == "model"
        and opt.current_value == "anthropic:claude-4.6"
        for opt in config_updates[-1].config_options
    )

    # `/key <provider> <key>` stores the key without echoing it back.
    client.updates.clear()
    await agent.prompt(sid, [TextContentBlock(text="/key anthropic sk-ant-test-secret")])
    texts = "".join(client.agent_texts(sid))
    assert "sk-ant-test-secret" not in texts
    assert "Stored the `anthropic` API key" in texts

    # The next query uses the session model and key.
    client.updates.clear()
    await agent.prompt(sid, [TextContentBlock(text="What is inside?")])
    last = session.presenter.last_execute  # type: ignore[attr-defined]
    assert last["model_id"] == "anthropic:claude-4.6"
    assert last["api_key"] == "sk-ant-test-secret"

    # `/key clear [provider]` removes it.
    client.updates.clear()
    await agent.prompt(sid, [TextContentBlock(text="/key clear anthropic")])
    assert "Cleared the `anthropic` API key" in "".join(client.agent_texts(sid))

    # A bare `/key <key>` targets the current model's provider.
    client.updates.clear()
    await agent.prompt(sid, [TextContentBlock(text="/key sk-ant-second-key")])
    assert "Stored the `anthropic` API key" in "".join(client.agent_texts(sid))


@pytest.mark.asyncio
async def test_slash_commands_and_chat_flow(acp_harness: Any, tmp_path: Path) -> None:
    agent, client, session = acp_harness()
    pdf = tmp_path / "q4_report.pdf"
    pdf.write_bytes(b"%PDF-1.4 dummy")
    created = await agent.new_session(cwd=str(tmp_path))
    sid = created.session_id

    # Asking before opening a document gives guidance instead of failing.
    r0 = await agent.prompt(sid, [TextContentBlock(text="What is revenue?")])
    assert r0.stop_reason == "end_turn"
    assert any("/open" in t for t in client.agent_texts(sid))

    # /open resolves relative paths against cwd, emits tool updates, and previews content.
    client.updates.clear()
    r1 = await agent.prompt(sid, [TextContentBlock(text="/open q4_report.pdf")])
    assert r1.stop_reason == "end_turn"
    assert session.active_document_name() == "q4_report.pdf"
    tool_events = client.tool_updates(sid)
    assert any(isinstance(e, ToolCallStart) for e in tool_events)
    assert any(isinstance(e, ToolCallProgress) and e.status == "completed" for e in tool_events)
    assert any("# q4_report.pdf pages 1-10" in t for t in client.agent_texts(sid))

    # /show (and /show rendered) prints the active document window.
    client.updates.clear()
    await agent.prompt(sid, [TextContentBlock(text="/show")])
    assert any("# q4_report.pdf pages 1-10" in t for t in client.agent_texts(sid))

    client.updates.clear()
    await agent.prompt(sid, [TextContentBlock(text="/show rendered")])
    assert any("```text" in t and "q4_report.pdf" in t for t in client.agent_texts(sid))

    # /docs and /status
    client.updates.clear()
    await agent.prompt(sid, [TextContentBlock(text="/docs")])
    assert any("q4_report.pdf" in t for t in client.agent_texts(sid))

    client.updates.clear()
    await agent.prompt(sid, [TextContentBlock(text="/status")])
    assert any("Sqwakvox Session Status" in t for t in client.agent_texts(sid))

    # /page seeks and displays the target page slice content.
    client.updates.clear()
    await agent.prompt(sid, [TextContentBlock(text="/page 15")])
    page_texts = "".join(client.agent_texts(sid))
    assert "15-24" in page_texts
    assert "# q4_report.pdf pages 15-24" in page_texts

    # /more loads and displays the newly fetched slice content.
    client.updates.clear()
    await agent.prompt(sid, [TextContentBlock(text="/more up")])
    more_texts = "".join(client.agent_texts(sid))
    assert "5-24" in more_texts
    assert "# q4_report.pdf pages 5-14" in more_texts

    # /validate
    client.updates.clear()
    await agent.prompt(sid, [TextContentBlock(text="/validate")])
    assert any("Financial Cross-Validation" in t for t in client.agent_texts(sid))

    # Natural-language Q&A streams agent reply + PII thought notice.
    client.updates.clear()
    r_ask = await agent.prompt(sid, [TextContentBlock(text="Summarize revenue and ssn")])
    assert r_ask.stop_reason == "end_turn"
    assert any("Answered: Summarize revenue and ssn" in t for t in client.agent_texts(sid))
    assert any("PII detected" in t for t in client.thoughts(sid))

    # load_session replays conversation history.
    client.updates.clear()
    loaded = await agent.load_session(cwd=str(tmp_path), session_id=sid)
    assert loaded.modes is not None
    assert any(isinstance(u, UserMessageChunk) for _, u in client.updates)
    assert any(isinstance(u, AgentMessageChunk) for _, u in client.updates)

    # /clear and /close
    client.updates.clear()
    await agent.prompt(sid, [TextContentBlock(text="/clear")])
    assert session.chat() == []

    await agent.prompt(sid, [TextContentBlock(text="/close")])
    assert session.active_source() is None


@pytest.mark.asyncio
async def test_agent_markdown_image_is_sent_as_acp_image_block(
    acp_harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, client, _session = acp_harness()
    created = await agent.new_session(cwd=str(tmp_path))
    sid = created.session_id
    payload = b"\xff\xd8\xff\xe0fake-jpeg"

    async def fake_fetch(url: str) -> tuple[bytes, str] | None:
        assert url == "https://example.com/chart.jpg"
        return payload, "image/jpeg"

    monkeypatch.setattr("sqwakvox.acp_presenter._fetch_image", fake_fetch)

    await agent._send_agent_reply(
        sid,
        "Here is the chart:\n\n![Quarterly revenue](https://example.com/chart.jpg)\n\nDone.",
    )

    texts = client.agent_texts(sid)
    assert any("Here is the chart:" in t for t in texts)
    assert any("Done." in t for t in texts)
    assert all("![Quarterly revenue]" not in t for t in texts)
    images = client.agent_images(sid)
    assert len(images) == 1
    assert images[0].mime_type == "image/jpeg"
    assert images[0].uri == "https://example.com/chart.jpg"
    assert base64.b64decode(images[0].data) == payload


@pytest.mark.asyncio
async def test_prompt_streams_chart_markdown_as_acp_image_block(
    acp_harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, client, session = acp_harness()
    doc_path = tmp_path / "report.md"
    doc_path.write_text("# Report\nRevenue: $10", encoding="utf-8")
    created = await agent.new_session(cwd=str(tmp_path))
    sid = created.session_id
    await agent.prompt(sid, [TextContentBlock(text="/open report.md")])
    client.updates.clear()

    async def fake_execute_agent(
        *, user_query: str, on_progress: Any = None, on_complete: Any = None, **_kwargs: Any
    ) -> Any:
        result = AgentResult(
            response="Revenue chart:\n\n![Revenue](https://example.com/revenue.jpg)",
            success=True,
        )
        if on_progress is not None:
            on_progress(TaskStatus.STARTED, None)
        if on_complete is not None:
            on_complete(TaskStatus.SUCCESS, result)
        return _DoneHandle(result)

    session.presenter.execute_agent = fake_execute_agent  # type: ignore[method-assign]

    async def fake_fetch(url: str) -> tuple[bytes, str] | None:
        assert url == "https://example.com/revenue.jpg"
        return b"\xff\xd8\xff\xe0chart", "image/jpeg"

    monkeypatch.setattr("sqwakvox.acp_presenter._fetch_image", fake_fetch)

    response = await agent.prompt(sid, [TextContentBlock(text="Make a revenue chart")])
    assert response.stop_reason == "end_turn"
    assert any("Revenue chart:" in t for t in client.agent_texts(sid))
    images = client.agent_images(sid)
    assert len(images) == 1
    assert images[0].uri == "https://example.com/revenue.jpg"
    assert base64.b64decode(images[0].data) == b"\xff\xd8\xff\xe0chart"


@pytest.mark.asyncio
async def test_agent_markdown_image_falls_back_to_text_when_fetch_fails(
    acp_harness: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, client, _session = acp_harness()
    created = await agent.new_session(cwd=str(tmp_path))
    sid = created.session_id

    async def fake_fetch(_url: str) -> tuple[bytes, str] | None:
        return None

    monkeypatch.setattr("sqwakvox.acp_presenter._fetch_image", fake_fetch)

    token = "![Chart](https://example.com/missing.png)"
    await agent._send_agent_reply(sid, f"Result: {token}")

    assert client.agent_images(sid) == []
    assert any(token in t for t in client.agent_texts(sid))


def test_sniff_image_mime_detects_common_formats() -> None:
    from sqwakvox.acp_presenter import _sniff_image_mime

    assert _sniff_image_mime(b"\x89PNG\r\n\x1a\nrest") == "image/png"
    assert _sniff_image_mime(b"\xff\xd8\xff\xe0rest") == "image/jpeg"
    assert _sniff_image_mime(b"GIF89arest") == "image/gif"
    assert _sniff_image_mime(b"RIFF1234WEBPrest") == "image/webp"
    assert _sniff_image_mime(b"not an image") is None


@pytest.mark.asyncio
async def test_resource_attachment_auto_ingests_and_answers(
    acp_harness: Any, tmp_path: Path
) -> None:
    agent, client, session = acp_harness()
    doc_path = tmp_path / "notes.md"
    doc_path.write_text("# Notes\nhello", encoding="utf-8")

    created = await agent.new_session(cwd=str(tmp_path))
    sid = created.session_id

    resp = await agent.prompt(
        sid,
        [
            ResourceContentBlock(name="notes.md", uri=doc_path.as_uri()),
            TextContentBlock(text="What is inside?"),
        ],
    )
    assert resp.stop_reason == "end_turn"
    assert session.active_document_name() == "notes.md"
    assert any("Answered: What is inside?" in t for t in client.agent_texts(sid))


@pytest.mark.asyncio
async def test_cancel_stops_inflight_prompt(acp_harness: Any, tmp_path: Path) -> None:
    agent, _client, _session = acp_harness(slow_agent=True)
    doc_path = tmp_path / "slow.md"
    doc_path.write_text("# Slow", encoding="utf-8")

    created = await agent.new_session(cwd=str(tmp_path))
    sid = created.session_id
    await agent.prompt(sid, [TextContentBlock(text="/open slow.md")])

    prompt_task = asyncio.create_task(agent.prompt(sid, [TextContentBlock(text="Take your time")]))
    await asyncio.sleep(0.05)
    await agent.cancel(sid)
    resp = await asyncio.wait_for(prompt_task, timeout=2.0)
    assert resp.stop_reason == "cancelled"


@pytest.mark.asyncio
async def test_new_session_registers_client_mcp_servers_and_list_close(
    acp_harness: Any, tmp_path: Path
) -> None:
    agent, _client, session = acp_harness()
    srv = McpServerStdio(
        name="orca-extra",
        command="echo",
        args=["hello"],
        env=[EnvVariable(name="FOO", value="bar")],
    )
    created = await agent.new_session(cwd=str(tmp_path), mcp_servers=[srv])
    assert any(name == "orca-extra" for name, _cfg, _doms in session.mcp_configs)

    listed = await agent.list_sessions(cwd=str(tmp_path))
    assert [s.session_id for s in listed.sessions] == [created.session_id]

    await agent.close_session(created.session_id)
    listed_after = await agent.list_sessions()
    assert listed_after.sessions == []


def test_resolve_source_handles_urls_and_file_uris(tmp_path: Path) -> None:
    sample = tmp_path / "my report.pdf"
    sample.write_bytes(b"pdf")
    assert _resolve_source("https://example.com/docs", str(tmp_path)) == "https://example.com/docs"
    assert _resolve_source(sample.as_uri(), str(tmp_path)) == str(sample.resolve())
    assert _resolve_source("my report.pdf", str(tmp_path)) == str(sample.resolve())


@pytest.mark.asyncio
async def test_sqwakoxy_presenter_context_and_resource_link_single_ingest_and_tab_switch(
    acp_harness: Any, tmp_path: Path
) -> None:
    """Sqwakoxy attaches ``[Presenter context]`` + ``ResourceLink`` to every prompt.

    Regression guard:
    1. ``/open`` must ingest the document only ONCE (not once for the
       ``ResourceLink`` and a second time for ``/open``) and must keep the
       session's ``domain_id`` rather than parsing ``[Presenter`` as the domain.
    2. Re-sending ``/open <path>`` for an already-loaded document in the same
       domain (Sqwakoxy tab switch) activates in-memory instead of re-running
       Docling, unless ``--reload`` is passed.
    3. ``/model``, ``/key``, and ``/close`` ignore trailing ``[Presenter context]``
       blocks and attached ``ResourceLink`` blocks.
    """
    agent, client, session = acp_harness()
    doc_a = tmp_path / "pyalgo.pdf"
    doc_b = tmp_path / "notes.md"
    doc_a.write_bytes(b"%PDF-1.4 dummy")
    doc_b.write_text("# Notes\nhello", encoding="utf-8")

    await agent.initialize(
        protocol_version=1,
        client_info=Implementation(name="sqwakvox-gui", version="0.1.0"),
    )
    created = await agent.new_session(cwd=str(tmp_path))
    sid = created.session_id
    await agent.set_session_mode(session_id=sid, mode_id="swe")

    presenter_ctx_block = TextContentBlock(
        text=(
            f"[Presenter context]\nDocument: {doc_a}\n"
            "Active page: 1 of 30\n[/Presenter context]\n\n"
        )
    )
    res_link_a = ResourceContentBlock(name="pyalgo.pdf", uri=doc_a.as_uri())

    # 1. /open with Presenter context + ResourceLink -> single parse in 'swe' domain.
    client.updates.clear()
    await agent.prompt(
        sid,
        [
            TextContentBlock(text=f'/open "{doc_a}"'),
            presenter_ctx_block,
            res_link_a,
        ],
    )
    presenter: _FakePresenter = session.presenter  # type: ignore[assignment]
    initial_slices = [c for c in presenter.parse_calls if c[2] == (1, 10)]
    assert initial_slices == [(str(doc_a), "swe", (1, 10))]
    assert session.domain_of(str(doc_a)) == "swe"
    open_reply = "".join(client.agent_texts(sid))
    assert "**(active)**" in open_reply
    assert "pages 1-10/30" in open_reply
    # GUI document-canvas client suppresses redundant markdown body dump on /open.
    assert "# pyalgo.pdf pages 1-10" not in open_reply

    # 2. Open second doc, then switch back via /open <doc_a> (Sqwakoxy tab switch).
    await agent.prompt(sid, [TextContentBlock(text=f'/open "{doc_b}"')])
    assert session.active_document_name() == "notes.md"
    parses_before_switch = len(presenter.parse_calls)

    client.updates.clear()
    await agent.prompt(
        sid,
        [TextContentBlock(text=f'/open "{doc_a}"'), presenter_ctx_block, res_link_a],
    )
    assert session.active_document_name() == "pyalgo.pdf"
    assert len(presenter.parse_calls) == parses_before_switch
    assert "**(active)**" in "".join(client.agent_texts(sid))

    # Explicit --reload still forces a fresh parse.
    await agent.prompt(sid, [TextContentBlock(text=f'/open "{doc_b}" --reload')])
    assert len(presenter.parse_calls) == parses_before_switch + 1

    # 3. /model and /key succeed even with trailing [Presenter context] + ResourceLink.
    client.updates.clear()
    await agent.prompt(
        sid,
        [
            TextContentBlock(text="/model anthropic:claude-4.6"),
            presenter_ctx_block,
            res_link_a,
        ],
    )
    assert "Model set to `anthropic:claude-4.6`" in "".join(client.agent_texts(sid))

    client.updates.clear()
    await agent.prompt(
        sid,
        [
            TextContentBlock(text="/key anthropic sk-ant-gui-secret"),
            presenter_ctx_block,
            res_link_a,
        ],
    )
    assert "Stored the `anthropic` API key" in "".join(client.agent_texts(sid))

    # 4. Chat prompt keeps primary attachment active in multi-doc mode without
    #    spamming 'Activated already-loaded' and forwards [Presenter context].
    res_link_b = ResourceContentBlock(name="notes.md", uri=doc_b.as_uri())
    await agent.prompt(sid, [TextContentBlock(text=f'/open "{doc_a}"')])
    client.updates.clear()
    await agent.prompt(
        sid,
        [
            presenter_ctx_block,
            TextContentBlock(text="Explain chapter 1"),
            res_link_a,
            res_link_b,
        ],
    )
    assert session.active_document_name() == "pyalgo.pdf"
    chat_out = "".join(client.agent_texts(sid))
    assert "Activated already-loaded" not in chat_out
    assert "Answered:" in chat_out
    assert "[Presenter context]" in presenter.last_execute["user_query"]

    # 5. /close includes updated Open Documents summary for GUI tab sync.
    client.updates.clear()
    await agent.prompt(
        sid,
        [TextContentBlock(text="/close"), presenter_ctx_block, res_link_a],
    )
    close_out = "".join(client.agent_texts(sid))
    assert "Closed" in close_out
    assert "### Open Documents" in close_out


@pytest.mark.asyncio
async def test_open_replays_saved_history_only_when_client_opts_in(
    acp_harness: Any, tmp_path: Path
) -> None:
    from acp.schema import ClientCapabilities, Implementation

    doc = tmp_path / "report.md"
    doc.write_text("# Report\nRevenue up 12%.", encoding="utf-8")

    # Without historyReplay capability, /open must not replay saved chat history.
    agent_a, client_a, session_a = acp_harness()
    await agent_a.initialize(
        protocol_version=1,
        client_capabilities=ClientCapabilities(_meta={"_document": {"version": 1}}),
        client_info=Implementation(name="sqwakvox-gui", version="0.1.0"),
    )
    sid_a = (await agent_a.new_session(cwd=str(tmp_path))).session_id
    await agent_a.prompt(sid_a, [TextContentBlock(text=f"/open {doc}")])
    src_a = session_a.active_source()
    assert src_a is not None
    session_a.append_chat(src_a, "user", "Old question")
    session_a.append_chat(src_a, "agent", "Old answer")
    client_a.updates.clear()
    await agent_a.prompt(sid_a, [TextContentBlock(text=f"/open {doc}")])
    assert "Old answer" not in "".join(client_a.agent_texts(sid_a))

    # With historyReplay=True, /open replays saved history once (not on second activate).
    agent_b, client_b, session_b = acp_harness()
    await agent_b.initialize(
        protocol_version=1,
        client_capabilities=ClientCapabilities(
            _meta={"_document": {"version": 1, "historyReplay": True}}
        ),
        client_info=Implementation(name="sqwakvox-gui", version="0.1.0"),
    )
    sid_b = (await agent_b.new_session(cwd=str(tmp_path))).session_id
    await agent_b.prompt(sid_b, [TextContentBlock(text=f"/open {doc}")])
    src_b = session_b.active_source()
    assert src_b is not None
    # Simulate opening a document that already had saved chat history before /open.
    session_b.append_chat(src_b, "user", "Old question")
    session_b.append_chat(src_b, "agent", "Old answer")
    agent_b._sessions[sid_b].replayed_sources.clear()
    client_b.updates.clear()
    await agent_b.prompt(sid_b, [TextContentBlock(text=f"/open {doc}")])
    assert "Old answer" in "".join(client_b.agent_texts(sid_b))

    # Re-activating the same doc in the same session does not duplicate history.
    client_b.updates.clear()
    await agent_b.prompt(sid_b, [TextContentBlock(text=f"/open {doc}")])
    assert "Old answer" not in "".join(client_b.agent_texts(sid_b))

    # /clear forgets the replayed marker so reopening can replay fresh history again.
    await agent_b.prompt(sid_b, [TextContentBlock(text="/clear")])
    session_b.append_chat(src_b, "agent", "Fresh answer")
    client_b.updates.clear()
    await agent_b.prompt(sid_b, [TextContentBlock(text=f"/open {doc}")])
    assert "Fresh answer" in "".join(client_b.agent_texts(sid_b))


@pytest.mark.asyncio
async def test_open_rejects_an_unsupported_extension(acp_harness: Any, tmp_path: Path) -> None:
    """A rejected extension fails on the tool card instead of crashing /open."""
    from acp.schema import ClientCapabilities

    agent, client, _session = acp_harness()
    await agent.initialize(
        protocol_version=1,
        client_capabilities=ClientCapabilities(_meta={"_document": {"version": 1}}),
        client_info=Implementation(name="sqwakvox-gui", version="0.1.0"),
    )
    sid = (await agent.new_session(cwd=str(tmp_path))).session_id
    await agent.prompt(sid, [TextContentBlock(text="/open /tmp/archive.zip")])
    out = "".join(client.agent_texts(sid))
    assert "Failed to open" in out
    assert "Unsupported file type" in out
