import os
import shutil
import time

import pytest

from src.database import MAX_FAILURES, READ_VERSION
from src.services import indexer as indexer_module
from src.services.indexer import Indexer
from src.services.scanner import ScanResult, VaultUnavailable
from src.services.vision import AnalysisError, Cancelled, OllamaUnavailable


class FakeScanner:
    """Stands in for the model. Set fail to an exception to make reads fail."""

    def __init__(self):
        self.vision, self.fail, self.read_files, self.hook = self, None, [], None
        self.renewed, self.known = [], None

    def check(self):
        if isinstance(self.fail, OllamaUnavailable):
            raise self.fail

    def renew_summary(self, path, full_text, pages_read, cancelled, progress):
        self.renewed.append((os.path.basename(path), full_text))
        return {"filename": os.path.basename(path), "subject": "Renewed", "summary": "s", "tags": [],
                "full_text": full_text, "page_count": 1, "pages_read": pages_read, "error": None}

    def read(self, path, cancelled, progress, known, keep):
        self.read_files.append(os.path.basename(path))
        self.known = known
        keep(1, "first page")
        if self.hook:
            self.hook()
        if cancelled():
            raise Cancelled()
        if self.fail:
            raise self.fail
        return {"filename": os.path.basename(path), "subject": f"Read {len(self.read_files)}",
                "summary": "s", "document_type": "letter", "tags": [], "full_text": "body",
                "page_count": 1, "pages_read": 1, "error": None}


@pytest.fixture
def scanner():
    return FakeScanner()


@pytest.fixture
def indexer(db, vault, scanner, monkeypatch):
    monkeypatch.setattr(indexer_module.settings, "watch_poll_seconds", 0)  # sync on every step
    monkeypatch.setattr(indexer_module.settings, "watch_debounce_seconds", 0)
    return Indexer(db, scanner, str(vault))


def run(indexer, limit=50):
    for _ in range(limit):
        if not indexer.step():
            return
    raise AssertionError("indexer never became idle")


def test_indexes_new_files_and_then_rests(indexer, scanner, make_pdf, db):
    make_pdf("a.pdf", "a")
    make_pdf("sub/b.pdf", "b")
    run(indexer)
    assert db.get_stats()["total"] == 2
    run(indexer)
    assert len(scanner.read_files) == 2
    status = indexer.status()
    assert (status["processed"], status["is_running"]) == (2, False)


def test_unavailable_vault_never_empties_the_index(indexer, make_pdf, vault, db):
    make_pdf("a.pdf")
    run(indexer)
    for path in vault.iterdir():
        path.unlink()
    with pytest.raises(VaultUnavailable):  # empty: what an unmounted drive looks like
        indexer.step()
    vault.rmdir()
    with pytest.raises(VaultUnavailable):
        indexer.step()
    assert db.get_stats()["total"] == 1


def test_partly_readable_vault_removes_nothing(indexer, make_pdf, db, monkeypatch):
    path = make_pdf("a.pdf", "a")
    make_pdf("b.pdf", "b")
    run(indexer)
    st = path.stat()
    monkeypatch.setattr(indexer_module, "scan_directory",
                        lambda d: ScanResult({str(path): (st.st_size, st.st_mtime)}, False))
    run(indexer)
    assert db.get_stats()["total"] == 2


def test_deleted_file_leaves_the_index(indexer, make_pdf, db):
    make_pdf("a.pdf", "a")
    make_pdf("b.pdf", "b")
    run(indexer)
    os.remove(indexer.directory + "/b.pdf")
    run(indexer)
    assert [d["filename"] for d in db.get_all_metadata()["results"]] == ["a.pdf"]


def test_moved_file_is_not_read_again(indexer, scanner, make_pdf, vault, db):
    path = make_pdf("a.pdf")
    run(indexer)
    path.rename(vault / "renamed.pdf")
    run(indexer)
    assert len(scanner.read_files) == 1
    assert db.get_all_metadata()["results"][0]["filename"] == "renamed.pdf"


def test_edited_file_replaces_its_old_version(indexer, make_pdf, db):
    make_pdf("a.pdf", "first")
    run(indexer)
    os.utime(make_pdf("a.pdf", "second version"), (1, 1))
    run(indexer)
    assert db.get_stats()["total"] == 1


def test_copies_are_read_once_and_survive_deletion(indexer, scanner, make_pdf, vault, db):
    path = make_pdf("a.pdf")
    shutil.copy2(path, vault / "copy.pdf")
    run(indexer)
    assert len(scanner.read_files) == 1
    path.unlink()
    run(indexer)
    assert db.get_all_metadata()["results"][0]["filename"] == "copy.pdf"


def test_failing_file_does_not_keep_coming_back(indexer, scanner, make_pdf, db):
    make_pdf("a.pdf")
    scanner.fail = AnalysisError("unreadable")
    run(indexer)
    run(indexer)
    assert len(scanner.read_files) == MAX_FAILURES
    assert db.get_failures()[0]["error"] == "unreadable"
    scanner.fail = None
    indexer.start_update()
    run(indexer)
    assert db.get_failures() == []


def test_failed_reread_keeps_the_good_version(indexer, scanner, make_pdf, db):
    make_pdf("a.pdf")
    run(indexer)
    scanner.fail = AnalysisError("model trouble")
    indexer.start_update(force=True)
    run(indexer)
    assert db.get_all_metadata()["results"][0]["subject"] == "Read 1"


def test_ollama_down_is_not_a_failure(indexer, scanner, make_pdf, db):
    make_pdf("a.pdf")
    scanner.fail = OllamaUnavailable("down")
    with pytest.raises(OllamaUnavailable):
        indexer.step()
    assert db.get_failures() == []
    scanner.fail = None
    run(indexer)
    assert db.get_stats()["total"] == 1


def test_new_file_goes_before_the_backlog(indexer, scanner, make_pdf):
    make_pdf("old1.pdf", "1")
    make_pdf("old2.pdf", "2")
    run(indexer)
    scanner.read_files.clear()
    indexer.start_update(force=True)
    indexer.step()
    make_pdf("new.pdf", "new")
    run(indexer)
    assert len(scanner.read_files) == 3
    assert scanner.read_files[1] == "new.pdf"


def test_backlog_needs_the_user_and_survives_a_restart(indexer, scanner, make_pdf, db):
    make_pdf("a.pdf")
    run(indexer)
    db.mark_outdated()
    run(indexer)
    assert len(scanner.read_files) == 1
    indexer.start_update()
    restarted = Indexer(db, scanner, indexer.directory)
    run(restarted)
    assert len(scanner.read_files) == 2
    assert Indexer(db, scanner, indexer.directory).updating is False


def test_stop_interrupts_and_stays_stopped(indexer, scanner, make_pdf):
    make_pdf("a.pdf", "a")
    make_pdf("b.pdf", "b")
    indexer.start_update()
    scanner.hook = indexer.stop_current
    indexer.step()
    run(indexer)
    assert len(scanner.read_files) == 1
    assert indexer.status()["is_running"] is False
    scanner.hook = None
    indexer.start_update()
    run(indexer)
    assert len(scanner.read_files) == 3


def test_requested_document_goes_first(indexer, scanner, make_pdf, db):
    make_pdf("a.pdf", "a")
    run(indexer)
    make_pdf("b.pdf", "b")
    indexer.request(db.get_all_metadata()["results"][0]["file_hash"])
    run(indexer)
    assert scanner.read_files == ["a.pdf", "a.pdf", "b.pdf"]


def test_progress_adds_up(indexer, scanner, make_pdf):
    for name in "abc":
        make_pdf(f"{name}.pdf", name)
    run(indexer)
    make_pdf("d.pdf", "d")
    seen = []
    scanner.hook = lambda: seen.append(indexer.status())
    run(indexer)
    assert (seen[0]["skipped"], seen[0]["total"], seen[0]["processed"]) == (3, 4, 0)


def test_retries_do_not_inflate_the_counters(indexer, scanner, make_pdf):
    for name in "abc":
        make_pdf(f"{name}.pdf", name)
    scanner.fail = AnalysisError("unreadable")
    seen = []
    scanner.hook = lambda: seen.append(indexer.status())
    run(indexer)
    assert len(seen) == 9
    assert {s["total"] for s in seen} == {3}
    assert max(s["done"] for s in seen) == 2
    assert indexer.status()["errors"] == 3


def set_version(db, version):
    db._get_connection().execute("UPDATE pdf_metadata SET index_version = ?", (version,))
    db._get_connection().commit()


def test_new_summary_uses_the_stored_text(indexer, scanner, make_pdf, db):
    make_pdf("a.pdf")
    run(indexer)
    set_version(db, READ_VERSION)
    run(indexer)
    assert scanner.renewed == []  # only when the user starts an update
    indexer.start_update()
    run(indexer)
    assert scanner.renewed == [("a.pdf", "body")] and len(scanner.read_files) == 1
    doc = db.get_all_metadata()["results"][0]
    assert (doc["subject"], db.get_stats()["outdated"]) == ("Renewed", 0)


def test_requested_document_is_really_read_again(indexer, scanner, make_pdf, db):
    make_pdf("a.pdf")
    run(indexer)
    set_version(db, READ_VERSION)
    indexer.request(db.get_all_metadata()["results"][0]["file_hash"])
    run(indexer)
    assert scanner.renewed == [] and len(scanner.read_files) == 2


def test_pages_survive_a_failure_but_not_a_success(indexer, scanner, make_pdf, db):
    make_pdf("a.pdf")
    scanner.fail = AnalysisError("page 2 failed")
    indexer.step()
    assert scanner.known == {}
    scanner.fail = None
    run(indexer)
    assert scanner.known == {1: "first page"}
    indexer.start_update(force=True)
    run(indexer)
    assert scanner.known == {}


def test_background_thread(indexer, make_pdf, db, monkeypatch):
    monkeypatch.setattr(indexer_module.settings, "watch_poll_seconds", 0.05)
    indexer.start()
    try:
        make_pdf("a.pdf")
        deadline = time.time() + 10
        while db.get_stats()["total"] == 0 and time.time() < deadline:
            time.sleep(0.05)
        assert db.get_stats()["total"] == 1
        assert indexer.alive
    finally:
        indexer.shutdown()
    assert not indexer.alive


def test_log_tells_what_happened(indexer, scanner, make_pdf, caplog):
    caplog.set_level("INFO")
    make_pdf("a.pdf")
    scanner.fail = AnalysisError("unreadable")
    run(indexer)
    assert "[1/1] Reading" in caplog.text
    assert "unreadable (will retry, 1 of 3)" in caplog.text
    assert "given up until" in caplog.text
    caplog.clear()
    run(indexer)
    assert caplog.text == ""  # nothing to do, nothing to say


def test_waiting_is_logged_once(indexer, scanner, make_pdf, caplog, monkeypatch):
    monkeypatch.setattr(indexer_module.settings, "watch_poll_seconds", 0.02)
    make_pdf("a.pdf")
    scanner.fail = OllamaUnavailable("down")
    indexer.start()
    time.sleep(0.5)
    scanner.fail = None
    deadline = time.time() + 10
    while indexer.db.get_stats()["total"] == 0 and time.time() < deadline:
        time.sleep(0.05)
    indexer.shutdown()
    assert caplog.text.count("Waiting: down") == 1
