"""Tests for the XSS-safe Markdown renderer used by the web presenter."""

from __future__ import annotations

from sqwakvox.web_markdown import render_markdown_html


def test_markdown_image_renders_safe_img_tag() -> None:
    html = render_markdown_html("![Quarterly revenue](https://example.com/chart.png)")
    assert (
        '<img src="https://example.com/chart.png" alt="Quarterly revenue" loading="lazy" />' in html
    )
    assert "![Quarterly revenue]" not in html


def test_markdown_image_escapes_alt_and_src() -> None:
    html = render_markdown_html('![<b>"x"</b>](https://example.com/a.png?x=1&y=2)')
    assert 'alt="&lt;b&gt;&quot;x&quot;&lt;/b&gt;"' in html
    assert 'src="https://example.com/a.png?x=1&amp;y=2"' in html
    assert "<b>" not in html


def test_markdown_image_only_allows_http_urls() -> None:
    for text in (
        "![x](javascript:alert(1))",
        "![x](data:image/png;base64,abc)",
        "![x](/relative.png)",
    ):
        html = render_markdown_html(text)
        assert "<img" not in html


def test_markdown_image_and_link_in_prose() -> None:
    html = render_markdown_html(
        "Here is the [chart](https://example.com/page):\n\n"
        "![Sales](https://example.com/sales.png)\n\nThanks"
    )
    assert '<a href="https://example.com/page"' in html
    assert ">chart</a>" in html
    assert '<img src="https://example.com/sales.png" alt="Sales" loading="lazy" />' in html
