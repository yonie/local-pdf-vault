"""The assistant tools, both over HTTP and through the real stdio server."""

import os
import sys
import threading

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from werkzeug.serving import make_server

import src.web as web

TOOLS = {"search_documents", "get_document", "list_document_types", "get_stats",
         "get_indexing_status"}


@pytest.fixture
def app(db, monkeypatch):
    app = web.create_app(start_indexer=False)
    monkeypatch.setattr(web, "db", db)
    return app


@pytest.fixture
def call(app):
    client = app.test_client()

    def call(name, **arguments):
        data = client.post("/mcp/tools/call", json={"name": name, "arguments": arguments}).get_json()
        return data["content"][0]["text"], data["isError"]
    return call


def test_search_returns_summary_and_match(call, db, document):
    db.store_metadata(document(summary="Factuur voor zonnepanelen.", tags=["zon"],
                               full_text="woord " * 100 + "omvormer op het dak"))
    text, failed = call("search_documents", query="omvormer")
    assert not failed
    assert "Summary: Factuur voor zonnepanelen." in text
    assert "omvormer op het dak" in text
    assert "a" * 64 in text


def test_search_filters_and_paging(call, db, document):
    for letter, day in zip("abc", ("01", "02", "03"), strict=True):
        db.store_metadata(document(letter, date=f"2026-01-{day}"))
    text, _ = call("search_documents", query="", date_from="2026-01-02", sort_by="date", limit=1)
    assert "Found 2 documents" in text and "c.pdf" in text and "offset=1" in text
    text, _ = call("search_documents", query="", date_from="2026-01-02", sort_by="date", offset=1)
    assert "2. b.pdf" in text


def test_long_text_can_be_read_on(call, db, document):
    db.store_metadata(document(full_text="x" * 20_000 + "THE END", page_count=9, pages_read=9))
    text, _ = call("get_document", file_hash="A" * 64)
    assert "offset=20000" in text and "THE END" not in text and "Pages: 9 (9 read)" in text
    text, _ = call("get_document", file_hash="a" * 64, offset=20_000)
    assert "THE END" in text


@pytest.mark.parametrize("name, arguments", [
    ("search_documents", {"query": ""}),
    ("search_documents", {"query": "x", "limit": "many"}),
    ("search_documents", {"query": "x", "sort_by": "size"}),
    ("get_document", {}),
    ("get_document", {"file_hash": "f" * 64}),
])
def test_mistakes_are_reported(call, name, arguments):
    assert call(name, **arguments)[1] is True


def test_overview_tools(call, db, document):
    db.store_metadata(document("a", document_type="invoice"))
    db.store_metadata(document("b", document_type="invoice"))
    assert "- invoice: 2" in call("list_document_types")[0]
    assert "Documents: 2" in call("get_stats")[0]
    assert "Running: no" in call("get_indexing_status")[0]


def test_unknown_tool_and_bad_body(app):
    client = app.test_client()
    assert client.post("/mcp/tools/call", json={"name": "nope"}).status_code == 404
    assert client.post("/mcp/tools/call", data="x").status_code == 400


def stdio(url):
    script = os.path.join(os.path.dirname(__file__), "..", "mcp_server.py")
    return stdio_client(StdioServerParameters(
        command=sys.executable, args=[script], env={**os.environ, "PDFVAULT_URL": url}))


@pytest.mark.asyncio
async def test_stdio_server(app, db, document):
    db.store_metadata(document(summary="Een samenvatting."))
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        async with stdio(f"http://127.0.0.1:{server.port}") as streams, ClientSession(*streams) as s:
            await s.initialize()
            assert {t.name for t in (await s.list_tools()).tools} == TOOLS
            result = await s.call_tool("search_documents", {"query": "samenvatting"})
            assert not result.isError and "Een samenvatting." in result.content[0].text
            result = await s.call_tool("get_document", {"file_hash": "unknown"})
            assert result.isError
    finally:
        server.shutdown()


@pytest.mark.asyncio
async def test_stdio_server_without_vault():
    async with stdio("http://127.0.0.1:1") as streams, ClientSession(*streams) as s:
        await s.initialize()
        result = await s.call_tool("get_stats", {})
        assert result.isError and "not reachable" in result.content[0].text
