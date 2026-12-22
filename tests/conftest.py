"""Shared fixtures. Settings are read at import time, so set them first."""

import os
import tempfile

_dir = tempfile.mkdtemp(prefix="pdfvault_test_")
os.environ.update({
    "SCAN_DIRECTORY": os.path.join(_dir, "vault"),
    "DATABASE_PATH": os.path.join(_dir, "app.db"),
    "OLLAMA_HOST": "127.0.0.1",
    "OLLAMA_PORT": "1",  # nothing listens here: tests never reach a real model
    "OLLAMA_MODEL": "test-model",
    "MAX_PAGES": "100",
    "WATCH_DEBOUNCE_SECONDS": "0",
})
os.makedirs(os.environ["SCAN_DIRECTORY"], exist_ok=True)

import pymupdf  # noqa: E402
import pytest  # noqa: E402

from src.database import DatabaseManager  # noqa: E402


@pytest.fixture
def db(tmp_path):
    manager = DatabaseManager(str(tmp_path / "test.db"))
    yield manager
    manager.close()


@pytest.fixture
def vault(tmp_path):
    path = tmp_path / "vault"
    path.mkdir()
    return path


@pytest.fixture
def make_pdf(vault):
    def make(name, text="Hello", pages=1):
        doc = pymupdf.open()
        for number in range(pages):
            doc.new_page().insert_text((72, 72), f"{text} {number}")
        path = vault / name
        path.parent.mkdir(parents=True, exist_ok=True)
        doc.save(str(path))
        doc.close()
        return path
    return make


@pytest.fixture
def document():
    """A stored document; pass a letter to get a distinct one."""
    def make(letter="a", **values):
        return {
            "file_hash": letter * 64, "filename": f"{letter}.pdf", "subject": "Subject",
            "summary": "", "date": "2026-01-01", "sender": "", "recipient": "",
            "document_type": "letter", "tags": [], "full_text": "", "error": None,
            "file_path": f"/vault/{letter}.pdf", "file_size": 1, "mtime": 1.0, **values,
        }
    return make
