# Intake: scanning, matching and review

> How a scanned book becomes a catalog entry: the scan sources, the matching passes and their scores, the review queue, and when stock is received.

## The path of a scan

Every way a book comes in produces an **observation** (`core.records.Observation`): what the scan saw, kept close to verbatim. That includes an ISBN, a title, authors, a price, a quantity, a binding, a shelf and any notes, plus the raw record (the card's full OCR text, the CSV row). `record` in `bookstore/intake/services.py` stores it as a **scan** (`intake.Scan`) with status `pending`. A scan with a source reference (a file name or a CSV row) is stored only once, so running an import again is safe, even when two imports run at once.

`process` then matches it:

| Outcome | When | Status |
| --- | --- | --- |
| Accepted automatically | the best candidate scores at least `BOOKSTORE_AUTO_ACCEPT` (0.88), or the ISBN is already in the catalog | `accepted`, resolution `auto` |
| Waiting for a person | anything less, including no candidates | `review`, with up to five ranked candidates and a note |
| Not yet matched | the lookup failed or the shop is offline with nothing cached | stays `pending`, with a note saying why |

From review, a person can **accept a candidate**, **catalog the scan as scanned** (an unverified entry built from the scan's own title and author, with optional corrections), **retry** it, which asks the providers again and bypasses the cache, or **reject** it. `bookstore review bulk --min 0.75` (or `POST /api/v1/scans/accept-best`) shows a plan for accepting every best candidate at or above a score, and `--apply` carries it out.

Every change of a scan's status takes the scan's row lock and checks its status again under it. The counter, the review page and a batch can reach for the same scan at once, and a scan accepted twice would catalog and stock its book twice: the second request is told the scan is already accepted. A scan a person resolves while a batch or a model is still matching it stays as the person resolved it. Each acceptance, rejection and reopening is an event in the audit trail, with the staff member who did it when it came through the API.

When a scan is accepted, the scan's `receive` count of copies goes into stock with its price, cost, condition and location (or the card's section). A scan at the counter with `--receive 1` therefore both catalogs and stocks the book. An import receives nothing unless you pass `--receive`.

## Scan sources

| Source | Command / endpoint | What it reads |
| --- | --- | --- |
| Barcode scanner | `bookstore scan` (stdin), the web Scan box | The ISBN the scanner types; an 18-digit EAN with a price add-on is cut to its ISBN |
| Barcode photo | `bookstore scan photo.jpg`, `POST /api/v1/scans/image` | EAN-13 symbols via zxing-cpp (`pip install '1984-bookstore[scan]'`); up to 15 MB and 50 megapixels, its format read from the bytes. The photo is kept in the media storage under a name of the shop's making and served with each scan it made at `/api/v1/scans/{id}/image` |
| Typed | `bookstore add ISBN`, `--title/--author`, `POST /api/v1/scans` | ISBN-10 or ISBN-13, checksum verified |
| Spreadsheet | `bookstore import csv FILE [--map "Col=field"]` | Columns are recognised by name (isbn, title, author, price, qty, condition, shelf …); authors are split on `;`. A binding is read as one of the catalog's ("paper" is `paperback`); one it cannot read stays in the scan's notes, as written |
| Digitized cards | `bookstore import cards FOLDER` | The per-page JSON from `tools/digitize` (`bookstore/scan/cards.py`): the card's fields already sorted (title, authors, publisher, binding, section, list price, cost, first quantity received), and the whole card (receipts, stock counts, image, digitizing flags) kept in the raw record for the book page. Blank pages are skipped; nothing is received. The page image is served at `/api/v1/scans/{id}/image` when `BOOKSTORE_CARD_IMAGES` names the folder holding `pages/` |
| Inventory cards | `bookstore import docai FOLDER` | Google Document AI JSON (`bookstore/scan/docai.py`): `book_title` / `book_author` entities plus the card text, from which the price, quantity, binding, date and unclassified lines are read |
| 2023 data | `bookstore import legacy [verified_output.csv]` | One scan per card (`bookstore/intake/transfer.py`). The old ISBN is kept only as a hint (see below) |
| A scanned book | `bookstore text import EXPORT --create` | An ocrmd document's catalogue entry (title, author, ISBN from its `document.yaml`) when no book exists for it yet. Its pages then attach to that book ([book-text.md](book-text.md)) |

## Matching

Providers are Open Library (no key) and Google Books (only with `GOOGLE_BOOKS_API_KEY`: the keyless quota is shared and usually spent). `Lookup` in `bookstore/enrich/providers.py` caches every answer in the database (`lookup_cache`) for `BOOKSTORE_CACHE_DAYS`, waits `BOOKSTORE_REQUEST_INTERVAL` seconds between requests, and skips a provider for the rest of a run after it answers 403 or 429. A command makes one Lookup per run and the web app one per request; the wait between requests is kept per process, so requests arriving together still take turns. A failed lookup never stops a batch: the scan stays pending with the error in its note.

Every command that looks things up takes `--offline` (`add`, `scan`, `process`, `import … --process`, `review retry`, `review rematch`): it answers only from the cache and asks no provider, as `BOOKSTORE_OFFLINE=1` does for everything.

`find_candidates` in `bookstore/enrich/matcher.py` asks in passes, and each pass runs only while nothing scores well enough:

1. **The scanned ISBN** gives the exact edition. That is the whole search when a provider knows the ISBN.
2. **The ISBN hint** (a legacy guess) looks up the edition behind it, but that edition is scored like any other candidate.
3. **Title + author.**
4. **The author text as a title.** This runs when the record looks swapped or has no title: cards put `Watership Down` in the author field.
5. **Free text** over both fields.
6. **Every work by the author**, scored on the title. This catches titles misread beyond what a search forgives (`Fride &prejudice.` → *Pride and Prejudice*).

## Scores

`score` in the same module returns a value from 0 to 1 and the reason for it, and the review queue shows both.

- A scanned ISBN that equals the candidate's scores **1.0**.
- Title and author similarities are **calibrated**. Edit-distance ratios give unrelated titles of similar length about 0.5 and unrelated names about 0.3, so anything below a floor (0.4 for titles, 0.5 for authors) counts as zero, and the range above the floor is stretched back to 0..1.
- The score is **0.6 × title + 0.4 × author**. An author match cannot rescue a title that doesn't match: when the title scores under 0.5, the total is capped just above it.
- A **title alone** is capped at 0.8, below auto-accept. "Persuasion" with no author is a likely match, never a certain one.
- Each candidate is also scored with title and author **swapped**, at a small penalty (×0.97) so that the record as captured wins a tie. Reading a `Last, First` string as a title costs much more (×0.6): `Strachey, Lytton` is a person, not the biography *Lytton Strachey*.
- An **ISBN hint** whose edition also agrees on title and author adds 0.05.
- A scan from the 1978-84 **inventory cards** carries the latest year its book can have been published (`Observation.published_by`): its first receipt between 1978 and 1984, else 1984. A receipt outside those years is a later reorder or a misread date, and says nothing about the printing. A work whose first edition came later than that is a later record of it, since Open Library holds many duplicates, so it costs a lot (×0.6), and an earlier record wins. A book scanned at the counter today has no such limit.
- Ties go to the candidate with more editions (the novel *Watership Down* over the film).

## The cards' dates

Every carded book was in print when the shop received it. The same limit narrows the reference search everywhere:

- **Matching:** a later record of the work loses to an earlier one (above).
- **Editions:** `bookstore enrich` ranks only the editions printed by the card's first receipt, or by 1984 for a card without one. A later printing is not a candidate, unless its ISBN is printed in the copy itself (see [book-text.md](book-text.md)).
- **Records:** a carded book matched to a record whose first edition is later is moved to the earlier record its card's editions were found under, and gets that record's year. With no earlier record, its year is cleared rather than kept wrong. On the catalog this moved 92 books and corrected 274 first years, for example *Story of Philosophy*, shown as 2025.
- **Prices:** the ISBNs that price a book prefer the editions printed by then (see [market-value.md](market-value.md)).

## A second opinion on the review queue

`bookstore review rematch --model qwen2.5:14b` (`bookstore/intake/rematch.py`) puts each card in review to a local language model, a different one from the vision model that read the cards. The model reads the card and names its book: the title, the authors as people's names, and the publisher. It splits "Nowak & Durrant", rewrites "Lawrence, DH", and notices a title and author swapped. Its reading is searched beside the card's own, once under each author it names. Then it picks one of the candidates, or none.

A scan is accepted only on two keys. The model must pick a candidate with high or medium confidence. The matcher must score that candidate at least `auto_accept` against the model's reading and at least `review_floor` against the card as typed, so a model cannot talk a card into a book it does not resemble. And the work must have been in print by the card's date. Every other scan stays in review with the model's pick first and its reason in the note. Every verdict is kept in `scan_rematches`. `--dry-run` asks the model and changes nothing, and `--scan` limits a run to given scans.

Over the 486 cards in review, `qwen2.5:14b` accepted 142 (138 of them at high confidence), suggested a match for 294 and found nothing for 50. The whole run took about 30 minutes on one 16 GB GPU, and nothing failed.

A sample of 45 of the accepted matches was checked by hand, and all 45 are right. Most of them were cards the matcher scored low on a name written "Eliot, TS" or "Shaw, GB", or two authors joined by "&". The matcher now reads run-together initials as initials (`core.text.person_name`).

The suggestions include *Dearest Isa* for a card about Robert Browning's letters to Isa Blagden, and Lanham's *Style* for "STYLE An Anti-Textbook". A one-word main title is shown as a candidate but never accepted unseen.

## Undoing a match

`bookstore review reopen SCAN… --note TEXT` sends accepted cards back to review, detached from their books. Use it for a wrong match, or for separate volumes merged into one book because Open Library records the set as one work. A book with nothing else on it (no other card, copy or scanned text) is removed with the card. Each reopening is logged as `scan.reopened`.

## An outside reviewer for the hardest cards

What neither the matcher nor a local model can settle goes to a stronger reviewer, a person or a model such as Claude:

- `bookstore review sheet --out sheet.jsonl` writes every card in review as a JSON line: what the card says, the local model's reading and pick, and up to ten candidate works from the mirror, each with its first year, its edition count, and who printed it by the card's date.
- The reviewer answers one JSON line per card: `{"scan", "decision": "match" | "none" | "unsure", "work": "OL…W", "confidence", "reason", "book"}`.
- For one volume of a set that Open Library records as one work, the answer adds `"separate": true` and the volume's own `"title"` ("The Letters of Virginia Woolf, Volume II"). The volume becomes a book of its own instead of joining the set's, and cards for the same volume share it.
- `bookstore review verdicts answers.jsonl --reviewer NAME --apply` applies the answers on the matcher's terms. A match at high or medium confidence is accepted when the work is in the mirror and was in print by the card's date. A low-confidence match, or a work with no edition by then, is a suggestion. Without `--apply` it only reports what it would do. Every verdict is kept in `scan_rematches` under the reviewer's name.
- The answers are checked before any is applied: a line that is not JSON, names no scan or a scan that does not exist, or has a decision other than `match`, `none` or `unsure` stops the run with nothing done.

On the 342 cards left after the local model, Claude Opus 5.5 matched 312 and accepted 303 of them, with resolution `claude`. Many were found by searching the mirror itself, under an original-language title (Fanon's *Les Damnés de la terre*), through an ISBN tail typed as the card's code, or through a Loeb series number. Of the 312 matches, 197 were high confidence, 106 medium and 9 low; the 9 low ones are suggestions. It found no match for 5 cards and was unsure of 25: cards that name only an author, and single Loeb volumes whose records carry no date. Those 39 were left in review.

Claude Sonnet 5.5 then audited every accepted card against its book (see `book-inventory-digitized/README.md`). The 129 cards it found on the wrong book, on a doubtful match, or merged with other volumes into one book were reopened and judged again by Claude Opus. It accepted 122 of them, 27 as volumes of their own: Woolf's letters, the Loeb Ammianus and Celsus, Langer's *Mind*, Popper's *Open Society*. A second audit of those 122 found one more wrong volume, now fixed. 46 cards remain in review.

## With the Open Library mirror

With `BOOKSTORE_OPENLIBRARY_MIRROR` set, every Open Library question above is answered from a local copy of Open Library's data dumps, so there is no request rate and no network ([openlibrary-mirror.md](openlibrary-mirror.md)). The passes and scores are the same.

## Why a work never carries an ISBN

An Open Library search returns **works**. A work's `isbn` list holds every edition's ISBNs (*Mansfield Park* has more than 1,100 editions), so picking one is a guess. The 2023 pipeline took the first one, and that is where most of its wrong ISBNs came from. A work-level match is therefore catalogued without an ISBN. The ISBN arrives later, when a copy's barcode is scanned or someone types it.

An inventory card is the exception that proves it. It names the publisher, the binding, the date received and often the publisher's catalog number, and `bookstore enrich` scores the work's editions against those ([openlibrary-mirror.md](openlibrary-mirror.md#editions-from-the-card)). The best of them is recorded as the book's **probable** edition, with its evidence, and a search by its ISBN finds the book. It becomes `books.isbn13` only when a person confirms it (`POST /api/v1/books/{id}/editions/{OL…M}/confirm`).
