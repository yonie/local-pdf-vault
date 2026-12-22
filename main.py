#!/usr/bin/env python3
"""
LocalPDFVault - Main Entry Point

A privacy-focused PDF indexing and search application.
All data stays on your computer - never sent to external services.

Author: yonie (https://github.com/yonie)
"""

import logging

from src.config import settings
from src.web import create_app

# Configure logging
logging.basicConfig(
    level=settings.log_level,
    format='%(asctime)s %(levelname)-7s %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
)
# Per-connection chatter, also at DEBUG
logging.getLogger('urllib3').setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


def main():
    app = create_app()
    logger.info(f"LocalPDFVault on http://{settings.web_host}:{settings.web_port}")
    logger.info(f"Vault: {settings.scan_directory}, model: {settings.ollama_model} at {settings.ollama_url}")

    if settings.debug:
        # No reloader: it would start a second indexer.
        app.run(host=settings.web_host, port=settings.web_port, debug=True, use_reloader=False)
    else:
        from waitress import serve
        serve(app, host=settings.web_host, port=settings.web_port, threads=8)


if __name__ == '__main__':
    main()
