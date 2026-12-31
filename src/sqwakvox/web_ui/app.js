/**
 * Sqwakvox web presenter.
 *
 * The browser has no private API: every action is an MCP tool call against the
 * in-process `sqwakvox-presenter` server (POST /api/call), and every state
 * change arrives as a session event over SSE (/api/events). Adding a tool to
 * `sqwakvox.mcp_presenter` therefore adds it to this UI for free — the generic
 * tool console builds its form from the tool's JSON Schema.
 */

const state = {
  token: sessionStorage.getItem("sqwakvox_token") || "",
  session: null,
  tools: [],
  documents: [],
  skills: [],
  activeSource: null,
  renderedSource: undefined,
  currentJob: null,
  lastSeq: 0,
  pendingChat: 0,
  view: "document",
  eventSource: null,
  connLive: false,
  backendReset: false,
  lastUploadedFile: null,
  lastUploadedPath: "",
  pageInfo: null,
  sidebarCollapsed: localStorage.getItem("sqwakvox_sidebar_collapsed") === "1",
  chatCollapsed: localStorage.getItem("sqwakvox_chat_collapsed") === "1",
  theme: localStorage.getItem("sqwakvox_theme") || "sqwakoxui",
  renderedHtml: "",
  tables: [],
  activeSheet: 0,
  tabulator: null,
};

/* ------------------------------------------------------------------ api --- */

function headers(json = false) {
  const h = {};
  if (json) h["Content-Type"] = "application/json";
  if (state.token) h["Authorization"] = `Bearer ${state.token}`;
  return h;
}

/** Call an MCP presenter tool. Throws on transport failure. */
async function callTool(tool, args = {}) {
  const response = await fetch("/api/call", {
    method: "POST",
    headers: headers(true),
    body: JSON.stringify({ tool, arguments: args }),
  });
  const body = await response.json().catch(() => ({}));
  if (response.status === 401) {
    showGate("Token rejected. Try again.");
    throw new Error("unauthorized");
  }
  if (body.ok === false && body.error) {
    throw new Error(body.error);
  }
  // Tools answer with {"ok": true, ...} inside `data`; a false `ok` there is a
  // tool-level failure the user should see, not a transport error.
  const data = body.data ?? {};
  if (data.ok === false) throw new Error(data.error || `Tool ${tool} failed`);
  return data;
}

/* ----------------------------------------------------------------- dom --- */

const $ = (id) => document.getElementById(id);
const el = (tag, props = {}, ...children) => {
  const node = Object.assign(document.createElement(tag), props);
  for (const child of children.flat()) {
    if (child != null) node.append(child.nodeType ? child : String(child));
  }
  return node;
};

function toast(message, isError = false) {
  const node = $("toast");
  node.textContent = message;
  node.classList.toggle("error", isError);
  node.classList.remove("hidden");
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => node.classList.add("hidden"), isError ? 8000 : 3500);
}

function setStatus(text) {
  $("status-text").textContent = text;
}

function setSidebarCollapsed(collapsed) {
  state.sidebarCollapsed = Boolean(collapsed);
  $("app").classList.toggle("sidebar-collapsed", state.sidebarCollapsed);
  localStorage.setItem("sqwakvox_sidebar_collapsed", state.sidebarCollapsed ? "1" : "0");
}

function setChatCollapsed(collapsed) {
  state.chatCollapsed = Boolean(collapsed);
  $("app").classList.toggle("chat-collapsed", state.chatCollapsed);
  localStorage.setItem("sqwakvox_chat_collapsed", state.chatCollapsed ? "1" : "0");
}

function setTheme(theme) {
  const valid = ["sqwakoxui", "sqwakoxui-light", "default"];
  const value = valid.includes(theme) ? theme : "sqwakoxui";
  state.theme = value;
  if (value === "default") {
    document.documentElement.removeAttribute("data-theme");
  } else {
    document.documentElement.dataset.theme = value;
  }
  localStorage.setItem("sqwakvox_theme", value);
  const select = $("theme-select");
  if (select && select.value !== value) select.value = value;
  if (state.renderedHtml) applyHtmlDocument(state.renderedHtml);
}

/* ---------------------------------------------------------------- boot --- */

async function boot() {
  setTheme(state.theme);
  try {
    const health = await (await fetch("/api/health", { headers: headers() })).json();
    if (!health.auth_required && state.token) {
      state.token = "";
      sessionStorage.removeItem("sqwakvox_token");
    }
    if (health.auth_required && !state.token) {
      showGate();
      return;
    }
  } catch (error) {
    showGate("Cannot reach the presenter.");
    return;
  }
  $("gate").classList.add("hidden");
  $("app").classList.remove("hidden");
  setSidebarCollapsed(state.sidebarCollapsed);
  setChatCollapsed(state.chatCollapsed);
  wireEvents();
  await refreshCatalogs();
  await refreshSession();
  await connectEvents();
  $("chat-input").focus();
}

function showGate(message = "") {
  $("gate").classList.remove("hidden");
  $("app").classList.add("hidden");
  $("gate-error").textContent = message;
  $("gate-token").focus();
}

/* ------------------------------------------------------------ catalogs --- */

async function refreshCatalogs() {
  const [domains, models] = await Promise.all([
    callTool("sqwakvox_presenter_list_domains"),
    callTool("sqwakvox_presenter_list_models"),
  ]);
  fillSelect($("domain"), domains.domains, (d) => [d.domain_id, `${d.display_name} — ${d.description}`]);
  fillSelect($("model"), models.models, (m) => [
    m.model_id,
    m.configured ? `${m.friendly_name} (${m.env_var} ✓)` : m.friendly_name,
  ]);
  await loadTools();
  await refreshSkills();
}

function fillSelect(select, items, toEntry) {
  select.replaceChildren();
  for (const item of items) {
    const [value, label] = toEntry(item);
    select.append(el("option", { value, textContent: label }));
  }
}

async function loadTools() {
  try {
    const response = await fetch("/api/tools", { headers: headers() });
    const body = await response.json();
    state.tools = body.tools || [];
    state.session = body.session || state.session;
    buildToolConsole();
  } catch (error) {
    console.warn("tool catalog unavailable", error);
  }
}

async function refreshSkills() {
  try {
    const data = await callTool("sqwakvox_presenter_list_skills", {
      domain_id: $("domain").value,
    });
    state.skills = data.skills || [];
  } catch {
    state.skills = [];
  }
  const list = $("skill-list");
  list.replaceChildren();
  if (!state.skills.length) {
    list.append(el("li", { textContent: "No skills stored yet." }));
    return;
  }
  for (const skill of state.skills) {
    list.append(
      el(
        "li",
        {},
        el("strong", { textContent: skill.name }),
        el("span", { className: "meta", textContent: skill.description || "" }),
      ),
    );
  }
}

function handleBackendReset(session) {
  state.backendReset = true;
  state.lastSeq = session?.seq || 0;
  state.documents = [];
  state.activeSource = null;
  state.renderedSource = null;
  state.currentJob = null;
  state.pageInfo = null;
  $("btn-cancel").disabled = true;
  $("chat-log").querySelectorAll(".msg.pending").forEach((n) => n.remove());
  renderDocuments();
  renderMcpServers(session?.mcp_servers || []);
  $("pager").replaceChildren();
  setStatus("session reset after inactivity — click Load & Parse to reload document");
  toast("Backend restarted after inactivity. On-screen content preserved.");
}

async function applySessionSnapshot(session, { preserveActive = false, syncMcpServers = false } = {}) {
  const hadRenderedContent = Boolean(state.renderedSource);
  const serverReset =
    (typeof session.seq === "number" && session.seq < state.lastSeq) ||
    (hadRenderedContent && (!session.documents || session.documents.length === 0));
  if (typeof session.seq === "number") {
    state.lastSeq = serverReset ? session.seq : Math.max(state.lastSeq, session.seq);
  }
  state.session = session;
  if (serverReset && hadRenderedContent) {
    handleBackendReset(session);
    return;
  }
  if (session.documents && session.documents.length > 0) {
    state.backendReset = false;
  }
  state.documents = session.documents || [];
  if (!preserveActive || session.active_source || !state.activeSource) {
    state.activeSource = session.active_source;
  }
  renderDocuments();
  if (syncMcpServers) {
    renderMcpServers(session.mcp_servers || []);
  }
  renderPager();
  if (state.activeSource !== state.renderedSource) {
    await Promise.all([renderDocument(state.activeSource), renderChat(state.activeSource)]);
  }
}

async function refreshSession() {
  const data = await callTool("sqwakvox_presenter_status");
  const session = data.session;
  if (!session) return;
  await applySessionSnapshot(session, { preserveActive: true, syncMcpServers: true });
}

/* ------------------------------------------------------------ documents --- */

function renderDocuments() {
  const list = $("doc-list");
  list.replaceChildren();
  if (!state.documents.length) {
    list.append(el("li", { textContent: "No documents loaded." }));
    renderTabs();
    return;
  }
  for (const doc of state.documents) {
    const isActive = state.activeSource ? doc.source === state.activeSource : Boolean(doc.active);
    const item = el(
      "li",
      { className: isActive ? "active" : "", title: doc.source },
      el("span", { textContent: doc.file_name }),
      el("span", {
        className: "meta",
        textContent: `${doc.domain_id} · ${doc.table_count} tables · ${doc.char_count} chars`,
      }),
    );
    item.onclick = () => activateDocument(doc.source);
    list.append(item);
  }
  renderTabs();
}

function renderTabs() {
  const tabs = $("tabs");
  tabs.replaceChildren();
  for (const doc of state.documents) {
    const isActive = state.activeSource ? doc.source === state.activeSource : Boolean(doc.active);
    const button = el(
      "button",
      { className: isActive ? "active" : "", title: doc.source },
      doc.file_name,
    );
    button.onclick = () => activateDocument(doc.source);
    const close = el("span", { className: "close", textContent: "✕" });
    close.onclick = async (event) => {
      event.stopPropagation();
      await callTool("sqwakvox_presenter_close_document", { source: doc.source }).catch(
        (error) => toast(error.message, true),
      );
    };
    button.append(close);
    tabs.append(button);
  }
}

function renderMcpServers(servers) {
  const list = $("mcp-list");
  list.replaceChildren();
  if (!servers.length) {
    list.append(el("li", { textContent: "No MCP servers configured (mcp_servers.json)." }));
    return;
  }
  for (const server of servers) {
    list.append(
      el(
        "li",
        {},
        el("span", { className: "dot", textContent: "● " }),
        el("strong", { textContent: server.name }),
        el("span", { className: "meta", textContent: server.command || server.url || "" }),
      ),
    );
  }
}

function renderPager() {
  const doc = state.documents.find((d) => d.source === state.activeSource);
  const pager = $("pager");
  pager.replaceChildren();
  const fresh = state.pageInfo?.source === doc?.source ? state.pageInfo : null;
  const info = fresh || doc?.page_range;
  if (!info || !info.paged) {
    setStatus(
      state.documents.length
        ? `${state.session?.active_document_name || doc?.file_name || ""} — ${state.session?.context_chars || 0} chars of agent context`
        : "ready",
    );
    return;
  }
  const total = info.total_pages;
  const start = info.start_page ?? 1;
  const end = info.end_page ?? info.rendered_pages ?? start;
  pager.append(
    el("span", {
      textContent: total
        ? `pages ${start}–${end} of ${total}`
        : `pages ${start}–${end} loaded`,
    }),
  );

  const form = el("form", { className: "pager-seek" });
  const input = el("input", {
    type: "number",
    min: "1",
    value: String(start),
    className: "page-input",
    title: "Jump to a page; loads that page and the next 9",
  });
  if (total) input.max = String(total);
  const go = el("button", { type: "submit", textContent: "Go", title: "Go to page" });
  form.append(input, go);
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (go.disabled) return;
    go.disabled = true;
    try {
      await seekToPage(doc.source, input.value);
    } finally {
      go.disabled = false;
    }
  };
  pager.append(form);

  const hasPrev = info.has_previous ?? start > 1;
  const prev = el("button", {
    textContent: hasPrev ? "Load more ↑" : "At page 1",
    title: hasPrev ? "Prepend earlier pages" : "Already at page 1",
  });
  prev.disabled = !hasPrev;
  prev.onclick = async () => {
    if (prev.disabled) return;
    prev.disabled = true;
    prev.textContent = "Loading…";
    try {
      const data = await callTool("sqwakvox_presenter_load_more", {
        source: doc.source,
        direction: "up",
      });
      if (data.page_range) state.pageInfo = { ...data.page_range, source: doc.source };
      await renderDocument(doc.source);
    } catch (e) {
      toast(e.message, true);
    } finally {
      renderPager();
    }
  };
  pager.append(prev);

  const more = el("button", {
    textContent: info.complete ? "All pages ✓" : "Load more ↓",
    title: info.complete ? "End of document reached" : "Append later pages",
  });
  more.disabled = Boolean(info.complete);
  more.onclick = async () => {
    if (more.disabled) return;
    more.disabled = true;
    more.textContent = "Loading…";
    try {
      const data = await callTool("sqwakvox_presenter_load_more", {
        source: doc.source,
        direction: "down",
      });
      if (data.page_range) state.pageInfo = { ...data.page_range, source: doc.source };
      await renderDocument(doc.source);
    } catch (e) {
      toast(e.message, true);
    } finally {
      renderPager();
    }
  };
  pager.append(more);
}

async function seekToPage(source, page) {
  const target = Number.parseInt(page, 10);
  if (!Number.isFinite(target) || target < 1) {
    toast("Enter a valid page number", true);
    return;
  }
  const window = 10;
  setStatus(`loading pages ${target}–${target + window - 1}…`);
  try {
    const data = await callTool("sqwakvox_presenter_seek_page", {
      source,
      page: target,
      window,
    });
    if (data.page_range) state.pageInfo = { ...data.page_range, source };
    await renderDocument(source);
    renderPager();
  } catch (error) {
    toast(error.message, true);
    setStatus("page seek failed");
  }
}

async function activateDocument(source) {
  if (!source) return;
  if (source === state.activeSource && source === state.renderedSource) return;
  state.activeSource = source;
  for (const doc of state.documents) {
    doc.active = doc.source === source;
  }
  renderDocuments();
  renderPager();
  await callTool("sqwakvox_presenter_activate_document", { source }).catch((e) =>
    toast(e.message, true),
  );
  await Promise.all([renderDocument(source), renderChat(source)]);
  await refreshSession().catch(() => {});
}

async function uploadFileToServer(file) {
  const formData = new FormData();
  formData.append("file", file);
  const response = await fetch("/api/upload", {
    method: "POST",
    headers: headers(false),
    body: formData,
  });
  const data = await response.json().catch(() => ({}));
  if (response.status === 401) {
    showGate("Token rejected. Try again.");
    throw new Error("unauthorized");
  }
  if (!data.ok || !data.path) {
    throw new Error(data.error || "File upload failed");
  }
  state.lastUploadedFile = file;
  state.lastUploadedPath = data.path;
  state.backendReset = false;
  return data;
}

async function openDocument() {
  let source = $("source").value.trim();
  if (!source) return;
  const button = $("btn-open");
  button.disabled = true;
  try {
    if (
      state.backendReset &&
      state.lastUploadedFile &&
      source === state.lastUploadedPath
    ) {
      setStatus(`re-uploading ${state.lastUploadedFile.name}…`);
      const uploaded = await uploadFileToServer(state.lastUploadedFile);
      source = uploaded.path;
      $("source").value = source;
    }
    setStatus(`ingesting ${source}…`);
    const job = await callTool("sqwakvox_presenter_open_document", {
      source,
      domain_id: $("domain").value,
      crawl: $("crawl").checked,
    });
    state.currentJob = job.job_id;
    $("btn-cancel").disabled = false;
    ensureFallbackPoll();
  } catch (error) {
    if (error.message !== "unauthorized") {
      toast(error.message, true);
      setStatus("ingest failed");
    }
  } finally {
    button.disabled = false;
  }
}

function buildHtmlSrcdoc(rawHtml) {
  const isDefault = state.theme === "default";
  const isLight = state.theme === "sqwakoxui-light";
  const scheme = isLight ? "light" : "dark";
  const bg = isLight ? "#fafbfd" : isDefault ? "#0e1116" : "#1e222a";
  const surface = isLight ? "#eceef2" : isDefault ? "#151a21" : "#232730";
  const border = isLight ? "rgba(0, 0, 0, 0.10)" : isDefault ? "#2a323d" : "rgba(255, 255, 255, 0.10)";
  const text = isLight ? "#1e222a" : isDefault ? "#d7dee8" : "#e8eaed";
  const muted = isLight ? "#5a6270" : isDefault ? "#8b98a8" : "#9aa1ae";
  const accent = isLight ? "#d95a12" : isDefault ? "#4aa8ff" : "#f26d21";
  const style = `<style>
    :root { color-scheme: ${scheme}; }
    body {
      margin: 0;
      padding: 18px 22px;
      background: ${bg};
      color: ${text};
      font: 14px/1.6 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
      overflow-wrap: anywhere;
    }
    h1, h2, h3, h4 { color: ${text}; margin-top: 1.2em; margin-bottom: 0.45em; }
    a { color: ${accent}; }
    img, svg { max-width: 100%; height: auto; border-radius: 4px; }
    .pdf-page { margin-bottom: 18px; }
    .page-label {
      font: 600 11px/1 ui-monospace, monospace;
      text-transform: uppercase;
      letter-spacing: 1px;
      color: ${muted};
      margin-bottom: 10px;
      padding-bottom: 4px;
      border-bottom: 1px solid ${border};
    }
    table {
      display: block;
      overflow-x: auto;
      border-collapse: collapse;
      width: max-content;
      min-width: 100%;
      margin: 14px 0;
      font-size: 13px;
    }
    th, td { border: 1px solid ${border}; padding: 6px 10px; text-align: left; white-space: nowrap; }
    th { background: ${surface}; position: sticky; top: 0; z-index: 1; }
    pre, code {
      background: ${surface};
      border: 1px solid ${border};
      border-radius: 4px;
      font-family: ui-monospace, "SFMono-Regular", "JetBrains Mono", Menlo, Consolas, monospace;
    }
    pre { padding: 10px 12px; overflow-x: auto; }
    code { padding: 1px 4px; }
    pre code { background: none; border: none; padding: 0; }
    hr { border: none; border-top: 1px solid ${border}; margin: 20px 0; }
    figcaption, .caption { color: ${muted}; font-size: 12px; }
  </style>`;
  if (/<\/head>/i.test(rawHtml)) {
    return rawHtml.replace(/<\/head>/i, `${style}</head>`);
  }
  return `<!doctype html><html><head><meta charset="utf-8" />${style}</head><body>${rawHtml}</body></html>`;
}

function setView(view) {
  state.view = view;
  for (const sibling of $("view-tabs").querySelectorAll("button")) {
    sibling.classList.toggle("active", sibling.dataset.view === view);
  }
  const showDoc = state.view === "document";
  $("document-view").classList.toggle("hidden", !showDoc || Boolean(state.renderedHtml));
  const htmlView = $("document-html-view");
  if (htmlView) htmlView.classList.toggle("hidden", !showDoc || !state.renderedHtml);
  const gridView = $("grid-view");
  if (gridView) gridView.classList.toggle("hidden", state.view !== "grid");
  $("agent-view").classList.toggle("hidden", state.view !== "agent");
  if (state.view === "grid" && state.tabulator && typeof state.tabulator.redraw === "function") {
    requestAnimationFrame(() => state.tabulator.redraw(true));
  }
}

function renderGridSheet(index) {
  const tableEl = $("grid-table");
  if (!tableEl) return;
  if (state.tabulator && typeof state.tabulator.destroy === "function") {
    state.tabulator.destroy();
    state.tabulator = null;
  }
  tableEl.replaceChildren();
  const table = state.tables[index];
  if (!table) return;

  const headersList = Array.isArray(table.headers) ? table.headers : [];
  const rawRows = Array.isArray(table.rows) ? table.rows : [];
  const colKeys = headersList.map((h, i) => `col_${i}`);
  const columns = headersList.map((h, i) => ({
    title: String(h ?? `Column ${i + 1}`),
    field: colKeys[i],
    headerFilter: "input",
    minWidth: 90,
  }));
  const data = rawRows.map((row) => {
    const rec = {};
    for (let i = 0; i < colKeys.length; i++) {
      rec[colKeys[i]] = Array.isArray(row) ? (row[i] ?? "") : "";
    }
    return rec;
  });

  if (typeof window.Tabulator === "function") {
    state.tabulator = new window.Tabulator(tableEl, {
      data,
      columns,
      layout: "fitData",
      height: "100%",
      placeholder: "No rows in this sheet.",
    });
  }
}

function renderGrid(tables, source) {
  state.tables = Array.isArray(tables) ? tables : [];
  state.activeSheet = 0;
  const gridBtn = $("btn-view-grid");
  const sheetsBar = $("grid-sheets");
  if (gridBtn) gridBtn.classList.toggle("hidden", state.tables.length === 0);

  if (sheetsBar) {
    sheetsBar.replaceChildren();
    sheetsBar.classList.toggle("hidden", state.tables.length <= 1);
    state.tables.forEach((tbl, idx) => {
      const btn = el("button", {
        type: "button",
        className: idx === 0 ? "active" : "",
        textContent: tbl.title || tbl.sheet_name || `Table ${idx + 1}`,
        onclick: () => {
          state.activeSheet = idx;
          for (const sib of sheetsBar.querySelectorAll("button")) {
            sib.classList.toggle("active", sib === btn);
          }
          renderGridSheet(idx);
        },
      });
      sheetsBar.append(btn);
    });
  }

  if (state.tables.length > 0) {
    renderGridSheet(0);
    if (/\.(xlsx|xls|ods|csv)$/i.test(source || "")) {
      setView("grid");
    }
  } else {
    if (state.tabulator && typeof state.tabulator.destroy === "function") {
      state.tabulator.destroy();
      state.tabulator = null;
    }
    if (state.view === "grid") setView("document");
  }
}

function applyHtmlDocument(rawHtml) {
  const textView = $("document-view");
  const htmlView = $("document-html-view");
  state.renderedHtml = rawHtml || "";
  if (rawHtml && htmlView) {
    htmlView.srcdoc = buildHtmlSrcdoc(rawHtml);
    const showingDoc = state.view === "document";
    htmlView.classList.toggle("hidden", !showingDoc);
    textView.classList.add("hidden");
  } else {
    if (htmlView) {
      htmlView.classList.add("hidden");
      htmlView.removeAttribute("srcdoc");
    }
    textView.classList.toggle("hidden", state.view !== "document");
  }
}

async function renderDocument(source = state.activeSource) {
  const view = $("document-view");
  if (!source) {
    state.renderedSource = null;
    applyHtmlDocument("");
    renderGrid([], "");
    view.textContent = "Load a document to see it rendered here.";
    return;
  }
  try {
    const data = await callTool("sqwakvox_presenter_document", { source });
    if (source === state.activeSource) {
      state.renderedSource = source;
      const html = data.document?.html || "";
      if (html) {
        applyHtmlDocument(html);
      } else {
        applyHtmlDocument("");
        view.textContent = data.document?.rendered || "(empty document)";
      }
      renderGrid(data.document?.tables || [], source);
      const info = data.document?.page_range;
      state.pageInfo = info ? { ...info, source } : null;
      renderPager();
    }
  } catch (error) {
    if (source === state.activeSource) {
      state.renderedSource = null;
      applyHtmlDocument("");
      renderGrid([], "");
      view.textContent = `Could not render document: ${error.message}`;
    }
  }
}

/* ----------------------------------------------------------------- chat --- */

function renderChat(source = state.activeSource) {
  const log = $("chat-log");
  log.replaceChildren();
  const agentView = $("agent-view");
  if (agentView) agentView.replaceChildren();
  if (!source) return Promise.resolve();
  return callTool("sqwakvox_presenter_chat", { source })
    .then((data) => {
      if (source !== state.activeSource) return;
      for (const message of data.messages || []) appendMessage(message);
      scrollChat();
    })
    .catch((error) => {
      console.warn("Could not load chat:", error);
    });
}

function appendInlineMarkdown(parent, text) {
  const tokenRe = /(`[^`]+`|\*\*[^*]+\*\*|\*[^*]+\*|!\[[^\]]*\]\(https?:\/\/[^)\s]+\)|\[[^\]]+\]\(https?:\/\/[^)\s]+\))/g;
  let last = 0;
  for (const match of text.matchAll(tokenRe)) {
    if (match.index > last) parent.append(document.createTextNode(text.slice(last, match.index)));
    const tok = match[0];
    if (tok.startsWith("`")) {
      parent.append(el("code", { textContent: tok.slice(1, -1) }));
    } else if (tok.startsWith("**")) {
      parent.append(el("strong", { textContent: tok.slice(2, -2) }));
    } else if (tok.startsWith("*")) {
      parent.append(el("em", { textContent: tok.slice(1, -1) }));
    } else if (tok.startsWith("![")) {
      const m = tok.match(/^!\[([^\]]*)\]\(([^)]+)\)$/);
      if (m) {
        parent.append(el("img", { src: m[2], alt: m[1], loading: "lazy" }));
      } else {
        parent.append(document.createTextNode(tok));
      }
    } else {
      const m = tok.match(/^\[([^\]]+)\]\(([^)]+)\)$/);
      if (m) {
        parent.append(
          el("a", { href: m[2], textContent: m[1], target: "_blank", rel: "noopener noreferrer" }),
        );
      } else {
        parent.append(document.createTextNode(tok));
      }
    }
    last = match.index + tok.length;
  }
  if (last < text.length) parent.append(document.createTextNode(text.slice(last)));
}

function parseMarkdownRow(line) {
  const trimmed = line.trim();
  if (!trimmed.includes("|")) return null;
  const inner = trimmed.replace(/^\|/, "").replace(/\|$/, "");
  const cells = inner.split("|").map((c) => c.trim());
  return cells.length >= 2 ? cells : null;
}

function isMarkdownTableSep(line) {
  const cells = parseMarkdownRow(line);
  return Boolean(cells && cells.every((c) => /^:?-{2,}:?$/.test(c)));
}

function renderMarkdown(text) {
  const root = el("div", { className: "md-body" });
  const lines = String(text || "").replace(/\r\n/g, "\n").split("\n");
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (line.trim().startsWith("```")) {
      const codeLines = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith("```")) {
        codeLines.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1;
      root.append(el("pre", {}, el("code", { textContent: codeLines.join("\n") })));
      continue;
    }
    if (/^\s*(?:---+|\*\*\*+)\s*$/.test(line)) {
      root.append(el("hr"));
      i += 1;
      continue;
    }
    const h = line.match(/^(#{1,4})\s+(.*)$/);
    if (h) {
      const tag = `h${h[1].length}`;
      const node = el(tag);
      appendInlineMarkdown(node, h[2]);
      root.append(node);
      i += 1;
      continue;
    }
    if (i + 1 < lines.length && parseMarkdownRow(line) && isMarkdownTableSep(lines[i + 1])) {
      const headerCells = parseMarkdownRow(line);
      const thead = el("thead");
      const htr = el("tr");
      for (const cell of headerCells) {
        const th = el("th");
        appendInlineMarkdown(th, cell);
        htr.append(th);
      }
      thead.append(htr);
      const tbody = el("tbody");
      i += 2;
      while (i < lines.length) {
        const rowCells = parseMarkdownRow(lines[i]);
        if (!rowCells) break;
        const tr = el("tr");
        for (let c = 0; c < headerCells.length; c++) {
          const td = el("td");
          appendInlineMarkdown(td, rowCells[c] ?? "");
          tr.append(td);
        }
        tbody.append(tr);
        i += 1;
      }
      root.append(el("div", { className: "md-table-wrap" }, el("table", {}, thead, tbody)));
      continue;
    }
    if (/^\s*[-*]\s+/.test(line)) {
      const ul = el("ul");
      while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
        const li = el("li");
        appendInlineMarkdown(li, lines[i].replace(/^\s*[-*]\s+/, ""));
        ul.append(li);
        i += 1;
      }
      root.append(ul);
      continue;
    }
    if (/^\s*\d+\.\s+/.test(line)) {
      const ol = el("ol");
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        const li = el("li");
        appendInlineMarkdown(li, lines[i].replace(/^\s*\d+\.\s+/, ""));
        ol.append(li);
        i += 1;
      }
      root.append(ol);
      continue;
    }
    if (!line.trim()) {
      i += 1;
      continue;
    }
    const p = el("p");
    const paraLines = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !lines[i].trim().startsWith("```") &&
      !/^\s*(?:---+|\*\*\*+)\s*$/.test(lines[i]) &&
      !/^#{1,4}\s+/.test(lines[i]) &&
      !/^\s*[-*]\s+/.test(lines[i]) &&
      !/^\s*\d+\.\s+/.test(lines[i]) &&
      !(i + 1 < lines.length && parseMarkdownRow(lines[i]) && isMarkdownTableSep(lines[i + 1]))
    ) {
      paraLines.push(lines[i]);
      i += 1;
    }
    paraLines.forEach((pl, idx) => {
      if (idx > 0) p.append(el("br"));
      appendInlineMarkdown(p, pl);
    });
    root.append(p);
  }
  return root;
}

function appendMessage(message) {
  if (!message || !message.role) return;
  const bubble = el("div", { className: `msg ${message.role} level-${message.level || "info"}` });
  bubble.append(el("span", { className: "who", textContent: message.role }));
  if (message.role === "agent") {
    bubble.append(renderMarkdown(message.text || ""));
  } else {
    bubble.append(document.createTextNode(message.text || ""));
  }
  $("chat-log").append(bubble);
  scrollChat();
  if (message.role === "agent") {
    $("agent-view").append(renderMarkdown(message.text || ""));
  }
}

function scrollChat() {
  const log = $("chat-log");
  log.scrollTop = log.scrollHeight;
}

function addPendingMessage(text) {
  const log = $("chat-log");
  const existing = log.querySelector(".msg.system.pending");
  if (existing) {
    existing.textContent = text;
    scrollChat();
    return existing;
  }
  const node = el("div", { className: "msg system pending", textContent: text });
  log.append(node);
  scrollChat();
  return node;
}

function clearPendingMessages() {
  $("chat-log").querySelectorAll(".msg.pending").forEach((n) => n.remove());
}

async function sendChat(event) {
  event.preventDefault();
  const input = $("chat-input");
  const query = input.value.trim();
  if (!query || !state.activeSource) return;
  input.value = "";
  appendMessage({ role: "user", text: query });
  const pending = addPendingMessage("Agent is thinking…");
  state.pendingChat += 1;
  try {
    const job = await callTool("sqwakvox_presenter_ask", {
      query,
      model_id: $("model").value,
      source: state.activeSource,
      api_key: $("api-key").value.trim(),
    });
    state.currentJob = job.job_id;
    $("btn-cancel").disabled = false;
    ensureFallbackPoll();
  } catch (error) {
    pending.remove();
    toast(error.message, true);
    state.pendingChat = Math.max(0, state.pendingChat - 1);
  }
}

/* ----------------------------------------------------------------- sse --- */

let reconnectTimer = null;
let reconnectDelay = 1000;
let fallbackPollTimer = null;

function connectEvents() {
  clearTimeout(reconnectTimer);
  reconnectTimer = null;
  if (state.eventSource) {
    state.eventSource.onopen = null;
    state.eventSource.onerror = null;
    state.eventSource.close();
    state.eventSource = null;
  }
  const url = new URL("/api/events", location.origin);
  url.searchParams.set("since_seq", state.lastSeq || 0);
  if (state.token) url.searchParams.set("token", state.token);
  const source = new EventSource(url, { withCredentials: false });
  state.eventSource = source;

  source.onopen = () => {
    reconnectDelay = 1000;
    setConn(true);
  };
  source.onerror = () => {
    setConn(false);
    if (state.eventSource === source) {
      source.onopen = null;
      source.onerror = null;
      source.close();
      state.eventSource = null;
    }
    scheduleReconnect();
    ensureFallbackPoll();
  };

  for (const kind of ["hello", "job", "document", "chat", "progress", "log", "render", "error"]) {
    source.addEventListener(kind, (event) => {
      reconnectDelay = 1000;
      setConn(true);
      handleEvent(kind, JSON.parse(event.data));
    });
  }
}

function scheduleReconnect() {
  if (reconnectTimer) return;
  const delay = reconnectDelay;
  reconnectDelay = Math.min(Math.round(reconnectDelay * 1.5), 5000);
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connectEvents();
  }, delay);
}

function ensureFallbackPoll() {
  if (fallbackPollTimer) return;
  fallbackPollTimer = setInterval(async () => {
    if (state.connLive && !state.currentJob) {
      clearInterval(fallbackPollTimer);
      fallbackPollTimer = null;
      return;
    }
    try {
      const data = await callTool("sqwakvox_presenter_events", {
        since_seq: state.lastSeq || 0,
      });
      setConn(true);
      if (!state.eventSource || state.eventSource.readyState === EventSource.CLOSED) {
        connectEvents();
      }
      for (const evt of data.events || []) {
        await handleEvent(evt.kind, evt);
      }
    } catch {
      setConn(false);
    }
  }, 2500);
}

function setConn(live) {
  state.connLive = Boolean(live);
  const node = $("conn");
  node.textContent = live ? "live" : "reconnecting…";
  node.className = `conn ${live ? "live" : "down"}`;
}

let refreshTimer = null;
function scheduleRefresh() {
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(async () => {
    await refreshSession().catch(() => {});
  }, 120);
}

async function handleEvent(kind, payload) {
  if (payload?.seq) state.lastSeq = Math.max(state.lastSeq, payload.seq);
  const data = payload?.data || payload || {};
  switch (kind) {
    case "hello": {
      const session = payload.session || data.session;
      if (session) {
        await applySessionSnapshot(session);
      } else {
        renderDocuments();
        renderPager();
        if (state.activeSource !== state.renderedSource) {
          await Promise.all([renderDocument(state.activeSource), renderChat(state.activeSource)]);
        }
      }
      break;
    }
    case "progress":
      addPendingMessage(data.message);
      break;
    case "log":
      clearPendingMessages();
      appendMessage({ role: "system", text: data.message });
      break;
    case "error":
      state.pendingChat = Math.max(0, state.pendingChat - 1);
      clearPendingMessages();
      appendMessage({ role: "system", text: `✗ ${data.message}`, level: "error" });
      toast(data.message, true);
      setStatus(`error: ${data.message}`);
      break;
    case "job":
      handleJobEvent(data.job);
      break;
    case "document":
      if (Array.isArray(data.document)) {
        state.backendReset = false;
        state.documents = data.document;
        const activeDoc = state.documents.find((d) => d.active);
        const newActive = activeDoc
          ? activeDoc.source
          : (data.event === "closed"
              ? (state.documents[0]?.source || null)
              : (state.activeSource || state.documents[0]?.source || null));
        state.activeSource = newActive;
        renderDocuments();
        renderPager();
        if (state.activeSource !== state.renderedSource) {
          await Promise.all([renderDocument(state.activeSource), renderChat(state.activeSource)]);
        }
      }
      scheduleRefresh();
      break;
    case "render":
      if (data.source === state.activeSource && data.page_range) {
        state.pageInfo = { ...data.page_range, source: data.source };
      }
      renderPager();
      await renderDocument(state.activeSource);
      break;
    case "chat":
      if (data.cleared) await renderChat(state.activeSource);
      else if (data.message) {
        state.pendingChat = Math.max(0, state.pendingChat - 1);
        clearPendingMessages();
        appendMessage(data.message);
      }
      break;
    default:
      break;
  }
}

function handleJobEvent(job) {
  if (!job) return;
  if (state.currentJob === job.job_id && ["success", "failure", "cancelled"].includes(job.state)) {
    state.currentJob = null;
    $("btn-cancel").disabled = true;
    clearPendingMessages();
  }
  if (job.kind === "prefetch") {
    return;
  }
  if (job.kind === "open_document") {
    const errText = job.error || job.result?.error;
    setStatus(
      job.state === "running"
        ? "ingesting…"
        : job.state === "success"
          ? `loaded ${job.result?.file_name || job.source}`
          : job.state === "failure"
            ? (errText ? `error: ${errText}` : "ingest failed")
            : "ingest cancelled",
    );
  }
  if (job.state !== "failure") {
    scheduleRefresh();
  }
}

/* ------------------------------------------------------- tool console --- */

function buildToolConsole() {
  const picker = $("tool-picker");
  picker.replaceChildren();
  for (const tool of state.tools) {
    picker.append(el("option", { value: tool.name, textContent: tool.name }));
  }
  picker.onchange = () => renderToolForm();
  renderToolForm();
}

function renderToolForm() {
  const name = $("tool-picker").value;
  const tool = state.tools.find((t) => t.name === name);
  $("tool-desc").textContent = tool?.description || "";
  const container = $("tool-args");
  container.replaceChildren();
  const schema = tool?.input_schema || {};
  for (const [key, spec] of Object.entries(schema.properties || {})) {
    const required = (schema.required || []).includes(key);
    const label = el("label", { className: "field" });
    label.append(el("span", { textContent: `${key}${required ? " *" : ""} (${spec.type || "any"})` }));
    const input = el("input", { type: "text", dataset: { arg: key } });
    input.placeholder = spec.default === undefined ? "" : String(spec.default);
    if (spec.enum) {
      input.setAttribute("list", `enum-${key}`);
      label.append(input, el("datalist", { id: `enum-${key}` }, spec.enum.map((v) => el("option", { value: v }))));
    } else {
      label.append(input);
    }
    container.append(label);
  }
}

async function runTool(event) {
  event.preventDefault();
  const name = $("tool-picker").value;
  const args = {};
  for (const input of $("tool-args").querySelectorAll("input[data-arg]")) {
    const value = input.value.trim();
    if (value !== "") args[input.dataset.arg] = value;
  }
  const output = $("tool-output");
  output.textContent = "running…";
  try {
    const data = await callTool(name, args);
    output.textContent = JSON.stringify(data, null, 2);
  } catch (error) {
    output.textContent = `Error: ${error.message}`;
  }
}

/* --------------------------------------------------------------- wiring --- */

function wireEvents() {
  $("gate-form").onsubmit = (event) => {
    event.preventDefault();
    state.token = $("gate-token").value.trim();
    sessionStorage.setItem("sqwakvox_token", state.token);
    boot();
  };

  const uploadFile = async (file) => {
    if (!file) return;
    setStatus(`uploading ${file.name}…`);
    try {
      const data = await uploadFileToServer(file);
      $("source").value = data.path;
      setStatus(`selected ${data.file_name}`);
      toast(`Selected ${data.file_name}`);
    } catch (error) {
      if (error.message !== "unauthorized") {
        toast(`Upload error: ${error.message}`, true);
        setStatus("upload failed");
      }
    } finally {
      const fileInput = $("file-input");
      if (fileInput) fileInput.value = "";
    }
  };

  const btnBrowse = $("btn-browse");
  const fileInput = $("file-input");
  if (btnBrowse && fileInput) {
    btnBrowse.onclick = () => fileInput.click();
    fileInput.onchange = () => {
      const file = fileInput.files?.[0];
      if (file) uploadFile(file);
    };
  }

  const sourceInput = $("source");
  if (sourceInput) {
    sourceInput.onkeydown = (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        openDocument();
      }
    };
    sourceInput.addEventListener("dragover", (event) => event.preventDefault());
    sourceInput.addEventListener("drop", (event) => {
      event.preventDefault();
      const file = event.dataTransfer?.files?.[0];
      if (file) uploadFile(file);
    });
  }

  $("btn-open").onclick = openDocument;
  $("btn-cancel").onclick = async () => {
    if (!state.currentJob) return;
    await callTool("sqwakvox_presenter_cancel", { job_id: state.currentJob }).catch((e) =>
      toast(e.message, true),
    );
  };
  $("btn-clear-chat").onclick = () =>
    callTool("sqwakvox_presenter_clear_chat", {}).catch((e) => toast(e.message, true));
  $("btn-collapse-sidebar").onclick = () => setSidebarCollapsed(true);
  $("btn-expand-sidebar").onclick = () => setSidebarCollapsed(false);
  $("btn-collapse-chat").onclick = () => setChatCollapsed(true);
  $("btn-expand-chat").onclick = () => {
    setChatCollapsed(false);
    $("chat-input").focus();
  };
  $("btn-xvalidate").onclick = async () => {
    if (!state.activeSource) return toast("Load a document first", true);
    addPendingMessage("Cross-validating table numbers…");
    try {
      const job = await callTool("sqwakvox_presenter_cross_validate_async", {
        source: state.activeSource,
      });
      state.currentJob = job.job_id;
      $("btn-cancel").disabled = false;
      ensureFallbackPoll();
    } catch (error) {
      toast(error.message, true);
    }
  };
  $("chat-form").onsubmit = sendChat;

  $("domain").onchange = refreshSkills;
  const themeSelect = $("theme-select");
  if (themeSelect) {
    themeSelect.onchange = () => setTheme(themeSelect.value);
  }
  $("api-key").oninput = () => {
    $("key-hint").textContent = $("api-key").value ? "in memory for this tab" : "";
  };

  $("chat-input").onkeydown = (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      $("chat-form").requestSubmit();
    }
  };

  for (const button of $("view-tabs").querySelectorAll("button")) {
    button.onclick = () => setView(button.dataset.view);
  }

  $("tool-run").onclick = runTool;
  document.addEventListener("keydown", (event) => {
    if (event.key === "F2") {
      event.preventDefault();
      $("tools-dialog").showModal();
    }
  });
  setStatus("press F2 for the MCP tool console");
}

boot();