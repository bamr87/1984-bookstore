# The digitized inventory cards

> The 4,214 pages of `book-inventory-combined.pdf` as enhanced images and checked JSON, the shop catalog built from them, and the catalog's cover images.

Each page of the PDF is a photo of one 5×3 inventory card: typewritten author, title, publisher, list price and binding, with handwritten receipts, costs and stock counts added over the years. [tools/digitize](../tools/digitize/README.md) turned every page into an image and a JSON record with OCR and a small vision model. The bookstore app then matched the cards against a local copy of Open Library to make the catalog.

Everything here is derived: it can be rebuilt from the PDF with the steps at the end.

## What is in this folder

| Path | What it holds |
| --- | --- |
| `pages/page-NNNN.png` | 4,214 enhanced page images: background flattened, denoised, contrast raised, deskewed, sharpened |
| `json/page-NNNN.json` | 4,214 records, one per page: the image details, every OCR read, the model's reading, the checked card, its status, confidence, flags and repairs |
| `cards.json` | All 4,214 cards in one file (the checked fields only), with the pipeline description and the summary counts below |
| `covers/` | 6,722 cover images from Open Library: 3,361 covers, each at sizes M and L, named `<cover id>-<size>.jpg` |
| `bulk-accept-plan.txt` | The list of 270 matches accepted in bulk at a score of 0.80 or more, written before they were applied |

The catalog itself is `bookstore.db` at the repository root. Like every shop database it is never committed (`*.db` is in `.gitignore`).

## How the pages came out

| Status | Pages | Meaning |
| --- | ---: | --- |
| ok | 2,871 | Every check passed |
| review | 614 | A check failed or the model was unsure: a person should look |
| blank | 729 | No card on the page (backs, separators, empty scans) |

The 786 cards that failed a check on the first reading were read a second time at higher resolution, with the first reading and its problems in the prompt. Of those second reads, 515 confirmed the first reading, 172 resolved the problem, 27 corrected a field and 72 kept the first reading.

The most common reasons a card went to review were costs that don't match the list price less the discount (383 cards) and list prices that no OCR read bears out (280). Next came 30 cards with no title read and 14 titles that no OCR read bears out.

Repairs were applied without a review when the card's own logic settled them. 1,536 inventory rows that repeated a receipt were removed. 864 ditto marks became the publisher. 429 stock counts that the model put in the cost were moved, and 326 receipts were moved out of the counts. 64 costs were one handwritten digit off the list price less the discount and were corrected to that amount.

### Accuracy on hand-checked cards

Eleven cards spread across the PDF were transcribed by hand and compared with the final JSON. Overall agreement is 0.905.

| Field | Agreement |
| --- | ---: |
| binding, section, code, discount, cost, received dates | 1.00 |
| author, title, source, list price | 0.91 |
| publisher | 0.82 |
| inventory counts (date, sold, on hand) | 0.40 |

"ok" is not a guarantee. One ok card reads a list price of 3.95 where the card says 6.95, and another reads "DA & JURREALISM" for "DADA & SURREALISM". The handwritten inventory counts are the weakest field: use them as a hint, not as stock figures.

## The catalog built from the cards

| | Count |
| --- | ---: |
| Cards with a title, recorded as scans | 3,483 |
| Accepted automatically (score of 0.88 or more) | 2,649 |
| Accepted in bulk (score of 0.80 or more, see the plan) | 242 |
| Accepted on a second opinion (`qwen2.5:14b`, with the matcher agreeing) | 138 |
| Accepted on Claude Opus 5.5's verdict: the hardest cards, and those the audit sent back | 408 |
| Waiting in the review queue | 46 |
| Books in the catalog | 3,380 |
| Books with Open Library's editions ranked against the card | 3,376 |
| Books with a probable edition | 1,201 |
| Probable editions that have an ISBN | 1,131 |
| Books with a confirmed ISBN | 0 |
| Books with a cover image | 2,519 |

No book carries an ISBN yet. The cards never printed one, and a probable edition is only the best guess from publisher, price, year and binding. A person confirms it on the book's page, and only then does its ISBN become the book's (see [docs/intake.md](../docs/intake.md)).

A copy's copyright page is better evidence than its card. Scanning it with ocrmd and attaching it moves the right edition to the top (see [docs/book-text.md](../docs/book-text.md)).

Every carded book was in print when the shop received it, so only editions printed by its first receipt, or by 1984, are ranked. 92 books matched to a later duplicate of their work in Open Library were moved to the earlier record, and 274 first years were corrected. A first year after 1984 is gone from the catalog; 205 books have no first year where none could be found (see [docs/intake.md](../docs/intake.md#the-cards-dates)).

The catalog is also loaded into the graph database and embedded for search by meaning. That covers the books, cards, sections and edition links, plus 745,718 Open Library works with five or more editions (see [docs/ai-and-graph.md](../docs/ai-and-graph.md)).

## Market value

Better World Books' prices come through Open Library's price lookup (see [docs/market-value.md](../docs/market-value.md)). They were collected in four runs at one request a second, from 2026-12-11 to 2026-12-13. The later runs asked about the newly matched books' editions, and about up to eight more editions for each book no used copy had been found for (`--deeper`).

| | Count |
| --- | ---: |
| ISBNs asked | 9,832 |
| ISBNs with a price | 4,506 |
| ISBNs with a used copy on offer | 3,240 |
| Books valued from their own edition's used copies | 696 |
| Books valued from other editions of the work | 1,388 |
| Books valued from the priced books most like them | 1,296 |
| Confidence | 240 high, 1,202 medium, 1,937 low |

Every book also carries the shop's base price of $19.84 (`BOOKSTORE_BASE_PRICE`), and its total is the base plus the estimated value. For one copy of each of the 3,380 books:

| | |
| --- | ---: |
| Estimated value | $31,848.31 |
| Base prices (3,380 × $19.84) | $67,059.20 |
| **Total** | **$98,907.51** |

Of the 2,084 books the market priced, the median value is $6.70. A book with no used price gets the median of the narrowest group of at least 20 priced books that share its binding, the list-price band on its card, and its kind of press (university, college or museum, or not).

The prices are asking prices, not sales, and mostly Better World Books' own price list. In the first run, 369 of 2,064 ISBNs with a used copy were priced at exactly $5.96. Condition is not considered.

The books worth most, at medium or high confidence, are:
- Eliade's *Zalmoxis: The Vanishing God* ($221.71, three copies of the University of Chicago Press edition, under Open Library's record for the French original *De Zalmoxis à Gengis-Khan*);
- *Homo loquens* ($96.13);
- Millay's *Collected sonnets* ($88.51);
- *The Complete Greek Tragedies: Euripides* ($88.45);
- Wiesel's *The town beyond the wall* ($88.43).

Each rests on one to four copies on offer, so check before pricing by it.

## Signs of rarity

4 books read rare and 108 scarce (`bookstore market rare`). The rare ones are:
- *The Codex Pérez and the Book of Chilam Balam of Maní*;
- *Satrianum*;
- Feinberg's *Doing & Deserving*;
- *The Drama of Nommo*.

For each, the market knows an ISBN, nobody offers a copy, and a seller asks a high price. A seller's asking price counts only for the book's own edition, or, without one, for the editions ranked against its card. *The Fellowship of the Ring* is not scarce for a $793.13 price on a 1975 printing when the shop's 1977 printing sells for $7. These are signs, not appraisals: check a rare-looking book by hand (printing, condition, jacket) before pricing it.

## The audit

Claude Sonnet 5.5 reviewed every accepted card against its book, 3,444 in all, for accuracy. It found 669 problems on 581 books; they are in [audit-2026-12-13.csv](audit-2026-12-13.csv), most severe first, each with what is wrong and, where it was sure, the fix:

| Finding | High | Medium | Low |
| --- | ---: | ---: | ---: |
| The wrong book (a biography for the subject's own book, another volume, a study guide) | 10 | 12 | 0 |
| A doubtful match | 0 | 27 | 14 |
| A wrong first year | 150 | 109 | 49 |
| Authors (a translator listed as author, one person under several spellings, junk) | 15 | 77 | 88 |
| Title | 8 | 12 | 26 |
| Publisher | 1 | 8 | 36 |
| Probable edition | 0 | 17 | 10 |

The first years were the systematic problem. Open Library dates a work by its earliest edition, junk or not, which put *Middlemarch* in 1800 and *Catch-22* in 1904. `bookstore enrich` now reads past those dates (see [docs/openlibrary-mirror.md](../docs/openlibrary-mirror.md)), and 60 of the flagged years have changed since. Most of the rest are reprint years where Open Library lacks the first edition; the CSV gives the year to check.

The 303 cards Claude Opus matched were audited the same way: one medium-severity wrong book and four doubtful matches, against 10 high-severity wrong books among the 3,141 earlier matches.

Then the wrong matches were put right. The 129 cards the audit found on the wrong book, on a doubtful match, or merged with other volumes into one book were reopened (`bookstore review reopen`) and judged again by Claude Opus. It accepted 122, 27 of them as volumes with books of their own: Woolf's letters and diary, Nin's diary, Langer's *Mind*, the Loeb Ammianus and Celsus, Popper's *Open Society*. A second Sonnet audit of those 122 found one volume still on another's book, since fixed, and no other clear error. The CSV keeps the first audit's findings as they were.

How complete the 3,380 book records are:

| Each book has | Books | Share |
| --- | ---: | ---: |
| An author | 3,369 | 99.7% |
| A publisher | 3,366 | 99.6% |
| A binding | 3,348 | 99.1% |
| A first year | 3,186 | 94.3% |
| Subjects | 2,673 | 79.1% |
| A cover image | 2,519 | 74.5% |
| A market price | 2,084 | 61.7% |
| A probable edition | 1,201 | 35.5% |
| A description | 1,037 | 30.7% |

Prices are kept as history: run `bookstore market collect` again after a month (the default freshness) to add a second reading.

## Using it

The repository's `.env` points the app here:

```bash
BOOKSTORE_DB=bookstore.db
BOOKSTORE_CARD_IMAGES=book-inventory-digitized
BOOKSTORE_COVERS=book-inventory-digitized/covers
BOOKSTORE_PROVIDERS=openlibrary
BOOKSTORE_OLLAMA_URL=http://127.0.0.1:11434
```

Then `bookstore serve` and open <http://127.0.0.1:8040>. A book's page shows its card image beside the record. The review queue holds the 46 cards that need a person, each with its reviewer's note.

Search by meaning, related books and Ask need an Ollama server with `nomic-embed-text` and `qwen3:8b`. Ranking editions again (`bookstore enrich`) needs the Open Library mirror (see [docs/openlibrary-mirror.md](../docs/openlibrary-mirror.md)).

## Rebuilding it

1. Digitize the PDF: `tools/digitize/run.sh book-inventory-combined.pdf work out legacy/combined_output.csv` (about 6 hours on one 16 GB GPU).
2. Build the Open Library mirror (see [docs/openlibrary-mirror.md](../docs/openlibrary-mirror.md)) and set `BOOKSTORE_OPENLIBRARY_MIRROR`.
3. Make the catalog:

```bash
bookstore import cards out --process     # record and match every card
bookstore review bulk --min 0.8          # see what would be accepted
bookstore review bulk --min 0.8 --apply
bookstore enrich --cards-only            # rank each book's editions against its card
bookstore covers fetch book-inventory-digitized/covers
bookstore embed                          # search by meaning
bookstore graph sync-shop                # the shop's layer in the graph, if Neo4j is set up
```

The cover images are the publishers' cover art, served by Open Library. They are here to show the shop's own catalog: don't republish them.
