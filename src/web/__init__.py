"""
Flask application.
"""

import logging
from urllib.parse import urlsplit

from flask import Flask, jsonify, render_template, request
from werkzeug.exceptions import HTTPException

from ..config import settings
from ..database import DatabaseManager
from ..services.indexer import Indexer

logger = logging.getLogger(__name__)

db: DatabaseManager = None
indexer: Indexer = None


def get_db() -> DatabaseManager:
    return db


def get_indexer() -> Indexer:
    return indexer


def create_app(start_indexer: bool = True) -> Flask:
    global db, indexer

    app = Flask(__name__, template_folder="../../templates", static_folder="../../static")
    db = DatabaseManager(settings.database_path)
    indexer = Indexer(db)

    from .routes.admin import admin_bp
    from .routes.api import api_bp
    from .routes.mcp import mcp_bp
    app.register_blueprint(api_bp, url_prefix="/api")
    app.register_blueprint(admin_bp, url_prefix="/api/admin")
    app.register_blueprint(mcp_bp)

    @app.before_request
    def same_origin_only():
        """Other websites in the user's browser must not control the vault."""
        origin = request.headers.get("Origin")
        if request.method == "POST" and origin and urlsplit(origin).netloc != request.host:
            return jsonify({"error": "Cross-origin request refused"}), 403
        return None

    @app.route("/")
    def index():
        return render_template("index.html")

    @app.route("/healthz")
    def healthz():
        healthy = db.ping() and (indexer.alive or not start_indexer)
        return jsonify({"status": "ok" if healthy else "error"}), 200 if healthy else 503

    @app.errorhandler(HTTPException)
    def http_error(e):
        return jsonify({"error": e.description or e.name}), e.code

    @app.errorhandler(Exception)
    def internal_error(e):
        logger.exception("Unhandled error")
        return jsonify({"error": "Internal server error"}), 500

    if start_indexer:
        indexer.start()
    return app
