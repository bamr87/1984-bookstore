"""Matching and intake, on the records that broke the 2023 pipeline."""

import threading

import pytest
from django.db import connection

from bookstore.catalog import services as catalog
from bookstore.core.models import AuditEvent
from bookstore.core.records import Candidate, Observation
from bookstore.enrich import find_candidates, score
from bookstore.enrich.models import LookupCache
from bookstore.enrich.providers import MAX_KEY, cache_key
from bookstore.intake import services as intake
from bookstore.intake.models import Scan
from bookstore.intake.services import IntakeError
from tests.fixtures_intake import lookup, make_lookup  # noqa: F401


def obs(title=None, author=None, **kw):
    return Observation(source="test", title=title, authors=[author] if author else [], **kw)


def test_scores_reward_agreement_and_punish_noise():
    mansfield = Candidate(provider="t", title="Mansfield Park", authors=["Jane Austen"])
    negro = Candidate(provider="t", title="The Negro American", authors=["Daedalus"])
    assert score(obs("Mansfield Park", "Austen, Jane"), mansfield)[0] > 0.95
    assert score(obs("field Park", "Austen, Jane"), mansfield)[0] < 0.88          # truncated: review, not auto
    assert score(obs("A MARRIAGE OF TRUE MINDS", "Daedalus"), negro)[0] < 0.45     # only the "author" agrees
    title_only = score(obs("Persuasion"), Candidate(provider="t", title="Persuasion", authors=["Jane Austen"]))
    assert title_only[0] <= 0.8 and "no author" in title_only[1]


def test_swapped_record_is_read_the_right_way_round():
    value, reason = score(obs("- Avon", "Watership Down"), Candidate(provider="t", title="Watership Down", authors=["Richard Adams"]))
    assert "swapped" in reason and value > 0.5


def test_a_name_is_not_a_title():
    value, _ = score(obs(None, "Strachey, Lytton"), Candidate(provider="t", title="Lytton Strachey", authors=["Michael Holroyd"]))
    assert value < 0.5


def test_isbn_beats_everything():
    cand = Candidate(provider="t", title="Anything", isbn13="9780141439808")
    assert score(Observation(source="t", isbn="9780141439808"), cand) == (1.0, "isbn")


def test_find_candidates_misread_title_falls_back_to_the_author(library, lookup):  # noqa: F811
    found = find_candidates(lookup, obs("Fride &prejudice.", "Austen, Jane"))
    assert found[0].title == "Pride and Prejudice" and found[0].score > 0.9
    assert found[0].isbn13 is None                      # a work, never one edition's ISBN


def test_find_candidates_prefers_the_popular_work_on_a_tie(library, lookup):  # noqa: F811
    found = find_candidates(lookup, obs("- Avon", "Watership Down"))
    assert found[0].authors == ["Richard Adams"]


def test_scanned_isbn_needs_one_request(library, lookup, web):  # noqa: F811
    found = find_candidates(lookup, Observation(source="t", isbn="9780141439808"))
    assert found[0].isbn13 == "9780141439808" and found[0].score == 1.0
    assert len(web.calls) == 1


def test_responses_are_cached(library, lookup, web):  # noqa: F811
    find_candidates(lookup, Observation(source="t", isbn="9780141439808"))
    find_candidates(lookup, Observation(source="t", isbn="9780141439808"))
    assert len(web.calls) == 1 and lookup.cache_hits == 1
    assert LookupCache.objects.count() == 1


def test_offline_mode_answers_only_from_cache(library, make_lookup, web):  # noqa: F811
    offline = make_lookup(offline=True)
    assert offline.by_isbn("9780141439808") == []
    assert web.calls == []


def test_provider_429_is_skipped_for_the_run(library, lookup, web):  # noqa: F811
    web.fail_with = 429
    assert lookup.by_isbn("9780141439808") == []
    assert lookup.search("Emma", None) == []
    assert len(web.calls) == 1 and "openlibrary" in lookup.disabled and "HTTP 429" in lookup.errors[0]


def test_a_long_request_is_cached_under_its_hash(library, lookup):  # noqa: F811
    """A btree index entry has a size limit: a key past it is kept as its hash (and never holds an API key)."""
    short = cache_key("https://openlibrary.org/search.json", {"q": "emma", "key": "secret"})
    assert short == "https://openlibrary.org/search.json?q=emma" and "secret" not in short
    long = cache_key("https://openlibrary.org/search.json", {"q": "ä" * 400})
    assert long.startswith("sha256:") and len(long) < MAX_KEY
    lookup.search("Mansfield Park " + "très long " * 120, "Jane Austen")
    assert LookupCache.objects.filter(key__startswith="sha256:").exists()


# -- intake --------------------------------------------------------------------------------------
def test_record_is_idempotent_per_source_ref():
    first = intake.record(obs("Emma", "Jane Austen", source_ref="card-1"))
    again = intake.record(obs("Emma", "Jane Austen", source_ref="card-1"))
    assert first == (first[0], True) and again == (first[0], False)
    with pytest.raises(IntakeError):
        intake.record(Observation(source="test"))


def test_record_drops_nul_characters_postgres_refuses():
    scan_id, _ = intake.record(Observation(source="docai", title="Mans\x00field Park", raw={"text": "3.50\x00\nAusten"}))
    scan = intake.get_scan(scan_id)
    assert scan["parsed"]["title"] == "Mansfield Park" and scan["raw"]["text"] == "3.50\nAusten"


def test_scanned_isbn_is_accepted_and_received(shop_settings, library, lookup):  # noqa: F811
    scan = intake.ingest(shop_settings, lookup, Observation(source="wedge", isbn="9780141439808", receive=2, price_cents=450, location="Fiction/British"))
    assert scan["status"] == "accepted" and scan["resolution"] == "auto"
    book = catalog.get_book(scan["book_id"])
    assert book["title"] == "Mansfield Park" and book["isbn13"] == "9780141439808" and book["verified"]
    assert book["stock"]["in_stock"] == 2
    # Scanning the same ISBN again links the existing book without asking anyone.
    again = intake.ingest(shop_settings, lookup, Observation(source="wedge", isbn="9780141439808", receive=1))
    assert again["book_id"] == book["id"] and catalog.get_book(book["id"])["stock"]["in_stock"] == 3
    kinds = list(AuditEvent.objects.filter(book_id=book["id"]).values_list("kind", flat=True))
    assert kinds.count("scan.accepted") == 2 and kinds.count("copy.received") == 3


def test_uncertain_match_waits_for_review_then_accepts(shop_settings, library, lookup):  # noqa: F811
    scan = intake.ingest(shop_settings, lookup, obs("Persuasion.", None, source_ref="pg_2383.json"))
    assert scan["status"] == "review"
    library.work("Persuasion", ["Jane Austen"], "/works/OL4W", editions=900)
    assert intake.process(shop_settings, lookup, intake.requeue(scan["id"])["id"])["candidates"] == []  # cached "nothing"
    retried = intake.retry(shop_settings, lookup, scan["id"])
    assert retried["status"] == "review" and retried["candidates"][0]["title"] == "Persuasion"
    accepted = intake.accept(scan["id"], candidate=0, receive=1)
    book = catalog.get_book(accepted["book_id"])
    assert book["title"] == "Persuasion" and book["stock"]["in_stock"] == 1
    with pytest.raises(IntakeError, match="already accepted"):
        intake.accept(scan["id"], candidate=0)
    with pytest.raises(IntakeError, match="no #3"):
        intake.accept(intake.ingest(shop_settings, lookup, obs("Persuasion", None))["id"], candidate=3)


def test_accept_as_scanned_and_reject(shop_settings, lookup):  # noqa: F811
    unknown = intake.ingest(shop_settings, lookup, obs("A Book Nobody Has Heard Of", "Some One"))
    assert unknown["status"] == "review" and unknown["note"] == "no candidates found"
    accepted = intake.accept(unknown["id"], manual={"title": "A Book Nobody Has Heard Of (2nd ed.)"})
    book = catalog.get_book(accepted["book_id"])
    assert book["title"] == "A Book Nobody Has Heard Of (2nd ed.)" and not book["verified"] and book["authors"] == ["Some One"]
    other = intake.ingest(shop_settings, lookup, obs("Smudge", None))
    assert intake.reject(other["id"], "not a book")["status"] == "rejected"
    assert intake.counts() == {"pending": 0, "review": 0, "accepted": 1, "rejected": 1}
    assert AuditEvent.objects.filter(kind="scan.rejected").count() == 1
    with pytest.raises(IntakeError, match="already accepted"):
        intake.reject(unknown["id"])
    with pytest.raises(IntakeError, match="nothing to redo"):
        intake.requeue(unknown["id"])
    with pytest.raises(IntakeError, match="^no scan"):
        intake.get_scan(10**9)


def test_failed_lookup_leaves_the_scan_pending(shop_settings, library, lookup):  # noqa: F811
    library.fail_with = 503
    scan = intake.ingest(shop_settings, lookup, obs("Emma", "Jane Austen"))
    assert scan["status"] == "pending" and "HTTP 503" in scan["note"]


def test_offline_with_nothing_cached_leaves_the_scan_pending(shop_settings, library, make_lookup):  # noqa: F811
    offline = shop_settings.override(offline=True)
    scan = intake.ingest(offline, make_lookup(offline=True), obs("Emma", "Jane Austen"))
    assert (scan["status"], scan["note"]) == ("pending", "offline: no cached answer yet") and library.calls == []


def test_bulk_accept_plans_before_it_applies(shop_settings, library, lookup):  # noqa: F811
    for title in ("Mansfield Park", "Pride and Prejudice"):
        intake.ingest(shop_settings, lookup, obs(title, None))
    plan = intake.accept_best(min_score=0.75)
    assert len(plan) == 2 and intake.counts()["review"] == 2
    intake.accept_best(min_score=0.75, apply=True)
    assert intake.counts()["accepted"] == 2
    assert set(Scan.objects.values_list("resolution", flat=True)) == {"bulk"}


def test_list_scans_filters_and_pages(shop_settings, lookup):  # noqa: F811
    ids = [intake.record(obs(f"Volume {n}", "A. Writer"))[0] for n in range(3)]
    intake.reject(ids[1])
    assert [s["id"] for s in intake.list_scans(status="pending")] == [ids[0], ids[2]]
    assert [s["id"] for s in intake.list_scans(after_id=ids[0], limit=1)] == [ids[1]]
    assert intake.list_scans(source="nowhere") == []
    with pytest.raises(IntakeError, match="status must be one of"):
        intake.list_scans(status="lost")


@pytest.mark.django_db(transaction=True)
def test_a_scan_accepted_twice_at_once_is_catalogued_once(shop_settings):
    """Two requests accepting one scan: the row lock lets one through, the other finds it accepted."""
    scan_id, _ = intake.record(Observation(source="web", title="Emma", authors=["Jane Austen"], receive=1))
    barrier, outcomes = threading.Barrier(2), []

    def accept() -> None:
        barrier.wait()
        try:
            outcomes.append(intake.accept(scan_id)["status"])
        except IntakeError as exc:
            outcomes.append(str(exc))
        finally:
            connection.close()

    threads = [threading.Thread(target=accept) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(outcomes) == ["accepted", f"scan {scan_id} is already accepted"]
    assert catalog.get_book(intake.get_scan(scan_id)["book_id"])["stock"]["in_stock"] == 1
