import sqlite3

import pytest

from src.database import INDEX_VERSION, MAX_FAILURES, SCHEMA_VERSION, DatabaseManager


def names(result):
    return [r["filename"] for r in result["results"]]


def check_index(db):
    db._get_connection().execute(
        "INSERT INTO pdf_search(pdf_search, rank) VALUES('integrity-check', 1)")


def test_store_and_read_back(db, document):
    db.store_metadata(document(tags=["één", "b"], full_text="body", page_count=3, pages_read=3))
    stored = db.get_metadata("a" * 64)
    assert stored["tags"] == ["één", "b"]
    assert stored["full_text"] == "body"
    assert stored["page_count"] == 3
    assert db.get_metadata("b" * 64) is None


def test_update_and_delete_keep_search_index_in_sync(db, document):
    db.store_metadata(document(full_text="oldword"))
    db.store_metadata(document(full_text="newword"))
    assert db.search_metadata("oldword")["total"] == 0
    assert db.search_metadata("newword")["total"] == 1
    check_index(db)
    db.delete_metadata("a" * 64)
    assert db.search_metadata("newword")["total"] == 0
    check_index(db)


def test_best_match_comes_first(db, document):
    db.store_metadata(document("a", subject="Hypotheek", full_text="hypotheek"))
    db.store_metadata(document("b", subject="Iets anders", full_text="woord " * 500 + "hypotheek"))
    found = db.search_metadata("hypotheek")
    assert names(found) == ["a.pdf", "b.pdf"]
    assert found["results"][0]["relevance_score"] > found["results"][1]["relevance_score"]
    assert names(db.search_metadata("hypotheek", sort_order="asc")) == ["b.pdf", "a.pdf"]


def test_snippet_shows_the_match(db, document):
    db.store_metadata(document(full_text="woord " * 200 + "zonnepaneel geleverd"))
    assert "zonnepaneel" in db.search_metadata("zonnepaneel")["results"][0]["snippet"]


@pytest.mark.parametrize("query", ['"auto', "auto's", "auto-onderhoud", "(auto)", "auto*", "AUTO"])
def test_punctuation_in_queries(db, document, query):
    db.store_metadata(document(full_text="auto's en auto-onderhoud"))
    assert db.search_metadata(query)["total"] == 1


def test_query_with_only_punctuation_finds_nothing(db, document):
    db.store_metadata(document())
    assert db.search_metadata("!!!")["total"] == 0
    assert db.search_metadata("  ")["total"] == 1


def test_filters_and_pagination(db, document):
    for i, letter in enumerate("abcde"):
        db.store_metadata(document(letter, date=f"2026-01-0{i + 1}", sender=f"Sender {letter}",
                                   document_type="invoice" if i < 3 else "letter"))
    page = db.search_metadata(document_type="invoice", sort_by="date", limit=2)
    assert (names(page), page["total"], page["has_more"]) == (["c.pdf", "b.pdf"], 3, True)
    page = db.search_metadata(document_type="invoice", sort_by="date", limit=2, offset=2)
    assert (names(page), page["has_more"]) == (["a.pdf"], False)
    assert db.search_metadata(sender="sender b")["total"] == 1
    assert db.search_metadata(date_from="2026-01-02", date_to="2026-01-04")["total"] == 3


@pytest.mark.parametrize("bad", [{"sort_order": "desc; DROP"}, {"sort_by": "(SELECT 1)"}])
def test_sorting_is_validated(db, bad):
    with pytest.raises(ValueError):
        db.search_metadata(**bad)


def test_failure_keeps_earlier_metadata(db, document):
    db.store_metadata(document(subject="Good", full_text="body"))
    db.record_failure("a" * 64, "a.pdf", "/vault/a.pdf", 1, 1.0, "broken")
    stored = db.get_metadata("a" * 64)
    assert (stored["subject"], stored["full_text"], stored["error"]) == ("Good", "body", "broken")
    assert db.get_stats()["errors"] == 1
    db.store_metadata(document(subject="Better"))
    assert db.get_metadata("a" * 64)["error"] is None


def test_work_order_and_failure_limit(db, document):
    for letter in "abc":
        db.upsert_file(f"/vault/{letter}.pdf", letter * 64, 1, 1.0)
    db.store_metadata(document("a", index_version=INDEX_VERSION - 1))
    db.record_failure("b" * 64, "b.pdf", "/vault/b.pdf", 1, 1.0, "broken")

    def work(outdated):
        return [w["file_hash"][0] for w in db.get_work(outdated)[0]]

    assert work(True) == ["c", "b", "a"]
    assert work(False) == ["c", "b"]
    for _ in range(MAX_FAILURES):
        db.record_failure("b" * 64, "b.pdf", "/vault/b.pdf", 1, 1.0, "broken")
    assert work(True) == ["c", "a"]
    db.reset_failures()
    assert work(True) == ["c", "b", "a"]


def test_document_survives_while_a_copy_exists(db, document):
    db.store_metadata(document())
    db.upsert_file("/vault/a.pdf", "a" * 64, 1, 1.0)
    db.upsert_file("/vault/sub/copy.pdf", "a" * 64, 1, 2.0)
    db.remove_files(["/vault/a.pdf"])
    assert db.reconcile_documents() == 0
    stored = db.get_metadata("a" * 64)
    assert (stored["file_path"], stored["filename"]) == ("/vault/sub/copy.pdf", "copy.pdf")
    db.remove_files(["/vault/sub/copy.pdf"])
    assert db.reconcile_documents() == 1


def test_migrates_an_old_wal_database(tmp_path):
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.execute("PRAGMA journal_mode=WAL")
    old.executescript("""
        CREATE TABLE pdf_metadata (file_hash TEXT PRIMARY KEY, filename TEXT NOT NULL, subject TEXT,
            summary TEXT, date TEXT, sender TEXT, recipient TEXT, document_type TEXT, tags TEXT,
            full_text TEXT, error TEXT, last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            file_path TEXT, file_size INTEGER, mtime REAL);
        CREATE VIRTUAL TABLE pdf_search USING fts5(file_hash, filename, subject, summary, sender,
            recipient, document_type, tags, content='pdf_metadata', content_rowid='rowid');
        CREATE TRIGGER pdf_search_delete AFTER DELETE ON pdf_metadata
            BEGIN DELETE FROM pdf_search WHERE rowid = OLD.rowid; END;
        CREATE TABLE indexing_status (id INTEGER PRIMARY KEY);
        INSERT INTO pdf_metadata(file_hash, filename, subject, tags, file_path, file_size, mtime)
            VALUES ('h1', 'x.pdf', 'Belasting', '["t"]', '/vault/x.pdf', 5, 2.5);
    """)
    old.close()

    db = DatabaseManager(path)
    try:
        assert db.search_metadata("belasting")["total"] == 1
        assert db.get_files() == {"/vault/x.pdf": {"hash": "h1", "size": 5, "mtime": 2.5}}
        assert [w["rank"] for w in db.get_work(True)[0]] == [2]
        conn = db._get_connection()
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "truncate"
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        check_index(db)
        db.remove_files(["/vault/x.pdf"])  # the old search table had no full_text column
        assert db.reconcile_documents() == 1
        check_index(db)
    finally:
        db.close()


def test_state(db):
    assert db.get_state("x", "default") == "default"
    db.set_state("x", "1")
    db.set_state("x", "2")
    assert db.get_state("x") == "2"
