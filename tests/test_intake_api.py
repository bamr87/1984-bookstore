"""``/api/v1/scans``: scanning by code, title or photo, the review queue, and what each answers when it is
wrong. Every provider request goes to FakeWeb."""

import io

import pytest

from bookstore.core.models import AuditEvent
from bookstore.intake.models import Scan
from tests.fixtures_intake import fake_providers, media, shop  # noqa: F401


@pytest.fixture
def client(api, fake_providers, library, media):  # noqa: F811
    return api


def barcode_png(isbn: str = "9780141439808") -> bytes:
    zxingcpp = pytest.importorskip("zxingcpp")
    from PIL import Image, ImageOps

    view = memoryview(zxingcpp.create_barcode(isbn, zxingcpp.BarcodeFormat.EAN13).to_image(scale=3))
    image = ImageOps.expand(Image.frombytes("L", (view.shape[1], view.shape[0]), bytes(view)), border=40, fill=255)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def test_the_scans_need_a_staff_account(anon):
    assert anon.get("/api/v1/scans").status_code == 401
    assert anon.post("/api/v1/scans", {"code": "9780141439808"}, format="json").status_code == 401


def test_error_envelope(client):
    bad_code = client.post("/api/v1/scans", {"code": "9780141439809"}, format="json")
    assert bad_code.status_code == 422 and bad_code.json()["error"]["code"] == "scan.not_an_isbn"
    nothing = client.post("/api/v1/scans", {"authors": ["Jane Austen"]}, format="json")
    assert nothing.status_code == 422 and nothing.json()["error"]["message"] == "give a code (ISBN) or a title"
    graded = client.post("/api/v1/scans", {"title": "Emma", "condition": "mint"}, format="json")
    assert graded.status_code == 422 and graded.json()["error"]["details"][0]["field"] == "condition"
    priced = client.post("/api/v1/scans", {"title": "Emma", "price": "lots"}, format="json")
    assert priced.status_code == 422 and priced.json()["error"]["details"][0]["field"] == "price"
    assert client.get("/api/v1/scans/abc").json()["error"]["code"] == "resource.not_found"
    assert client.get("/api/v1/scans/999999999").status_code == 404
    assert client.get("/api/v1/scans?status=lost").status_code == 422
    assert client.get("/api/v1/scans?cursor=abc").json()["error"]["code"] == "request.bad_cursor"


def test_scan_receives_and_shows_on_the_book(client, staff):
    scan = client.post("/api/v1/scans", {"code": "9780141439808", "receive": 2, "price": "4.50", "condition": "Very Good",
                                         "location": "Fiction/British"}, format="json")
    assert scan.status_code == 201
    body = scan.json()
    assert body["status"] == "accepted" and isinstance(body["book_id"], str) and isinstance(body["id"], str)
    assert body["created_at"].endswith("Z") and body["image"] is None
    book = client.get(f"/api/v1/books/{body['book_id']}").json()
    assert book["title"] == "Mansfield Park" and len(book["copies"]) == 2 and book["copies"][0]["price_cents"] == 450
    assert book["copies"][0]["condition"] == "very_good" and book["copies"][0]["location"] == "Fiction/British"
    accepted = AuditEvent.objects.get(kind="scan.accepted")
    assert accepted.actor == staff and accepted.detail["scan_id"] == int(body["id"])


def test_review_flow(client):
    scan = client.post("/api/v1/scans", {"title": "Persuasion"}, format="json").json()
    assert scan["status"] == "review"
    queue = client.get("/api/v1/scans?status=review").json()
    assert [s["id"] for s in queue["items"]] == [scan["id"]] and queue["next_cursor"] is None
    assert client.post(f"/api/v1/scans/{scan['id']}/accept", {"isbn": "123"}, format="json").status_code == 422
    accepted = client.post(f"/api/v1/scans/{scan['id']}/accept", {"title": "Persuasion", "authors": ["Jane Austen"], "receive": 1}, format="json")
    assert accepted.json()["status"] == "accepted"
    again = client.post(f"/api/v1/scans/{scan['id']}/reject", {}, format="json")
    assert again.status_code == 409 and again.json()["error"]["code"] == "intake.conflict"
    assert client.post(f"/api/v1/scans/{scan['id']}/accept", {"candidate": 0}, format="json").status_code == 409


def test_reject_retry_and_accept_best(client, library):
    first = client.post("/api/v1/scans", {"title": "Mansfield Park"}, format="json").json()
    second = client.post("/api/v1/scans", {"title": "Smudge"}, format="json").json()
    rejected = client.post(f"/api/v1/scans/{second['id']}/reject", {"note": "not a book"}, format="json").json()
    assert (rejected["status"], rejected["note"]) == ("rejected", "not a book")
    library.work("Smudge", ["A. Smudger"], "/works/OL77W")
    retried = client.post(f"/api/v1/scans/{second['id']}/retry").json()
    assert retried["status"] == "review" and retried["candidates"][0]["title"] == "Smudge"
    plan = client.post("/api/v1/scans/accept-best", {"min_score": 0.75}, format="json").json()
    assert plan["applied"] is False and [p["scan_id"] for p in plan["items"]] == [first["id"], second["id"]]   # a title alone: 0.80
    assert client.post("/api/v1/scans/accept-best", {"min_score": 0.85}, format="json").json()["items"] == []
    assert client.post("/api/v1/scans/accept-best", {"min_score": 0.2}, format="json").status_code == 422
    done = client.post("/api/v1/scans/accept-best", {"min_score": 0.75, "limit": 1, "apply": True}, format="json").json()
    assert done["applied"] and [p["scan_id"] for p in done["items"]] == [first["id"]]
    assert [client.get(f"/api/v1/scans/{s['id']}").json()["status"] for s in (first, second)] == ["accepted", "review"]


def test_paging_the_queue(client):
    ids = [client.post("/api/v1/scans", {"title": f"Volume {n}", "authors": ["A. Writer"]}, format="json").json()["id"] for n in range(3)]
    first = client.get("/api/v1/scans?limit=2").json()
    assert [s["id"] for s in first["items"]] == ids[:2] and first["next_cursor"] == ids[1]
    rest = client.get(f"/api/v1/scans?limit=2&cursor={first['next_cursor']}").json()
    assert [s["id"] for s in rest["items"]] == ids[2:] and rest["next_cursor"] is None
    assert client.get("/api/v1/scans?source=web&status=review").json()["items"][0]["source"] == "web"


def test_image_scan_keeps_the_photo(client, media):  # noqa: F811
    png = barcode_png()
    photo = io.BytesIO(png)
    photo.name = "back cover.png"
    result = client.post("/api/v1/scans/image", {"image": photo, "receive": "1"}, format="multipart")
    assert result.status_code == 201 and result.json()["isbns"] == ["9780141439808"]
    scan = result.json()["items"][0]
    assert scan["source"] == "image" and scan["image"] == f"/api/v1/scans/{scan['id']}/image"
    stored = Scan.objects.get(id=scan["id"]).image.name
    assert stored.startswith("scans/") and stored.endswith(".png") and "back" not in stored   # a name of the shop's making
    photo = client.get(scan["image"])
    assert photo.status_code == 200 and photo["content-type"] == "image/png" and b"".join(photo.streaming_content) == png


def test_image_scan_refuses_what_it_cannot_read(client, monkeypatch):
    from bookstore.scan import barcode

    pytest.importorskip("zxingcpp")
    text = io.BytesIO(b"hello")
    text.name = "x.txt"
    assert client.post("/api/v1/scans/image", {"image": text}, format="multipart").status_code == 415
    fake = io.BytesIO(b"not a png at all")
    fake.name = "cover.png"
    unreadable = client.post("/api/v1/scans/image", {"image": fake}, format="multipart")
    assert unreadable.status_code == 422 and unreadable.json()["error"]["code"] == "scan.unreadable_image"
    monkeypatch.setattr(barcode, "MAX_IMAGE_BYTES", 100)
    big = io.BytesIO(barcode_png())
    big.name = "cover.png"
    assert client.post("/api/v1/scans/image", {"image": big}, format="multipart").status_code == 413
    assert client.post("/api/v1/scans/image", {}, format="multipart").status_code == 422
    assert not Scan.objects.exists()


def test_an_image_with_no_barcode_keeps_nothing(client, media):  # noqa: F811
    from PIL import Image

    pytest.importorskip("zxingcpp")
    buffer = io.BytesIO()
    Image.new("L", (60, 40), 255).save(buffer, format="JPEG")
    buffer.seek(0)
    buffer.name = "blank.jpg"
    result = client.post("/api/v1/scans/image", {"image": buffer}, format="multipart")
    assert result.status_code == 201 and result.json() == {"isbns": [], "items": []}
    assert not media.exists() or not any(media.rglob("*.jpg"))


def test_a_missing_mirror_is_a_service_that_is_off(client, shop, tmp_path):  # noqa: F811
    shop(openlibrary_mirror=tmp_path / "nowhere.sqlite")
    off = client.post("/api/v1/scans", {"title": "Emma"}, format="json")
    assert off.status_code == 503 and off.json()["error"]["code"] == "mirror.unavailable"
