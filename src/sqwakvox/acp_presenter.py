"""ACP Presenter — expose Sqwakvox as an Agent Client Protocol (ACP) agent.

Speaks JSON-RPC 2.0 over stdio using the official ``agent-client-protocol``
Python SDK so ACP-compatible presenters (such as Orca or Zed) can launch and
drive Sqwakvox natively.

Architecture
------------
Sits at Layer L12 alongside :mod:`sqwakvox.mcp_presenter` and
:mod:`sqwakvox.web_presenter`, delegating all document ingestion, incremental
PDF paging/seek, chat persistence, worker management, and live event streaming
to :class:`sqwakvox.doc_session.DocSession`.

Stdio discipline
----------------
Because ACP transports JSON-RPC frames on ``stdout``, all logging is directed
strictly to ``stderr`` and this module never writes directly to ``stdout``.

Launch with::

    sqwakvox-acp
    uv run sqwakvox-acp
    python -m sqwakvox.acp_presenter --domain swe --model openai:gpt-5.5-high
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import importlib.metadata
import logging
import os
import re
import shlex
import sys
import urllib.request
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import unquote, urlparse

from acp import (
    PROTOCOL_VERSION,
    Agent,
    Client,
    InitializeResponse,
    LoadSessionResponse,
    NewSessionResponse,
    PromptResponse,
    RequestError,
    SetSessionConfigOptionResponse,
    SetSessionModeResponse,
    run_agent,
)
from acp.schema import (
    AcpMcpServer,
    AgentCapabilities,
    AgentMessageChunk,
    AgentThoughtChunk,
    AudioContentBlock,
    AvailableCommand,
    AvailableCommandInput,
    AvailableCommandsUpdate,
    ClientCapabilities,
    CloseSessionResponse,
    ConfigOptionUpdate,
    ContentToolCallContent,
    CurrentModeUpdate,
    EmbeddedResourceContentBlock,
    HttpMcpServer,
    ImageContentBlock,
    Implementation,
    ListSessionsResponse,
    McpServerStdio,
    PromptCapabilities,
    ResourceContentBlock,
    SessionCapabilities,
    SessionConfigOptionBoolean,
    SessionConfigOptionSelect,
    SessionConfigSelectOption,
    SessionInfo,
    SessionListCapabilities,
    SessionMode,
    SessionModeState,
    SseMcpServer,
    TextContentBlock,
    TextResourceContents,
    ToolCallProgress,
    ToolCallStart,
    UnstructuredCommandInput,
    UserMessageChunk,
)

from sqwakvox.doc_session import (
    EVENT_CHAT,
    EVENT_ERROR,
    EVENT_LOG,
    EVENT_PROGRESS,
    DocSession,
    Job,
    SessionEvent,
    get_session,
)
from sqwakvox.models import ModelProvider

logger = logging.getLogger(__name__)

PromptBlock = (
    TextContentBlock
    | ImageContentBlock
    | AudioContentBlock
    | ResourceContentBlock
    | EmbeddedResourceContentBlock
)
McpServerSpec = HttpMcpServer | SseMcpServer | AcpMcpServer | McpServerStdio
ConfigOptionItem = SessionConfigOptionSelect | SessionConfigOptionBoolean
ToolKind = Literal[
    "read",
    "edit",
    "delete",
    "move",
    "search",
    "execute",
    "think",
    "fetch",
    "switch_mode",
    "other",
]
ToolStatus = Literal["pending", "in_progress", "completed", "failed"]


def _package_version() -> str:
    try:
        return importlib.metadata.version("sqwakvox")
    except importlib.metadata.PackageNotFoundError:
        return "0.0.0"


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _provider_of(model_id: str) -> str:
    """Provider prefix for a ``provider:model`` id (e.g. ``openai``)."""
    return model_id.split(":", 1)[0].strip().lower()


def _known_providers() -> dict[str, str]:
    """Map every selectable provider prefix to the env var that holds its key."""
    providers: dict[str, str] = {}
    for model_id, meta in ModelProvider.MAP.items():
        providers.setdefault(_provider_of(model_id), str(meta.get("env_var", "")))
    return providers


def _normalize_provider(value: str) -> str | None:
    """Accept a bare provider (``openai``) or a full model id (``openai:...``)."""
    candidate = value.strip().lower()
    providers = _known_providers()
    if candidate in providers:
        return candidate
    prefix = _provider_of(candidate)
    return prefix if prefix in providers else None


def _key_status(provider: str, state: _ACPSessionState) -> str:
    """Describe where a provider key comes from without revealing the key."""
    if state.api_keys.get(provider):
        return "session key"
    env_var = _known_providers().get(provider, "")
    if env_var and os.environ.get(env_var, "").strip():
        return "environment key"
    return "key not set"


#: Default character limit for inline page/document display (use ``/show full``
#: to stream the entire loaded window without truncation).
DEFAULT_SHOW_CHARS = 12_000
#: Opening preview cap shown after ``/open`` or standalone file attachment.
OPEN_PREVIEW_CHARS = 4_000
#: Maximum characters emitted per ``AgentMessageChunk`` notification.
STREAM_CHUNK_CHARS = 8_000

#: Markdown image syntax for remote images returned by tools (e.g. charts).
_MARKDOWN_IMAGE_RE = re.compile(r"!\[([^\]\n]*)\]\((https?://[^)\s]+)\)")
#: Refuse remote images larger than this many bytes.
MAX_IMAGE_BYTES = 12 * 1024 * 1024
#: Network timeout when fetching a remote image for ACP display.
IMAGE_FETCH_TIMEOUT_SECS = 15.0
_IMAGE_MIME_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}


def _sniff_image_mime(data: bytes) -> str | None:
    """Detect common raster image formats from magic bytes."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _fetch_image_sync(url: str) -> tuple[bytes, str] | None:
    """Fetch a remote image and return ``(bytes, mime_type)`` or ``None``."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "sqwakvox-acp/1.0 (ACP image support)",
            "Accept": "image/*",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=IMAGE_FETCH_TIMEOUT_SECS) as response:
            content_type = response.headers.get_content_type()
            data = response.read(MAX_IMAGE_BYTES + 1)
    except (OSError, ValueError) as exc:
        logger.debug("Could not fetch ACP image %s: %s", url, exc)
        return None
    if not data or len(data) > MAX_IMAGE_BYTES:
        return None
    # Prefer magic-byte sniffing: some chart hosts mislabel PNG payloads as JPEG.
    mime_type = _sniff_image_mime(data)
    if mime_type is None and content_type in _IMAGE_MIME_TYPES:
        mime_type = content_type
    if mime_type is None:
        return None
    return data, mime_type


async def _fetch_image(url: str) -> tuple[bytes, str] | None:
    """Fetch a remote image off the event loop."""
    return await asyncio.to_thread(_fetch_image_sync, url)


def _available_commands() -> list[AvailableCommand]:
    """Slash commands published to ACP clients via ``available_commands_update``."""

    def _cmd(name: str, description: str, hint: str | None = None) -> AvailableCommand:
        cmd_input = (
            AvailableCommandInput(root=UnstructuredCommandInput(hint=hint))
            if hint is not None
            else None
        )
        return AvailableCommand(name=name, description=description, input=cmd_input)

    return [
        _cmd(
            "open",
            "Ingest and open a document (PDF, EPUB, DOCX/PPTX/XLSX, CSV, "
            "RTF, Markdown, HTML, or URL)",
            "<path-or-url> [financial|swe]",
        ),
        _cmd("show", "Show the active document or current PDF page contents", "[full|rendered]"),
        _cmd("docs", "List open documents, domains, and PDF page ranges"),
        _cmd("switch", "Switch the active document tab", "<index-or-source>"),
        _cmd("close", "Close the active (or specified) document", "[source]"),
        _cmd("page", "Seek the active PDF to a specific page and display it", "<page-number>"),
        _cmd(
            "more",
            "Load and display the next (down) or earlier (up) PDF page slice",
            "[down|up]",
        ),
        _cmd("validate", "Run financial numerical cross-validation on the active document"),
        _cmd("search", "Search SWE FTS5 indexed chunks", "<query>"),
        _cmd("skills", "List stored SWE skills"),
        _cmd("clear", "Clear chat history for the active document"),
        _cmd(
            "model",
            "Show or choose the LLM model for this session",
            "[provider:model]",
        ),
        _cmd(
            "key",
            "Set, show, or clear an in-memory API key for a provider",
            "[provider] [api-key] | clear [provider]",
        ),
        _cmd("status", "Show active document, model, domain, running jobs, and workers"),
    ]


def _resolve_source(raw: str, cwd: str) -> str:
    """Normalise a file URI, URL, or relative path against the session's *cwd*."""
    value = raw.strip()
    if not value:
        return ""
    if value.startswith(("http://", "https://")):
        return value
    if value.startswith("file://"):
        parsed = urlparse(value)
        value = unquote(parsed.path)
    path = Path(value).expanduser()
    if not path.is_absolute() and cwd:
        candidate = Path(cwd) / path
        if candidate.exists():
            return str(candidate.resolve())
    return str(path.resolve()) if path.exists() else value


_PRESENTER_CONTEXT_RE = re.compile(
    r"\[Presenter context\]\s*(.*?)\s*\[/Presenter context\]",
    re.DOTALL,
)


def _split_presenter_context(raw: str) -> tuple[str, str]:
    """Separate ``[Presenter context]...[/Presenter context]`` blocks from user text."""
    contexts: list[str] = []

    def _collect(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        if inner:
            contexts.append(inner)
        return ""

    cleaned = _PRESENTER_CONTEXT_RE.sub(_collect, raw).strip()
    return cleaned, "\n".join(contexts).strip()


def _extract_prompt_parts_with_context(
    blocks: list[PromptBlock], cwd: str
) -> tuple[list[str], str, str]:
    """Split ACP prompt blocks into ``(attached_sources, user_text, presenter_context)``."""
    sources: list[str] = []
    texts: list[str] = []
    contexts: list[str] = []
    for block in blocks:
        if isinstance(block, TextContentBlock):
            if block.text.strip():
                cleaned, ctx = _split_presenter_context(block.text)
                if ctx:
                    contexts.append(ctx)
                if cleaned:
                    texts.append(cleaned)
        elif isinstance(block, ResourceContentBlock):
            resolved = _resolve_source(block.uri, cwd)
            if resolved and resolved not in sources:
                sources.append(resolved)
        elif isinstance(block, EmbeddedResourceContentBlock):
            resource = block.resource
            uri = getattr(resource, "uri", "")
            resolved = _resolve_source(uri, cwd) if uri else ""
            if resolved and Path(resolved).is_file():
                if resolved not in sources:
                    sources.append(resolved)
            elif isinstance(resource, TextResourceContents) and resource.text.strip():
                label = uri or "attached-resource"
                texts.append(f"[Attached {label}]\n{resource.text}")
    return sources, "\n\n".join(texts).strip(), "\n\n".join(contexts).strip()


def _extract_prompt_parts(blocks: list[PromptBlock], cwd: str) -> tuple[list[str], str]:
    """Split ACP prompt blocks into ``(attached_sources, combined_text)``."""
    sources, text, _ctx = _extract_prompt_parts_with_context(blocks, cwd)
    return sources, text


def _format_page_range(page_info: dict[str, Any]) -> str:
    if not page_info.get("paged"):
        return ""
    start = page_info.get("start_page", 1)
    end = page_info.get("end_page") or page_info.get("rendered_pages", "?")
    total = page_info.get("total_pages")
    return f"pages {start}-{end}/{total}" if total else f"pages {start}-{end}"


def _format_docs(docs: list[dict[str, Any]]) -> str:
    if not docs:
        return "No documents open. Use `/open <path-or-url>` or attach a file to get started."
    lines = ["### Open Documents", ""]
    for idx, doc in enumerate(docs, start=1):
        marker = "**(active)** " if doc.get("active") else ""
        page_str = _format_page_range(doc.get("page_range") or {})
        extra = f", {page_str}" if page_str else ""
        lines.append(
            f"{idx}. {marker}`{doc['file_name']}` — domain: `{doc['domain_id']}`, "
            f"{doc.get('table_count', 0)} table(s), {doc.get('char_count', 0)} chars{extra}\n"
            f"   `{doc['source']}`"
        )
    return "\n".join(lines)


def _format_status(snapshot: dict[str, Any], domain_id: str, state: _ACPSessionState) -> str:
    active = snapshot.get("active_document_name") or "(none)"
    docs = snapshot.get("documents") or []
    jobs = snapshot.get("jobs") or []
    workers = snapshot.get("workers") or []
    mcp_servers = [s.get("name", "?") for s in (snapshot.get("mcp_servers") or [])]
    model_id = state.model_id or str(snapshot.get("model_id", ""))
    provider = _provider_of(model_id)
    lines = [
        "### Sqwakvox Session Status",
        f"- **Active document:** `{active}`",
        f"- **Default expert domain:** `{domain_id}`",
        f"- **Active document domain:** `{snapshot.get('active_domain_id', domain_id)}`",
        f"- **Model:** `{model_id}`",
        f"- **API key ({provider or 'model'}):** {_key_status(provider, state)}",
        f"- **Open documents:** {len(docs)}",
        f"- **Running jobs:** {len(jobs)}",
        f"- **Managed workers:** {', '.join(f'`{w}`' for w in workers) if workers else 'none'}",
        f"- **MCP servers:** {', '.join(f'`{m}`' for m in mcp_servers) if mcp_servers else 'none'}",
    ]
    return "\n".join(lines)


def _format_validation(results: list[dict[str, Any]]) -> str:
    if not results:
        return "No numeric table columns found to cross-validate in the active document."
    lines = ["### Financial Cross-Validation", ""]
    for row in results:
        icon = "✓" if row.get("ok") else "✗"
        lines.append(
            f"- {icon} **{row.get('label', 'Column')}**: "
            f"computed `{row.get('computed', 0.0):.2f}` vs "
            f"document `{row.get('expected', 0.0):.2f}`"
        )
    return "\n".join(lines)


def _format_chunks(query: str, chunks: list[dict[str, Any]]) -> str:
    if not chunks:
        return f"No indexed SWE chunks matched `{query}`."
    lines = [f"### Search Results for `{query}` ({len(chunks)} hit(s))", ""]
    for idx, chunk in enumerate(chunks, start=1):
        heading = chunk.get("heading") or chunk.get("title") or f"Chunk {idx}"
        body = (chunk.get("content") or chunk.get("snippet") or "").strip()
        if len(body) > 500:
            body = body[:500].rstrip() + "…"
        lines.append(f"#### {idx}. {heading}\n{body}")
    return "\n\n".join(lines)


def _format_skills(skills: list[dict[str, Any]]) -> str:
    if not skills:
        return "No stored SWE skills yet."
    lines = ["### Stored SWE Skills", ""]
    for skill in skills:
        name = skill.get("name", "unnamed")
        desc = skill.get("description", "")
        lines.append(f"- **`{name}`**{f': {desc}' if desc else ''}")
    return "\n".join(lines)


def _truncate_text(text: str, max_chars: int | None) -> tuple[str, bool]:
    """Truncate *text* cleanly on a line boundary if it exceeds *max_chars*."""
    if max_chars is None or len(text) <= max_chars:
        return text, False
    cut = text.rfind("\n", 0, max_chars)
    if cut < max_chars // 2:
        cut = max_chars
    return text[:cut].rstrip(), True


def _format_document_content(
    detail: dict[str, Any],
    *,
    rendered: bool = False,
    max_chars: int | None = DEFAULT_SHOW_CHARS,
    body_override: str | None = None,
) -> str:
    """Format the active document (or newly loaded page slice) for ACP chat display."""
    file_name = str(detail.get("file_name") or "document")
    page_str = _format_page_range(detail.get("page_range") or {})
    header = f"### `{file_name}`" + (f" ({page_str})" if page_str else "")

    if body_override is not None:
        raw = body_override.strip()
    elif rendered:
        raw = str(detail.get("rendered") or detail.get("markdown") or "").strip()
    else:
        raw = str(detail.get("markdown") or detail.get("rendered") or "").strip()

    if not raw:
        return f"{header}\n\n*(No extracted text content available for this window.)*"

    body, was_truncated = _truncate_text(raw, max_chars)
    body_block = f"```text\n{body}\n```" if rendered else body

    if was_truncated:
        footer = (
            f"\n\n---\n*Showing {len(body):,} of {len(raw):,} chars — "
            "run `/show full` for the complete loaded window, or `/page <n>` to jump.*"
        )
        return f"{header}\n\n{body_block}{footer}"
    return f"{header}\n\n{body_block}"


@dataclass
class _ACPSessionState:
    session_id: str
    cwd: str
    domain_id: str
    model_id: str = ""
    #: Provider prefix -> API key, kept in memory for this ACP session only.
    api_keys: dict[str, str] = field(default_factory=dict, repr=False)
    updated_at: str = field(default_factory=_utc_now_iso)
    title: str | None = None
    active_job_id: str | None = None
    active_task: asyncio.Task[PromptResponse] | None = None
    cancelled: bool = False
    #: Document sources whose saved chat history has already been replayed in this session.
    replayed_sources: set[str] = field(default_factory=set)


class SqwakvoxACPAgent:
    """Agent Client Protocol (ACP) adapter backed by :class:`DocSession`."""

    def __init__(
        self,
        session: DocSession | None = None,
        *,
        default_domain: str = "financial",
        default_model: str | None = None,
    ) -> None:
        self._session = session if session is not None else get_session()
        self._default_domain = default_domain
        self._default_model = default_model or self._session.model_id
        if default_model:
            self._session.set_credentials(default_model, "")
        self._conn: Client | None = None
        self._sessions: dict[str, _ACPSessionState] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._client_has_document_canvas: bool = False
        self._client_wants_history_replay: bool = False

    @property
    def session(self) -> DocSession:
        return self._session

    def on_connect(self, conn: Client) -> None:
        self._conn = conn

    # ------------------------------------------------------------------ #
    # ACP Handshake & Session Lifecycle
    # ------------------------------------------------------------------ #
    async def initialize(
        self,
        protocol_version: int,
        client_capabilities: ClientCapabilities | None = None,
        client_info: Implementation | None = None,
        **kwargs: Any,
    ) -> InitializeResponse:
        del kwargs
        has_doc_meta = False
        if client_capabilities is not None:
            meta: Any = getattr(client_capabilities, "field_meta", None) or getattr(
                client_capabilities, "_meta", None
            )
            if meta is None and hasattr(client_capabilities, "model_dump"):
                with contextlib.suppress(Exception):
                    meta = client_capabilities.model_dump(by_alias=True).get("_meta")
            doc_meta = meta.get("_document") if isinstance(meta, dict) else None
            if isinstance(doc_meta, dict):
                has_doc_meta = True
                self._client_wants_history_replay = bool(doc_meta.get("historyReplay"))
        is_gui_client = bool(
            client_info is not None
            and getattr(client_info, "name", "") in ("sqwakvox-gui", "sqwakoxy")
        )
        self._client_has_document_canvas = has_doc_meta or is_gui_client
        if (os.cpu_count() or 2) <= 4 and not os.environ.get("SQWAKVOX_PDF_PREFETCH", "").strip():
            self._session.prefetch_next_slice = False

        # Pre-warm Celery workers (and Docling weights) in the background so the
        # first document open does not pay the cold worker startup penalty.
        warm_task = asyncio.create_task(asyncio.to_thread(self._session.prewarm_workers))
        self._bg_tasks.add(warm_task)
        warm_task.add_done_callback(self._bg_tasks.discard)

        negotiated = min(protocol_version, PROTOCOL_VERSION)
        return InitializeResponse(
            protocol_version=negotiated,
            agent_info=Implementation(
                name="sqwakvox",
                title="Sqwakvox Document Assistant",
                version=_package_version(),
            ),
            agent_capabilities=AgentCapabilities(
                load_session=True,
                prompt_capabilities=PromptCapabilities(embedded_context=True),
                session_capabilities=SessionCapabilities(list=SessionListCapabilities()),
            ),
        )

    async def new_session(
        self,
        cwd: str,
        additional_directories: list[str] | None = None,
        mcp_servers: list[McpServerSpec] | None = None,
        system_prompt: Any = None,
        config_options: Any = None,
        **kwargs: Any,
    ) -> NewSessionResponse:
        del additional_directories, system_prompt, config_options, kwargs
        session_id = f"sqwakvox-{uuid.uuid4().hex[:12]}"
        state = _ACPSessionState(
            session_id=session_id,
            cwd=cwd,
            domain_id=self._default_domain,
            model_id=self._default_model,
        )
        self._sessions[session_id] = state
        if mcp_servers:
            self._register_client_mcp_servers(mcp_servers)
        self._schedule_available_commands(session_id)
        return NewSessionResponse(
            session_id=session_id,
            modes=self._build_modes(state),
            config_options=self._build_config_options(state),
        )

    async def load_session(
        self,
        cwd: str,
        session_id: str,
        mcp_servers: list[McpServerSpec] | None = None,
        additional_directories: list[str] | None = None,
        system_prompt: Any = None,
        config_options: Any = None,
        **kwargs: Any,
    ) -> LoadSessionResponse:
        del additional_directories, system_prompt, config_options, kwargs
        state = self._sessions.get(session_id)
        if state is None:
            state = _ACPSessionState(
                session_id=session_id,
                cwd=cwd,
                domain_id=self._session.domain_of(None) or self._default_domain,
                model_id=self._default_model,
            )
            self._sessions[session_id] = state
        else:
            state.cwd = cwd or state.cwd
            state.model_id = state.model_id or self._default_model
            state.updated_at = _utc_now_iso()
        if mcp_servers:
            self._register_client_mcp_servers(mcp_servers)

        # Replay active document chat history so the client restores the transcript.
        active_src = self._session.active_source()
        if active_src:
            await self._replay_document_chat(session_id, active_src)
            state.replayed_sources.add(active_src)

        self._schedule_available_commands(session_id)
        return LoadSessionResponse(
            modes=self._build_modes(state),
            config_options=self._build_config_options(state),
        )

    async def list_sessions(
        self,
        cwd: str | None = None,
        cursor: str | None = None,
        archived: str | None = None,
        **kwargs: Any,
    ) -> ListSessionsResponse:
        del cursor, archived, kwargs
        items: list[SessionInfo] = []
        active_name = self._session.active_document_name()
        for state in self._sessions.values():
            if cwd and state.cwd != cwd:
                continue
            items.append(
                SessionInfo(
                    session_id=state.session_id,
                    cwd=state.cwd,
                    title=state.title or active_name or "Sqwakvox Session",
                    updated_at=state.updated_at,
                )
            )
        return ListSessionsResponse(sessions=items)

    async def close_session(self, session_id: str, **kwargs: Any) -> CloseSessionResponse:
        del kwargs
        await self.cancel(session_id)
        self._sessions.pop(session_id, None)
        return CloseSessionResponse()

    # ------------------------------------------------------------------ #
    # Modes & Configuration Options
    # ------------------------------------------------------------------ #
    async def _set_domain_mode(
        self,
        session_id: str,
        state: _ACPSessionState,
        domain_id: str,
        *,
        param_name: str,
    ) -> None:
        valid_domains = {d["domain_id"] for d in self._session.list_domains()}
        if domain_id not in valid_domains:
            raise RequestError.invalid_params(
                {param_name: f"Unknown domain '{domain_id}'. Available: {sorted(valid_domains)}"}
            )
        state.domain_id = domain_id
        await self._send_update(session_id, CurrentModeUpdate(current_mode_id=domain_id))

    async def _emit_config_update(self, session_id: str, state: _ACPSessionState) -> list[Any]:
        state.updated_at = _utc_now_iso()
        options = self._build_config_options(state)
        await self._send_update(session_id, ConfigOptionUpdate(config_options=options))
        return options

    async def set_session_mode(
        self,
        session_id: str,
        mode_id: str,
        **kwargs: Any,
    ) -> SetSessionModeResponse:
        del kwargs
        state = self._require_session(session_id)
        await self._set_domain_mode(session_id, state, mode_id, param_name="modeId")
        await self._emit_config_update(session_id, state)
        return SetSessionModeResponse()

    async def set_config_option(
        self,
        config_id: str,
        session_id: str,
        value: str | bool,
        **kwargs: Any,
    ) -> SetSessionConfigOptionResponse:
        del kwargs
        state = self._require_session(session_id)
        str_value = str(value)
        if config_id == "mode":
            await self._set_domain_mode(session_id, state, str_value, param_name="value")
        elif config_id == "model":
            valid_models = {m["model_id"] for m in self._session.list_models()}
            if str_value not in valid_models:
                raise RequestError.invalid_params(
                    {"value": f"Unknown model '{str_value}'. Available: {sorted(valid_models)}"}
                )
            state.model_id = str_value
            # Keep the DocSession default in sync for the TUI/web presenters.
            self._session.set_credentials(str_value, "")
        else:
            raise RequestError.invalid_params({"configId": f"Unknown config option '{config_id}'."})

        options = await self._emit_config_update(session_id, state)
        return SetSessionConfigOptionResponse(config_options=options)

    def _build_modes(self, state: _ACPSessionState) -> SessionModeState:
        modes = [
            SessionMode(
                id=str(d["domain_id"]),
                name=str(d["display_name"]),
                description=str(d.get("description") or ""),
            )
            for d in self._session.list_domains()
        ]
        return SessionModeState(current_mode_id=state.domain_id, available_modes=modes)

    def _build_config_options(self, state: _ACPSessionState) -> list[ConfigOptionItem]:
        domain_opts = [
            SessionConfigSelectOption(
                value=str(d["domain_id"]),
                name=str(d["display_name"]),
                description=str(d.get("description") or ""),
            )
            for d in self._session.list_domains()
        ]
        model_opts = [
            SessionConfigSelectOption(
                value=str(m["model_id"]),
                name=str(m["friendly_name"]),
                description=(
                    f"{m['env_var']} ({_key_status(_provider_of(str(m['model_id'])), state)})"
                ),
            )
            for m in self._session.list_models()
        ]
        return [
            SessionConfigOptionSelect(
                id="mode",
                name="Expert Domain",
                description="Document assistant profile used for new documents",
                category="mode",
                current_value=state.domain_id,
                options=domain_opts,
            ),
            SessionConfigOptionSelect(
                id="model",
                name="Model",
                description=(
                    "LLM model used for document chat queries. Use "
                    "`/key <provider> <api-key>` to add a key for this session."
                ),
                category="model",
                current_value=state.model_id or self._session.model_id,
                options=model_opts,
            ),
        ]

    # ------------------------------------------------------------------ #
    # Prompt & Cancellation
    # ------------------------------------------------------------------ #
    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        del kwargs
        state = self._sessions.get(session_id)
        if state is None:
            return
        state.cancelled = True
        if state.active_job_id:
            with contextlib.suppress(Exception):
                self._session.cancel(state.active_job_id)
        if state.active_task is not None and not state.active_task.done():
            state.active_task.cancel()

    async def prompt(
        self,
        session_id: str,
        prompt: list[PromptBlock],
        **kwargs: Any,
    ) -> PromptResponse:
        del kwargs
        state = self._require_session(session_id)
        state.cancelled = False
        state.updated_at = _utc_now_iso()
        state.active_task = asyncio.current_task()

        try:
            attachments, text, presenter_context = _extract_prompt_parts_with_context(
                prompt, state.cwd
            )

            # 1. Dispatch slash commands directly to DocSession without first
            #    auto-ingesting presenter ResourceLinks (which would otherwise
            #    double-convert on `/open` or re-open right before `/close`).
            if text.startswith("/"):
                return await self._handle_slash_command(session_id, state, text)

            # 2. Auto-ingest any @file / resource blocks attached to the prompt.
            for idx, src in enumerate(attachments):
                if state.cancelled:
                    return PromptResponse(stop_reason="cancelled")
                ok = await self._open_or_activate(
                    session_id,
                    state,
                    src,
                    state.domain_id,
                    show_preview=not bool(text) and not self._client_has_document_canvas,
                    quiet_if_loaded=bool(text),
                    activate=(idx == 0),
                )
                if not ok and not text:
                    return PromptResponse(stop_reason="end_turn")

            # In multi-document prompts (first attachment is the active doc),
            # ensure the primary attachment remains active after iterating.
            if (
                len(attachments) > 1
                and attachments[0] in self._session.loaded_documents
                and self._session.active_source() != attachments[0]
            ):
                self._session.activate(attachments[0])

            if not text:
                if not attachments:
                    await self._send_agent_text(
                        session_id,
                        "Send a question about the active document, attach a file, or use "
                        "`/open <path-or-url>` to load a document.",
                    )
                return PromptResponse(stop_reason="end_turn")

            # 3. Natural-language query against the active document.
            if not self._session.active_source():
                await self._send_agent_text(
                    session_id,
                    "No document is currently loaded.\n\n"
                    "Load one first with `/open <path-or-url>` (or attach a file via `@file`), "
                    "then ask your question.",
                )
                return PromptResponse(stop_reason="end_turn")

            full_query = (
                f"[Presenter context]\n{presenter_context}\n[/Presenter context]\n\n{text}"
                if presenter_context
                else text
            )
            return await self._run_ask(session_id, state, full_query)

        except asyncio.CancelledError:
            if state.cancelled:
                return PromptResponse(stop_reason="cancelled")
            raise
        finally:
            state.active_job_id = None
            state.active_task = None

    # ------------------------------------------------------------------ #
    # Slash Commands
    # ------------------------------------------------------------------ #
    async def _handle_slash_command(
        self, session_id: str, state: _ACPSessionState, raw: str
    ) -> PromptResponse:
        try:
            parts = shlex.split(raw)
        except ValueError:
            parts = raw.split()
        cmd = parts[0].lstrip("/").lower()
        args = parts[1:]

        handlers: dict[
            str, Callable[[str, _ACPSessionState, list[str]], Awaitable[PromptResponse]]
        ] = {
            "open": self._cmd_open,
            "show": self._cmd_show,
            "view": self._cmd_show,
            "read": self._cmd_show,
            "docs": self._cmd_docs,
            "switch": self._cmd_switch,
            "close": self._cmd_close,
            "page": self._cmd_page,
            "more": self._cmd_more,
            "validate": self._cmd_validate,
            "search": self._cmd_search,
            "skills": self._cmd_skills,
            "clear": self._cmd_clear,
            "model": self._handle_model_command,
            "models": self._handle_model_command,
            "key": self._handle_key_command,
            "keys": self._handle_key_command,
            "status": self._cmd_status,
            "help": self._cmd_help,
        }
        handler = handlers.get(cmd)
        if handler is not None:
            return await handler(session_id, state, args)

        await self._send_agent_text(
            session_id,
            f"Unknown command `/{cmd}`. Use `/help` to list available Sqwakvox commands.",
        )
        return PromptResponse(stop_reason="end_turn")

    async def _cmd_open(
        self, session_id: str, state: _ACPSessionState, args: list[str]
    ) -> PromptResponse:
        if not args:
            await self._send_agent_text(session_id, "Usage: `/open <path-or-url> [financial|swe]`")
            return PromptResponse(stop_reason="end_turn")
        flag_args = {a.lower() for a in args[1:] if a.startswith("-")}
        pos_args = [a for a in args[1:] if not a.startswith("-")]
        force_reload = bool(flag_args & {"--reload", "--force", "-f"})
        source = _resolve_source(args[0], state.cwd)
        valid_domains = {str(d["domain_id"]) for d in self._session.list_domains()}
        domain_id = state.domain_id
        for extra in pos_args:
            low = extra.strip().lower()
            if low in ("reload", "force"):
                force_reload = True
            elif low in valid_domains:
                domain_id = low
            else:
                await self._send_agent_text(
                    session_id,
                    f"Unknown domain `{extra}`. Available domains: "
                    f"{', '.join(f'`{d}`' for d in sorted(valid_domains))}.",
                )
                return PromptResponse(stop_reason="end_turn")

        already_same_domain = (
            source in self._session.loaded_documents
            and self._session.domain_of(source) == domain_id
        )
        await self._open_or_activate(
            session_id,
            state,
            source,
            domain_id,
            force_open=force_reload or not already_same_domain,
            show_preview=not self._client_has_document_canvas,
        )
        return PromptResponse(stop_reason="end_turn")

    async def _cmd_show(
        self, session_id: str, state: _ACPSessionState, args: list[str]
    ) -> PromptResponse:
        del state
        if not self._session.active_source():
            await self._send_agent_text(
                session_id, "No active document loaded. Use `/open <path-or-url>` first."
            )
            return PromptResponse(stop_reason="end_turn")
        flags = {a.lower() for a in args}
        full = bool(flags & {"full", "all"})
        rendered = "rendered" in flags
        detail = self._session.document_detail(include_text=True, include_rendered=rendered)
        content = _format_document_content(
            detail,
            rendered=rendered,
            max_chars=None if full else DEFAULT_SHOW_CHARS,
        )
        await self._send_long_agent_text(session_id, content)
        return PromptResponse(stop_reason="end_turn")

    async def _cmd_docs(
        self, session_id: str, state: _ACPSessionState, args: list[str]
    ) -> PromptResponse:
        del state, args
        await self._send_agent_text(session_id, _format_docs(self._session.documents()))
        return PromptResponse(stop_reason="end_turn")

    async def _cmd_switch(
        self, session_id: str, state: _ACPSessionState, args: list[str]
    ) -> PromptResponse:
        del state
        if not args:
            await self._send_agent_text(session_id, "Usage: `/switch <index-or-source>`")
            return PromptResponse(stop_reason="end_turn")
        target = self._resolve_doc_target(args[0])
        if target and self._session.activate(target):
            docs_summary = _format_docs(self._session.documents())
            await self._send_agent_text(
                session_id,
                f"Switched active document to `{self._session.active_document_name()}`.\n\n"
                f"{docs_summary}",
            )
        else:
            await self._send_agent_text(session_id, f"Could not find open document `{args[0]}`.")
        return PromptResponse(stop_reason="end_turn")

    async def _cmd_close(
        self, session_id: str, state: _ACPSessionState, args: list[str]
    ) -> PromptResponse:
        target = self._resolve_doc_target(args[0]) if args else self._session.active_source()
        if target and self._session.close_document(target):
            state.replayed_sources.discard(target)
            docs_summary = _format_docs(self._session.documents())
            await self._send_agent_text(session_id, f"Closed `{target}`.\n\n{docs_summary}")
        else:
            await self._send_agent_text(session_id, "No matching open document to close.")
        return PromptResponse(stop_reason="end_turn")

    async def _cmd_page(
        self, session_id: str, state: _ACPSessionState, args: list[str]
    ) -> PromptResponse:
        if not args:
            await self._send_agent_text(session_id, "Usage: `/page <page-number>`")
            return PromptResponse(stop_reason="end_turn")
        try:
            page = int(args[0])
        except ValueError:
            await self._send_agent_text(session_id, f"Invalid page number: `{args[0]}`.")
            return PromptResponse(stop_reason="end_turn")
        return await self._run_seek_page(session_id, state, page)

    async def _cmd_more(
        self, session_id: str, state: _ACPSessionState, args: list[str]
    ) -> PromptResponse:
        direction = args[0].lower() if args else "down"
        return await self._run_load_more(session_id, state, direction)

    async def _cmd_validate(
        self, session_id: str, state: _ACPSessionState, args: list[str]
    ) -> PromptResponse:
        del args
        return await self._run_cross_validate(session_id, state)

    async def _cmd_search(
        self, session_id: str, state: _ACPSessionState, args: list[str]
    ) -> PromptResponse:
        del state
        if not args:
            await self._send_agent_text(session_id, "Usage: `/search <query>`")
            return PromptResponse(stop_reason="end_turn")
        query = " ".join(args)
        chunks = self._session.search_chunks(query)
        await self._send_agent_text(session_id, _format_chunks(query, chunks))
        return PromptResponse(stop_reason="end_turn")

    async def _cmd_skills(
        self, session_id: str, state: _ACPSessionState, args: list[str]
    ) -> PromptResponse:
        del state, args
        skills = self._session.list_skills("swe")
        await self._send_agent_text(session_id, _format_skills(skills))
        return PromptResponse(stop_reason="end_turn")

    async def _cmd_clear(
        self, session_id: str, state: _ACPSessionState, args: list[str]
    ) -> PromptResponse:
        del args
        active_src = self._session.active_source()
        if self._session.clear_chat():
            if active_src:
                state.replayed_sources.discard(active_src)
            await self._send_agent_text(session_id, "Cleared chat history for active document.")
        else:
            await self._send_agent_text(session_id, "No active document to clear chat for.")
        return PromptResponse(stop_reason="end_turn")

    async def _cmd_status(
        self, session_id: str, state: _ACPSessionState, args: list[str]
    ) -> PromptResponse:
        del args
        await self._send_agent_text(
            session_id,
            _format_status(self._session.snapshot(), state.domain_id, state),
        )
        return PromptResponse(stop_reason="end_turn")

    async def _cmd_help(
        self, session_id: str, state: _ACPSessionState, args: list[str]
    ) -> PromptResponse:
        del state, args
        lines = ["### Sqwakvox ACP Commands", ""]
        for available in _available_commands():
            hint = (
                f" `{available.input.root.hint}`"
                if available.input is not None and available.input.root.hint
                else ""
            )
            lines.append(f"- `/{available.name}`{hint} — {available.description}")
        await self._send_agent_text(session_id, "\n".join(lines))
        return PromptResponse(stop_reason="end_turn")

    async def _handle_model_command(
        self, session_id: str, state: _ACPSessionState, args: list[str]
    ) -> PromptResponse:
        models = self._session.list_models()
        valid = {str(m["model_id"]) for m in models}
        current = state.model_id or self._session.model_id

        if not args:
            lines = [f"### Available Models (current: `{current}`)", ""]
            for model in models:
                model_id = str(model["model_id"])
                marker = " **(current)**" if model_id == current else ""
                status = _key_status(_provider_of(model_id), state)
                lines.append(f"- `{model_id}` — {model['friendly_name']} ({status}){marker}")
            lines += [
                "",
                "Switch with `/model <provider:model>`. Add a key with "
                "`/key <provider> <api-key>`.",
            ]
            await self._send_agent_text(session_id, "\n".join(lines))
            return PromptResponse(stop_reason="end_turn")

        if len(args) > 1:
            await self._send_agent_text(
                session_id, "Usage: `/model <provider:model>` (run `/model` to list)."
            )
            return PromptResponse(stop_reason="end_turn")

        requested = args[0].strip()
        target = requested if requested in valid else None
        if target is None and ":" not in requested:
            matches = [mid for mid in valid if _provider_of(mid) == requested.lower()]
            if len(matches) == 1:
                target = matches[0]
        if target is None:
            await self._send_agent_text(
                session_id,
                f"Unknown model `{requested}`. Use `/model` to list the available models.",
            )
            return PromptResponse(stop_reason="end_turn")

        state.model_id = target
        # Keep the shared DocSession default in sync for other presenters.
        self._session.set_credentials(target, "")
        await self._emit_config_update(session_id, state)

        provider = _provider_of(target)
        suffix = ""
        if _key_status(provider, state) == "key not set":
            env_var = _known_providers().get(provider, "")
            suffix = (
                f" No `{provider}` API key is set; add one with "
                f"`/key {provider} <api-key>`" + (f" or set `{env_var}`." if env_var else ".")
            )
        await self._send_agent_text(session_id, f"Model set to `{target}`.{suffix}")
        return PromptResponse(stop_reason="end_turn")

    async def _handle_key_command(
        self, session_id: str, state: _ACPSessionState, args: list[str]
    ) -> PromptResponse:
        providers = _known_providers()

        if not args:
            lines = ["### API Keys (in memory, per session)", ""]
            for provider_name, env_var in providers.items():
                lines.append(
                    f"- `{provider_name}` — {_key_status(provider_name, state)} "
                    f"(environment: `{env_var}`)"
                )
            lines += [
                "",
                "Set with `/key <provider> <api-key>`, or `/key <api-key>` to use the "
                "current model's provider. Clear with `/key clear [provider]`.",
                "Keys are kept in memory only and are never written to disk or echoed back.",
            ]
            await self._send_agent_text(session_id, "\n".join(lines))
            return PromptResponse(stop_reason="end_turn")

        first = args[0].strip()
        if first.lower() in {"clear", "unset", "reset"}:
            if len(args) > 1:
                clear_provider = _normalize_provider(args[1])
                if clear_provider is None:
                    await self._send_agent_text(
                        session_id,
                        f"Unknown provider `{args[1]}`. Known providers: "
                        f"{', '.join(f'`{p}`' for p in providers)}.",
                    )
                    return PromptResponse(stop_reason="end_turn")
                state.api_keys.pop(clear_provider, None)
                message = f"Cleared the `{clear_provider}` API key for this session."
            else:
                state.api_keys.clear()
                message = "Cleared all session API keys."
            await self._emit_config_update(session_id, state)
            await self._send_agent_text(session_id, message)
            return PromptResponse(stop_reason="end_turn")

        provider = _normalize_provider(first)
        if provider is not None:
            if len(args) < 2:
                await self._send_agent_text(
                    session_id,
                    f"Usage: `/key {provider} <api-key>` (or `/key clear {provider}`).",
                )
                return PromptResponse(stop_reason="end_turn")
            if len(args) > 2:
                await self._send_agent_text(
                    session_id,
                    "Usage: `/key <provider> <api-key>` — quote the key if it contains spaces.",
                )
                return PromptResponse(stop_reason="end_turn")
            key = args[1].strip()
        else:
            if len(args) != 1:
                await self._send_agent_text(
                    session_id,
                    "Usage: `/key <provider> <api-key>`, `/key <api-key>`, or "
                    "`/key clear [provider]`.",
                )
                return PromptResponse(stop_reason="end_turn")
            provider = _provider_of(state.model_id or self._session.model_id)
            key = first

        if not key:
            await self._send_agent_text(session_id, "API key cannot be empty.")
            return PromptResponse(stop_reason="end_turn")

        state.api_keys[provider] = key
        await self._emit_config_update(session_id, state)
        await self._send_agent_text(
            session_id,
            f"Stored the `{provider}` API key for this session "
            f"(in memory only; never written to disk or echoed back).",
        )
        return PromptResponse(stop_reason="end_turn")

    def _resolve_doc_target(self, selector: str) -> str | None:
        docs = self._session.documents()
        if selector.isdigit():
            idx = int(selector) - 1
            if 0 <= idx < len(docs):
                return str(docs[idx]["source"])
        for doc in docs:
            if selector in (doc["source"], doc["file_name"]):
                return str(doc["source"])
        return None

    # ------------------------------------------------------------------ #
    # DocSession Job Bridges (with Live ACP Tool-Call & Event Streaming)
    # ------------------------------------------------------------------ #
    async def _run_tool_job(
        self,
        session_id: str,
        state: _ACPSessionState,
        *,
        prefix: str,
        title: str,
        kind: ToolKind,
        job_fn: Callable[[], Job],
        fail_label: str,
        require_active: bool = True,
    ) -> tuple[dict[str, Any], str] | PromptResponse:
        if require_active and not self._session.active_source():
            await self._send_agent_text(session_id, "No active document loaded.")
            return PromptResponse(stop_reason="end_turn")
        tool_id = f"{prefix}-{uuid.uuid4().hex[:8]}"
        await self._send_tool_start(session_id, tool_id, title, kind=kind)
        try:
            job = job_fn()
        except Exception as exc:
            # e.g. DocSession.open_document rejecting an unsupported extension
            # — report it on the tool card instead of crashing the handler.
            err = str(exc) or fail_label
            await self._send_tool_done(session_id, tool_id, "failed", err)
            await self._send_agent_text(session_id, f"{fail_label}: {err}")
            return PromptResponse(stop_reason="end_turn")
        result, cancelled = await self._await_job_with_events(
            session_id, state, job, forward_chat=False
        )
        if cancelled:
            await self._send_tool_done(session_id, tool_id, "failed", "Cancelled.")
            return PromptResponse(stop_reason="cancelled")
        if not result.get("ok"):
            err = str(result.get("error") or f"{fail_label}.")
            await self._send_tool_done(session_id, tool_id, "failed", err)
            await self._send_agent_text(session_id, f"{fail_label}: {err}")
            return PromptResponse(stop_reason="end_turn")
        return result, tool_id

    async def _open_or_activate(
        self,
        session_id: str,
        state: _ACPSessionState,
        source: str,
        domain_id: str,
        *,
        force_open: bool = False,
        show_preview: bool = False,
        quiet_if_loaded: bool = False,
        activate: bool = True,
    ) -> bool:
        if not force_open and source in self._session.loaded_documents:
            if activate:
                self._session.activate(source)
                state.title = self._session.active_document_name()
            if not quiet_if_loaded:
                active_name = self._session.active_document_name()
                page_str = _format_page_range(self._session.page_info(source))
                msg = f"Activated already-loaded **(active)** document `{active_name}`" + (
                    f", {page_str}" if page_str else "."
                )
                await self._send_agent_text(session_id, msg)
            if show_preview:
                await self._send_active_document(session_id, max_chars=OPEN_PREVIEW_CHARS)
            if (
                self._client_wants_history_replay
                and activate
                and not quiet_if_loaded
                and source not in state.replayed_sources
            ):
                await self._replay_document_chat(session_id, source)
                state.replayed_sources.add(source)
            return True

        outcome = await self._run_tool_job(
            session_id,
            state,
            prefix="open",
            title=f"Open document ({domain_id}): {Path(source).name}",
            kind="read",
            job_fn=lambda: self._session.open_document(source, domain_id=domain_id),
            fail_label=f"Failed to open `{source}`",
            require_active=False,
        )
        if isinstance(outcome, PromptResponse):
            return False
        result, tool_id = outcome

        file_name = str(result.get("file_name") or Path(source).name)
        state.title = file_name
        page_str = _format_page_range(result.get("page_range") or {})
        summary = (
            f"Loaded **(active)** `{file_name}` (`{domain_id}`): "
            f"{result.get('table_count', 0)} table(s), "
            f"{result.get('char_count', 0)} chars" + (f", {page_str}" if page_str else ".")
        )
        await self._send_tool_done(session_id, tool_id, "completed", summary)
        await self._send_agent_text(session_id, summary)
        if show_preview:
            await self._send_active_document(session_id, max_chars=OPEN_PREVIEW_CHARS)
        replay_source = self._session.active_source() or source
        if (
            self._client_wants_history_replay
            and activate
            and not quiet_if_loaded
            and replay_source not in state.replayed_sources
        ):
            await self._replay_document_chat(session_id, replay_source)
            state.replayed_sources.add(replay_source)
        return True

    async def _run_seek_page(
        self, session_id: str, state: _ACPSessionState, page: int
    ) -> PromptResponse:
        outcome = await self._run_tool_job(
            session_id,
            state,
            prefix="seek",
            title=f"Seek to page {page}",
            kind="read",
            job_fn=lambda: self._session.seek_page(page=page),
            fail_label="Seek failed",
        )
        if isinstance(outcome, PromptResponse):
            return outcome
        result, tool_id = outcome
        page_str = _format_page_range(result.get("page_range") or {})
        file_name = result.get("file_name", "")
        msg = (
            f"Showing **(active)** `{file_name}` — {page_str}"
            if page_str
            else f"Showing **(active)** `{file_name}` (page {page})."
        )
        await self._send_tool_done(session_id, tool_id, "completed", msg)
        if self._client_has_document_canvas:
            await self._send_agent_text(session_id, msg)
        else:
            await self._send_active_document(session_id, max_chars=DEFAULT_SHOW_CHARS)
        return PromptResponse(stop_reason="end_turn")

    async def _run_load_more(
        self, session_id: str, state: _ACPSessionState, direction: str
    ) -> PromptResponse:
        active_source = self._session.active_source()
        loaded_before = self._session.loaded_documents.get(active_source) if active_source else None
        prev_len = len(loaded_before.structured.raw_markdown or "") if loaded_before else 0

        outcome = await self._run_tool_job(
            session_id,
            state,
            prefix="more",
            title=f"Load more pages ({direction})",
            kind="read",
            job_fn=lambda: self._session.load_more(direction=direction),
            fail_label="Load more failed",
        )
        if isinstance(outcome, PromptResponse):
            return outcome
        result, tool_id = outcome
        page_str = _format_page_range(result.get("page_range") or {})
        added = result.get("pages_added", 0)
        active_name = self._session.active_document_name()
        msg = (
            f"Loaded {added} page(s) ({direction}) for **(active)** `{active_name}`"
            f" — now showing {page_str}"
            if page_str
            else f"Loaded {added} page(s) ({direction})."
        )
        await self._send_tool_done(session_id, tool_id, "completed", msg)
        await self._send_agent_text(session_id, msg)

        if not self._client_has_document_canvas:
            detail = self._session.document_detail(include_text=True, include_rendered=False)
            full_md = str(detail.get("markdown") or "")
            slice_md: str | None = None
            if added and len(full_md) > prev_len:
                norm_dir = direction.strip().lower()
                if norm_dir in ("up", "prev", "previous", "backward", "before"):
                    slice_md = full_md[: len(full_md) - prev_len].strip()
                else:
                    slice_md = full_md[prev_len:].strip()

            if slice_md:
                content = _format_document_content(
                    detail, max_chars=DEFAULT_SHOW_CHARS, body_override=slice_md
                )
                await self._send_long_agent_text(session_id, f"\n\n{content}")
        return PromptResponse(stop_reason="end_turn")

    async def _send_active_document(
        self,
        session_id: str,
        *,
        rendered: bool = False,
        max_chars: int | None = DEFAULT_SHOW_CHARS,
    ) -> None:
        try:
            detail = self._session.document_detail(include_text=True, include_rendered=rendered)
        except Exception as exc:
            logger.debug("Could not read active document detail: %s", exc)
            return
        content = _format_document_content(detail, rendered=rendered, max_chars=max_chars)
        await self._send_long_agent_text(session_id, f"\n\n{content}")

    async def _run_cross_validate(self, session_id: str, state: _ACPSessionState) -> PromptResponse:
        outcome = await self._run_tool_job(
            session_id,
            state,
            prefix="cv",
            title="Cross-validate financial tables",
            kind="execute",
            job_fn=lambda: self._session.cross_validate(),
            fail_label="Cross-validation failed",
        )
        if isinstance(outcome, PromptResponse):
            return outcome
        result, tool_id = outcome
        report = _format_validation(result.get("results") or [])
        await self._send_tool_done(session_id, tool_id, "completed", report)
        await self._send_agent_text(session_id, report)
        return PromptResponse(stop_reason="end_turn")

    async def _run_ask(
        self, session_id: str, state: _ACPSessionState, query: str
    ) -> PromptResponse:
        model_id = state.model_id or self._session.model_id
        job = self._session.ask(
            query,
            model_id=model_id,
            api_key=state.api_keys.get(_provider_of(model_id), ""),
            remember=False,
        )
        result, cancelled = await self._await_job_with_events(
            session_id, state, job, forward_chat=True
        )
        if cancelled:
            return PromptResponse(stop_reason="cancelled")
        if not result.get("ok") and result.get("error"):
            await self._send_agent_text(session_id, f"Error: {result['error']}")
        return PromptResponse(stop_reason="end_turn")

    async def _await_job_with_events(
        self,
        session_id: str,
        state: _ACPSessionState,
        job: Job,
        *,
        forward_chat: bool,
    ) -> tuple[dict[str, Any], bool]:
        """Await *job* while streaming matching :class:`SessionEvent` updates to ACP."""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[SessionEvent | None] = asyncio.Queue()
        state.active_job_id = job.job_id

        def _sink(event: SessionEvent) -> None:
            loop.call_soon_threadsafe(queue.put_nowait, event)

        unsubscribe = self._session.subscribe(_sink)
        emitted_error = False

        async def _drain() -> None:
            nonlocal emitted_error
            while True:
                event = await queue.get()
                if event is None:
                    break
                if event.kind in (EVENT_PROGRESS, EVENT_LOG):
                    msg = str(event.data.get("message") or "").strip()
                    if msg:
                        await self._send_thought(session_id, msg)
                elif event.kind == EVENT_ERROR:
                    msg = str(event.data.get("message") or "").strip()
                    if msg:
                        emitted_error = True
                        await self._send_agent_text(session_id, f"Error: {msg}")
                elif event.kind == EVENT_CHAT and forward_chat:
                    entry = event.data.get("message") or {}
                    role = entry.get("role")
                    body = str(entry.get("text") or "")
                    if not body:
                        continue
                    if role == "agent":
                        await self._send_agent_reply(session_id, body)
                    elif role == "system":
                        level = entry.get("level")
                        if level == "error":
                            emitted_error = True
                            await self._send_agent_text(session_id, f"**System:** {body}")
                        else:
                            await self._send_thought(session_id, body)

        drainer = asyncio.create_task(_drain())
        try:
            if job.future is None:
                raw_result: dict[str, Any] = job.result or {}
            else:
                raw_result = await asyncio.wrap_future(job.future)
        except asyncio.CancelledError:
            self._session.cancel(job.job_id)
            if state.cancelled:
                return {"ok": False, "error": "Cancelled."}, True
            raise
        except Exception as exc:
            raw_result = {"ok": False, "error": str(exc)}
        finally:
            unsubscribe()
            queue.put_nowait(None)
            with contextlib.suppress(asyncio.CancelledError):
                await drainer
            if state.active_job_id == job.job_id:
                state.active_job_id = None

        if emitted_error and not raw_result.get("ok"):
            # Error was already streamed via EVENT_ERROR / system chat entry.
            raw_result = {**raw_result, "error": ""}
        return raw_result, state.cancelled

    # ------------------------------------------------------------------ #
    # Client MCP Registration & ACP Notification Helpers
    # ------------------------------------------------------------------ #
    def _register_client_mcp_servers(self, servers: list[McpServerSpec]) -> None:
        """Merge client-provided ACP MCP servers into the session config list."""
        from sqwakvox.mcp import MCPSse, MCPStdio, MCPStreamableHttp

        existing_names = {name for name, _cfg, _domains in self._session.mcp_configs}
        for srv in servers:
            name = getattr(srv, "name", "")
            if not name or name in existing_names:
                continue
            cfg: Any = None
            if isinstance(srv, McpServerStdio):
                env = {e.name: e.value for e in srv.env} if srv.env else None
                cfg = MCPStdio(command=srv.command, args=list(srv.args), env=env)
            elif isinstance(srv, HttpMcpServer):
                headers = {h.name: h.value for h in srv.headers} if srv.headers else None
                cfg = MCPStreamableHttp(url=srv.url, headers=headers)
            elif isinstance(srv, SseMcpServer):
                headers = {h.name: h.value for h in srv.headers} if srv.headers else None
                cfg = MCPSse(url=srv.url, headers=headers)
            if cfg is not None:
                self._session.mcp_configs.append((name, cfg, None))
                existing_names.add(name)

    def _require_session(self, session_id: str) -> _ACPSessionState:
        state = self._sessions.get(session_id)
        if state is None:
            raise RequestError.invalid_params({"sessionId": f"Unknown session '{session_id}'."})
        return state

    def _schedule_available_commands(self, session_id: str) -> None:
        if self._conn is None:
            return
        task = asyncio.create_task(
            self._send_update(
                session_id,
                AvailableCommandsUpdate(available_commands=_available_commands()),
            )
        )
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _send_update(self, session_id: str, update: Any) -> None:
        if self._conn is None:
            return
        try:
            await self._conn.session_update(session_id=session_id, update=update)
        except Exception as exc:
            logger.debug("ACP session_update failed for %s: %s", session_id, exc)

    async def _send_agent_text(self, session_id: str, text: str) -> None:
        await self._send_update(
            session_id,
            AgentMessageChunk(content=TextContentBlock(text=text)),
        )

    async def _replay_document_chat(self, session_id: str, source: str | None = None) -> int:
        """Replay persisted chat history for *source* (or the active document)."""
        target = source or self._session.active_source()
        if not target:
            return 0
        replayed = 0
        for entry in self._session.chat(target):
            role = str(entry.get("role", "system"))
            text = str(entry.get("text", ""))
            if not text:
                continue
            if role == "user":
                await self._send_update(
                    session_id, UserMessageChunk(content=TextContentBlock(text=text))
                )
            elif role == "agent":
                await self._send_agent_reply(session_id, text)
            else:
                await self._send_thought(session_id, text)
            replayed += 1
        return replayed

    async def _send_agent_reply(self, session_id: str, text: str) -> None:
        """Send agent prose, converting Markdown image links into ACP image blocks."""
        pos = 0
        for match in _MARKDOWN_IMAGE_RE.finditer(text):
            if match.start() > pos:
                await self._send_agent_text(session_id, text[pos : match.start()])
            url = match.group(2)
            fetched = await _fetch_image(url)
            if fetched is None:
                await self._send_agent_text(session_id, match.group(0))
            else:
                data, mime_type = fetched
                await self._send_update(
                    session_id,
                    AgentMessageChunk(
                        content=ImageContentBlock(
                            data=base64.b64encode(data).decode("ascii"),
                            mime_type=mime_type,
                            uri=url,
                        )
                    ),
                )
            pos = match.end()
        if pos < len(text):
            await self._send_agent_text(session_id, text[pos:])

    async def _send_long_agent_text(self, session_id: str, text: str) -> None:
        """Stream *text* across newline-aligned chunks for smooth ACP rendering."""
        pos = 0
        length = len(text)
        while pos < length:
            if length - pos <= STREAM_CHUNK_CHARS:
                await self._send_agent_text(session_id, text[pos:])
                break
            cut = text.rfind("\n", pos, pos + STREAM_CHUNK_CHARS)
            if cut <= pos:
                cut = pos + STREAM_CHUNK_CHARS
            else:
                cut += 1
            await self._send_agent_text(session_id, text[pos:cut])
            pos = cut

    async def _send_thought(self, session_id: str, text: str) -> None:
        await self._send_update(
            session_id,
            AgentThoughtChunk(content=TextContentBlock(text=text)),
        )

    async def _send_tool_start(
        self, session_id: str, tool_call_id: str, title: str, *, kind: ToolKind = "other"
    ) -> None:
        await self._send_update(
            session_id,
            ToolCallStart(
                tool_call_id=tool_call_id,
                title=title,
                kind=kind,
                status="in_progress",
            ),
        )

    async def _send_tool_done(
        self,
        session_id: str,
        tool_call_id: str,
        status: ToolStatus,
        summary: str,
    ) -> None:
        await self._send_update(
            session_id,
            ToolCallProgress(
                tool_call_id=tool_call_id,
                status=status,
                content=[ContentToolCallContent(content=TextContentBlock(text=summary))],
            ),
        )


# --------------------------------------------------------------------------- #
# Entry-point
# --------------------------------------------------------------------------- #


async def _serve(default_domain: str, default_model: str | None) -> None:
    session = get_session()
    agent = SqwakvoxACPAgent(
        session=session,
        default_domain=default_domain,
        default_model=default_model,
    )
    try:
        await run_agent(cast(Agent, agent))
    finally:
        with contextlib.suppress(Exception):
            session.publish_session_clear()
        with contextlib.suppress(Exception):
            session.close()


def main() -> None:
    """Run the Sqwakvox ACP agent server over stdio."""
    parser = argparse.ArgumentParser(description="Sqwakvox ACP presenter (stdio JSON-RPC 2.0)")
    parser.add_argument(
        "--domain",
        default="financial",
        help="Default expert domain for new documents (default: financial)",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Default LLM model id (e.g. openai:gpt-5.5-high)",
    )
    parser.add_argument(
        "--log-level",
        default="WARNING",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Stderr log verbosity (default: WARNING)",
    )
    args = parser.parse_args()

    # ACP uses stdout exclusively for JSON-RPC frames — route all logs to stderr.
    logging.basicConfig(
        stream=sys.stderr,
        level=getattr(logging, args.log_level),
        format="%(levelname)s %(name)s: %(message)s",
    )

    import atexit

    from sqwakvox.telemetry import setup_telemetry, shutdown_telemetry

    tm = setup_telemetry(role="acp")
    atexit.register(shutdown_telemetry)
    logger.info("Sqwakvox ACP telemetry initialized (exporter=%s)", tm.exporter_name)

    try:
        asyncio.run(_serve(default_domain=args.domain, default_model=args.model))
    except KeyboardInterrupt:
        pass
    finally:
        shutdown_telemetry()


if __name__ == "__main__":
    main()
