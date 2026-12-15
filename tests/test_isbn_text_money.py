import pytest

from bookstore.core import isbn, money
from bookstore.core.text import clean_title, fold, name_likeness, name_similarity, person_name, similarity, sort_name, sort_title


@pytest.mark.parametrize("value", ["9780141439808", "978-0-14-143980-8", "ISBN 978 0 14 143980 8", "isbn-13: 9780141439808"])
def test_isbn13_forms(value):
    assert isbn.normalize(value) == "9780141439808"


def test_isbn10_converts_both_ways():
    assert isbn.to_isbn13("0141439807") == "9780141439808"
    assert isbn.to_isbn10("9780141439808") == "0141439807"
    assert isbn.is_isbn10("080442957X")
    assert isbn.to_isbn13("080442957X") == "9780804429573"


def test_isbn_rejects_bad_checksums_and_979_has_no_isbn10():
    assert isbn.normalize("9780141439809") is None
    assert isbn.normalize("0141439808") is None
    assert isbn.normalize("") is None
    assert isbn.to_isbn10("9791032305690") is None
    assert isbn.is_isbn13("9791032305690")


def test_barcode_with_price_addon():
    assert isbn.from_barcode("978014143980851299") == "9780141439808"
    assert isbn.from_barcode("012345678905") is None  # a UPC is not a book


def test_find_isbns_in_text():
    text = "Penguin Classics\nISBN 0-14-143980-7\n9.84\n3-84\nalso 978-0-14-143951-8"
    assert isbn.find_isbns(text) == ["9780141439808", "9780141439518"]
    assert isbn.find_isbns("1234567890123 and 12") == []


def test_names():
    assert person_name("Austen, Jane") == "Jane Austen"
    assert person_name("Addison, Joseph &") == "Joseph Addison"
    assert person_name("Howe, J.") == "J. Howe"
    assert sort_name("Jane Austen") == "Austen, Jane"
    assert sort_name("Martin Luther King Jr.") == "King, Martin Luther, Jr."
    assert name_likeness("Austen, Jane") > 0.9
    assert name_likeness("Watership Down") < 0.3
    assert name_likeness("") == 0


def test_titles():
    assert clean_title("SELECTED ESSAYS") == "Selected Essays"
    assert clean_title("Northanger abbey.") == "Northanger abbey"
    assert clean_title("- Avon") == "Avon"
    assert clean_title("A MARRIAGE OF TRUE MINDS") == "A Marriage of True Minds"
    assert sort_title("The Waves") == "waves"
    assert fold("Fride &prejudice.") == "fride and prejudice"


def test_similarity_does_not_reward_fragments():
    assert similarity("Fride &prejudice.", "Pride and Prejudice") > 0.9
    assert similarity("Park", "Mansfield Park") < 0.6
    assert name_similarity("Austen", "Jane Austen") > 0.9
    assert name_similarity("Jane", "Jane Austen") < 0.8


def test_money():
    assert money.parse("3.50") == 350
    assert money.parse("$12") == 1200
    assert money.parse("3,5") == 350
    assert money.parse(None) is None and money.parse("  ") is None
    with pytest.raises(ValueError):
        money.parse("cheap")
    assert money.fmt(123456) == "$1,234.56"
    assert money.fmt(-5, "EUR") == "-€0.05"
    assert money.fmt(None) == "—"


def test_head_similarity_reads_a_card_title_that_runs_on():
    from bookstore.core.text import head_similarity

    assert head_similarity("ART BEFORE COLUMBUS Art of Anct. Mexico", "Art before Columbus") > 0.9
    assert head_similarity("CONVERSATIONS WITH WILLIE (Somerset Maugham)", "Conversations with Willie") == 1.0
    assert head_similarity("LIMITS OF ART, I", "The limits of art") > 0.9      # the article and a volume number aside
    assert head_similarity("Mansfield Park", "Park") == 0.0                    # only the beginning counts
    assert head_similarity("Mansfield Park", "Mansfield") <= 0.7               # a single word is weak evidence
    assert head_similarity("Art before Columbus", "Art") == 0.0                # and a short one none

    matcher = pytest.importorskip("bookstore.enrich.matcher")
    score = matcher.score
    from bookstore.core.records import Candidate, Observation

    # a one-word main title with the card's author: a candidate worth showing, never one to accept unseen
    card = Observation(source="card", title="STYLE An Anti-Textbook", authors=["Lanham, Richard A."])
    value, _ = score(card, Candidate(provider="openlibrary", title="Style", authors=["Richard A. Lanham"], year=1974))
    assert 0.45 <= value < 0.88


def test_initials_match_the_names_they_stand_for():
    from bookstore.core.text import name_similarity

    assert name_similarity("Heizer, R.F.", "Robert Fleming Heizer") >= 0.95
    assert name_similarity("Eliot, TS", "Thomas Stearns Eliot") >= 0.95       # run-together initials, as the cards type them
    assert name_similarity("Lawrence, DH", "D. H. Lawrence") >= 0.95
    assert name_similarity("Tolkien, JRR", "J.R.R. Tolkien") >= 0.95
    from bookstore.core.text import person_name

    assert person_name("Eliot, TS") == "T. S. Eliot" and person_name("WILSON, ED") == "Ed Wilson"   # all capitals: maybe a name
    assert name_similarity("Martin, R.", "Ralph G. Martin") >= 0.95
    assert name_similarity("Austen, J.", "Henry Austen") <= 0.6               # initials that disagree
    assert name_similarity("Buel, Richard, jr", "Richard Buel") == 1.0         # a suffix does not count


def test_expand_spells_out_a_typists_shortcuts():
    from bookstore.core.text import expand, similarity

    assert "seventeenth century" in expand('STUDIES IN 17"CENTURY POETIC').lower()
    assert expand("WORKING LIFE OF WOMEN IN THE 17th Century").endswith("seventeenth Century")
    assert expand("BOOK OF GODS & RITES & ANC. CALENDAR") == "BOOK OF GODS & RITES & ancient CALENDAR"
    assert expand("Between Us") == "Between Us"                              # a word, not an abbreviation
    assert similarity("COMMUNISTIC SOCIETIES OF THE US", "Communistic Societies of the United States") == 1.0


def test_squash_is_linear_on_long_runs_of_punctuation():
    """A run of separators that does not reach the end used to backtrack quadratically (CodeQL py/polynomial-redos)."""
    import time

    from bookstore.core.text import squash

    started = time.perf_counter()
    assert squash("- Avon -" + " -" * 50_000 + " x").startswith("Avon")
    assert squash("- Avon, ") == "Avon" and squash("Penguin Books Ltd.") == "Penguin Books Ltd." and squash("The End.") == "The End"
    assert time.perf_counter() - started < 1.0
