"""A second opinion on the cards in review from a language model, accepted only on two keys: the model
picks a candidate, and the matcher agrees with its reading and still sees the card in that book."""

from __future__ import annotations

import json
import re

import httpx
import pytest

from bookstore.catalog.models import Book
from bookstore.core.llm import Ollama
from bookstore.core.models import AuditEvent
from bookstore.core.records import Observation
from bookstore.intake import services as intake
from bookstore.intake.models import ScanRematch
from bookstore.intake.rematch import rematch, rematch_scan
from tests.fixtures_intake import lookup, make_lookup  # noqa: F401


class FakeModel:
    """Reads a card as told, and picks the record with the title it was told to."""

    def __init__(self, answers: dict[str, tuple[dict | None, str | None]]):
        self.answers = answers   # the card's title -> (its reading, or None to answer nonsense; the title to pick)
        self.calls: list[str] = []
        self.before_judging = None   # something that happens while the model thinks

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        system, user = body["messages"][0]["content"], body["messages"][1]["content"]
        assert body["model"] == "judge:14b" and body["options"]["temperature"] == 0 and body["format"]["type"] == "object"
        card = json.loads(user if system.startswith("You read") else user.split("\n", 1)[0].removeprefix("The card: "))
        reading, pick = self.answers[card["title"]]
        if system.startswith("You read"):
            self.calls.append("read")
            return httpx.Response(200, json={"message": {"content": json.dumps(reading) if reading else "not json"}})
        self.calls.append("judge")
        assert "printed by 1984" in system
        if self.before_judging:
            self.before_judging()
        number = next((int(n) for n, title in re.findall(r"^(\d+)\. Title: ([^;]+)", user, re.M) if title == pick), 0)
        return httpx.Response(200, json={"message": {"content": json.dumps({"choice": number, "confidence": "high", "reason": f"it is {pick}"})}})


@pytest.fixture
def queue(shop_settings, lookup, library):  # noqa: F811
    """Three cards in review: two authors joined by "&", one the catalog does not know, one the model chokes on."""
    ids = {}
    for title, authors in (("MARRIAGE OF TRUE MINDS", ["Spater & Parsons"]), ("THE MOUSE ON THE MOON", ["Wibberley"]), ("BROKEN CARD", ["Nobody"])):
        scan_id, _ = intake.record(Observation(source="card", title=title, authors=authors, published_by=1984))
        intake.process(shop_settings, lookup, scan_id)
        ids[title] = scan_id
    assert [intake.get_scan(i)["status"] for i in ids.values()] == ["review"] * 3
    return ids


def model(settings, answers):
    fake = FakeModel(answers)
    client = httpx.Client(transport=httpx.MockTransport(fake.handler), base_url="http://ollama.test")
    return Ollama(settings.override(ollama_url="http://ollama.test", chat_model="judge:14b"), client=client), fake


ANSWERS = {
    "MARRIAGE OF TRUE MINDS": ({"title": "Marriage of True Minds", "authors": ["George Spater", "Ian Parsons"], "publisher": None,
                                "swapped": False}, "Marriage of True Minds"),
    # the model talks itself into a book the card does not resemble
    "THE MOUSE ON THE MOON": ({"title": "Mansfield Park", "authors": ["Jane Austen"], "publisher": None, "swapped": False}, "Mansfield Park"),
    "BROKEN CARD": (None, None),
}


def test_the_model_and_the_matcher_must_both_agree(shop_settings, lookup, queue):  # noqa: F811
    ollama, fake = model(shop_settings, ANSWERS)
    result = rematch(shop_settings, lookup, ollama)
    assert (result["accepted"], result["suggested"], result["none"], result["failed"]) == (1, 1, 0, 1)

    joined = intake.get_scan(queue["MARRIAGE OF TRUE MINDS"])
    assert (joined["status"], joined["resolution"]) == ("accepted", "model")
    assert Book.objects.get(id=joined["book_id"]).title == "Marriage of True Minds"

    mouse = intake.get_scan(queue["THE MOUSE ON THE MOON"])
    assert mouse["status"] == "review" and mouse["note"].startswith("judge:14b: #1 Mansfield Park — it is Mansfield Park (high")
    top = mouse["candidates"][0]
    assert top["title"] == "Mansfield Park" and top["score"] < 0.45 and "as judge:14b read it 1.00" in top["reason"]

    broken = intake.get_scan(queue["BROKEN CARD"])
    assert broken["status"] == "review"
    kept = list(ScanRematch.objects.order_by("scan_id").values_list("decision", "confidence"))
    assert kept == [("accepted", "high"), ("suggested", "high"), ("failed", None)]
    assert AuditEvent.objects.filter(kind="scan.rematched").count() == 3
    assert fake.calls.count("read") == 3 and fake.calls.count("judge") == 2   # no verdict without a reading

    dry = rematch(shop_settings, lookup, ollama, scan_ids=[queue["THE MOUSE ON THE MOON"]], apply=False)
    assert dry["suggested"] == 1 and ScanRematch.objects.count() == 3          # nothing kept


def test_a_scan_resolved_while_the_model_thinks_stays_as_resolved(shop_settings, lookup, queue):  # noqa: F811
    ollama, fake = model(shop_settings, ANSWERS)
    mouse = queue["THE MOUSE ON THE MOON"]
    fake.before_judging = lambda: intake.reject(mouse, "a person decided first")
    result = rematch_scan(shop_settings, lookup, ollama, mouse)
    assert result == {"scan_id": mouse, "decision": "skipped", "status": "rejected"}
    assert intake.get_scan(mouse)["note"] == "a person decided first" and not ScanRematch.objects.filter(scan_id=mouse).exists()
