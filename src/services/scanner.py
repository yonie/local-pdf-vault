"""
Finds PDF files in the vault and turns one PDF into index data.
"""

import hashlib
import logging
import os
import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, NamedTuple

import pymupdf

from ..config import settings
from ..database import INDEX_VERSION
from .vision import AnalysisError, PageUnreadable, VisionAnalyzer, _never

logger = logging.getLogger(__name__)
pymupdf.TOOLS.mupdf_display_errors(False)

# Rendering: 180 dpi, but never larger than this many pixels on a side.
ZOOM = 2.5
MAX_PIXELS = 2200


class VaultUnavailable(Exception):
    """The vault directory cannot be listed."""


class ScanResult(NamedTuple):
    files: dict[str, tuple[int, float]]  # path -> (size, mtime)
    complete: bool  # False when part of the vault could not be read


def scan_directory(directory: str) -> ScanResult:
    """List all PDFs under directory."""
    def scan(path: str):
        files, subdirs, ok = {}, [], True
        try:
            with os.scandir(path) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir():
                            subdirs.append(entry.path)
                        elif entry.name.lower().endswith(".pdf") and entry.is_file():
                            st = entry.stat()
                            files[entry.path] = (st.st_size, st.st_mtime)
                    except OSError as e:
                        logger.warning(f"Cannot read {entry.path}: {e}")
                        ok = False
        except OSError as e:
            if path == directory:
                raise VaultUnavailable(f"Vault {directory} cannot be read: {e}") from e
            logger.warning(f"Cannot read {path}: {e}")
            ok = False
        return files, subdirs, ok

    found: dict[str, tuple[int, float]] = {}
    complete = True
    queue = [directory]
    with ThreadPoolExecutor(max_workers=settings.max_parallel_scanning) as pool:
        while queue:
            results = list(pool.map(scan, queue))
            queue = []
            for files, subdirs, ok in results:
                found.update(files)
                queue.extend(subdirs)
                complete = complete and ok
    return ScanResult(found, complete)


def hash_file(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def select_pages(total: int, limit: int) -> list[int]:
    """Page numbers (from 0) to read: all, or most of the start plus the end."""
    if limit <= 0 or total <= limit:
        return list(range(total))
    tail = limit // 5
    return [*range(limit - tail), *range(total - tail, total)]


def fit_text(pages: list[str], budget: int) -> str:
    """Join page texts within budget characters, shortening the longest pages.

    Every page keeps a share, so a summary always covers the whole document.
    """
    remaining, share = budget, 0
    lengths = sorted(len(p) for p in pages)
    for i, length in enumerate(lengths):
        share = remaining // (len(lengths) - i)
        if length > share:
            break
        remaining -= length
    else:
        return "\n\n".join(pages)
    return "\n\n".join(p if len(p) <= share else p[:share] + " [...]" for p in pages)


def render(page: pymupdf.Page) -> bytes:
    longest = max(page.rect.width, page.rect.height, 1)
    zoom = min(ZOOM, MAX_PIXELS / longest)
    return page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom)).tobytes("png")


def open_pdf(path: str) -> pymupdf.Document:
    try:
        doc = pymupdf.open(path, filetype="pdf")
    except Exception as e:
        raise AnalysisError(f"Not a readable PDF: {e}") from e
    problem = "PDF is password protected" if doc.needs_pass else "" if doc.page_count else "PDF has no pages"
    if problem:
        doc.close()
        raise AnalysisError(problem)
    return doc


class PDFScanner:
    def __init__(self, vision: VisionAnalyzer | None = None):
        self.vision = vision or VisionAnalyzer()

    def read(self, path: str, cancelled: Callable[[], bool] = _never,
             progress: Callable[[str], None] = lambda text: None,
             known: dict[int, str] | None = None,
             keep: Callable[[int, str], None] = lambda page, text: None) -> dict[str, Any]:
        """Read a PDF completely. Raises instead of returning partial results.

        known holds pages read in an earlier, interrupted attempt; keep is called
        with every newly read page.
        """
        known = known or {}
        with open_pdf(path) as doc:
            total = doc.page_count
            numbers = select_pages(total, settings.max_pages)
            if len(numbers) < total:
                logger.info(f"  {total} pages, reading {len(numbers)} of them (MAX_PAGES)")
            if resumed := sum(n + 1 in known for n in numbers):
                logger.info(f"  continuing: {resumed} of {len(numbers)} pages were read before")
            texts, previous, unreadable = [], -1, []
            for done, number in enumerate(numbers, 1):
                progress(f"page {done} of {len(numbers)}")
                text = known.get(number + 1)
                if text is None:
                    started = time.monotonic()
                    try:
                        image = render(doc[number])
                    except Exception as e:
                        raise AnalysisError(f"Page {number + 1} cannot be rendered: {e}") from e
                    try:
                        text = self.vision.transcribe_page(image, number + 1, total, cancelled)
                    except PageUnreadable as e:
                        # One bad page must not cost the rest of the document.
                        unreadable.append(e)
                        if len(unreadable) == len(numbers):
                            raise
                        logger.warning(f"  page {number + 1}/{total}: skipped, could not be read")
                        text = "[This page could not be read]"
                    else:
                        keep(number + 1, text)
                        logger.info(f"  page {number + 1}/{total}: {len(text)} characters "
                                    f"in {time.monotonic() - started:.0f}s")
                if number != previous + 1:
                    texts.append(f"[Pages {previous + 2} to {number} were not read]")
                texts.append(f"--- Page {number + 1} ---\n{text}")
                previous = number

            return self._catalogue(doc, path, texts, len(numbers), cancelled, progress)

    def renew_summary(self, path: str, full_text: str, pages_read: int,
                      cancelled: Callable[[], bool] = _never,
                      progress: Callable[[str], None] = lambda text: None) -> dict[str, Any]:
        """Catalogue a document again from the text that was read before."""
        texts = re.split(r"\n\n(?=--- Page \d+ ---\n|\[Pages \d+ to \d+ were not read\])", full_text)
        with open_pdf(path) as doc:
            return self._catalogue(doc, path, texts, pages_read, cancelled, progress)

    def _catalogue(self, doc: pymupdf.Document, path: str, texts: list[str], pages_read: int,
                   cancelled: Callable[[], bool], progress: Callable[[str], None]) -> dict[str, Any]:
        progress("writing summary")
        filename, total = os.path.basename(path), doc.page_count
        key_pages = dict.fromkeys([0, min(1, total - 1), total - 1])
        images = [render(doc[n]) for n in key_pages]
        pages = str(total)
        if pages_read < total:
            pages += f", of which {pages_read} were transcribed"
        # Leave room for images and the answer; about 2.5 characters per token.
        budget = max(10_000, int((settings.ollama_num_ctx - 20_000) * 2.5))
        summary = self.vision.summarise(filename, fit_text(texts, budget), images, pages, cancelled)

        return {
            **summary,
            "filename": filename,
            "full_text": "\n\n".join(texts),
            "page_count": total,
            "pages_read": pages_read,
            "index_version": INDEX_VERSION,
            "error": None,
        }
