import json

import pytest
import requests

from src.services import vision
from src.services.scanner import PDFScanner, fit_text, select_pages
from src.services.vision import (
    AnalysisError,
    Cancelled,
    OllamaUnavailable,
    VisionAnalyzer,
    drop_repeats,
    parse_summary,
)

SUMMARY = {"subject": "Factuur zonnepanelen", "summary": "Een factuur voor acht zonnepanelen.",
           "date": "2026-03-03", "sender": "Sunny Energy", "recipient": "J. Jansen",
           "document_type": "invoice", "tags": ["zon", "zon", " factuur "]}


class FakeResponse:
    def __init__(self, text="", reason="stop", status=200, finish=True):
        self.status_code, self.text, self.closed = status, text, False
        chunks = [{"response": part} for part in (text[:5], text[5:])]
        if finish:
            chunks.append({"response": "", "done": True, "done_reason": reason})
        self.lines = [json.dumps(c).encode() for c in chunks]

    def iter_lines(self):
        yield from self.lines

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True


@pytest.fixture
def ollama(monkeypatch):
    """Queue replies for the model; collects the requests made."""
    class Ollama:
        replies, calls = [], []
    Ollama.replies, Ollama.calls = [], []

    def post(url, json, stream, timeout):
        Ollama.calls.append(json)
        reply = Ollama.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply
    monkeypatch.setattr(vision.requests, "post", post)
    return Ollama


def test_page_is_requested_as_plain_text_without_thinking(ollama):
    ollama.replies = [FakeResponse("Page text")]
    assert VisionAnalyzer().transcribe_page(b"png", 1, 1) == "Page text"
    assert ollama.calls[0]["think"] is False
    assert "format" not in ollama.calls[0]


def test_empty_answer_is_retried(ollama):
    ollama.replies = [FakeResponse(""), FakeResponse("Page text")]
    assert VisionAnalyzer().transcribe_page(b"png", 1, 1) == "Page text"


def test_cut_off_page_is_kept_and_marked(ollama):
    ollama.replies = [FakeResponse("Start " + "x " * 50, "length") for _ in range(3)]
    text = VisionAnalyzer().transcribe_page(b"png", 1, 1)
    assert text.startswith("Start x") and "incomplete" in text and len(text) < 80


def test_unreadable_page_fails(ollama):
    ollama.replies = [FakeResponse("") for _ in range(3)]
    with pytest.raises(AnalysisError, match="Page 2"):
        VisionAnalyzer().transcribe_page(b"png", 2, 3)


def test_broken_stream_is_retried(ollama):
    ollama.replies = [FakeResponse("half", finish=False), FakeResponse("whole")]
    assert VisionAnalyzer().transcribe_page(b"png", 1, 1) == "whole"


@pytest.mark.parametrize("reply", [requests.ConnectionError(), requests.ReadTimeout(),
                                   FakeResponse(status=404)])
def test_server_trouble_is_not_blamed_on_the_document(ollama, reply):
    ollama.replies = [reply]
    with pytest.raises(OllamaUnavailable):
        VisionAnalyzer().transcribe_page(b"png", 1, 1)


def test_cancel_closes_the_stream(ollama):
    reply = FakeResponse("text")
    ollama.replies = [reply]
    with pytest.raises(Cancelled):
        VisionAnalyzer().transcribe_page(b"png", 1, 1, cancelled=lambda: True)
    assert reply.closed


def test_summary_retries_bad_json(ollama):
    ollama.replies = [FakeResponse('{"subject": "Fac', "length"), FakeResponse("nonsense"),
                      FakeResponse(json.dumps(SUMMARY))]
    result = VisionAnalyzer().summarise("f.pdf", "text with {braces}", [], "1")
    assert result["subject"] == "Factuur zonnepanelen"
    assert "text with {braces}" in ollama.calls[0]["prompt"]


def test_parse_summary_cleans_values():
    result = parse_summary(json.dumps({**SUMMARY, "date": "maart 2026", "document_type": "Factuur"}))
    assert (result["date"], result["document_type"]) == ("", "other")
    assert result["tags"] == ["zon", "factuur"]


@pytest.mark.parametrize("change", [{"summary": ""}, {"subject": None}])
def test_parse_summary_refuses_empty_results(change):
    with pytest.raises(AnalysisError):
        parse_summary(json.dumps({**SUMMARY, **change}))


def test_drop_repeats_leaves_normal_text():
    table = "\n".join(f"Row {i} | {i * 3}" for i in range(50))
    assert drop_repeats(table) == table
    assert drop_repeats("Intro. " + "la la. " * 100).startswith("Intro. la")


def test_select_pages():
    assert select_pages(5, 100) == [0, 1, 2, 3, 4]
    assert select_pages(500, 0) == list(range(500))
    assert select_pages(500, 10) == [0, 1, 2, 3, 4, 5, 6, 7, 498, 499]


def test_fit_text_keeps_every_page():
    pages = ["short", "a" * 1000, "b" * 1000]
    assert fit_text(pages, 5000) == "\n\n".join(pages)
    fitted = fit_text(pages, 505)
    assert "short" in fitted and "a" * 250 in fitted and "b" * 250 in fitted
    assert len(fitted) < 550


class FakeVision:
    def __init__(self):
        self.pages, self.summary_input = [], None

    def check(self):
        pass

    def transcribe_page(self, image, page, total, cancelled):
        self.pages.append(page)
        return f"text of page {page}"

    def summarise(self, filename, text, images, pages, cancelled):
        self.summary_input = (text, len(images), pages)
        return dict(SUMMARY)


def test_every_page_is_read_by_vision(make_pdf):
    fake = FakeVision()
    result = PDFScanner(fake).read(str(make_pdf("doc.pdf", pages=9)))
    assert fake.pages == list(range(1, 10))
    assert all(f"text of page {n}" in result["full_text"] for n in range(1, 10))
    assert "text of page 5" in fake.summary_input[0]
    assert fake.summary_input[1] == 3
    assert (result["page_count"], result["pages_read"]) == (9, 9)


def test_skipped_pages_are_stated(make_pdf, monkeypatch):
    monkeypatch.setattr(vision.settings, "max_pages", 5)
    result = PDFScanner(FakeVision()).read(str(make_pdf("doc.pdf", pages=9)))
    assert "[Pages 5 to 8 were not read]" in result["full_text"]
    assert (result["page_count"], result["pages_read"]) == (9, 5)


def test_broken_and_protected_files(vault, make_pdf):
    import pymupdf
    broken = vault / "broken.pdf"
    broken.write_bytes(b"not a pdf")
    with pytest.raises(AnalysisError):
        PDFScanner(FakeVision()).read(str(broken))
    locked = vault / "locked.pdf"
    doc = pymupdf.open(str(make_pdf("open.pdf")))
    doc.save(str(locked), encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="x", owner_pw="y")
    doc.close()
    with pytest.raises(AnalysisError, match="password"):
        PDFScanner(FakeVision()).read(str(locked))
