from pathlib import Path

import pytest

from bookstore.intake import transfer
from bookstore.scan.card import parse_card, repair_title
from bookstore.scan.docai import iter_folder, parse_document

from .conftest import LEGACY, legacy_json


def test_card_lines_are_sorted_not_guessed():
    card = parse_card("3.50\nAusten, Jane\nMansfield Park\npaper\nBrit\nPenguin\nPenguin\n41%\n3-84\n2\n9.84\nて\n")
    assert card.price_cents == 350
    assert card.other_amounts == [984]
    assert card.quantity == 2
    assert card.binding == "paperback"
    assert card.date == "3-84"
    assert card.percent == "41%"
    assert card.names == ["Austen, Jane"]
    assert "Mansfield Park" in card.text and "Brit" in card.text
    assert "て" in card.ignored


def test_repair_title_needs_a_real_fragment():
    lines = ["Mansfield Park", "Penguin"]
    assert repair_title("field Park", lines) == "Mansfield Park"
    assert repair_title("Park", lines) == "Park"            # too short to trust
    assert repair_title("Emma", lines) == "Emma"
    assert repair_title(None, lines) is None


def test_document_ai_sample_from_2023():
    obs = parse_document(legacy_json(), "pg_2379.json")
    assert obs.source == "docai" and obs.source_ref == "pg_2379.json"
    assert obs.title == "Mansfield Park"                    # the entity said "field Park"
    assert obs.authors == ["Austen, Jane"]
    assert obs.price_cents == 350 and obs.quantity == 2 and obs.binding == "paperback"
    assert obs.receive == 0
    assert "Brit" in obs.notes and "date 3-84" in obs.notes
    assert obs.raw["entities"][1]["mention_text"] == "field Park"
    assert parse_document(legacy_json(), "x", receive=True).receive == 2


def test_iter_folder_reports_bad_files(tmp_path: Path):
    (tmp_path / "good.json").write_text((LEGACY / "test" / "2adbb1321d218103" / "pg_2379.json").read_text())
    (tmp_path / "bad.json").write_text("[1, 2]")
    results = dict((p.name, o) for p, o in iter_folder(tmp_path))
    assert results["good.json"].title == "Mansfield Park"
    assert isinstance(results["bad.json"], ValueError)


def test_legacy_csv_keeps_its_isbn_only_as_a_hint():
    rows = list(transfer.legacy_observations(LEGACY / "verified_output.csv"))
    assert len(rows) == 3508
    first = dict(rows)[2]
    assert first.title == "field Park" and first.authors == ["Austen, Jane"] and first.isbn is None and first.isbn_hint is None
    ending_up = next(o for _, o in rows if o.title == "ENDING UP")
    assert ending_up.isbn is None and ending_up.isbn_hint == "9780140124606"
    assert ending_up.raw["title_verified"] == "Ending up"


def test_csv_import_maps_columns(tmp_path: Path):
    path = tmp_path / "stock.csv"
    path.write_text("Book Name,Writer,ISBN,Price,Qty,Shelf\nEmma,Jane Austen,0141439580,4.00,3,Fiction\nNo isbn,Someone,,,,\nBad,X,123,,,\n")
    rows = list(transfer.rows_to_observations(transfer.read_csv(path), source="csv", ref_prefix="stock.csv", mapping={"Book Name": "title"}, receive=True))
    first = rows[0][1]
    assert first.title == "Emma" and first.authors == ["Jane Austen"] and first.isbn == "9780141439587"
    assert first.price_cents == 400 and first.quantity == 3 and first.receive == 3 and first.location == "Fiction"
    assert first.source_ref == "stock.csv:2"
    assert rows[1][1].receive == 1 and rows[1][1].isbn is None
    assert isinstance(rows[2][1], ValueError)


def test_csv_bindings_are_the_catalogs_and_odd_ones_kept_as_notes(tmp_path: Path):
    """The catalog's binding is one of its own words: a spreadsheet's "paper" or "Trade Paperback" is read as one,
    and anything else stays in the scan's notes, as written."""
    path = tmp_path / "stock.csv"
    path.write_text("Title,Binding,Qty,Price\nEmma,paper,,\nMiddlemarch,Trade Paperback,,\nNostromo,leather with gilt edges,,\nBad,,lots,\nWorse,,,3.4.5\n")
    rows = [o for _, o in transfer.rows_to_observations(transfer.read_csv(path), source="csv", ref_prefix="stock.csv")]
    assert [o.binding for o in rows[:3]] == ["paperback", "trade_paperback", None]
    assert rows[2].notes == ["binding leather with gilt edges"]
    assert all(isinstance(o, ValueError) for o in rows[3:])
    with pytest.raises(ValueError, match="unknown fields: titel"):
        list(transfer.rows_to_observations(iter([]), source="csv", ref_prefix="x", mapping={"Name": "titel"}))


def _barcode(tmp_path: Path, scale: int = 3) -> Path:
    zxingcpp = pytest.importorskip("zxingcpp")
    from PIL import Image, ImageOps

    symbol = zxingcpp.create_barcode("9780141439808", zxingcpp.BarcodeFormat.EAN13).to_image(scale=scale)
    view = memoryview(symbol)
    image = ImageOps.expand(Image.frombytes("L", (view.shape[1], view.shape[0]), bytes(view)), border=40, fill=255)
    path = tmp_path / "back-cover.png"
    image.save(path)
    return path


def test_barcode_photo_round_trip(tmp_path: Path):
    from bookstore.scan.barcode import image_format, read_isbns

    path = _barcode(tmp_path)
    assert read_isbns(path) == ["9780141439808"]
    assert read_isbns(path.read_bytes()) == ["9780141439808"]
    assert image_format(path.read_bytes()) == "PNG"


def test_a_photo_is_checked_before_it_is_read(tmp_path: Path, monkeypatch):
    from bookstore.scan import barcode

    path = _barcode(tmp_path)
    monkeypatch.setattr(barcode, "MAX_PIXELS", 100)
    with pytest.raises(ValueError, match="megapixels"):
        barcode.read_isbns(path.read_bytes())
    with pytest.raises(ValueError, match="larger than 15 MB"):
        barcode.read_isbns(b"0" * (barcode.MAX_IMAGE_BYTES + 1))


def test_a_copys_condition_is_checked_where_it_is_typed(tmp_path: Path):
    assert transfer.condition("Very Good") == "very_good" and transfer.condition(" ") is None
    with pytest.raises(ValueError, match="condition must be one of"):
        transfer.condition("mint")
    path = tmp_path / "stock.csv"
    path.write_text("Title,Condition\nEmma,Fine\nMiddlemarch,mint\n")
    rows = [o for _, o in transfer.rows_to_observations(transfer.read_csv(path), source="csv", ref_prefix="stock.csv")]
    assert rows[0].condition == "fine" and isinstance(rows[1], ValueError)
