import pytest

import src.web as web


@pytest.fixture
def client(db, monkeypatch):
    app = web.create_app(start_indexer=False)
    monkeypatch.setattr(web, "db", db)
    return app.test_client()


@pytest.mark.parametrize("url", ["/api/search?sort_order=x", "/api/search?limit=abc",
                                 "/api/documents?sort_order=,(select+1)", "/api/documents?limit=-1"])
def test_bad_parameters(client, url):
    assert client.get(url).status_code == 400


def test_other_sites_cannot_control_the_vault(client):
    url = "/api/admin/watch/stop"
    assert client.post(url, headers={"Origin": "http://evil.example"}).status_code == 403
    assert client.post(url, headers={"Origin": "null"}).status_code == 403
    assert client.post(url, headers={"Origin": "http://localhost"}).status_code == 200
    assert client.post(url).status_code == 200


def test_files_outside_the_vault_are_not_served(client, db, document, tmp_path):
    outside = tmp_path / "secret.pdf"
    outside.write_bytes(b"%PDF")
    db.store_metadata(document(file_path=str(outside)))
    assert client.get("/api/pdf/" + "a" * 64).status_code == 403


def test_indexing_controls(client, db, document):
    assert client.post("/api/admin/index/stop").status_code == 400
    assert client.post("/api/admin/index", json={}).get_json()["success"]
    assert client.post("/api/admin/index", json={}).status_code == 409
    assert client.post("/api/admin/index/stop").status_code == 200
    db.record_failure("a" * 64, "a.pdf", "/vault/a.pdf", 1, 1.0, "broken")
    assert client.get("/api/admin/failures").get_json()["failures"][0]["error"] == "broken"
    assert client.post("/api/admin/reindex/" + "a" * 64).status_code == 200
    assert client.post("/api/admin/reindex/" + "b" * 64).status_code == 404


def test_export_and_unknown_page(client, db, document):
    db.store_metadata(document(tags=["x", "y"]))
    assert b"x;y" in client.get("/api/export?format=csv").data
    assert client.get("/nope").status_code == 404
