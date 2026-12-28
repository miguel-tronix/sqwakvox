# HTMX Uplift Plan — Sqwakvox Web Presenter

> **Stack:** Python + Starlette + Jinja2 + HTMX (+ minimal vanilla JS/Alpine for local UI state)
> **Goal:** Match the visual polish and rendering quality of the Rust desktop app, fix PDF/ePub rendering via semantic Docling normalization, and replace full-page reloads with surgical HTMX partial updates—without an SPA rewrite.

---

## 1. Goals & Non-Goals

### Goals
- Render Docling PDFs and ePubs with consistent semantic hierarchy (`h1–h6`, `<p>`, `<pre><code>`, `<figure>`, page cards).
- Fix broken extracted images in both ePub and PDF views.
- Port the **Bullhorn Dark / Light** CSS token system and 3-pane layout (`Sidebar | Document | Chat`) to match the Rust app.
- Move pagination controls out of the floating content overlay into a sticky sub-header.
- Use HTMX partial swaps for:
  - Load & Parse workflow
  - Document tab switching / closing
  - Pagination (`Load more ↑/↓`, page jump)
  - Theme switching
  - Agent chat send / streaming / thinking-trace toggle
- Server-render Markdown from agent responses (`**bold**`, headings, inline code) so raw asterisks don't leak.

### Non-Goals
- No React/Angular/Vue SPA rewrite.
- No client-side PDF.js re-parsing (Docling stays the source of truth).
- No breaking changes to the Python agent backend API contract.

---

## 2. Target Architecture

