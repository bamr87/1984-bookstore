"""The inventory cards' dates: a carded book was in print when the shop received it, by 1984 at the
latest, so later records of a work and later editions are not the shop's copy."""

from __future__ import annotations

from bookstore.core.records import Candidate, Observation, card_published_by
from bookstore.enrich.editions import CardEvidence, score_edition
from bookstore.enrich.matcher import score
from bookstore.enrich.mirror import Edition
from bookstore.scan.cards import observation


def edition(year: int | None, publisher: str = "Penguin") -> Edition:
    return Edition(key=f"openlibrary:/books/OL{year or 0}M", work_key="openlibrary:/works/OL1W", title="Studies in Classic American Literature",
                   subtitle=None, publishers=[publisher], publish_date=str(year) if year else None, year=year,
                   physical_format="Paperback", pages=180, isbn13=None, isbn10=None, cover_url=None, language="eng",
                   series=None, lc_class=None, dewey=None)


def test_the_latest_year_comes_from_the_first_receipt_in_the_cards_years():
    assert card_published_by([1981, 1979, 1987]) == 1979        # a 1987 reorder says nothing about the printing
    assert card_published_by([1960]) == 1984                     # a misread year neither
    assert card_published_by([]) == 1984
    obs = observation({"page": 9, "card": {"title": "Emma", "authors": ["Austen, Jane"],
                                           "received": [{"date": "3-80", "date_iso": "1980-03"}, {"date": "10-30-87", "date_iso": "1987-10-30"}]}})
    assert obs.published_by == 1980 and obs.to_dict()["published_by"] == 1980


def test_a_later_record_of_the_work_loses_to_the_earlier_one():
    card = Observation(source="card", title="STUDIES IN CLASSIC AMERICAN LITERATURE", authors=["Lawrence, D. H."], published_by=1984)
    earlier = Candidate(provider="openlibrary", title="Studies in classic American literature", authors=["D. H. Lawrence"], year=1923)
    later = Candidate(provider="openlibrary", title="Studies in Classic American Literature", authors=["D. H. Lawrence"], year=2011)
    first, why_first = score(card, earlier)
    second, why_second = score(card, later)
    assert first > 0.9 and second < 0.6 < first
    assert "first published 2011, after the card's 1984" in why_second and "after" not in why_first
    today = Observation(source="barcode", title=card.title, authors=card.authors)   # a book in hand today: no limit
    assert score(today, later)[0] == first


def test_editions_after_the_cards_end_are_not_this_copy():
    no_dates = CardEvidence.from_cards([{"publisher": "Penguin", "received": [{"date_iso": "1960-02"}]}])   # a misread year
    assert (no_dates.received_year, no_dates.published_by) == (None, 1984)
    by_then = score_edition(no_dates, edition(1977))
    after = score_edition(no_dates, edition(1990))
    assert "published 1977, by 1984, when the cards end" in by_then.evidence
    assert any("after the cards end in 1984: not this one" in e for e in after.evidence) and after.score < by_then.score * 0.5
    dated = CardEvidence.from_cards([{"publisher": "Penguin", "received": [{"date_iso": "1979-05"}, {"date_iso": "1987-10-30"}]}])
    assert dated.published_by == 1979
    assert any("after the shop received it in 1979" in e for e in score_edition(dated, edition(1981)).evidence)
    uncarded = CardEvidence(publisher="Penguin")   # only a copyright page, scanned today: no limit
    assert uncarded.published_by is None and not any("not this one" in e for e in score_edition(uncarded, edition(1990)).evidence)


def test_a_book_on_a_later_record_moves_to_the_earlier_one():
    from dataclasses import replace

    from bookstore.enrich.editions import EditionMatch, _earlier_record

    class Mirror:
        def work(self, key):
            return {"openlibrary:/works/OL1W": {"first_publish_year": 1923}, "openlibrary:/works/OL9W": {"first_publish_year": 2011}}.get(key)

        def first_year(self, key):
            return (self.work(key) or {}).get("first_publish_year")

    book = {"work_key": "openlibrary:/works/OL9W", "published_year": 2011}   # matched to Open Library's 2011 duplicate
    found = [EditionMatch(edition(1977), 0.9)]                                 # its card's edition sits under the 1923 record
    assert _earlier_record(Mirror(), book, found, 1984) == {"work_key": "openlibrary:/works/OL1W", "published_year": 1923}
    stray = [EditionMatch(replace(edition(1977), work_key="openlibrary:/works/OL9W"), 0.9)]
    assert _earlier_record(Mirror(), book, stray, 1984) == {"published_year": 1977}   # no earlier record: its earliest edition by then
    assert _earlier_record(Mirror(), book, [], 1984) == {"published_year": None}       # none at all: the year is not known
    assert _earlier_record(Mirror(), {**book, "published_year": 1975}, found, 1984) == {}
