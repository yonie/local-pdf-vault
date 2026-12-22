#!/usr/bin/env python3
"""
MCP server for LocalPDFVault (stdio transport).

Passes every call to the running web app, which is the only program that opens
the database. Set PDFVAULT_URL when the app is not on http://localhost:4337.
"""

import asyncio
import os

import requests
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

VAULT_URL = os.environ.get("PDFVAULT_URL", "http://localhost:4337").rstrip("/")

app = Server("local-pdf-vault")


def _request(method: str, path: str, **kwargs) -> dict:
    try:
        response = requests.request(method, f"{VAULT_URL}{path}", timeout=60, **kwargs)
    except requests.RequestException as e:
        raise RuntimeError(f"LocalPDFVault is not reachable at {VAULT_URL}") from e
    try:
        data = response.json()
    except ValueError:
        data = {}
    if not response.ok:
        raise RuntimeError(data.get("error") or f"LocalPDFVault error {response.status_code}")
    return data


@app.list_tools()
async def list_tools() -> list[Tool]:
    data = await asyncio.to_thread(_request, "GET", "/mcp/tools/list")
    return [Tool(**tool) for tool in data["tools"]]


@app.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    data = await asyncio.to_thread(
        _request, "POST", "/mcp/tools/call", json={"name": name, "arguments": arguments})
    text = "\n".join(part["text"] for part in data["content"])
    if data.get("isError"):
        raise RuntimeError(text)  # the SDK reports this as a failed call
    return [TextContent(type="text", text=text)]


async def main():
    async with stdio_server() as (reader, writer):
        await app.run(reader, writer, app.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
