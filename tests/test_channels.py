"""Sales channels, listings: each channel lists a copy in the shape its API wants and ends it when the copy
leaves the shop; a sale at the till ends it everywhere; a failed end is recorded and finished by the
reconcile run, which also ends stray listings; the feeds' formats; the settings; the API and who may use it."""

import logging
import xml.etree.ElementTree as ET

import pytest
from django.core.management import call_command
from django.test import override_settings

from bookstore.channels import services
from bookstore.channels.models import ChannelSync, Listing
from bookstore.conf import ConfigError, current, load_settings
from bookstore.core.logs import JsonFormatter
from bookstore.inventory import services as inventory
from bookstore.inventory.models import Copy
from bookstore.sales import services as sales

pytest_plugins = ["tests.fixtures_channels"]   # the channels and stock fixtures

pytest.register_assert_rewrite("tests.fixtures_channels")   # its fakes' asserts report like a test's
from tests.fixtures_channels import EBAY_TOKEN, LOCATION  # noqa: E402 - after the rewrite is registered


def listing(sku: str, channel: str) -> Listing:
    return Listing.objects.get(copy__sku=sku, channel=channel)


# -- settings --------------------------------------------------------------------------------------
def test_a_channel_is_on_only_when_all_its_settings_are_set():
    s = load_settings({})
    assert s.enabled_channels == () and "BOOKSTORE_ABEBOOKS_API_KEY" in s.channel_missing("abebooks")
    partial = load_settings({"BOOKSTORE_SHOPIFY_STORE_DOMAIN": "https://The-Shop.myshopify.com/", "BOOKSTORE_SHOPIFY_LOCATION_ID": "77"})
    assert partial.shopify_store_domain == "the-shop.myshopify.com" and partial.shopify_location_id == "gid://shopify/Location/77"
    assert not partial.shopify_enabled and partial.channel_missing("shopify") == ["BOOKSTORE_SHOPIFY_ADMIN_TOKEN (or BOOKSTORE_SHOPIFY_CLIENT_ID and _SECRET)"]
    on = load_settings({"BOOKSTORE_SHOPIFY_STORE_DOMAIN": "the-shop.myshopify.com", "BOOKSTORE_SHOPIFY_LOCATION_ID": "77",
                        "BOOKSTORE_SHOPIFY_CLIENT_ID": "id", "BOOKSTORE_SHOPIFY_CLIENT_SECRET": "secret",
                        "BOOKSTORE_ABEBOOKS_USERNAME": "u", "BOOKSTORE_ABEBOOKS_API_KEY": "k"})
    assert on.enabled_channels == ("shopify", "abebooks") and on.shopify_webhook_secret == "secret"
    paused = load_settings({"BOOKSTORE_ABEBOOKS_USERNAME": "u", "BOOKSTORE_ABEBOOKS_API_KEY": "k", "BOOKSTORE_CHANNELS_PAUSED": "abebooks"})
    assert paused.enabled_channels == ()
    with pytest.raises(ConfigError, match="myshopify.com"):
        load_settings({"BOOKSTORE_SHOPIFY_STORE_DOMAIN": "books.example.com"})
    with pytest.raises(ConfigError, match="32 to 80"):
        load_settings({"BOOKSTORE_EBAY_VERIFICATION_TOKEN": "short"})
    with pytest.raises(ConfigError, match="sandbox, production"):
        load_settings({"BOOKSTORE_EBAY_ENV": "staging"})
    with pytest.raises(ConfigError, match="unknown channels"):
        load_settings({"BOOKSTORE_CHANNELS_PAUSED": "amazon"})
    assert load_settings({"BOOKSTORE_BIBLIO_PROTOCOL": "SFTP"}).biblio_protocol == "sftp"


def test_ebay_tokens_are_redacted_whole_in_logs():
    record = logging.makeLogRecord({"msg": f"token {EBAY_TOKEN} end", "levelname": "INFO", "name": "bookstore.channels"})
    assert "Ul4x" not in JsonFormatter().format(record) and "def==" not in JsonFormatter().format(record)


# -- listing on each channel -----------------------------------------------------------------------
def test_shopify_gets_one_product_per_copy_upserted_by_its_sku(channels, stock):
    sku = stock["a"]["sku"]
    assert services.sync_copy(stock["a"]["id"], ["shopify"]) == {"shopify": "listed"}
    sent = channels.shopify.ops("productSet")[0]
    data, variant = sent["input"], sent["input"]["variants"][0]
    assert sent["identifier"] == {"handle": sku.lower()} and data["handle"] == sku.lower() and data["status"] == "ACTIVE"
    assert data["title"].startswith("Nineteen Eighty-Four by George Orwell (Signet Classic, 1961) Paperback")
    assert variant["sku"] == sku and variant["price"] == "12.50" and variant["inventoryPolicy"] == "DENY"
    assert variant["inventoryQuantities"] == [{"locationId": LOCATION, "name": "available", "quantity": 1}]
    assert variant["optionValues"] == [{"optionName": "Title", "name": "Default Title"}] and data["productOptions"][0]["name"] == "Title"
    assert "Condition: Very good" in data["descriptionHtml"] and "Light wear; name on endpaper" in data["descriptionHtml"]
    assert data["files"][0]["originalSource"].startswith("https://covers.openlibrary.org/") and "1984-bookstore" in data["tags"]
    found = listing(sku, "shopify")
    assert found.status == "active" and found.external_id == "gid://shopify/Product/1" and found.price_cents == 1250
    assert services.sync_copy(stock["a"]["id"], ["shopify"]) == {"shopify": "unchanged"} and len(channels.shopify.ops("productSet")) == 1
    inventory.set_price(sku, 1100)
    assert services.sync_copy(stock["a"]["id"], ["shopify"]) == {"shopify": "updated"}
    again = channels.shopify.ops("productSet")[1]["input"]
    assert again["variants"][0]["price"] == "11.00" and "files" not in again     # the picture is sent once


def test_ebay_gets_an_inventory_item_and_a_published_offer(channels, stock):
    sku = stock["b"]["sku"]
    assert services.sync_copy(stock["b"]["id"], ["ebay"]) == {"ebay": "listed"}
    item = channels.ebay.items[sku]
    assert item["condition"] == "USED_GOOD" and item["availability"]["shipToLocationAvailability"]["quantity"] == 1
    assert item["product"]["aspects"]["Author"] == ["Virginia Woolf"] and item["product"]["aspects"]["Edition"] == ["First Edition"]
    assert item["product"]["aspects"]["Format"] == ["Hardcover"] and len(item["product"]["title"]) <= 80
    assert "Dust jacket: Fair" in item["conditionDescription"] and item["packageWeightAndSize"]["weight"] == {"value": 480, "unit": "GRAM"}
    (offer,) = channels.ebay.offers.values()
    assert offer["categoryId"] == "261186" and offer["format"] == "FIXED_PRICE" and offer["listingDuration"] == "GTC"
    assert offer["pricingSummary"]["price"] == {"value": "45.00", "currency": "USD"} and offer["merchantLocationKey"] == "shop"
    assert offer["listingPolicies"] == {"fulfillmentPolicyId": "fp1", "paymentPolicyId": "pp1", "returnPolicyId": "rp1"}
    assert offer["status"] == "PUBLISHED"
    found = listing(sku, "ebay")
    assert found.external_id == offer["offerId"] and found.external_url == f"https://www.ebay.com/itm/11{offer['offerId']}"
    services.sync_copy(stock["a"]["id"], ["ebay"])
    assert channels.ebay.tokens == 1                                              # the user token is cached
    assert channels.ebay.items[stock["a"]["sku"]]["condition"] == "USED_VERY_GOOD"
    assert channels.ebay.items[stock["a"]["sku"]]["product"]["isbn"] == ["9780451524935"]


def test_abebooks_gets_the_book_as_xml(channels, stock):
    sku = stock["b"]["sku"]
    assert services.sync_copy(stock["b"]["id"], ["abebooks"]) == {"abebooks": "listed"}
    book = channels.abebooks.books[sku]
    assert book["price"] == ("45.00", {"currency": "USD"}) and book["bookCondition"][0] == "Good" and book["quantity"][1] == {"amount": "1"}
    assert book["binding"] == ("Hardcover", {"type": "hard"}) and book["firstEdition"][0] == "true" and book["jacketCondition"][0] == "Fair"
    assert book["author"][0] == "Virginia Woolf" and book["weight"] == ("480.00", {"unit": "GRAMS"})
    assert listing(sku, "abebooks").status == "active"


def test_text_outside_latin1_reaches_abebooks_as_character_references(channels, stock):
    inventory.describe(stock["a"]["sku"], condition_notes="Inscribed “to Julia” – 1984")
    services.sync_copy(stock["a"]["id"], ["abebooks"])
    assert b"&#8220;to Julia&#8221;" in channels.abebooks.sent[-1]
    assert "“to Julia”" in ET.fromstring(channels.abebooks.sent[-1]).find(".//description").text


def test_biblio_gets_a_file_of_every_copy_that_may_be_listed(channels, stock):
    assert services.sync_copy(stock["a"]["id"], ["biblio"]) == {"biblio": "queued"}
    name, body = channels.uploads[-1]
    assert name.startswith("1984-bookstore-") and name.endswith(".txt")
    header, *rows = body.strip().split("\n")
    assert header.split("\t")[:4] == ["SKU", "Status", "Author", "Title"]
    skus = {row.split("\t")[0]: row.split("\t") for row in rows}
    assert set(skus) == {stock["a"]["sku"], stock["b"]["sku"], stock["c"]["sku"]}               # not the unpriced copy
    assert skus[stock["a"]["sku"]][1] == "A" and skus[stock["a"]["sku"]][-3:-1] == ["1", "12.50"]
    assert {li.copy.sku for li in Listing.objects.filter(channel="biblio", status="active")} == set(skus)


# -- ending ------------------------------------------------------------------------------------------
def test_a_sale_at_the_till_ends_the_copys_listings_everywhere(channels, stock, django_capture_on_commit_callbacks):
    sku, copy_id = stock["a"]["sku"], stock["a"]["id"]
    assert services.sync_copy(copy_id) == {"shopify": "listed", "ebay": "listed", "abebooks": "listed", "biblio": "queued"}
    with django_capture_on_commit_callbacks(execute=True):
        order = sales.open_order()
        sales.add_copy(order.id, sku)               # held at the till: ended at once, before it is paid for
    assert listing(sku, "ebay").status == "ended" and listing(sku, "ebay").detail["ended"] == "reserved"
    with django_capture_on_commit_callbacks(execute=True):
        sales.record_payment(order.id, "cash", tendered_cents=2000)
        sales.complete(order.id)
    assert Copy.objects.get(id=copy_id).status == "sold"
    assert {li.channel: li.status for li in Listing.objects.filter(copy_id=copy_id)} == dict.fromkeys(("shopify", "ebay", "abebooks", "biblio"), "ended")
    product = channels.shopify.products[sku.lower()]
    assert product["status"] == "ARCHIVED" and product["quantity"] == 0
    assert channels.shopify.ops("inventorySetQuantities")[0]["input"]["quantities"][0]["quantity"] == 0
    assert channels.ebay.offers[listing(sku, "ebay").external_id]["status"] == "UNPUBLISHED"
    assert channels.ebay.items[sku]["availability"]["shipToLocationAvailability"]["quantity"] == 0
    assert sku not in channels.abebooks.books
    ended_row = [row.split("\t") for row in channels.last_file.split("\n") if row.startswith(sku)]
    assert ended_row and ended_row[0][1] == "D" and ended_row[0][-3] == "0"


def test_a_copy_coming_back_is_listed_again(channels, stock, django_capture_on_commit_callbacks):
    sku = stock["c"]["sku"]
    services.sync_copy(stock["c"]["id"], ["shopify", "ebay"])
    with django_capture_on_commit_callbacks(execute=True):
        sales.quick_sale(sku)
    assert listing(sku, "ebay").status == "ended"
    with django_capture_on_commit_callbacks(execute=True):
        sales.return_copy(sku)
    assert listing(sku, "ebay").status == "active" and listing(sku, "shopify").status == "active"
    assert channels.shopify.products[sku.lower()]["status"] == "ACTIVE" and channels.ebay.offers[listing(sku, "ebay").external_id]["status"] == "PUBLISHED"
    assert listing(sku, "shopify").detail["generation"] == 2                     # a new idempotency key for the next end


def test_a_failed_end_is_recorded_and_the_reconcile_run_finishes_it(channels, stock, django_capture_on_commit_callbacks):
    sku = stock["a"]["sku"]
    services.sync_copy(stock["a"]["id"], ["ebay"])
    channels.ebay.fail["POST withdraw"] = [503, 503, 503]                         # every try of the first sync
    with django_capture_on_commit_callbacks(execute=True):
        inventory.withdraw(sku, "water damage")
    failed = listing(sku, "ebay")
    assert failed.status == "error" and failed.detail["want"] == "ended" and "503" in failed.error and failed.attempts == 1
    assert services.status()[1]["errors"][0]["sku"] == sku
    report = services.reconcile("ebay")
    assert report["ended"] == 1 and listing(sku, "ebay").status == "ended" and listing(sku, "ebay").error == ""
    assert ChannelSync.objects.filter(channel="ebay", kind="reconcile").count() == 1


def test_reconcile_ends_stray_listings_and_lists_what_is_missing(channels, stock):
    sold, withdrawn = stock["a"], stock["b"]
    services.sync_copy(sold["id"], ["shopify"])
    sales.quick_sale(sold["sku"])                    # outside a commit hook: the listing was never told
    inventory.withdraw(withdrawn["sku"], "lost")
    channels.shopify.product(withdrawn["sku"].lower(), withdrawn["sku"])     # live on Shopify, unknown here
    channels.shopify.product("gift-card", "GIFT-1")                          # not a copy: left alone
    report = services.reconcile("shopify")
    assert listing(sold["sku"], "shopify").status == "ended" and channels.shopify.products[sold["sku"].lower()]["status"] == "ARCHIVED"
    assert channels.shopify.products[withdrawn["sku"].lower()]["status"] == "ARCHIVED" and listing(withdrawn["sku"], "shopify").status == "ended"
    assert channels.shopify.products["gift-card"]["status"] == "ACTIVE" and report["unknown_sku"] == 1 and report["stray_ended"] == 1
    assert listing(stock["c"]["sku"], "shopify").status == "active" and report["listed"] == 1   # missing, now listed
    assert not Listing.objects.filter(copy__sku=stock["unpriced"]["sku"]).exists()


def test_a_refusal_is_recorded_and_waits_longer_each_time(channels, stock):
    from datetime import timedelta

    from django.utils import timezone

    channels.shopify.throttle = 10                                    # throttled on every try
    assert services.sync_copy(stock["a"]["id"], ["shopify"]) == {"shopify": "retry"}
    failed = listing(stock["a"]["sku"], "shopify")
    assert failed.status == "error" and failed.detail["want"] == "listed" and "throttled" in failed.error
    assert not services.due(failed) and services.due(failed, timezone.now() + timedelta(minutes=16))


# -- feeds ---------------------------------------------------------------------------------------------
def test_the_feeds_formats(channels, stock, capsys):
    tsv = services.feed("tsv").split("\n")
    assert tsv[0].count("\t") == 22 and len([r for r in tsv[1:] if r]) == 3
    uiee = services.feed("uiee")
    first = uiee.split("\r\n\r\n")[0].split("\r\n")
    assert first[0] == f"UR|{stock['a']['sku'].replace('-', '_')}" and first[1] == "TI|Nineteen Eighty-Four"
    assert first[-5:] == ["PR|12.50", "XA|4", "XB|1", "XC|BO", "XD|S"] and "CO|1" in first
    assert "AA|George Orwell" in first and "BN|9780451524935" in first and "CN|Very good" in first
    assert services.find_copy_sku(stock["a"]["sku"].replace("-", "_")) == stock["a"]["sku"]      # a UIEE id maps back
    call_command("channels", "feed", "uiee")
    assert capsys.readouterr().out == uiee


def test_biblio_over_sftp_is_refused_clearly(channels, stock):
    with override_settings(SHOP=current().override(biblio_protocol="sftp")):
        assert services.sync_copy(stock["a"]["id"], ["biblio"]) == {"biblio": "queued"}
        run = ChannelSync.objects.filter(channel="biblio", kind="feed").first()
        assert "paramiko" in run.error and listing(stock["a"]["sku"], "biblio").status == "pending"


# -- the API ------------------------------------------------------------------------------------------
def test_the_channels_api_and_who_may_use_it(api, as_user, manager, anon, channels, stock):
    assert anon.get("/api/v1/channels").status_code == 401
    seen = {c["channel"]: c for c in api.get("/api/v1/channels").json()["items"]}
    assert seen["shopify"]["enabled"] and seen["ebay"]["missing"] == [] and seen["biblio"]["listings"]["active"] == 0
    denied = api.post("/api/v1/channels/shopify/sync", {}, format="json")
    assert denied.status_code == 403 and denied.json()["error"]["code"] == "auth.forbidden"
    boss = as_user(manager)
    queued = boss.post("/api/v1/channels/shopify/sync", {}, format="json")
    assert queued.status_code == 202 and queued.json() == {"channel": "shopify", "status": "queued"}
    page = api.get("/api/v1/listings", {"channel": "shopify", "status": "active"}).json()
    assert {i["sku"] for i in page["items"]} == {stock["a"]["sku"], stock["b"]["sku"], stock["c"]["sku"]} and page["next_cursor"] is None
    assert isinstance(page["items"][0]["id"], str) and page["items"][0]["price_cents"] == 1250
    first = api.get("/api/v1/listings", {"limit": 1}).json()
    assert len(first["items"]) == 1 and api.get("/api/v1/listings", {"cursor": first["next_cursor"]}).json()["items"][0]["id"] != first["items"][0]["id"]
    assert api.get("/api/v1/listings", {"status": "lost"}).status_code == 422
    listing_id = page["items"][0]["id"]
    assert api.post(f"/api/v1/listings/{listing_id}/retry", format="json").status_code == 403
    assert boss.post(f"/api/v1/listings/{listing_id}/retry", format="json").status_code == 202
    assert boss.post("/api/v1/listings/999999/retry", format="json").json()["error"]["code"] == "resource.not_found"
    assert boss.post("/api/v1/channels/amazon/sync", {}, format="json").status_code == 404
    with override_settings(SHOP=current().override(channels_paused=("ebay",))):
        refused = boss.post("/api/v1/channels/ebay/sync", {}, format="json")
        assert refused.status_code == 409 and refused.json()["error"]["code"] == "channels.conflict" and "paused" in refused.json()["error"]["message"]


def test_the_cli(channels, stock, capsys):
    call_command("channels", "sync", "abebooks")
    assert '"listed": 3' in capsys.readouterr().out and len(channels.abebooks.books) == 3
    call_command("channels", "status")
    out = capsys.readouterr().out
    assert "AbeBooks  on" in out and "active 3" in out


def test_biblio_files_go_only_when_something_changed_and_always_end_what_left(channels, stock, django_capture_on_commit_callbacks):
    sku = stock["a"]["sku"]
    services.sync_all("biblio")
    sent = len(channels.uploads)
    services.reconcile("biblio")
    assert len(channels.uploads) == sent                                     # nothing changed: no file
    with django_capture_on_commit_callbacks(execute=True):
        inventory.set_price(sku, None)                                       # no price: it may not be listed
    row = [r.split("\t") for r in channels.last_file.split("\n") if r.startswith(sku)][0]
    assert row[1] == "D" and row[-3:-1] == ["0", "12.50"] and listing(sku, "biblio").status == "ended"


def test_an_answer_not_shaped_as_documented_is_recorded_not_raised(channels, stock, monkeypatch):
    import httpx

    real = channels.ebay.handle
    monkeypatch.setattr(channels.ebay, "handle", lambda request: httpx.Response(201, json={}) if request.url.path == "/sell/inventory/v1/offer"
                        and request.method == "POST" else real(request))
    assert services.sync_copy(stock["a"]["id"], ["ebay", "abebooks"]) == {"ebay": "error", "abebooks": "listed"}
    failed = listing(stock["a"]["sku"], "ebay")
    assert failed.status == "error" and "unexpected answer: KeyError" in failed.error


def test_a_regrade_reaches_the_listings_at_once(channels, stock, django_capture_on_commit_callbacks):
    sku = stock["c"]["sku"]
    services.sync_copy(stock["c"]["id"], ["shopify"])
    before = len([op for op, _ in channels.shopify.calls if op == "productSet"])
    with django_capture_on_commit_callbacks(execute=True):
        inventory.set_condition(sku, "fair")
    assert len([op for op, _ in channels.shopify.calls if op == "productSet"]) == before + 1
