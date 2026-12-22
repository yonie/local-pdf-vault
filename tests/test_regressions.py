"""Regression tests for the 2026 refresh: full_text storage, FTS sync,
vault pruning, watcher deletes and FTS query sanitisation."""

import pymupdf
import pytest

from src.database import DatabaseManager
from src.services.scanner import PDFScanner
from src.services.watcher import FileWatcher, make_change_handler
from src.services.vision import METADATA_SCHEMA


def _doc(**overrides):
    base = {
        'file_hash': 'a' * 64,
        'filename': 'test.pdf',
        'subject': 'Old subject',
        'summary': '',
        'date': '',
        'sender': '',
        'recipient': '',
        'document_type': 'letter',
        'tags': [],
        'full_text': 'oldtoken alpha',
        'error': None,
        'file_path': '/vault/test.pdf',
        'file_size': 100,
        'mtime': 1.0,
    }
    base.update(overrides)
    return base


@pytest.fixture
def db(tmp_path):
    manager = DatabaseManager(str(tmp_path / 'test.db'))
    yield manager
    manager.close()


@pytest.fixture
def vault(tmp_path):
    root = tmp_path / 'vault'
    root.mkdir()
    return root


class TestFtsSync:
    def test_update_replaces_index_terms(self, db):
        db.store_metadata(_doc())
        db.store_metadata(_doc(subject='New subject', full_text='newtoken beta'))

        assert db.search_metadata('oldtoken')['total'] == 0
        assert db.search_metadata('alpha')['total'] == 0
        assert db.search_metadata('newtoken')['total'] == 1
        assert db.search_metadata('beta')['total'] == 1
        # Index is structurally sound
        db._get_connection().execute(
            "INSERT INTO pdf_search(pdf_search) VALUES('integrity-check')"
        ).fetchone()

    def test_delete_removes_index_entry(self, db):
        db.store_metadata(_doc())
        db.delete_metadata('a' * 64)

        assert db.search_metadata('oldtoken')['total'] == 0
        assert db.get_metadata('a' * 64) is None

    def test_quoted_and_punctuation_queries_do_not_error(self, db):
        db.store_metadata(_doc())
        for query in ['"oldtoken"', '""', '"', '!!!', 'alpha "beta']:
            result = db.search_metadata(query)
            assert 'results' in result
        assert db.search_metadata('"oldtoken"')['total'] == 1


class TestPruning:
    def test_delete_missing_files_prunes_only_inside_root(self, db):
        db.store_metadata(_doc(file_hash='1' * 64, file_path='/vault/keep.pdf'))
        db.store_metadata(_doc(file_hash='2' * 64, file_path='/vault/gone.pdf'))
        db.store_metadata(_doc(file_hash='3' * 64, file_path='/other/mounted.pdf'))

        removed = db.delete_missing_files({'/vault/keep.pdf'}, root='/vault')

        assert removed == 1
        assert db.get_metadata('1' * 64) is not None
        assert db.get_metadata('2' * 64) is None
        # Entries from a different mount are not touched
        assert db.get_metadata('3' * 64) is not None

    def test_delete_metadata_by_path(self, db):
        db.store_metadata(_doc(file_hash='4' * 64, file_path='/vault/bypath.pdf'))

        assert db.delete_metadata_by_path('/vault/bypath.pdf') is True
        assert db.get_metadata('4' * 64) is None
        assert db.delete_metadata_by_path('/vault/bypath.pdf') is False


class TestFullTextPipeline:
    def test_process_pdf_keeps_full_text(self, tmp_path, db, monkeypatch):
        pdf_path = tmp_path / 'sample.pdf'
        pdf = pymupdf.open()
        page = pdf.new_page()
        page.insert_text((72, 72), 'Sample document body')
        pdf.save(str(pdf_path))
        pdf.close()

        scanner = PDFScanner(db_manager=db)
        monkeypatch.setattr(
            scanner.vision,
            'analyze_pdf',
            lambda path, images, attempt=0: {
                'filename': 'sample.pdf',
                'subject': 'Vision subject',
                'summary': 'Summary',
                'date': '2026-01-02',
                'sender': 'Sender',
                'recipient': 'Recipient',
                'document_type': 'letter',
                'tags': ['tag'],
                'full_text': 'uniquevisionbodytext',
            },
        )

        result = scanner.process_pdf(str(pdf_path))
        assert result['error'] is None
        assert result['full_text'] == 'uniquevisionbodytext'
        assert db.store_metadata(result) is True

        stored = db.get_metadata(result['file_hash'])
        assert stored['full_text'] == 'uniquevisionbodytext'
        assert db.search_metadata('uniquevisionbodytext')['total'] == 1

    def test_ollama_payload_uses_json_schema(self, monkeypatch):
        from src.services import vision as vision_module

        captured = {}

        class FakeResponse:
            status_code = 200

            @staticmethod
            def json():
                return {'response': '{"subject":"x","summary":"y","date":"","sender":"",'
                                    '"recipient":"","document_type":"letter","tags":[],'
                                    '"full_text":"body","filename":"f.pdf"}'}

        def fake_post(url, json, timeout):
            captured['payload'] = json
            return FakeResponse()

        monkeypatch.setattr(vision_module.requests, 'post', fake_post)
        analyzer = vision_module.VisionAnalyzer()
        analyzer.analyze_pdf('f.pdf', [b'png'])

        assert captured['payload']['format'] == METADATA_SCHEMA
        assert captured['payload']['options']['num_predict'] > 4096


class TestWatcher:
    def test_deleted_file_is_removed_from_index(self, db):
        db.store_metadata(_doc(file_hash='5' * 64, file_path='/vault/gone.pdf'))
        handler = make_change_handler(db)

        handler('/vault/gone.pdf', 'deleted')

        assert db.get_metadata('5' * 64) is None

    def test_diff_emits_deleted(self, tmp_path):
        events = []
        watcher = FileWatcher(lambda path, kind: events.append((path, kind)))
        watcher.snapshot = {'/vault/old.pdf': (10, 1.0)}

        watcher._diff({})

        assert events == [('/vault/old.pdf', 'deleted')]
