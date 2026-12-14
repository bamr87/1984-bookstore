from typer.testing import CliRunner

from bookstore.cli import app

from .conftest import LEGACY

runner = CliRunner()


def run(tmp_path, *args, input=None):
    result = runner.invoke(app, ["--db", str(tmp_path / "shop.db"), "--offline", *args], input=input)
    return result


def test_version_and_help():
    assert "1984 Bookstore" in runner.invoke(app, ["--version"]).output
    assert "Commands" in runner.invoke(app, ["--help"]).output


def test_catalog_stock_and_report_offline(tmp_path):
    added = run(tmp_path, "add", "--title", "Jacob's Room", "-a", "Woolf, Virginia")
    assert added.exit_code == 0, added.output
    assert "[pending]" in added.output and "offline" in added.output   # matched when next online; a person may decide now
    accepted = run(tmp_path, "review", "accept", "1", "--receive", "2")
    assert "accepted -> book 1" in accepted.output, accepted.output
    assert "Jacob's Room" in run(tmp_path, "search", "woolf").output
    run(tmp_path, "price", "000001-01", "6.00")
    sold = run(tmp_path, "sell", "000001-01")
    assert "sold 000001-01" in sold.output and "$6.00" in sold.output
    assert "1 sold" in run(tmp_path, "report", "summary").output
    assert "copy.sold" in run(tmp_path, "history", "--book", "1").output
    assert run(tmp_path, "sell", "000001-01").exit_code == 1       # already sold: a clean error, not a traceback
    exported = run(tmp_path, "export", "copies")
    assert exported.output.splitlines()[0].startswith("sku,") and "000001-02" in exported.output


def test_scanner_reads_stdin(tmp_path):
    result = run(tmp_path, "scan", "--receive", "1", input="9780141439809\n9780141439808\n")
    assert "not an ISBN" in result.output
    assert "scan 1 [pending] 9780141439808" in result.output       # offline: waits to be matched online


def test_legacy_import(tmp_path):
    result = run(tmp_path, "import", "legacy", str(LEGACY / "verified_output.csv"))
    assert "recorded 3508 new scan(s)" in result.output
    again = run(tmp_path, "import", "legacy", str(LEGACY / "verified_output.csv"))
    assert "0 new" in again.output and "3508 already known" in again.output


def test_mirror_cards_and_enrich_commands(tmp_path):
    import json

    from .test_cards_enrich import AUSTEN, DRYDEN
    from .test_mirror import PENGUIN_MP, write_dumps

    dumps = write_dumps(tmp_path / "dumps")
    built = runner.invoke(app, ["mirror", "build", str(dumps), "--out", str(tmp_path / "ol.sqlite"), "--jobs", "1"])
    assert built.exit_code == 0 and "BOOKSTORE_OPENLIBRARY_MIRROR=" in built.output, built.output
    env = {"BOOKSTORE_OPENLIBRARY_MIRROR": str(tmp_path / "ol.sqlite")}

    def go(*args):
        result = runner.invoke(app, ["--db", str(tmp_path / "shop.db"), "--offline", *args], env=env)
        assert result.exit_code == 0, result.output
        return result.output

    assert "2026-11-30" in go("mirror", "info")
    assert "OL10W" in go("mirror", "search", "mansfield park", "--author", "Austen, Jane")
    assert "Penguin Books" in go("mirror", "isbn", PENGUIN_MP)

    cards = tmp_path / "cards" / "json"
    cards.mkdir(parents=True)
    for data in (AUSTEN, DRYDEN, {"page": 1500, "status": "blank", "card": None}):
        (cards / f"page-{data['page']:04d}.json").write_text(json.dumps(data))
    imported = go("import", "cards", str(tmp_path / "cards"), "--process")
    assert "recorded 2 new scan(s)" in imported and "1 blank page(s) skipped" in imported and "2 accepted" in imported
    assert "2 with a probable edition, 2 of them with its ISBN" in go("enrich", "--cards-only")
    shown = go("show", "1")
    assert "card p.2379" in shown and "probable" in shown and "9780140430165" in shown
