"""``bookstore seed``: a small, made-up but plausible shop to develop and demonstrate against (UPS-OPS-32).

Every book is a public-domain classic (its author died before 1955, the title was published before 1930),
catalogued as the shop would catalogue a work with no ISBN. The copies, prices, shelves and sales are
invented: no real shop's data, and no network. It goes through the same services as the till and the API,
so the audit trail, SKUs, orders and search vectors are exactly what the app itself would have written.
"""

from __future__ import annotations

import random
from datetime import timedelta
from typing import Annotated, Optional

import typer
from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone
from django_typer.management import TyperCommand

from ....catalog import organize
from ....catalog import services as catalog
from ....catalog.models import Book
from ....inventory import services as inventory
from ....inventory.models import Copy, Location
from ....sales.models import Channel, Order, PaymentMethod
from ....sales.services import quick_sale, return_copy

# (title, author, first published, its first publisher, subjects, shelf). Ordered so a small --books still
# reaches most shelves.
CLASSICS: list[tuple[str, str, int, str | None, list[str], str]] = [
    ("Pride and Prejudice", "Jane Austen", 1813, "T. Egerton", ["Fiction", "Courtship", "England -- Social life and customs"], "Fiction/British"),
    ("Moby-Dick", "Herman Melville", 1851, "Harper & Brothers", ["Fiction", "Whaling", "Sea stories"], "Fiction/American"),
    ("Mrs Dalloway", "Virginia Woolf", 1925, "Hogarth Press", ["Fiction", "London (England)", "Modernism"], "Fiction/British"),
    ("Anna Karenina", "Leo Tolstoy", 1878, None, ["Fiction", "Russia", "Adultery"], "Fiction/European"),
    ("Leaves of Grass", "Walt Whitman", 1855, None, ["Poetry", "American poetry"], "Poetry"),
    ("On the Origin of Species", "Charles Darwin", 1859, "John Murray", ["Science", "Evolution (Biology)", "Natural selection"], "Science"),
    ("Alice's Adventures in Wonderland", "Lewis Carroll", 1865, "Macmillan", ["Children's stories", "Fantasy fiction"], "Children"),
    ("The History of the Decline and Fall of the Roman Empire", "Edward Gibbon", 1776, "Strahan & Cadell", ["History", "Rome -- History"], "History"),
    ("The Great Gatsby", "F. Scott Fitzgerald", 1925, "Charles Scribner's Sons", ["Fiction", "Long Island (N.Y.)", "Wealth"], "Fiction/American"),
    ("Emma", "Jane Austen", 1815, "John Murray", ["Fiction", "Matchmaking", "England"], "Fiction/British"),
    ("Great Expectations", "Charles Dickens", 1861, "Chapman & Hall", ["Fiction", "Orphans", "England"], "Fiction/British"),
    ("Middlemarch", "George Eliot", 1871, "William Blackwood and Sons", ["Fiction", "Provincial life", "England"], "Fiction/British"),
    ("Jane Eyre", "Charlotte Brontë", 1847, "Smith, Elder & Co.", ["Fiction", "Governesses", "Love stories"], "Fiction/British"),
    ("Wuthering Heights", "Emily Brontë", 1847, "Thomas Cautley Newby", ["Fiction", "Yorkshire (England)", "Revenge"], "Fiction/British"),
    ("Walden", "Henry David Thoreau", 1854, "Ticknor and Fields", ["Philosophy", "Nature", "Simplicity"], "Philosophy"),
    ("The Wind in the Willows", "Kenneth Grahame", 1908, "Methuen", ["Children's stories", "Animals -- Fiction"], "Children"),
    ("Crime and Punishment", "Fyodor Dostoevsky", 1866, None, ["Fiction", "Saint Petersburg (Russia)", "Murder"], "Fiction/European"),
    ("My Ántonia", "Willa Cather", 1918, "Houghton Mifflin", ["Fiction", "Nebraska", "Immigrants"], "Fiction/American"),
    ("Songs of Innocence and of Experience", "William Blake", 1794, None, ["Poetry", "English poetry"], "Poetry"),
    ("The Interpretation of Dreams", "Sigmund Freud", 1899, "Franz Deuticke", ["Psychology", "Dreams"], "Science"),
    ("Bleak House", "Charles Dickens", 1853, "Bradbury & Evans", ["Fiction", "Law", "London (England)"], "Fiction/British"),
    ("To the Lighthouse", "Virginia Woolf", 1927, "Hogarth Press", ["Fiction", "Families", "Modernism"], "Fiction/British"),
    ("Adventures of Huckleberry Finn", "Mark Twain", 1885, "Charles L. Webster and Company", ["Fiction", "Mississippi River", "Boys"], "Fiction/American"),
    ("Madame Bovary", "Gustave Flaubert", 1857, "Michel Lévy Frères", ["Fiction", "France", "Adultery"], "Fiction/European"),
    ("Tess of the d'Urbervilles", "Thomas Hardy", 1891, "James R. Osgood, McIlvaine & Co.", ["Fiction", "Wessex (England)"], "Fiction/British"),
    ("Dubliners", "James Joyce", 1914, "Grant Richards", ["Fiction", "Dublin (Ireland)", "Short stories"], "Fiction/Irish"),
    ("The Age of Innocence", "Edith Wharton", 1920, "D. Appleton & Company", ["Fiction", "New York (N.Y.)", "Upper class"], "Fiction/American"),
    ("Frankenstein", "Mary Shelley", 1818, "Lackington, Hughes, Harding, Mavor & Jones", ["Fiction", "Horror tales", "Science fiction"], "Fiction/British"),
    ("Dracula", "Bram Stoker", 1897, "Archibald Constable and Company", ["Fiction", "Horror tales", "Vampires"], "Fiction/British"),
    ("The Time Machine", "H. G. Wells", 1895, "William Heinemann", ["Science fiction", "Time travel"], "Fiction/British"),
    ("Poems", "Emily Dickinson", 1890, "Roberts Brothers", ["Poetry", "American poetry"], "Poetry"),
    ("The Hound of the Baskervilles", "Arthur Conan Doyle", 1902, "George Newnes", ["Detective and mystery stories", "Dartmoor (England)"], "Mystery"),
    ("The Picture of Dorian Gray", "Oscar Wilde", 1891, "Ward, Lock & Co.", ["Fiction", "Portraits", "Hedonism"], "Fiction/Irish"),
    ("The Portrait of a Lady", "Henry James", 1881, "Macmillan", ["Fiction", "Americans -- Europe"], "Fiction/American"),
    ("Twenty Thousand Leagues Under the Seas", "Jules Verne", 1870, "Pierre-Jules Hetzel", ["Science fiction", "Submarines", "Sea stories"], "Fiction/European"),
    ("A Room of One's Own", "Virginia Woolf", 1929, "Hogarth Press", ["Essays", "Women authors", "Feminism"], "Philosophy"),
]

# A first edition of these sits in the locked case: (price, jacket, what a buyer is told).
FIRST_EDITIONS = {
    "Mrs Dalloway": (285000, "good", "First edition, first printing. Original jacket, chipped at the spine ends; light foxing to the endpapers."),
    "The Great Gatsby": (650000, None, "First edition, first printing, without the jacket. Cloth rubbed at the corners; text clean and bright."),
    "The Wind in the Willows": (390000, None, "First edition. Original green cloth gilt; frontispiece present; a former owner's name on the front free endpaper."),
}
CONDITIONS = ["new", "fine", "very_good", "very_good", "good", "good", "good", "fair", "poor"]
SHARE = {"new": 1.0, "fine": 0.9, "very_good": 0.75, "good": 0.6, "fair": 0.4, "poor": 0.25}   # of a new copy's price


class Command(TyperCommand):
    help = "Fill an empty database with a small made-up shop of public-domain classics, for development and demos."

    def handle(
        self,
        books: Annotated[Optional[int], typer.Option("--books", help=f"How many books, 1 to {len(CLASSICS)} (default: all)")] = None,
        force: Annotated[bool, typer.Option("--force", help="Seed a catalog that is not empty: adds only the books it lacks")] = False,
    ) -> None:
        count = len(CLASSICS) if books is None else books
        if not 1 <= count <= len(CLASSICS):
            raise CommandError(f"--books must be between 1 and {len(CLASSICS)}")
        if Book.objects.exists() and not force:
            raise CommandError("the catalog is not empty, so it was left alone; pass --force to add the seed books it lacks")
        with transaction.atomic():
            summary = seed(CLASSICS[:count])
        if not summary["books"]:
            self.stdout.write("Nothing to add: every seed book is already in the catalog.")
            return
        self.stdout.write(
            f"Seeded {summary['books']} books and {summary['copies']} copies ({summary['first_editions']} first editions) "
            f"on {summary['shelves']} shelves; {summary['sales']} sales, {summary['returns']} returned; "
            f"1 collection, {summary['tagged']} tagged books.")


def seed(classics: list[tuple[str, str, int, str | None, list[str], str]]) -> dict[str, int]:
    """Catalogue ``classics`` (skipping any already there by title and author), stock them, and sell a few."""
    rng = random.Random(1984)   # the same shop every time
    now = timezone.now()
    added: list[tuple[int, str]] = []
    copies: list[dict] = []
    first_editions = 0
    for title, author, year, publisher, subjects, shelf in classics:
        if Book.objects.filter(title__iexact=title, book_authors__author__name__iexact=author).exists():
            continue
        book_id = catalog.add_book(title=title, authors=[author], published_year=year, publisher=publisher, subjects=subjects,
                                   source="seed", language="eng")
        added.append((book_id, title))
        new_price = rng.randrange(1200, 3200, 50)
        for _ in range(rng.choice((1, 1, 2, 3))):
            condition = rng.choice(CONDITIONS)
            price = max(300, round(new_price * SHARE[condition] / 25) * 25)
            copies += inventory.receive(
                book_id, condition=condition, price_cents=price, cost_cents=round(price * rng.uniform(0.2, 0.4) / 5) * 5,
                location=shelf, acquired_at=now - timedelta(days=rng.randrange(30, 400)), source="seed",
                weight_grams=rng.randrange(250, 950, 10))
        if title in FIRST_EDITIONS:
            price, jacket, notes = FIRST_EDITIONS[title]
            inventory.receive(book_id, condition="very_good", price_cents=price, cost_cents=price // 3, location="Rare Books/Locked Case",
                              acquired_at=now - timedelta(days=rng.randrange(90, 700)), source="seed", first_edition=True,
                              jacket_condition=jacket, condition_notes=notes, weight_grams=rng.randrange(400, 900, 10))
            first_editions += 1
    if not added:
        return {"books": 0}

    organize.create_collection("Staff Picks", "The books we press on friends")
    organize.add_to_collection("Staff Picks", *[book_id for book_id, _title in added[::4]])
    tagged = 0
    for book_id, title in added:
        if title in ("Pride and Prejudice", "Mrs Dalloway", "The Great Gatsby", "Middlemarch"):
            organize.tag(book_id, "book club")
            tagged += 1
        if title in ("Alice's Adventures in Wonderland", "The Wind in the Willows", "Walden"):
            organize.tag(book_id, "gift idea")
            tagged += 1

    # A few weeks of trade: two at the till, one through the web store, one on eBay; the first comes back.
    plan = [(Channel.STORE, PaymentMethod.CASH, 20), (Channel.STORE, PaymentMethod.CARD, 12), (Channel.WEB, None, 5),
            (Channel.EBAY, None, 1)]
    sold: list[Order] = []
    for (channel, method, days_ago), copy in zip(plan, copies[: len(plan)], strict=False):
        sold.append(quick_sale(copy["sku"], channel=channel, payment_method=method, sold_at=now - timedelta(days=days_ago)))
    returns = 0
    if sold:
        return_copy(copies[0]["sku"], reason="a duplicate of a gift")
        returns = 1
    return {"books": len(added), "copies": len(copies) + first_editions, "first_editions": first_editions,
            "shelves": Location.objects.filter(copies__isnull=False).distinct().count(), "sales": len(sold), "returns": returns,
            "tagged": tagged, "in_stock": Copy.objects.filter(status="in_stock").count()}
