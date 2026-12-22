"""
Tools for AI assistants: search the vault and read documents.

mcp_server.py exposes these over the MCP stdio transport.
"""

import logging
from typing import Any

from flask import Blueprint, jsonify, request

from .. import get_db, get_indexer

logger = logging.getLogger(__name__)
mcp_bp = Blueprint("mcp", __name__, url_prefix="/mcp")

TEXT_CHUNK = 20_000
NO_ARGUMENTS = {"type": "object", "properties": {}}

TOOLS = [
    {
        "name": "search_documents",
        "description": (
            "Search the personal PDF archive. Matches documents containing all words (or words "
            "starting with them) in the text, title, summary, sender, recipient or tags; best "
            "match first. Returns each document's summary and the matching passage."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Words to find. Documents are mostly Dutch, some English. "
                                   "May be empty when a filter is given.",
                },
                "document_type": {
                    "type": "string",
                    "description": "Exact document type, see list_document_types",
                },
                "sender": {"type": "string", "description": "Part of the sender's name"},
                "date_from": {"type": "string", "description": "Earliest date, YYYY-MM-DD"},
                "date_to": {"type": "string", "description": "Latest date, YYYY-MM-DD"},
                "sort_by": {"type": "string", "enum": ["relevance", "date"],
                            "description": "'date' puts the newest first", "default": "relevance"},
                "limit": {"type": "integer", "description": "Results to return, at most 50",
                          "default": 10},
                "offset": {"type": "integer", "description": "Results to skip", "default": 0},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_document",
        "description": "Get one document: its details, summary and full text by page.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_hash": {"type": "string", "description": "Hash from search_documents"},
                "offset": {"type": "integer", "default": 0,
                           "description": "Character offset into the text, to read on"},
            },
            "required": ["file_hash"],
        },
    },
    {
        "name": "list_document_types",
        "description": "List the document types in the archive with counts.",
        "inputSchema": NO_ARGUMENTS,
    },
    {
        "name": "get_stats",
        "description": "Get the number of documents, failures and most common types.",
        "inputSchema": NO_ARGUMENTS,
    },
    {
        "name": "get_indexing_status",
        "description": "Get the progress of the indexer.",
        "inputSchema": NO_ARGUMENTS,
    },
]


class ToolError(Exception):
    """Shown to the assistant as a failed tool call."""


def _integer(arguments: dict[str, Any], name: str, default: int) -> int:
    try:
        return max(0, int(arguments.get(name) or default))
    except (TypeError, ValueError):
        raise ToolError(f"'{name}' must be a whole number") from None


def _details(doc: dict[str, Any], indent: str = "") -> list[str]:
    fields = (("Subject", "subject"), ("Date", "date"), ("From", "sender"), ("To", "recipient"),
              ("Type", "document_type"))
    lines = [f"{indent}{label}: {doc[key]}" for label, key in fields if doc.get(key)]
    if doc.get("tags"):
        lines.append(f"{indent}Tags: {', '.join(doc['tags'])}")
    if doc.get("error"):
        lines.append(f"{indent}Last read failed: {doc['error']}")
    return lines


def search_documents(arguments: dict[str, Any]) -> str:
    query = str(arguments.get("query") or "").strip()
    filters = {k: arguments.get(k) or None
               for k in ("document_type", "sender", "date_from", "date_to")}
    if not query and not any(filters.values()):
        raise ToolError("Give a query or at least one filter")
    sort_by = arguments.get("sort_by") or "relevance"
    if sort_by not in ("relevance", "date"):
        raise ToolError("'sort_by' must be relevance or date")

    limit = min(_integer(arguments, "limit", 10) or 10, 50)
    offset = _integer(arguments, "offset", 0)
    found = get_db().search_metadata(query, limit, offset, sort_by=sort_by, **filters)

    lines = [f"Found {found['total']} documents."]
    for number, doc in enumerate(found["results"], offset + 1):
        lines += ["", f"{number}. {doc['filename']}", *_details(doc, "   ")]
        if doc["summary"]:
            lines.append(f"   Summary: {doc['summary']}")
        if doc.get("snippet"):
            lines.append(f"   Match: {doc['snippet']}")
        lines.append(f"   Hash: {doc['file_hash']}")
    if found["has_more"]:
        lines += ["", f"More results: pass offset={offset + limit}."]
    return "\n".join(lines)


def get_document(arguments: dict[str, Any]) -> str:
    file_hash = str(arguments.get("file_hash") or "").strip().lower()
    if not file_hash:
        raise ToolError("'file_hash' is required")
    doc = get_db().get_metadata(file_hash)
    if not doc:
        raise ToolError(f"No document with hash {file_hash}")

    lines = [doc["filename"], *_details(doc), f"Path: {doc['file_path']}"]
    if doc["page_count"]:
        lines.append(f"Pages: {doc['page_count']} ({doc['pages_read']} read)")
    if doc["summary"]:
        lines += ["", "Summary:", doc["summary"]]

    text = doc["full_text"]
    offset = _integer(arguments, "offset", 0)
    end = offset + TEXT_CHUNK
    lines += ["", "Text:", text[offset:end] or "(no text)"]
    if len(text) > end:
        lines += ["", f"(Characters {offset} to {end} of {len(text)}; "
                      f"pass offset={end} to read on.)"]
    return "\n".join(lines)


def list_document_types(arguments: dict[str, Any]) -> str:
    types = get_db().get_stats()["by_type"]
    return "\n".join([f"{len(types)} document types:", *(f"- {t}: {n}" for t, n in types.items())])


def get_stats(arguments: dict[str, Any]) -> str:
    stats = get_db().get_stats()
    top = list(stats["by_type"].items())[:10]
    return "\n".join([
        f"Documents: {stats['total']}",
        f"Could not be read: {stats['errors']}",
        f"Waiting to be re-read: {stats['outdated']}",
        "Most common types:", *(f"- {t}: {n}" for t, n in top),
    ])


def get_indexing_status(arguments: dict[str, Any]) -> str:
    status = get_indexer().status()
    lines = [f"Running: {'yes' if status['is_running'] else 'no'}"]
    if status["is_running"]:
        lines += [f"Current: {status['current_file']}",
                  f"Done: {status['processed']}, failed: {status['errors']}, "
                  f"already up to date: {status['skipped']}, total: {status['total']}"]
    if status["message"]:
        lines.append(status["message"])
    return "\n".join(lines)


HANDLERS = {f.__name__: f for f in (search_documents, get_document, list_document_types,
                                    get_stats, get_indexing_status)}


@mcp_bp.route("/tools/list", methods=["GET", "POST"])
def list_tools():
    return jsonify({"tools": TOOLS})


@mcp_bp.route("/tools/call", methods=["POST"])
def call_tool():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data.get("name"):
        return jsonify({"error": "Expected a JSON body with 'name' and 'arguments'"}), 400
    handler = HANDLERS.get(data["name"])
    if not handler:
        return jsonify({"error": f"Unknown tool: {data['name']}"}), 404
    try:
        text, failed = handler(data.get("arguments") or {}), False
    except ToolError as e:
        text, failed = str(e), True
    return jsonify({"content": [{"type": "text", "text": text}], "isError": failed})
