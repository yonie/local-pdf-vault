"""
SQLite storage for the vault.

Two tables matter:

- ``pdf_metadata``: one row per unique document (keyed on content hash).
- ``vault_files``: one row per file on disk. Several files can hold the same
  document, so removing one copy never removes the document itself.

``pdf_search`` is an external-content FTS5 index over ``pdf_metadata``.
"""

import json
import logging
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any

logger = logging.getLogger(__name__)

# Database layout. Bump together with a step in _migrate().
SCHEMA_VERSION = 3

# How documents are catalogued. A manual "Update Index" renews rows with a lower
# index_version. Bump INDEX_VERSION when the summary prompt or its fields change:
# the summary is then made again from the stored text, which is quick. Set
# READ_VERSION to the new INDEX_VERSION as well when the pages themselves must be
# read again; that takes a day or more.
INDEX_VERSION = 2
READ_VERSION = 1

# A document that failed this many times is left alone until its file changes
# or the user starts an update.
MAX_FAILURES = 3

# Indexed columns with their bm25 weight.
_FTS_WEIGHTS = {
    "file_hash": 0.0, "filename": 5.0, "subject": 10.0, "summary": 5.0, "sender": 6.0,
    "recipient": 3.0, "document_type": 3.0, "tags": 5.0, "full_text": 1.0,
}
_FTS_COLUMNS = tuple(_FTS_WEIGHTS)
_COLS = ", ".join(_FTS_COLUMNS)
_NEW = ", ".join(f"NEW.{c}" for c in _FTS_COLUMNS)
_OLD = ", ".join(f"OLD.{c}" for c in _FTS_COLUMNS)

# Deletes must use the FTS5 'delete' command with the OLD column values; a plain
# DELETE corrupts an external-content index.
_FTS_DELETE = f"INSERT INTO pdf_search(pdf_search, rowid, {_COLS}) VALUES ('delete', OLD.rowid, {_OLD});"
_FTS_INSERT = f"INSERT INTO pdf_search(rowid, {_COLS}) VALUES (NEW.rowid, {_NEW});"
_FTS_TRIGGERS = {
    "pdf_search_insert": f"AFTER INSERT ON pdf_metadata BEGIN {_FTS_INSERT} END",
    "pdf_search_delete": f"AFTER DELETE ON pdf_metadata BEGIN {_FTS_DELETE} END",
    "pdf_search_update": (
        f"AFTER UPDATE OF {_COLS} ON pdf_metadata BEGIN {_FTS_DELETE} {_FTS_INSERT} END"
    ),
}

_SORT_COLUMNS = {"date", "filename", "last_updated", "document_type"}

_STORED = (
    "file_hash", "filename", "subject", "summary", "date", "sender", "recipient",
    "document_type", "tags", "full_text", "error", "file_path", "file_size", "mtime",
    "page_count", "pages_read", "index_version",
)


class DatabaseManager:
    """All reads and writes of the vault database."""

    def __init__(self, db_path: str = "pdfscanner.db"):
        self.db_path = db_path
        self._local = threading.local()
        self._create_tables()
        self._migrate()

    # ------------------------------------------------------------ connection

    def _get_connection(self) -> sqlite3.Connection:
        """One connection per thread."""
        conn = getattr(self._local, "connection", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, timeout=30)
            conn.row_factory = sqlite3.Row
            # A rollback journal, not WAL: WAL needs shared memory between all
            # users of the file, which a bind mount from Windows does not give.
            conn.execute("PRAGMA journal_mode=TRUNCATE")
            conn.execute("PRAGMA synchronous=FULL")
            self._local.connection = conn
        return conn

    @contextmanager
    def _transaction(self):
        conn = self._get_connection()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def close(self):
        """Close this thread's connection."""
        conn = getattr(self._local, "connection", None)
        if conn is not None:
            conn.close()
            self._local.connection = None

    def ping(self) -> bool:
        try:
            self._get_connection().execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error as e:
            logger.error(f"Database ping failed: {e}")
            return False

    # ---------------------------------------------------------------- schema

    def _create_tables(self):
        with self._transaction() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS pdf_metadata (
                    file_hash TEXT PRIMARY KEY,
                    filename TEXT NOT NULL,
                    subject TEXT,
                    summary TEXT,
                    date TEXT,
                    sender TEXT,
                    recipient TEXT,
                    document_type TEXT,
                    tags TEXT,
                    full_text TEXT,
                    error TEXT,
                    last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    file_path TEXT,
                    file_size INTEGER,
                    mtime REAL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS vault_files (
                    path TEXT PRIMARY KEY,
                    file_hash TEXT NOT NULL,
                    size INTEGER,
                    mtime REAL
                )
            """)
            # Pages of documents that are not finished yet, so that a failure or a
            # restart does not mean reading them again.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS page_texts (
                    file_hash TEXT NOT NULL,
                    page INTEGER NOT NULL,
                    read_version INTEGER NOT NULL,
                    text TEXT NOT NULL,
                    PRIMARY KEY (file_hash, page)
                )
            """)
            conn.execute("CREATE TABLE IF NOT EXISTS app_state (key TEXT PRIMARY KEY, value TEXT)")

    def _migrate(self):
        """Bring the database to SCHEMA_VERSION. Any failure stops the app."""
        conn = self._get_connection()
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version >= SCHEMA_VERSION:
            return

        logger.info(f"Migrating database {version} -> {SCHEMA_VERSION}")
        with self._transaction() as txn:
            txn.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in txn.execute("PRAGMA table_info(pdf_metadata)")}
            for name, kind in (
                ("full_text", "TEXT"),
                ("page_count", "INTEGER"),
                ("pages_read", "INTEGER"),
                ("index_version", "INTEGER NOT NULL DEFAULT 0"),
                ("fail_count", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if name not in columns:
                    txn.execute(f"ALTER TABLE pdf_metadata ADD COLUMN {name} {kind}")

            txn.execute("""
                INSERT OR IGNORE INTO vault_files(path, file_hash, size, mtime)
                SELECT file_path, file_hash, file_size, mtime FROM pdf_metadata
                WHERE file_path IS NOT NULL AND file_path != ''
            """)

            # Always recreate the search table: old ones lack columns, and an
            # FTS5 table cannot be altered. Its content comes from pdf_metadata.
            for name in _FTS_TRIGGERS:
                txn.execute(f"DROP TRIGGER IF EXISTS {name}")
            txn.execute("DROP TABLE IF EXISTS pdf_search")
            txn.execute(f"""
                CREATE VIRTUAL TABLE pdf_search USING fts5(
                    {_COLS}, content='pdf_metadata', content_rowid='rowid', tokenize='unicode61'
                )
            """)
            for name, body in _FTS_TRIGGERS.items():
                txn.execute(f"CREATE TRIGGER {name} {body}")
            txn.execute("INSERT INTO pdf_search(pdf_search) VALUES('rebuild')")

            for column in ("document_type", "date", "sender", "last_updated"):
                txn.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_{column} ON pdf_metadata({column})"
                )
            txn.execute("CREATE INDEX IF NOT EXISTS idx_files_hash ON vault_files(file_hash)")
            txn.execute("DROP TABLE IF EXISTS indexing_status")
            txn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        logger.info("Database migrated")

    # ------------------------------------------------------------- documents

    def store_metadata(self, metadata: dict[str, Any]) -> None:
        """Insert or replace a successfully read document; clears failures."""
        values = {name: metadata.get(name) for name in _STORED}
        values["tags"] = json.dumps(metadata.get("tags") or [], ensure_ascii=False)
        values["index_version"] = metadata.get("index_version", INDEX_VERSION)
        updates = ", ".join(f"{c} = excluded.{c}" for c in _STORED if c != "file_hash")
        with self._transaction() as conn:
            # Upsert, not REPLACE: REPLACE skips the delete trigger.
            conn.execute(
                f"INSERT INTO pdf_metadata ({', '.join(_STORED)}) "
                f"VALUES ({', '.join(':' + c for c in _STORED)}) "
                f"ON CONFLICT(file_hash) DO UPDATE SET {updates}, "
                "fail_count = 0, last_updated = CURRENT_TIMESTAMP",
                values,
            )
            conn.execute("DELETE FROM page_texts WHERE file_hash = ?", (values["file_hash"],))

    def get_pages(self, file_hash: str) -> dict[int, str]:
        """Pages of an unfinished document that were already read."""
        rows = self._get_connection().execute(
            "SELECT page, text FROM page_texts WHERE file_hash = ? AND read_version = ?",
            (file_hash, READ_VERSION))
        return {r["page"]: r["text"] for r in rows}

    def keep_page(self, file_hash: str, page: int, text: str) -> None:
        with self._transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO page_texts VALUES (?, ?, ?, ?)",
                         (file_hash, page, READ_VERSION, text))

    def record_failure(self, file_hash: str, filename: str, file_path: str,
                       file_size: int, mtime: float, error: str) -> int:
        """Note a failed read; returns the failures so far.

        Metadata from an earlier success is kept.
        """
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO pdf_metadata
                    (file_hash, filename, tags, error, file_path, file_size, mtime, fail_count)
                VALUES (?, ?, '[]', ?, ?, ?, ?, 1)
                ON CONFLICT(file_hash) DO UPDATE SET
                    error = excluded.error, fail_count = fail_count + 1
                """,
                (file_hash, filename, error, file_path, file_size, mtime),
            )
            return conn.execute("SELECT fail_count FROM pdf_metadata WHERE file_hash = ?",
                                (file_hash,)).fetchone()[0]

    def reset_failures(self) -> None:
        """Give every failed document a fresh set of attempts."""
        with self._transaction() as conn:
            conn.execute("UPDATE pdf_metadata SET fail_count = 0 WHERE error IS NOT NULL")

    def mark_outdated(self, file_hash: str | None = None) -> None:
        """Queue one document, or all of them, to be read again."""
        with self._transaction() as conn:
            if file_hash is None:
                conn.execute("UPDATE pdf_metadata SET index_version = 0")
                conn.execute("DELETE FROM page_texts")
            else:
                conn.execute("DELETE FROM page_texts WHERE file_hash = ?", (file_hash,))
                conn.execute(
                    "UPDATE pdf_metadata SET index_version = 0 WHERE file_hash = ?", (file_hash,)
                )

    def get_metadata(self, file_hash: str) -> dict[str, Any] | None:
        row = self._get_connection().execute(
            "SELECT * FROM pdf_metadata WHERE file_hash = ?", (file_hash,)
        ).fetchone()
        return self._to_dict(row, full_text=True) if row else None

    def delete_metadata(self, file_hash: str) -> None:
        with self._transaction() as conn:
            conn.execute("DELETE FROM pdf_metadata WHERE file_hash = ?", (file_hash,))
            conn.execute("DELETE FROM vault_files WHERE file_hash = ?", (file_hash,))

    @staticmethod
    def _to_dict(row: sqlite3.Row, full_text: bool = False) -> dict[str, Any]:
        doc = {
            "file_hash": row["file_hash"],
            "filename": row["filename"],
            "subject": row["subject"] or "",
            "summary": row["summary"] or "",
            "date": row["date"],
            "sender": row["sender"] or "",
            "recipient": row["recipient"] or "",
            "document_type": row["document_type"] or "",
            "tags": json.loads(row["tags"]) if row["tags"] else [],
            "error": row["error"],
            "last_updated": row["last_updated"],
            "file_path": row["file_path"],
            "file_size": row["file_size"],
            "mtime": row["mtime"],
            "page_count": row["page_count"],
            "pages_read": row["pages_read"],
        }
        if full_text:
            doc["full_text"] = row["full_text"] or ""
        return doc

    # ----------------------------------------------------------- vault files

    def get_files(self) -> dict[str, dict[str, Any]]:
        """Known files: path -> {hash, size, mtime}."""
        rows = self._get_connection().execute("SELECT path, file_hash, size, mtime FROM vault_files")
        return {r["path"]: {"hash": r["file_hash"], "size": r["size"], "mtime": r["mtime"]}
                for r in rows}

    def upsert_file(self, path: str, file_hash: str, size: int, mtime: float) -> None:
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO vault_files(path, file_hash, size, mtime) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(path) DO UPDATE SET file_hash = excluded.file_hash, "
                "size = excluded.size, mtime = excluded.mtime",
                (path, file_hash, size, mtime),
            )

    def remove_files(self, paths: list[str]) -> None:
        with self._transaction() as conn:
            conn.executemany("DELETE FROM vault_files WHERE path = ?", [(p,) for p in paths])

    def reconcile_documents(self) -> int:
        """Match documents to the files that hold them.

        Documents without any file left are deleted; documents whose displayed
        file is gone or now holds something else move to a remaining copy.
        Returns the number of deleted documents.
        """
        with self._transaction() as conn:
            deleted = conn.execute(
                "DELETE FROM pdf_metadata WHERE file_hash NOT IN (SELECT file_hash FROM vault_files)"
            ).rowcount
            conn.execute(
                "DELETE FROM page_texts WHERE file_hash NOT IN (SELECT file_hash FROM vault_files)")
            moved = conn.execute("""
                SELECT m.file_hash, MIN(f.path) AS path, f.size, f.mtime
                FROM pdf_metadata m JOIN vault_files f ON f.file_hash = m.file_hash
                WHERE NOT EXISTS (SELECT 1 FROM vault_files v
                                  WHERE v.path = m.file_path AND v.file_hash = m.file_hash)
                GROUP BY m.file_hash
            """).fetchall()
            for row in moved:
                name = row["path"].replace("\\", "/").rsplit("/", 1)[-1]
                conn.execute(
                    "UPDATE pdf_metadata SET file_path = ?, filename = ?, file_size = ?, mtime = ? "
                    "WHERE file_hash = ?",
                    (row["path"], name, row["size"], row["mtime"], row["file_hash"]),
                )
            return deleted

    def get_work(self, include_outdated: bool) -> tuple[list[dict[str, Any]], int]:
        """Documents that still need reading, most urgent first, and the total.

        Order: new, failed, to be read again, only a new summary needed; newest
        file first within each.
        """
        rows = self._get_connection().execute("""
            SELECT f.file_hash, MIN(f.path) AS path, f.size, MAX(f.mtime) AS mtime,
                   m.file_hash IS NULL AS is_new, m.error, m.fail_count, m.index_version,
                   COALESCE(m.full_text, '') != '' AS has_text
            FROM vault_files f LEFT JOIN pdf_metadata m ON m.file_hash = f.file_hash
            GROUP BY f.file_hash
        """).fetchall()
        work = []
        for row in rows:
            summary_only = bool(row["has_text"]) and READ_VERSION <= row["index_version"] < INDEX_VERSION
            if row["is_new"]:
                rank = 0
            elif row["error"]:
                if row["fail_count"] >= MAX_FAILURES:
                    continue
                rank = 1
            elif include_outdated and row["index_version"] < INDEX_VERSION:
                rank = 3 if summary_only else 2
            else:
                continue
            work.append({"file_hash": row["file_hash"], "path": row["path"], "size": row["size"],
                         "mtime": row["mtime"] or 0, "rank": rank,
                         "summary_only": summary_only})
        work.sort(key=lambda w: (w["rank"], -w["mtime"], w["path"]))
        return work, len(rows)

    # ---------------------------------------------------------------- search

    @staticmethod
    def _build_fts_query(query: str) -> str:
        """Turn user input into a safe FTS5 query: every word, as a prefix."""
        words = "".join(ch if ch.isalnum() else " " for ch in query or "").split()
        return " ".join(f'"{word}"*' for word in words)

    def search_metadata(self, query: str = "", limit: int = 50, offset: int = 0,
                        document_type: str | None = None, sender: str | None = None,
                        date_from: str | None = None, date_to: str | None = None,
                        sort_by: str = "relevance", sort_order: str = "desc") -> dict[str, Any]:
        """Search documents. Relevance 'desc' means best match first."""
        if sort_order not in ("asc", "desc"):
            raise ValueError("sort_order must be asc or desc")
        if sort_by != "relevance" and sort_by not in _SORT_COLUMNS:
            raise ValueError(f"sort_by must be relevance or one of {sorted(_SORT_COLUMNS)}")

        terms = self._build_fts_query(query)
        if (query or "").strip() and not terms:
            return {"results": [], "total": 0, "limit": limit, "offset": offset, "has_more": False}

        source, extra = "pdf_metadata pm", ""
        conditions: list[str] = []
        params: list[Any] = []
        if terms:
            source += " JOIN pdf_search ON pm.rowid = pdf_search.rowid"
            weights = ", ".join(str(w) for w in _FTS_WEIGHTS.values())
            extra = (f", bm25(pdf_search, {weights}) AS relevance"
                     ", snippet(pdf_search, -1, '', '', ' … ', 24) AS snippet")
            conditions.append("pdf_search MATCH ?")
            params.append(terms)
        for clause, value in (
            ("pm.document_type = ?", document_type),
            ("pm.sender LIKE ?", f"%{sender}%" if sender else None),
            ("pm.date >= ?", date_from),
            ("pm.date <= ?", date_to),
        ):
            if value:
                conditions.append(clause)
                params.append(value)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

        if sort_by == "relevance" and terms:
            # bm25 is lower for better matches
            order = f"relevance {'ASC' if sort_order == 'desc' else 'DESC'}"
        else:
            column = "last_updated" if sort_by == "relevance" else sort_by
            order = f"pm.{column} {sort_order.upper()}"

        conn = self._get_connection()
        total = conn.execute(f"SELECT COUNT(*) FROM {source} {where}", params).fetchone()[0]
        rows = conn.execute(
            f"SELECT pm.*{extra} FROM {source} {where} ORDER BY {order}, pm.rowid LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()

        results = []
        for row in rows:
            doc = self._to_dict(row)
            if terms:
                doc["relevance_score"] = -row["relevance"]
                doc["snippet"] = " ".join((row["snippet"] or "").split())
            results.append(doc)
        return {"results": results, "total": total, "limit": limit, "offset": offset,
                "has_more": offset + len(results) < total}

    def get_all_metadata(self, limit: int = 1000, offset: int = 0,
                         sort_by: str = "last_updated", sort_order: str = "desc") -> dict[str, Any]:
        return self.search_metadata("", limit, offset, sort_by=sort_by, sort_order=sort_order)

    def get_stats(self) -> dict[str, Any]:
        conn = self._get_connection()
        one = lambda sql, *args: conn.execute(sql, args).fetchone()[0]  # noqa: E731
        by_type = conn.execute("""
            SELECT document_type, COUNT(*) AS n FROM pdf_metadata
            WHERE document_type IS NOT NULL AND document_type != ''
            GROUP BY document_type ORDER BY n DESC, document_type
        """)
        return {
            "total": one("SELECT COUNT(*) FROM pdf_metadata"),
            "by_type": {row[0]: row[1] for row in by_type},
            "errors": one("SELECT COUNT(*) FROM pdf_metadata WHERE error IS NOT NULL"),
            "outdated": one(
                "SELECT COUNT(*) FROM pdf_metadata WHERE error IS NULL AND index_version < ?",
                INDEX_VERSION),
        }

    def get_failures(self) -> list[dict[str, Any]]:
        rows = self._get_connection().execute(
            "SELECT file_hash, filename, error FROM pdf_metadata WHERE error IS NOT NULL "
            "ORDER BY filename")
        return [dict(row) for row in rows]

    def get_document_types(self) -> list[str]:
        return sorted(self.get_stats()["by_type"])

    def get_senders(self, limit: int = 100) -> list[str]:
        rows = self._get_connection().execute(
            "SELECT DISTINCT sender FROM pdf_metadata WHERE sender IS NOT NULL AND sender != '' "
            "ORDER BY sender LIMIT ?", (limit,))
        return [row[0] for row in rows]

    # ----------------------------------------------------------------- state

    def get_state(self, key: str, default: str = "") -> str:
        row = self._get_connection().execute(
            "SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def set_state(self, key: str, value: str) -> None:
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO app_state(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
