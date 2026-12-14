import io

import pytest
from fastapi.testclient import TestClient

from bookstore.api import create_app


@pytest.fixture
def client(conn, settings, library, lookup):
    with TestClient(create_app(settings, conn=conn, lookup=lookup)) as test_client:
        yield test_client


def test_ops_endpoints_and_headers(client):
    health = client.get("/healthz", headers={"X-Request-Id": "abc123"})
    assert health.json() == {"status": "ok"}
    assert health.headers["x-request-id"] == "abc123" and health.headers["x-app-version"]
    assert client.get("/readyz").json()["checks"]["db"] == "ok"
    assert client.get("/version").json()["name"] == "1984-bookstore"
    page = client.get("/")
    assert page.status_code == 200 and "default-src 'self'" in page.headers["content-security-policy"]
    assert page.headers["x-frame-options"] == "DENY"
    assert client.get("/static/app.js").status_code == 200


def test_error_envelope(client):
    missing = client.get("/api/v1/books/999")
    assert missing.status_code == 404
    error = missing.json()["error"]
    assert error["code"] == "resource.not_found" and error["status"] == 404 and error["request_id"]
    invalid = client.post("/api/v1/books", json={"title": ""})
    assert invalid.status_code == 422 and invalid.json()["error"]["details"][0]["field"] == "title"
    bad_code = client.post("/api/v1/scans", json={"code": "9780141439809"})
    assert bad_code.status_code == 422 and bad_code.json()["error"]["code"] == "scan.not_an_isbn"
    assert client.get("/api/v1/nowhere").json()["error"]["code"] == "resource.not_found"


def test_scan_sell_and_report(client):
    scan = client.post("/api/v1/scans", json={"code": "9780141439808", "receive": 2, "price": "4.50", "location": "Fiction/British"})
    assert scan.status_code == 201
    body = scan.json()
    assert body["status"] == "accepted" and isinstance(body["book_id"], str)
    book = client.get(f"/api/v1/books/{body['book_id']}").json()
    assert book["title"] == "Mansfield Park" and len(book["copies"]) == 2 and book["copies"][0]["price_cents"] == 450
    sku = book["copies"][0]["sku"]
    assert client.post(f"/api/v1/copies/{sku}/sell", json={}).json()["status"] == "sold"
    assert client.post(f"/api/v1/copies/{sku}/sell", json={}).status_code == 409
    assert client.patch(f"/api/v1/copies/{book['copies'][1]['sku']}", json={"price": "5", "location": "Front Table"}).json()["location"] == "Front Table"
    summary = client.get("/api/v1/analytics/summary").json()
    assert summary["sales"]["revenue_cents"] == 450 and summary["copies"]["in_stock"] == 1
    assert client.get("/api/v1/analytics/breakdown?by=location").json()["items"][0]["key"] == "Front Table"
    assert client.get("/api/v1/analytics/breakdown?by=colour").status_code == 422
    csv = client.get("/api/v1/exports/copies.csv")
    assert csv.headers["content-type"].startswith("text/csv") and sku in csv.text


def test_review_flow(client):
    scan = client.post("/api/v1/scans", json={"title": "Persuasion"}).json()
    assert scan["status"] == "review"
    queue = client.get("/api/v1/scans?status=review").json()
    assert [s["id"] for s in queue["items"]] == [scan["id"]] and queue["next_cursor"] is None
    accepted = client.post(f"/api/v1/scans/{scan['id']}/accept", json={"title": "Persuasion", "authors": ["Jane Austen"], "receive": 1})
    assert accepted.json()["status"] == "accepted"
    assert client.post(f"/api/v1/scans/{scan['id']}/reject", json={}).status_code == 409


def test_books_search_and_pagination(client):
    ids = [client.post("/api/v1/books", json={"title": f"Volume {n}", "authors": ["A. Writer"]}).json()["id"] for n in range(5)]
    first = client.get("/api/v1/books?limit=2").json()
    assert [b["id"] for b in first["items"]] == ids[:2] and first["next_cursor"] == ids[1]
    rest = client.get(f"/api/v1/books?limit=10&cursor={first['next_cursor']}").json()
    assert [b["id"] for b in rest["items"]] == ids[2:] and rest["next_cursor"] is None
    hits = client.get("/api/v1/search?q=volume&limit=3").json()
    assert hits["total"] == 5 and len(hits["items"]) == 3 and hits["next_cursor"] == "3"
    assert len(client.get("/api/v1/search?q=volume&limit=3&cursor=3").json()["items"]) == 2
    patched = client.patch(f"/api/v1/books/{ids[0]}", json={"title": "Volume Zero", "isbn": "0141439807"}).json()
    assert patched["isbn13"] == "9780141439808"
    assert client.post(f"/api/v1/books/{ids[1]}/tags", json={"tags": ["Signed"]}).json() == {"tags": ["signed"]}
    assert client.post("/api/v1/collections", json={"name": "Shelf picks"}).status_code == 201
    assert len(client.post("/api/v1/collections/Shelf picks/books", json={"book_ids": ids[:2]}).json()["books"]) == 2
    assert client.delete(f"/api/v1/books/{ids[4]}").status_code == 204


def test_image_scan(client):
    zxingcpp = pytest.importorskip("zxingcpp")
    from PIL import Image, ImageOps

    view = memoryview(zxingcpp.create_barcode("9780141439808", zxingcpp.BarcodeFormat.EAN13).to_image(scale=3))
    image = ImageOps.expand(Image.frombytes("L", (view.shape[1], view.shape[0]), bytes(view)), border=40, fill=255)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    result = client.post("/api/v1/scans/image", files={"image": ("cover.png", buffer.getvalue(), "image/png")}, data={"receive": "1"})
    assert result.status_code == 201 and result.json()["isbns"] == ["9780141439808"]
    assert client.post("/api/v1/scans/image", files={"image": ("x.txt", b"hello", "text/plain")}).status_code == 415


def test_concurrent_requests_share_the_database_lock(conn, settings, library, lookup):
    """FastAPI enters and leaves a sync dependency in separate thread-pool calls, which may run on
    different threads: the database lock must be releasable from any thread, or a request fails and
    the lock stays held by a thread that never comes back for it."""
    import asyncio

    import httpx

    app = create_app(settings, conn=conn, lookup=lookup)

    async def burst() -> list[int]:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            calls = [http.get("/api/v1/books") for _ in range(60)] + [http.get("/api/v1/analytics/summary") for _ in range(20)]
            responses = await asyncio.wait_for(asyncio.gather(*calls), timeout=20)
        return [r.status_code for r in responses]

    assert set(asyncio.run(burst())) == {200}


def test_concurrent_requests_do_not_wedge_the_database_lock(client):
    """FastAPI may run a sync dependency's setup and teardown on different threads: a thread-owned lock
    (RLock) then fails to release and blocks every later request. A browser fires several at once."""
    from concurrent.futures import ThreadPoolExecutor

    paths = ["/api/v1/search?q=austen", "/api/v1/browse", "/api/v1/analytics/summary", "/api/v1/tags", "/api/v1/scans?status=review"] * 8
    with ThreadPoolExecutor(max_workers=8) as pool:
        codes = list(pool.map(lambda p: client.get(p).status_code, paths))
    assert codes == [200] * len(paths)
    assert client.get("/api/v1/browse").status_code == 200
