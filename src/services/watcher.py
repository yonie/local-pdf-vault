"""
File watcher service for automatic reindexing.

Polls the vault directory and diffs it against an in-memory snapshot of
(path, size, mtime). Polling is used instead of inotify because bind-mounted
Windows drives on Docker Desktop do not deliver filesystem events into the
container - an inotify observer there stays silent forever.

The first pass only records a baseline, so an existing vault is never
re-indexed on startup. The scan runs in its own thread, so the web app is
available immediately.
"""

import logging
import os
import threading
import time
from typing import Callable, Dict, Optional, Tuple

from ..config import settings
from .scanner import PDFScanner

logger = logging.getLogger(__name__)


class FileWatcher:
    """Watches a directory for PDF file changes by polling a snapshot."""

    def __init__(self, on_file_changed: Callable[[str, str], None]):
        """
        Initialize the file watcher.

        Args:
            on_file_changed: Callback function(path, event_type) when a file changes
                           event_type is one of: 'created', 'modified', 'deleted'
        """
        self.on_file_changed = on_file_changed
        self.scanner = PDFScanner()
        self.poll_seconds = settings.watch_poll_seconds
        self.settle_seconds = settings.watch_debounce_seconds
        self.directory = ""
        self.snapshot: Dict[str, Tuple[int, float]] = {}
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._watching = False

    def start(self, directory: str) -> bool:
        """
        Start watching a directory.

        Args:
            directory: Directory to watch

        Returns:
            True if started successfully
        """
        if self._watching:
            logger.warning("File watcher already running")
            return False

        if not os.path.isdir(directory):
            logger.error(f"Directory does not exist: {directory}")
            return False

        self.directory = directory
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run, name="pdf-watcher", daemon=True
        )
        self._thread.start()
        self._watching = True

        logger.info(
            f"Started watching directory: {directory} (poll every {self.poll_seconds}s)"
        )
        return True

    def stop(self):
        """Stop watching."""
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=10)
            self._thread = None
        self._watching = False
        logger.info("File watcher stopped")

    @property
    def is_watching(self) -> bool:
        """Check if watcher is running."""
        return self._watching

    def _run(self):
        """Poll the directory and emit events for changes."""
        baseline = True

        while not self._stop_event.is_set():
            try:
                current = {
                    path: (size, mtime)
                    for path, size, mtime in self.scanner.scan_directory(self.directory)
                }
            except Exception as e:
                logger.error(f"Watcher scan failed: {e}")
                self._stop_event.wait(self.poll_seconds)
                continue

            if baseline:
                self.snapshot = current
                baseline = False
                logger.info(f"Watcher baseline: {len(current)} PDFs indexed from disk")
            else:
                self._diff(current)

            self._stop_event.wait(self.poll_seconds)

    def _diff(self, current: Dict[str, Tuple[int, float]]):
        """Compare against the snapshot and emit events."""
        now = time.time()
        next_snapshot: Dict[str, Tuple[int, float]] = {}

        for path, stat in current.items():
            previous = self.snapshot.get(path)

            if previous == stat:
                next_snapshot[path] = stat
                continue

            if now - stat[1] < self.settle_seconds:
                # Still being written - leave it out of the snapshot so the
                # next poll picks it up.
                continue

            next_snapshot[path] = stat
            self._emit(path, "created" if previous is None else "modified")

        for path in self.snapshot:
            if path not in current:
                self._emit(path, "deleted")

        self.snapshot = next_snapshot

    def _emit(self, path: str, event_type: str):
        """Invoke the callback, never letting one failure kill the loop."""
        try:
            self.on_file_changed(path, event_type)
        except Exception as e:
            logger.error(f"Error processing {event_type} event for {path}: {e}")


# Global watcher instance
_watcher: Optional[FileWatcher] = None


def get_watcher() -> Optional[FileWatcher]:
    """Get the global file watcher instance."""
    return _watcher


def start_watcher(directory: str, on_file_changed: Callable[[str, str], None]) -> bool:
    """
    Start the global file watcher.

    Args:
        directory: Directory to watch
        on_file_changed: Callback for file changes

    Returns:
        True if started successfully
    """
    global _watcher

    if _watcher and _watcher.is_watching:
        logger.warning("File watcher already running")
        return False

    _watcher = FileWatcher(on_file_changed)
    return _watcher.start(directory)


def stop_watcher():
    """Stop the global file watcher."""
    global _watcher

    if _watcher:
        _watcher.stop()
        _watcher = None


def make_change_handler(db) -> Callable[[str, str], None]:
    """Build the watcher callback shared by the app and the admin routes.

    Handles created/modified (index, dedup by content hash) and deleted
    (drop from the index so vanished files stop showing up in search).
    """
    scanner = PDFScanner(db_manager=db)

    def on_file_changed(path: str, event_type: str) -> None:
        if event_type == 'deleted':
            if db.delete_metadata_by_path(path):
                logger.info(f"Removed from index: {path}")
            return

        if event_type not in ('created', 'modified'):
            return

        if not scanner.test_ollama_connection():
            logger.warning(f"Ollama unavailable, skipping {path}")
            return

        file_hash = scanner.generate_file_hash(path)
        if file_hash:
            existing = db.get_metadata(file_hash)
            if existing and existing.get('file_path') != path:
                db.update_file_path(file_hash, path)
                logger.info(f"Dedup: {os.path.basename(path)} already indexed, updated path")
                return

        result = scanner.process_pdf(path)
        if result.get('file_hash'):
            db.store_metadata(result)
        if result.get('error') is None:
            logger.info(f"Auto-indexed: {os.path.basename(path)}")
        else:
            logger.error(f"Auto-index failed for {path}: {result.get('error')}")

    return on_file_changed
