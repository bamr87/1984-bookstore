"""The catalog, stock and report commands (``bookstore search``, ``receive``, ``sell``, ``report`` ...): the same
names, options and output as before, and a platform error is one line and exit status 1."""

from __future__ import annotations

import json

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from bookstore.catalog import services as catalog
from bookstore.inventory import services as inventory

from .fixtures_search import *  # noqa: F403


def run(capsys, *args: str) -> str:
    capsys.readouterr()
    call_command(*args)
    return capsys.readouterr().out


def fails(capsys, *args: str) -> str:
    capsys.readouterr()
    with pytest.raises(CommandError) as raised:
        call_command(*args)
    assert raised.value.returncode == 1
    return capsys.readouterr().err


def test_catalog_stock_and_report(capsys):
    book = catalog.add_book(title="Jacob's Room", authors=["Woolf, Virginia"], subjects=["Fiction"])
    sku1, sku2 = f"{book:06d}-01", f"{book:06d}-02"
    assert run(capsys, "receive", str(book), "--qty", "2", "--price", "5", "--location", "Fiction") == f"received {sku1}, {sku2}\n"
    assert "Jacob's Room" in run(capsys, "search", "woolf")
    assert "6.00" in run(capsys, "price", sku1, "6.00")
    sold = run(capsys, "sell", sku1)
    assert f"sold {sku1}" in sold and "$6.00" in sold
    assert "1 sold" in run(capsys, "report", "summary")
    assert "copy.sold" in run(capsys, "history", "--book", str(book))
    assert "is sold; cannot sell it" in fails(capsys, "sell", sku1)   # already sold: a clean error, not a traceback
    assert fails(capsys, "price", sku2, "lots") == "error: price: not an amount: 'lots'\n"
    exported = run(capsys, "export", "copies")
    assert exported.splitlines()[0].startswith("sku,") and sku2 in exported
    assert run(capsys, "return", sku1) == f"{sku1} is back in stock\n"
    assert run(capsys, "move", sku1, "Front Table") == f"{sku1} -> Front Table\n"
    assert run(capsys, "withdraw", sku2, "--reason", "water damage") == f"{sku2} withdrawn: water damage\n"
    listed = run(capsys, "copies", "--status", "in_stock")
    assert listed.splitlines()[0].split() == ["SKU", "TITLE", "STATUS", "CONDITION", "PRICE", "LOCATION"] and sku1 in listed and sku2 not in listed
    assert json.loads(run(capsys, "copies", "--json"))[0]["sku"] == sku1


def test_search_show_edit_and_tag(capsys, shop):
    inventory.receive(shop["waves"], price_cents=800, location="Fiction/Modern")
    listed = run(capsys, "search", "--group", "author")
    assert listed.splitlines()[0].split()[:3] == ["AUTHOR", "ID", "TITLE"] and "3 book(s), by title" in listed
    assert "closest spellings" in run(capsys, "search", "Virgina", "Wolf", "Waves")
    as_json = json.loads(run(capsys, "search", "year:1930-1935", "--sort", "year", "--desc", "--json"))
    assert [i["title"] for i in as_json["items"]] == ["Selected Essays", "The Waves"] and as_json["order"] == "desc"
    shown = run(capsys, "show", str(shop["waves"]))
    assert shown.startswith("The Waves\n") and "Virginia Woolf" in shown and "Fiction/Modern" in shown and "(unverified)" in shown
    assert json.loads(run(capsys, "show", str(shop["waves"]), "--json"))["copies"][0]["price_cents"] == 800
    assert fails(capsys, "show", "999999") == "error: no book 999999\n"
    assert run(capsys, "edit", str(shop["waves"]), "--year", "1932", "--verified") == f"book {shop['waves']} updated: The Waves\n"
    assert catalog.get_book(shop["waves"])["published_year"] == 1932 and catalog.get_book(shop["waves"])["verified"]
    assert "nothing to change" in fails(capsys, "edit", str(shop["waves"]))
    assert run(capsys, "tag", str(shop["waves"]), "Signed", "first edition") == f"book {shop['waves']}: first edition, signed\n"
    assert run(capsys, "tag", str(shop["waves"]), "signed", "--remove") == f"book {shop['waves']}: first edition\n"
    assert run(capsys, "reindex") == "indexed 3 books\n"


def test_organizing_and_duplicates(capsys, shop):
    inventory.receive(shop["waves"])
    inventory.receive(shop["eliot"])
    plan = run(capsys, "shelve")
    assert "Fiction" in plan and "run again with --apply" in plan
    assert "moved 2 copies" in run(capsys, "shelve", "--apply")
    assert run(capsys, "locations") == "Fiction  (1)\nHistory  (1)\n"
    assert run(capsys, "collection", "create", "Bloomsbury", "--description", "The group") == "collection 'Bloomsbury' ready\n"
    assert run(capsys, "collection", "add", "Bloomsbury", str(shop["waves"]), str(shop["eliot"])) == "Bloomsbury: 2 book(s)\n"
    assert run(capsys, "collection", "remove", "bloomsbury", str(shop["eliot"])) == "Bloomsbury: 1 book(s)\n"
    assert "The Waves" in run(capsys, "collection", "show", "Bloomsbury")
    assert "Bloomsbury" in run(capsys, "collection", "show")
    twin = catalog.add_book(title="Emma", authors=["Jane Austen"])
    assert "1 group(s)" in run(capsys, "dupes")
    assert run(capsys, "dupes", "--merge", str(shop["emma"]), str(twin)) == f"merged {twin} into {shop['emma']}: Emma\n"
    assert run(capsys, "dupes") == "0 group(s)\n"


def test_reports(capsys, shop):
    copies = inventory.receive(shop["emma"], quantity=2, price_cents=450, cost_cents=100, acquired_at="2025-01-01T00:00:00Z")
    inventory.sell(copies[0]["sku"], sold_at="2026-11-02T10:00:00Z")
    assert "catalog   3 books by 3 authors" in run(capsys, "report", "summary")
    assert json.loads(run(capsys, "report", "summary", "--json"))["sales"]["units"] == 1
    by = run(capsys, "report", "by", "subject")
    assert by.splitlines()[0].split()[:2] == ["SUBJECT", "TITLES"] and "Fiction" in by
    assert "breakdown by one of" in fails(capsys, "report", "by", "colour")
    assert "2026-11" in run(capsys, "report", "sales") and "2026" in run(capsys, "report", "sales", "--period", "year")
    assert "365+ days" in run(capsys, "report", "aging")
    assert copies[1]["sku"] in run(capsys, "report", "aging", "--slow", "300")


def test_init_says_what_to_do_next(capsys):
    said = run(capsys, "init")
    assert "is up to date" in said and "bookstore staff add" in said and "bookstore serve" in said
