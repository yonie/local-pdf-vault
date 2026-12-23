"""
Keeps the index in step with the vault.

One background thread does all the work, one document at a time: Ollama serves
one request at a time, so parallel jobs only make each other time out. Before
each document it picks the most urgent one again, so a new file does not have to
wait for a long re-read of the archive.

Two reasons to work:

- watching: new and changed files are picked up on their own;
- an update started by the user: also re-reads documents made by an older
  pipeline. It is remembered, so it continues after a restart.
"""

import logging
import os
import threading
import time
from typing import Any

from ..config import settings
from ..database import MAX_FAILURES, DatabaseManager
from .scanner import PDFScanner, VaultUnavailable, hash_file, scan_directory
from .vision import AnalysisError, Cancelled, OllamaUnavailable

logger = logging.getLogger(__name__)

_UPDATE_KEY = "update_active"


class Indexer:
    def __init__(self, db: DatabaseManager, scanner: PDFScanner | None = None,
                 directory: str | None = None):
        self.db = db
        self.scanner = scanner or PDFScanner()
        self.directory = directory or settings.scan_directory
        self.watching = settings.watch_enabled
        self.updating = db.get_state(_UPDATE_KEY) == "1"

        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._cancel = threading.Event()
        self._shutdown = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_sync: float | None = None
        self._requested: list[str] = []  # documents the user asked to re-read
        self._deferred: set[str] = set()  # work the user stopped
        self._status: dict[str, Any] = {
            "is_running": False, "current_file": "", "processed": 0, "errors": 0,
            "skipped": 0, "total": 0, "done": 0, "message": "",
        }
        self._failed: set[str] = set()  # a retry is not another failure

    # --------------------------------------------------------------- control

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="indexer", daemon=True)
        self._thread.start()

    def shutdown(self) -> None:
        self._shutdown.set()
        self._cancel.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=30)

    def start_update(self, force: bool = False) -> None:
        """Bring everything up to date; force re-reads every document."""
        if force:
            self.db.mark_outdated()
        self.db.reset_failures()
        self.db.set_state(_UPDATE_KEY, "1")
        with self._lock:
            self._deferred.clear()
            self._failed.clear()
            self._last_sync = None
            self.updating = True
            self._status.update(is_running=True, processed=0, errors=0, done=0,
                                current_file="Discovering files...", message="")
        logger.info("Re-read of all documents requested" if force else "Update requested")
        self._wake.set()

    def request(self, file_hash: str) -> None:
        """Re-read one document before anything else."""
        self.db.mark_outdated(file_hash)
        with self._lock:
            if file_hash not in self._requested:
                self._requested.append(file_hash)
        self._wake.set()

    def stop_current(self) -> None:
        """Stop working. What was queued waits for the next update."""
        self.db.set_state(_UPDATE_KEY, "0")
        with self._lock:
            self.updating = False
            self._requested.clear()
            work, _ = self.db.get_work(include_outdated=False)
            self._deferred.update(w["file_hash"] for w in work)
            if self._status["is_running"]:
                self._cancel.set()
        logger.info("Stop requested")
        self._wake.set()

    def set_watching(self, on: bool) -> None:
        self.watching = on
        logger.info(f"Watching for new files: {'on' if on else 'off'}")
        self._wake.set()

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {**self._status, "updating": self.updating,
                    "stop_requested": self._cancel.is_set(), "last_directory": self.directory}

    def _set(self, **values: Any) -> None:
        with self._lock:
            self._status.update(values)

    # ------------------------------------------------------------------ loop

    def _run(self) -> None:
        while not self._shutdown.is_set():
            try:
                busy = self.step()
            except (VaultUnavailable, OllamaUnavailable) as e:
                # Nothing wrong with the documents: wait and try again.
                message = f"Waiting: {e}"
                if message != self.status()["message"]:  # once, not every minute
                    logger.warning(message)
                self._set(message=message, current_file="")
                busy = False
            except Exception:
                logger.exception("Indexer error")
                self._set(message="Internal error, see the log", current_file="")
                busy = False
            if not busy:
                self._wake.wait(settings.watch_poll_seconds)
            self._wake.clear()

    def step(self) -> bool:
        """Do one piece of work. Returns False when there is nothing to do."""
        self._cancel.clear()
        if not (self.watching or self.updating or self._requested):
            self._set(is_running=False, current_file="")
            return False

        now = time.monotonic()
        if self._last_sync is None or now - self._last_sync >= settings.watch_poll_seconds:
            self.sync()
            self._last_sync = time.monotonic()

        item, remaining, total = self._next()
        if item is None:
            if self.updating:
                self.db.set_state(_UPDATE_KEY, "0")
                status = self.status()
                logger.info(f"Update complete: {status['processed']} read, {status['errors']} failed, "
                            f"{total} documents in total")
            with self._lock:
                self.updating = False
                self._status.update(is_running=False, current_file="", message="")
            return False

        with self._lock:
            if not self._status["is_running"]:
                self._status.update(processed=0, errors=0)
                self._failed.clear()
            handled = self._status["processed"] + self._status["errors"]
            done = max(0, total - remaining)
            self._status.update(is_running=True, current_file=item["name"],
                                total=total, done=done, skipped=max(0, done - handled))
        self.scanner.vision.check()
        if self.status()["message"]:
            logger.info("Continuing")
            self._set(message="")
        self._process(item)
        return True

    def _next(self) -> tuple[dict[str, Any] | None, int, int]:
        work, total = self.db.get_work(include_outdated=self.updating)
        with self._lock:
            requested = list(self._requested)
            work = [w for w in work if w["file_hash"] not in self._deferred]
        for file_hash in requested:
            doc = self.db.get_metadata(file_hash)
            if doc and doc["file_path"]:
                item = {"file_hash": file_hash, "path": doc["file_path"],
                        "size": doc["file_size"], "mtime": doc["mtime"]}
                remaining = len({w["file_hash"] for w in work} | {file_hash})
                return {**item, "name": doc["filename"]}, remaining, total
            self._forget_request(file_hash)
        if not work:
            return None, 0, total
        return {**work[0], "name": os.path.basename(work[0]["path"])}, len(work), total

    def _forget_request(self, file_hash: str) -> None:
        with self._lock:
            if file_hash in self._requested:
                self._requested.remove(file_hash)

    def _process(self, item: dict[str, Any]) -> None:
        name, path = item["name"], item["path"]
        status = self.status()
        position = status["done"] + 1
        renew = item.get("summary_only", False)
        logger.info(f"[{position}/{status['total']}] {'New summary for' if renew else 'Reading'} {path}")
        started = time.monotonic()
        try:
            def progress(text: str) -> None:
                self._set(current_file=f"{name} ({text})")

            file_hash = item["file_hash"]
            if renew:
                stored = self.db.get_metadata(file_hash) or {}
                document = self.scanner.renew_summary(
                    path, stored["full_text"], stored["pages_read"], cancelled=self._cancel.is_set,
                    progress=progress)
            else:
                document = self.scanner.read(
                    path, cancelled=self._cancel.is_set, progress=progress,
                    known=self.db.get_pages(file_hash),
                    keep=lambda page, text: self.db.keep_page(file_hash, page, text))
        except Cancelled:
            logger.info(f"Stopped while reading {name}")
            self._set(is_running=False, current_file="")
            return
        except OllamaUnavailable:
            raise
        except Exception as e:
            if not os.path.exists(path):
                # Moved or removed meanwhile; the next sync sorts it out.
                self._last_sync = None
                logger.info(f"{path} disappeared while reading")
                scan_directory(self.directory)  # raises when the whole vault is gone
                self._forget_request(item["file_hash"])
                return
            failures = self.db.record_failure(
                item["file_hash"], name, path, item["size"], item["mtime"], str(e))
            logger.error(f"[{position}/{status['total']}] Failed {name} after "
                         f"{time.monotonic() - started:.0f}s: {e} "
                         + (f"(will retry, {failures} of {MAX_FAILURES})" if failures < MAX_FAILURES
                            else "(given up until the file changes or an update is started)"),
                         exc_info=not isinstance(e, AnalysisError))
            with self._lock:
                self._failed.add(item["file_hash"])
                self._status["errors"] = len(self._failed)
        else:
            self.db.store_metadata({**document, "file_hash": item["file_hash"], "file_path": path,
                                    "file_size": item["size"], "mtime": item["mtime"]})
            logger.info(f"[{position}/{status['total']}] "
                        + (f"Renewed summary of {name} " if renew else
                           f"Indexed {name}: {document['pages_read']} pages ")
                        + f"in {time.monotonic() - started:.0f}s")
            with self._lock:
                self._status["processed"] += 1
                self._failed.discard(item["file_hash"])
                self._status["errors"] = len(self._failed)
        self._forget_request(item["file_hash"])

    # ------------------------------------------------------------------ sync

    def sync(self) -> None:
        """Record which files exist and drop documents that are really gone."""
        found, complete = scan_directory(self.directory)
        known = self.db.get_files()
        changed = 0
        now = time.time()

        for path, (size, mtime) in found.items():
            old = known.get(path)
            if old and old["size"] == size and abs((old["mtime"] or 0) - mtime) < 0.01:
                continue
            if 0 <= now - mtime < settings.watch_debounce_seconds:
                continue  # may still be being written; next round
            try:
                self.db.upsert_file(path, hash_file(path), size, mtime)
                changed += 1
            except OSError as e:
                logger.warning(f"Cannot read {path}: {e}")

        if changed:
            logger.info(f"Vault: {changed} new or changed files, {len(found)} in total")

        root = os.path.join(self.directory, "")
        gone = [p for p in known if p not in found and p.startswith(root)]
        if gone and not found:
            # An empty vault is far more likely an unmounted drive.
            raise VaultUnavailable(f"No PDFs found in {self.directory}; is the drive connected? "
                                   "The index is kept as it is")
        if gone and not complete:
            logger.warning(f"Vault only partly readable; keeping {len(gone)} missing files")
        elif gone:
            self.db.remove_files(gone)
            logger.info(f"Vault: {len(gone)} files moved or removed")
        self.db.reconcile_documents()
