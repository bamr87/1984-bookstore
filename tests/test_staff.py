"""The staff workbench at /staff/: signed-in staff only, served under a strict CSP with a nonce'd script, and
talking to the API with the session and the CSRF token."""

from __future__ import annotations

import re
from pathlib import Path

from django.contrib.staticfiles import finders
from django.test import Client

STAFF_STATIC = Path(__file__).resolve().parents[1] / "src" / "bookstore" / "staff" / "static" / "staff"


def test_anonymous_people_are_sent_to_sign_in(client):
    response = client.get("/staff/")
    assert response.status_code == 302 and response["Location"] == "/accounts/login/?next=/staff/"


def test_a_customer_is_refused(client, django_user_model):
    customer = django_user_model.objects.create_user("reader@example.com", "a long test password")
    client.force_login(customer)
    assert client.get("/staff/").status_code == 403


def test_staff_get_the_page_with_a_nonced_script_under_the_csp(client, staff):
    client.force_login(staff)
    response = client.get("/staff/")
    assert response.status_code == 200 and response["Content-Type"].startswith("text/html")
    html = response.content.decode()
    policy = response["Content-Security-Policy"]
    nonce = re.search(r"'nonce-([^']+)'", policy).group(1)
    assert f'<script src="/static/staff/app.js" nonce="{nonce}" defer></script>' in html
    assert "<script>" not in html and " style=" not in html and "'unsafe-inline'" not in policy
    assert "default-src 'self'" in policy and "style-src 'self'" in policy and "frame-ancestors 'none'" in policy
    assert "https://covers.openlibrary.org" in policy and "https://*.archive.org" in policy   # where Open Library's covers redirect
    assert response["X-Frame-Options"] == "DENY" and "no-store" in response["Cache-Control"]
    assert response.cookies["csrftoken"].value                                    # the script sends it back on every change
    assert "Signed in as <b>Clerk</b>" in html and 'action="/accounts/logout/"' in html
    for name in ("brand/tokens.css", "brand/marks.css", "brand/favicon.svg", "staff/app.css", "staff/app.js"):
        assert finders.find(name) and f"/static/{name}" in html, name


def test_the_api_takes_the_session_and_wants_the_csrf_token(staff):
    browser = Client(enforce_csrf_checks=True)
    browser.force_login(staff)
    token = browser.get("/staff/").cookies["csrftoken"].value
    assert browser.get("/api/v1/search").status_code == 200
    refused = browser.post("/api/v1/books", {"title": "Emma"}, content_type="application/json")
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "auth.forbidden"
    made = browser.post("/api/v1/books", {"title": "Emma"}, content_type="application/json", HTTP_X_CSRFTOKEN=token)
    assert made.status_code == 201 and made.json()["title"] == "Emma"


def test_signing_out_comes_back_to_the_sign_in_page(client, staff):
    client.force_login(staff)
    form = re.search(r'<form class="who" method="post" action="([^"]+)">(.*?)</form>', client.get("/staff/").content.decode(), re.S)
    next_page = re.search(r'name="next" value="([^"]+)"', form.group(2)).group(1)
    signed_out = client.post(form.group(1), {"next": next_page})
    assert signed_out.status_code == 302 and signed_out["Location"] == "/accounts/login/"
    assert client.get("/staff/").status_code == 302


def test_the_sign_in_page_wears_the_brand(client):
    html = client.get("/accounts/login/").content.decode()
    assert 'class="wordmark"' in html and "Back from the memory hole." in html and "/static/brand/marks.css" in html


def test_the_script_builds_the_page_from_text_and_sends_the_token():
    script = (STAFF_STATIC / "app.js").read_text(encoding="utf-8")
    assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\(|new Function", script)
    assert '"X-CSRFToken"' in script and 'cookie("csrftoken")' in script
    assert script.count("fetch(") == 1                                             # one door to the API, which adds the token
