"""
Indexing control.
"""

import re

from flask import Blueprint, jsonify, request

from ...config import settings
from .. import get_db, get_indexer

admin_bp = Blueprint("admin", __name__)


@admin_bp.route("/index", methods=["POST"])
def start_indexing():
    """Update the index. {"force": true} reads every document again."""
    data = request.get_json(silent=True) or {}
    indexer = get_indexer()
    if indexer.updating:
        return jsonify({"success": False, "error": "Indexing already in progress"}), 409
    indexer.start_update(force=data.get("force") is True)
    return jsonify({"success": True})


@admin_bp.route("/index/status")
def indexing_status():
    return jsonify(get_indexer().status())


@admin_bp.route("/index/stop", methods=["POST"])
def stop_indexing():
    indexer = get_indexer()
    status = indexer.status()
    if not (status["is_running"] or status["updating"]):
        return jsonify({"success": False, "error": "No indexing in progress"}), 400
    indexer.stop_current()
    return jsonify({"success": True, "message": "Stop signal sent"})


@admin_bp.route("/failures")
def failures():
    """Documents that could not be read, and why."""
    return jsonify({"failures": get_db().get_failures()})


@admin_bp.route("/reindex/<file_hash>", methods=["POST"])
def reindex_document(file_hash):
    """Read one document again, ahead of everything else."""
    if not re.fullmatch(r"[a-fA-F0-9]{64}", file_hash):
        return jsonify({"success": False, "error": "Invalid hash format"}), 400
    file_hash = file_hash.lower()
    if not get_db().get_metadata(file_hash):
        return jsonify({"success": False, "error": "Document not found"}), 404
    get_indexer().request(file_hash)
    return jsonify({"success": True})


@admin_bp.route("/watch/start", methods=["POST"])
def start_watching():
    if not settings.watch_enabled:
        return jsonify({"success": False, "error": "File watching is disabled in config"}), 400
    get_indexer().set_watching(True)
    return jsonify({"success": True, "message": "File watcher started"})


@admin_bp.route("/watch/stop", methods=["POST"])
def stop_watching():
    get_indexer().set_watching(False)
    return jsonify({"success": True, "message": "File watcher stopped"})


@admin_bp.route("/watch/status")
def watcher_status():
    return jsonify({"enabled": settings.watch_enabled, "running": get_indexer().watching})
