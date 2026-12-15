"""The platform: settings, operations endpoints, authentication, the error envelope, the headers every
response carries, and the API's conventions."""

import json
import logging

import pytest
from django.test import Client

from bookstore import __version__
from bookstore.accounts.models import ApiKey
from bookstore.conf import ConfigError, load_settings
from bookstore.core.logs import JsonFormatter, redact


def test_settings_defaults_and_production_requirements():
    s = load_settings({})
    assert s.app_env == "development" and s.debug and s.base_price_cents == 1984 and s.providers == ("openlibrary", "googlebooks")
    with pytest.raises(ConfigError, match="BOOKSTORE_SECRET_KEY.*BOOKSTORE_ALLOWED_HOSTS.*BOOKSTORE_SITE_URL.*DATABASE_URL"):
        load_settings({"APP_ENV": "production"})
    good = {"APP_ENV": "production", "BOOKSTORE_SECRET_KEY": "x" * 50, "BOOKSTORE_ALLOWED_HOSTS": "shop.example.com",
            "BOOKSTORE_SITE_URL": "https://shop.example.com", "DATABASE_URL": "postgres://u:p@db/bookstore"}
    prod = load_settings(good)
    assert prod.production and not prod.debug and prod.log_format == "json" and prod.allowed_hosts == ("shop.example.com",)
    with pytest.raises(ConfigError, match="40 characters"):
        load_settings({**good, "BOOKSTORE_SECRET_KEY": "short"})
    with pytest.raises(ConfigError, match="https"):
        load_settings({**good, "BOOKSTORE_SITE_URL": "http://shop.example.com"})
    with pytest.raises(ConfigError, match="APP_ENV"):
        load_settings({"APP_ENV": "staging"})
    with pytest.raises(ConfigError, match="unknown providers"):
        load_settings({"BOOKSTORE_PROVIDERS": "amazon"})


def test_health_ready_and_version():
    client = Client()
    assert client.get("/healthz").json() == {"status": "ok"}
    ready = client.get("/readyz")
    assert ready.status_code == 200 and ready.json() == {"status": "ok", "checks": {"db": "ok", "migrations": "ok", "cache": "ok"}}
    version = client.get("/version").json()
    assert version["name"] == "1984-bookstore" and version["version"] == __version__


def test_every_response_has_a_request_id_and_version():
    response = Client().get("/healthz", HTTP_X_REQUEST_ID="abc-123")
    assert response["X-Request-Id"] == "abc-123" and response["X-App-Version"] == __version__
    assert len(Client().get("/healthz", HTTP_X_REQUEST_ID="bad id with spaces")["X-Request-Id"]) == 32


def test_the_api_needs_a_staff_account(anon, django_user_model):
    response = anon.get("/api/v1/books")
    body = response.json()
    assert response.status_code == 401 and body["error"]["code"] == "auth.required" and body["error"]["request_id"]
    customer = django_user_model.objects.create_user("reader@example.com", "a long test password")
    anon.force_authenticate(customer)
    assert anon.get("/api/v1/books").json()["error"]["code"] == "auth.forbidden"


def test_api_keys(anon, staff):
    key, text = ApiKey.issue(staff, "ocrmd")
    assert text.startswith(f"bk_{key.prefix}_") and key.digest != text
    assert anon.get("/api/v1/books", HTTP_AUTHORIZATION=f"Bearer {text}").status_code == 200
    assert anon.get("/api/v1/books", HTTP_X_API_KEY=text).status_code == 200
    assert anon.get("/api/v1/books", HTTP_X_API_KEY=text[:-2] + "xx").json()["error"]["code"] == "auth.invalid_token"
    assert anon.get("/api/v1/books", HTTP_X_API_KEY="not-a-key").status_code == 401
    key.revoked_at = key.created_at
    key.save()
    assert anon.get("/api/v1/books", HTTP_X_API_KEY=text).status_code == 401
    assert redact(f"key {text} used") == "key [redacted] used"


def test_api_keys_survive_a_secret_key_rotation_while_the_old_key_is_a_fallback(anon, staff, settings):
    _key, text = ApiKey.issue(staff, "mcp")
    old = settings.SECRET_KEY
    settings.SECRET_KEY = "a-new-secret-key-" + "x" * 40
    assert anon.get("/api/v1/books", HTTP_X_API_KEY=text).status_code == 401
    settings.SECRET_KEY_FALLBACKS = [old]
    assert anon.get("/api/v1/books", HTTP_X_API_KEY=text).status_code == 200


def test_the_error_envelope(api):
    missing = api.get("/api/v1/books/999999").json()["error"]
    assert missing["code"] == "resource.not_found" and missing["status"] == 404 and missing["details"] == []
    invalid = api.post("/api/v1/books", {"title": "", "published_year": 99}, format="json").json()["error"]
    assert invalid["code"] == "request.invalid" and {d["field"] for d in invalid["details"]} == {"title", "published_year"}
    book = api.post("/api/v1/books", {"title": "Emma", "isbn": "0141439580"}, format="json").json()
    clash = api.post("/api/v1/books", {"title": "Emma", "isbn": "9780141439587"}, format="json")
    assert clash.status_code == 409 and clash.json()["error"]["code"] == "catalog.conflict"
    assert api.get("/api/v1/books?cursor=abc").json()["error"]["code"] == "request.bad_cursor"
    assert book["id"] == str(int(book["id"]))   # ids are strings


def test_books_and_copies_over_the_api(api):
    book = api.post("/api/v1/books", {"title": "The Waves", "authors": ["Virginia Woolf"], "published_year": 1931}, format="json").json()
    received = api.post(f"/api/v1/books/{book['id']}/copies", {"quantity": 2, "price": "12.50", "location": "Fiction", "first_edition": True},
                        format="json")
    assert received.status_code == 201
    a, b = received.json()["items"]
    assert a["price_cents"] == 1250 and a["first_edition"] and a["location"] == "Fiction" and a["book_id"] == book["id"]
    assert api.patch(f"/api/v1/copies/{a['sku']}", {"price": "15", "signed": True}, format="json").json()["signed"]
    sold = api.post(f"/api/v1/copies/{a['sku']}/sell", {}, format="json").json()
    assert sold["status"] == "sold"
    detail = api.get(f"/api/v1/books/{book['id']}").json()
    assert detail["stock"] == {"in_stock": 1, "reserved": 0, "sold": 1, "withdrawn": 0} and len(detail["copies"]) == 2
    assert api.post(f"/api/v1/copies/{a['sku']}/sell", {}, format="json").json()["error"]["code"] == "inventory.conflict"
    first = api.get("/api/v1/copies?limit=1").json()
    assert len(first["items"]) == 1 and first["next_cursor"] == first["items"][0]["id"]
    events = api.get("/api/v1/events").json()["items"]
    sold = next(e for e in events if e["kind"] == "copy.sold")
    assert sold["actor"] == "clerk@example.com" and sold["order_id"] and {"order.placed", "order.fulfilled"} <= {e["kind"] for e in events}
    assert api.post(f"/api/v1/copies/{b['sku']}/withdraw", {"reason": "torn"}, format="json").json()["status"] == "withdrawn"


def test_html_gets_a_strict_content_security_policy(client):
    response = client.get("/accounts/login/")
    policy = response["Content-Security-Policy"]
    assert "script-src 'self'" in policy and "frame-ancestors 'none'" in policy and "'unsafe-inline'" not in policy
    assert response["X-Content-Type-Options"] == "nosniff" and response["Referrer-Policy"] == "strict-origin-when-cross-origin"


def test_json_logs_carry_the_fleet_fields_and_redact_tokens():
    record = logging.makeLogRecord({"msg": "calling with sk-ant-abc123 and ghp_" + "a" * 30, "levelname": "INFO", "name": "bookstore.x"})
    entry = json.loads(JsonFormatter().format(record))
    assert entry["app"] == "1984-bookstore" and entry["version"] == __version__ and "sk-ant" not in entry["msg"] and "ghp_" not in entry["msg"]
    assert set(entry) >= {"ts", "level", "msg", "logger", "request_id", "app", "version"}


def test_env_example_lists_every_setting():
    """UPS-OPS-03: .env.example is complete: every variable bookstore.conf reads is in it."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    read = set(re.findall(r'env(?:\.get)?\(\s*"([A-Z][A-Z_0-9]+)"', (root / "src/bookstore/conf.py").read_text()))
    listed = set(re.findall(r"^([A-Z][A-Z_0-9]+)=", (root / ".env.example").read_text(), re.M))
    assert read - listed - {"NEO4J_PASSWORD"} == set()   # NEO4J_PASSWORD: an alias of BOOKSTORE_NEO4J_PASSWORD
