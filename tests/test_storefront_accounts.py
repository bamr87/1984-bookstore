"""Accounts on allauth: customers sign up by email and verify it before they can sign in; staff sign in at the
same door (their address counts as verified) and, with BOOKSTORE_STAFF_MFA, must set up an authenticator
before the workbench, the admin or the API by session; a customer's account page shows only their orders."""

# ruff: noqa: F811 - the fixtures imported below are named again by the tests that use them
from __future__ import annotations

import re

from allauth.account.models import EmailAddress
from allauth.mfa.models import Authenticator
from django.test import Client

from bookstore.sales import services as sales
from bookstore.sales.models import Order

from .fixtures_storefront import store  # noqa: F401


def test_staff_sign_in_through_allauth_and_land_on_the_workbench(staff):
    browser = Client()
    response = browser.post("/accounts/login/", {"login": "clerk@example.com", "password": "a long test password"})
    assert response.status_code == 302 and response["Location"] == "/staff/"
    assert browser.get("/staff/").status_code == 200
    assert EmailAddress.objects.get(user=staff).verified                            # made by the owner, so verified


def test_customers_sign_up_and_must_verify_their_address(mailoutbox, django_user_model):
    browser = Client()
    response = browser.post("/accounts/signup/", {"email": "reader@example.com", "password1": "a long reader password",
                                                  "password2": "a long reader password"})
    assert response.status_code == 302 and "confirm-email" in response["Location"]
    user = django_user_model.objects.get(email="reader@example.com")
    assert not user.is_staff and not EmailAddress.objects.get(user=user).verified
    (mail,) = mailoutbox
    link = re.search(r"https?://\S+/accounts/confirm-email/\S+/", mail.body).group(0)
    assert browser.get("/account/").status_code == 302                              # not signed in until the address is confirmed
    signed_out = Client()
    refused = signed_out.post("/accounts/login/", {"login": "reader@example.com", "password": "a long reader password"})
    assert refused.status_code == 302 and "confirm-email" in refused["Location"]
    path = link.split("://", 1)[1].split("/", 1)[1]
    assert browser.post(f"/{path}").status_code == 302
    assert EmailAddress.objects.get(user=user).verified
    assert Client().post("/accounts/login/", {"login": "reader@example.com", "password": "a long reader password"})["Location"] == "/account/"


def test_staff_without_an_authenticator_are_sent_to_set_one_up(client, staff, settings):
    client.force_login(staff)
    assert client.get("/staff/").status_code == 200                                 # off in development and test
    settings.SHOP = settings.SHOP.override(staff_mfa=True)
    for path in ("/staff/", "/staff/till/", "/admin/"):
        response = client.get(path)
        assert response.status_code == 302 and response["Location"].startswith("/accounts/2fa/totp/activate/?next="), path
    api = client.get("/api/v1/books")
    assert api.status_code == 403 and api.json()["error"]["code"] == "auth.mfa_required"
    first = client.get("/accounts/2fa/totp/activate/")                            # allauth asks for the password again first
    assert first.status_code == 302 and first["Location"].startswith("/accounts/reauthenticate/")
    assert b'class="wordmark"' in client.get(first["Location"]).content
    client.post(first["Location"], {"password": "a long test password"})
    setup = client.get("/accounts/2fa/totp/activate/")
    assert setup.status_code == 200 and b"data:image/svg+xml;base64," in setup.content and b'class="wordmark"' in setup.content
    Authenticator.objects.create(user=staff, type=Authenticator.Type.TOTP, data={"secret": "JBSWY3DPEHPK3PXP"})
    assert client.get("/staff/").status_code == 200 and client.get("/api/v1/books").status_code == 200
    assert client.get("/").status_code == 200                                       # the store is not guarded


def test_customers_are_not_asked_for_an_authenticator(client, settings, django_user_model):
    settings.SHOP = settings.SHOP.override(staff_mfa=True)
    client.force_login(django_user_model.objects.create_user("reader@example.com", "a long test password"))
    assert client.get("/account/").status_code == 200


def test_the_admin_signs_in_at_the_one_door(client):
    response = client.get("/admin/")
    assert response.status_code == 302
    login = client.get(response["Location"], follow=False)
    assert login.status_code == 302 and login["Location"].startswith("/accounts/login/?next=")


def test_an_account_shows_only_its_own_orders(client, store, django_user_model):
    ada = django_user_model.objects.create_user("ada@example.com", "a long test password")
    EmailAddress.objects.create(user=ada, email="ada@example.com", verified=True, primary=True)
    mine = sales.quick_sale(store["a"])
    theirs = sales.quick_sale(store["b"])
    Order.objects.filter(id=mine.id).update(email="ADA@example.com")
    Order.objects.filter(id=theirs.id).update(email="bob@example.com")
    unpaid = sales.open_order("web", email="ada@example.com")                        # a checkout never paid: not listed
    client.force_login(ada)
    html = client.get("/account/").content.decode()
    assert mine.number in html and theirs.number not in html and unpaid.number not in html
    assert "/orders/" in html and "Two-factor authentication" in html
    EmailAddress.objects.filter(user=ada).update(verified=False)                     # an address not yet confirmed proves nothing
    assert mine.number not in client.get("/account/").content.decode()


def test_signing_out_from_the_store(client, staff):
    client.force_login(staff)
    html = client.get("/account/").content.decode()
    assert 'action="/accounts/logout/"' in html
    assert client.post("/accounts/logout/").status_code == 302 and client.get("/account/").status_code == 302
