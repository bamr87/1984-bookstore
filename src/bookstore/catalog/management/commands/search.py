"""``bookstore search``: find books in the catalog, or list it sorted and grouped."""

from __future__ import annotations

from enum import Enum
from typing import Annotated

import typer
from django_typer.management import Typer

from ... import search
from ...cli import JsonOption, emit, errors, show_money, table

SortChoice = Enum("SortChoice", {s: s for s in search.SORTS}, type=str)
GroupChoice = Enum("GroupChoice", {g: g for g in search.GROUPS}, type=str)

app = Typer(help="Find books in the catalog (typos forgiven), or list it sorted and grouped.")


@app.command()
@errors
def search_cmd(
    query: Annotated[list[str] | None, typer.Argument(
        help="Words, or prefixes: author: subject: tag: isbn: in: year:1900-1950 value:5-20 status:in_stock. None: every book")] = None,
    in_stock: Annotated[bool, typer.Option("--in-stock", help="Only books with a copy in stock.")] = False,
    sort: Annotated[SortChoice | None, typer.Option(help="Default: relevance with words, value with value:, else title.")] = None,
    desc: Annotated[bool | None, typer.Option("--desc/--asc", help="Sort direction (default: desc for value and added).")] = None,
    group: Annotated[GroupChoice | None, typer.Option(
        help="Group the list; a book is listed under each of its authors or sections.")] = None,
    limit: Annotated[int, typer.Option(help="At most this many books.")] = 25,
    as_json: JsonOption = False,
) -> None:
    """Find books in the catalog (typos forgiven), or list it sorted and grouped."""
    q = search.parse(" ".join(query or []), in_stock=in_stock or None)
    q.limit, q.sort, q.group = limit, sort and sort.value, group and group.value
    q.order = None if desc is None else "desc" if desc else "asc"
    result = search.search(q)
    if as_json:
        emit(result)
        return
    rows = [{**i, "authors": ", ".join(i["authors"]), "price": show_money(i["price_from"]) if i["price_from"] is not None else "",
             "value": show_money(i["value_cents"]) if i["value_cents"] and i["value_basis"] != "similar" else "",
             "total": show_money(i["total_cents"]) if i["total_cents"] is not None else "",
             "where": ", ".join(i["locations"])} for i in result["items"]]
    columns = [("id", "ID"), ("title", "TITLE"), ("authors", "AUTHORS"), ("published_year", "YEAR"), ("value", "VALUE"),
               ("total", "TOTAL"), ("in_stock", "STOCK"), ("price", "FROM"), ("where", "SHELF")]
    table(rows, ([("group_label", group.value.upper())] if group else []) + columns, empty="no matches")
    listed = f" ({result['total']} listings)" if result["total"] != result["books"] else ""
    typer.echo(f"\n{result['books']} book(s){listed}, by {result['sort']}" + (" (closest spellings — nothing matched exactly)" if result["fuzzy"] else ""))
