# The Open Library mirror

> A local copy of Open Library, built from its monthly data dumps: every author, work, edition and ISBN, queried by the matcher and the enrichment instead of the web API.

## Why

Open Library's web API answers one question a second at best, and a title search returns *works* with no edition detail. The 3,800 inventory cards need more than that. Each card names a publisher, a binding, a date and often a catalog number, and those only mean something against the editions themselves. Open Library publishes its whole catalog every month under CC0, so bookstore can keep a copy and ask it anything, offline and at full speed.

## The dataset

| Dump | Records (2026-11-30) | Compressed |
| --- | --- | --- |
| `ol_dump_authors` | authors: name, dates, other names | 0.8 GB |
| `ol_dump_works` | works: title, authors, subjects, description, covers | 3.9 GB |
| `ol_dump_editions` | editions: publishers, date, format, pages, ISBNs, series, LC and Dewey class, covers | 12.1 GB |

`tools/openlibrary/fetch_dumps.sh DIR` downloads the latest set from archive.org. archive.org throttles each connection to about 1 MB/s, so the script fetches 256 MB ranges, 16 at a time, and checks each file against archive.org's MD5.

## Building and using it

```bash
tools/openlibrary/fetch_dumps.sh /data/openlibrary/dumps
bookstore mirror build /data/openlibrary/dumps --out /data/openlibrary/openlibrary.sqlite --jobs 24
export BOOKSTORE_OPENLIBRARY_MIRROR=/data/openlibrary/openlibrary.sqlite
bookstore mirror info
bookstore mirror search "mansfield park" --author "Austen, Jane"
bookstore mirror isbn 0140430164
```

The 2026-11-30 dump makes a 29 GB file: 15.6 million authors, 42.1 million works, 57.4 million editions and 37.3 million ISBNs. It builds in 23 minutes on a 32-thread workstation, and a title-and-author search answers in about 0.2 seconds.

The mirror stays a SQLite file beside the shop's Postgres database. It is a read-only lookup table rebuilt whole each month, not the shop's data, and Postgres would gain nothing from holding it. The `mirror` commands never touch the shop's database and skip Django's system checks, so a mirror builds on a machine that cannot reach the shop.

The build (`bookstore/enrich/mirror.py`) uses only the standard library, and the module imports without Django set up, as its worker processes need. Worker processes parse the dump lines and one writer appends them to unindexed staging tables. Each table is then copied into its real one in id order, and the indexes and full-text index are built last. The dump comes in key-string order, which is random against the numeric ids, so inserting straight into the indexed tables slows down as they grow. The file keeps Open Library's numeric ids (`/works/OL45883W` is work 45883):

| Table | Holds |
| --- | --- |
| `authors` | Name, birth and death dates, other names |
| `works` | Title, subtitle, author names (for search and display), first publication year (the work's own date, else its earliest edition's), subjects, description, cover, edition count |
| `editions` | Work, title, publishers, publication date and year, physical format, pages, first ISBN-13 and ISBN-10, cover, language, series, LC class, Dewey class, OCLC, LCCN |
| `isbns` | Every ISBN-13 of every edition (ISBN-10s converted) |
| `works_fts` | FTS5 over each work's title and author names |

## How the matcher uses it

With `BOOKSTORE_OPENLIBRARY_MIRROR` set, `Lookup` (`bookstore/enrich/providers.py`) answers every Open Library question from the file. Google Books is unchanged. A setting that names no file makes every lookup answer that the mirror is unavailable (503 `mirror.unavailable` from the API), rather than silently asking the web. The answers have the same shape as the API's, so the scoring in [intake.md](intake.md) applies as it is:

- **Title and author.** All the title words together with the author's surname. When that finds nothing, any of the title's rarer words with the surname. A word found in more than 250,000 works is too common to search on alone.
- **Free text.** The same, over title and author together. This is how `MYTH, RELG & MOTHER RIGH T` by `Bashofen` still finds Bachofen's *Myth, religion, and mother right*.
- **An author's works**, most-published first.
- **An ISBN** gives its edition, with the work's description and subjects.

Open Library holds many stray copies of famous works, each with one edition. Among hits with equally close titles, the work with the most editions comes first.

## Editions from the card

`bookstore enrich` goes further for books matched from inventory cards (`bookstore/enrich/editions.py`). It scores each of the work's editions against the card's evidence, including the editions of the work's duplicate records: Open Library often holds one book as several works, and the card's edition may sit under another.

| Evidence | Weight |
| --- | --- |
| The card's publisher in the edition's publishers. House words like "Books" and "Press" are ignored; a typist's shorthand is read ("HBJ", "RKP", "Cal" for California); a matching house with an extra imprint ("Avon Bard") counts. The card's source line counts at 70% | 0.45 |
| Paper or cloth, against the edition's format | 0.15 |
| Published no later than the year the shop received the book, with a tie-breaking edge (up to 0.01) to the printing nearest that year; an edition published after it cannot be it (score × 0.3) | 0.20 |
| The card's catalog number in the edition's series ("MB22" in "Midland books ; MB 22") or among its ISBN's title digits | 0.20 |
| The edition has an ISBN | 0.05 |
| The edition's ISBN is printed in the copy: its copyright page, scanned with ocrmd, digits both readings agreed on ([book-text.md](book-text.md#the-copyright-page)) | 0.50 |

When no card names the publisher, a copyright page that names the edition's publisher counts as publisher evidence. The copyright page and the ISBNs printed in the copy come from the library's scanned text (`library.services.evidence`).

A record without an ISBN folds into one with the same publisher and year: it is the same printing, recorded twice. The best three go into `book_editions` (`catalog.BookEdition`) with their evidence. The top one is **probable** when it scores at least 0.75, leads every other printing by 0.1, and agrees on the publisher or has its ISBN printed in the copy. A probable edition fills the book's publisher, pages and cover, with or without an ISBN. Its ISBN does not become `books.isbn13`: that still takes a person, who confirms it on the book page ("This is the edition") or through `POST /api/v1/books/{id}/editions/{OL…M}/confirm`. A search for any ranked edition's ISBN finds the book.

In a trial on 960 cards against the full dump, 37% of the matched books got a probable edition (35% with its ISBN). Most of the rest are a publisher's printings too close to tell apart (a cloth and a paper ISBN in the same year, or reprints a few years apart), which stay listed as possible editions for a person to pick; or an edition the shop had that Open Library does not hold under that work.

The same pass fills the book's gaps from its work (description, subjects, cover, first year). It tags the book with its card's shelf sections and adds it to the collection *Inventory cards 1978-1984*.

A work's first year in the mirror is the earliest date Open Library holds for it, junk or not. One stray edition dated 1709 makes *Green Hills of Africa* older than Hemingway, and "1800" stands in for many Victorian novels. `Mirror.first_year` reads past these with two cautious rules:
- a year before the first-named author's twelfth birthday is an error;
- with no birth year known, a lone year more than a century before every other is an error.

A long gap with an author's birth known is left alone: Boswell's *Life of Johnson* (1791) has no edition in Open Library until 1904. `bookstore enrich` corrects a book's first year only where it was copied from the record. On the catalog that corrected 66 years, among them *Middlemarch* 1800 → 1871, *Catch-22* 1904 → 1961 and *The Naked Ape* 1772 → 1967. Reprint years cannot be fixed this way when Open Library lacks the first edition: the Sonnet audit lists about 200 of those for a person to check.
