# Market value

> What the shop's books are worth on the open market: prices for every ISBN from Better World Books (through Open Library) and eBay, kept as history, and an estimated retail value for each book with its basis and confidence.

The inventory cards say what the shop paid and charged in 1978–84. They don't say what a copy sells for now. `bookstore market collect` asks the open market about every ISBN the catalog can be priced by, keeps every answer, and values each book from the closest prices it has.

Every value is an estimate for a used copy in ordinary condition, built from sellers' prices. It is a starting point for pricing a copy, not an appraisal.

The code is the market app: `src/bookstore/market/services.py` (the sources, collecting and valuing), `rarity.py` (the signs of rarity), `api.py` (the endpoints) and the `bookstore market` command (`market/management/commands/market.py`).

## Where the prices come from

| Source (`BOOKSTORE_MARKET_SOURCES`) | What it gives | Needs |
| --- | --- | --- |
| `betterworldbooks` (the default) | Better World Books' price for a used copy and how many it has, the same for new copies, and a "market price". It comes through Open Library's price lookup (`openlibrary.org/prices.json?isbn=…`) | Nothing: no key. The lookup is undocumented and could change |
| `ebay` | Fixed-price listings in eBay's Books category from the Browse API. Searched by ISBN, or for a book with no ISBN, by title and the author's surname, keeping only listings whose title matches the book's. Gives the count of used and new listings, their medians, and the lowest and highest | An application key pair from [developer.ebay.com](https://developer.ebay.com): `BOOKSTORE_EBAY_CLIENT_ID` and `BOOKSTORE_EBAY_CLIENT_SECRET`. The default allowance is 5,000 calls a day |

Both give asking prices, not what copies actually sold for. Better World Books' used prices are mostly its own price list: in the first run over the catalog, 369 of the 2,064 ISBNs with a used copy were priced at exactly $5.96. eBay keeps sold prices behind its restricted Marketplace Insights API. No free, documented source of used-book sale prices was found. ISBNdb sells prices only on its $99.99-a-month plan and up; the rest are scrapers.

## Which ISBNs price a book

A book is priced through the ISBNs closest to the shop's copy. Each one's relation is kept in `market_isbns`:

| Relation | The ISBN is |
| --- | --- |
| `confirmed` | The book's own ISBN, confirmed by a person |
| `probable` | The edition its card or copyright page points to ([openlibrary-mirror.md](openlibrary-mirror.md#editions-from-the-card)), not yet confirmed |
| `edition` | Another of the up to three editions ranked against its card |
| `work` | For a book whose ranked editions carry no ISBN: up to two other editions of the same work from the local Open Library mirror. With `bookstore market collect --deeper`, a book no used copy was found for gets up to eight more, from all of Open Library's records of the work. These are recorded, so valuing again later doesn't need the mirror |

Other editions are taken closest to the shop's copy first. English editions come first, then, for a carded book, the editions printed by the card's date, the latest of them first: the printing in print when the shop bought it. Later reprints follow, earliest first, as stand-ins. A book with none of these can be priced only by an eBay title search.

## How a book is valued

The value comes from the first of these that has a used price:

| Step | Value | Confidence |
| --- | --- | --- |
| 1. Used copies of its own edition (`confirmed` or `probable`) | The median of the used prices | High with two or more prices or three or more copies on offer, else medium |
| 2. Used copies of other editions (`edition`, `work`) | The lowest of the used prices | Medium with two or more prices or three or more copies, else low |
| 3. eBay listings found by title | The median of the matching used listings | Medium with five or more listings, else low |
| 4. No used price at all | The median value of the priced books most like it, in the narrowest group of at least 20: the same binding, list price band on the card and kind of press; then the same binding and band; then the same binding; then all priced books. The low and high figures are that group's quartiles | Low (basis `similar`) |

The order follows how a bookseller prices. A copy on offer is real, and the shop's own edition says more than another edition does.

A "market price" is kept and shown but never sets a value. Where a used copy is on offer, Better World Books' market price runs close to it: in the first run over the catalog, a median of 1.11 times the used price across 2,001 ISBNs, so it adds nothing. Where no copy is on offer, it is an asking price for a scarce book, often set by repricing software. The 371 ISBNs priced that way ranged up to $913.91. Among the editions ranked for the shop's *Fellowship of the Ring*, one 1975 Ballantine paperback carries a market price of $793.13, while used copies of the probable edition sell for about $7. A book whose own edition has only a market price gets the similar-books value, and its explanation names the price it left out. That rule moved 74 books from market-price values (up to $499.79) to the similar-books value.

Another edition's used copies are valued by the lowest price, not the median, because a reader who wants the work buys the cheapest copy. A scarce edition's asking price can be far above what a copy fetches: when its own edition had no offer, *Johnny Got His Gun* had one Bantam paperback edition at $74.30 and another at $24.99, and the value is $24.99. The low and high figures still show the whole spread.

Each value keeps a one-line explanation, which the book page shows. For example: "Used copies of the probable edition (not confirmed), ISBN 9780345272584: Better World Books $7.06 (1 copy)." It also keeps the prices behind it and the ones it set aside: `detail.used` and `detail.other`, or for a similar-books value, `detail.set_aside`. A probable edition is still not the book's ISBN; only a person confirms that.

A book with no used price is compared on three traits, each of which goes with higher used prices among the 1,540 market-priced books:
- its binding;
- the list price on its card, in 1978-84 dollars, banded at $3, $5, $8, $15 and $30;
- whether a university, college or museum published it.

The correlation is loose: Spearman 0.26 for the card's price. Still, a university-press paperback listed at $5–8 has a median value of $9.56, and an ordinary paperback listed under $3 has $6.11. On the catalog, the similar-books estimates now run from $6.04 to $12.75 (26 distinct figures), instead of one median for every paperback. A book with no binding recorded is compared across bindings, on its card price and press.

The book's condition is not considered. A fine first printing and a reading copy get the same estimate.

## Signs of rarity

`bookstore.market.rarity` reads each book's signs of being rare from what the catalog already holds, with the points each sign adds and a sentence that says why:

| Sign | Points |
| --- | --- |
| No copy of any of its ISBNs on offer, though the market knows them | 25 |
| No seller lists any of its ISBNs | 10 |
| Only one copy on offer | 10 |
| A seller asks $75 or more ($25 or more) where nobody offers a copy | 25 (15) |
| Used copies sell for $50 or more ($25 or more) | 30 (15), halved at low confidence |
| Open Library knows a single edition of the work (2–3, 4–6) | 15 (10, 5) |
| Its edition was printed by 1950 (by 1965) | 10 (5) |
| Listed at $25 or more ($15 or more) on its card | 10 (5) |

A score of 60 or more reads **rare**, and 35 or more **scarce**. The edition count is `books.edition_count`, summed over Open Library's duplicate records of the work by `bookstore enrich`. Rarity is worked out again each time the books are valued, and kept in `book_rarity`.

These are signs, not an appraisal. A rare-looking book is one to check by hand before pricing: its printing, its condition, a dust jacket, a signature. The asking prices that `market.services` sets aside from the value are one of the signs, which is the use they have.

Rarity shows on book pages, as a pill on search results and Browse tiles, in Browse (a filter, a sort and a grouping), as `rarity:rare` and `rarity:scarce` in the search box, in Insights ("Possibly rare"), in `bookstore market rare`, in the CSV export, in the MCP tools and on the graph's `ShopBook` nodes.

## What is kept

| Table | Holds |
| --- | --- |
| `market_quotes` | Every answer from every source, as history. Each row has the ISBN (or, for a title search, the book and the query), whether anything was found, the used and new price and count, the market price, the lowest, median and highest listing, the currency, a link for people, the source's answer, and when it was asked. Prices are integer cents |
| `market_isbns` | Which ISBNs price which book, and how each relates to it |
| `book_values` | Each book's value: the figure, a low and a high, the currency, the basis (`edition`, `work`, `title`, `similar`), the confidence, how many prices and copies it rests on, the explanation and the detail. It is rebuilt whenever books are valued |

The market app's models are these tables (`src/bookstore/market/models.py`), in the shop's Postgres database. A merge moves a dropped book's title-search prices to the book it is merged into. Every collection writes one `market.collected` event to the audit trail, with how many were asked, found and valued; a refresh of one book (the command's `--book`, or the API) carries that book's id and the account that asked. `book_rarity` holds each book's signs, rebuilt with the values.

## Collecting

```bash
bookstore market collect                 # every book; skips anything asked within BOOKSTORE_MARKET_MAX_AGE_DAYS (30)
bookstore market collect --book 308      # one book
bookstore market collect --limit 500     # at most 500 questions this run; the rest wait for the next
bookstore market collect --refresh       # ask again even about recent prices
bookstore market value                   # value every book again from the prices kept (no network)
bookstore market show 308                # a book's value, its explanation, the latest prices and its card's price
bookstore market summary                 # coverage, totals, the books worth most
```

Better World Books is asked about one ISBN a second (`BOOKSTORE_REQUEST_INTERVAL`), so a catalog of a few thousand books takes about an hour the first time. Prices are saved as they come in, so a run can be stopped and started again. A source that answers 401, 403 or 429 is skipped for the rest of the run. With `bookstore market collect --offline` (or `BOOKSTORE_OFFLINE`), nothing is asked.

On a book's page, "Check prices now" asks the sources about that book alone (`POST /api/v1/books/{id}/market`, staff only). No database transaction is held while a source is being asked: each answer is saved as it comes in. Two valuations at once, a command and a refresh, take turns at rewriting `book_values` and `book_rarity` instead of interleaving.

## Base price and total

Every book carries the shop's base price beside its estimated value. It is $19.84 unless `BOOKSTORE_BASE_PRICE` says otherwise, and 0 turns it off. The **total** is the two added: `book_values.base_cents` and `book_values.total_cents`. The total is a generated column Postgres computes, so every sum and sort agrees with its parts. Valuing again, with `bookstore market value` or after a collection, writes the current base price.

The total shows on Browse tiles and search results ("$26.90", with "?" when the value's confidence is low), in Browse's list, on the book page (where it is also the suggested price when receiving copies), in Insights, in `report summary`, `report by` and `market summary`, in the CSV export (`base_price`, `total`), in the API and MCP tools, and on the graph's `ShopBook` nodes. On the catalog, one copy of each of the 3,380 books comes to $98,907.51: $31,848.31 of estimated value and $67,059.20 of base prices.

## Where values show up

| Where | What |
| --- | --- |
| Book page | A "Market value" section: the estimate with its range and confidence, its basis and explanation, the card's 1978–84 list price, and a table of each source's latest price per ISBN, linked to the source. Also a "Market value" fact, and the estimate as the suggested price when receiving copies |
| Search | `value:20-` (20 and up), `value:-5`, `value:5-20`: books the market priced, most valuable first. A value borrowed from similar books doesn't count. Results show `≈ $7.06` on books the market priced, `≈ $7.06?` when the confidence is low |
| Insights | Market value of one copy of each book, books priced by the market, a "Worth most" list (medium and high confidence only), and a market-value column in each breakdown |
| API | `value` on `GET /api/v1/books/{id}`; `GET`/`POST /api/v1/books/{id}/market`; `GET /api/v1/market`; `market` in `GET /api/v1/analytics/summary`; `value_cents` in search results and breakdowns |
| CLI | `bookstore market …`; a `market` line in `report summary`; a market-value column in `report by` |
| CSV | `estimated_value`, `value_basis` and `value_confidence` in `books.csv` |
| MCP | `book_market_value(book_id)` and `market_summary(limit)`; `shop_book` and `shop_search` include the value ([ai-and-graph.md](ai-and-graph.md)) |
| Graph | `value_cents` and `value_basis` on each `ShopBook` after `bookstore graph sync-shop` |

## Keeping it fair to the sources

Requests go out one at a time, at Open Library's pace, under the app's own user agent (`BOOKSTORE_USER_AGENT`), with no personal details. Each ISBN is asked once per source per run and not again for a month. Links to Better World Books go to the shop itself, not through Open Library's affiliate redirect.
