"""共享信息源的解析、真实 HTTP 和网页阅读工具行为。"""

import json
from unittest.mock import MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from muika.config import mas_config
from muika.core.state import MuikaState
from muika.llm._schema import ToolCall
from muika.llm.utils.tools import dispatch_tool
from muika.plugin.func_call import get_tool_list
from muika.plugin.func_call.context import tool_context
from muika.sources.rss import parse_rss_feed
from muika.sources.web import fetch_web_content


@pytest.mark.parametrize(
    ("feed", "expected"),
    [
        (
            (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<rss version="2.0"><channel><title>Reading</title><item>'
                "<title>月亮与花园</title><link>https://example.com/garden</link>"
                "<pubDate>Mon, 23 Nov 2026 12:00:00 GMT</pubDate>"
                "<description>A quiet evening.</description></item></channel></rss>"
            ).encode("utf-8"),
            ("月亮与花园", "https://example.com/garden", "Mon, 23 Nov 2026 12:00:00 GMT", "A quiet evening."),
        ),
        (
            '<feed xmlns="http://www.w3.org/2005/Atom"><title>Reading</title>'
            '<entry><title>Books</title><link href="https://example.com/books"/>'
            "<published>2026-11-23T12:00:00Z</published><summary>Shared reading.</summary></entry></feed>",
            ("Books", "https://example.com/books", "2026-11-23T12:00:00Z", "Shared reading."),
        ),
        (
            '<rss version="2.0"><channel><title>Reading</title>'
            "<item><title>Only a title</title></item></channel></rss>",
            ("Only a title", "", "", ""),
        ),
    ],
    ids=["rss-bytes", "atom-text", "missing-fields"],
)
def test_feed_parser_preserves_entry_fields(feed, expected):
    entries = parse_rss_feed(feed)

    assert [(entry.title, entry.link, entry.published, entry.description) for entry in entries] == [expected]


async def test_raw_fetch_uses_configured_proxy_and_preserves_bytes(monkeypatch):
    payload = b"\x00\xffraw feed bytes"
    requests: list[tuple[str, str]] = []

    async def proxy(request):
        requests.append((request.method, request.raw_path))
        return web.Response(body=payload)

    application = web.Application()
    application.router.add_get("/{path:.*}", proxy)
    async with TestServer(application) as server:
        monkeypatch.setattr(mas_config, "proxy", str(server.make_url("/")))

        result = await fetch_web_content("http://articles.invalid/feed.xml")

    assert result == payload
    assert requests == [("GET", "http://articles.invalid/feed.xml")]


@pytest.mark.parametrize("outcome", ["article", "unsupported-scheme", "connection-error"])
async def test_web_reading_tool_returns_content_and_updates_curiosity(monkeypatch, outcome):
    from muika.core.actions.tools import _info  # noqa: F401

    monkeypatch.setattr(mas_config, "proxy", None)
    paragraph = "Reading a book in the garden can connect a quiet evening with a distant writer. " * 5
    hits: list[str] = []

    async def article(request):
        hits.append(request.path)
        return web.Response(text=f"<html><body><article><p>{paragraph}</p></article></body></html>")

    application = web.Application()
    application.router.add_get("/article", article)
    async with TestServer(application) as server:
        url = str(server.make_url("/article"))
        if outcome == "unsupported-scheme":
            url = "file:///private.txt"
        elif outcome == "connection-error":
            await server.close()
        state = MuikaState(curiosity=0.9)
        tools = {tool.name: tool for tool in get_tool_list("read_only")}

        with tool_context(state, MagicMock()):
            result = await dispatch_tool(
                ToolCall(id="reading", name="fetch_web_content", arguments=json.dumps({"url": url})), tools
            )

    if outcome == "article":
        assert not result.is_error
        assert "Reading a book in the garden" in result.text
        assert "<html>" not in result.text
        assert state.curiosity == 1.0
        assert hits == ["/article"]
    else:
        assert state.curiosity == 0.9
        assert hits == []
        if outcome == "unsupported-scheme":
            assert "only http/https is supported" in result.text
        else:
            assert result.is_error
