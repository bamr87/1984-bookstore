# Text from inside the books

> How a book's own pages come into 1984 Bookstore from ocrmd: chapters, the copyright page as edition evidence, search inside the books, search by meaning, Ask with passages, the MCP tools, and what is kept private.

## Why

A catalog record says what a book is. Its pages say what is in it: the chapters, what the copyright page prints about this particular copy (ISBN, publisher, edition, printing), and the text itself. [ocrmd](https://github.com/bamr87/ocrmd) scans books page by page, from a webcam over the book, a folder of photos, a PDF, or a paired phone. It reads every page twice, once by local OCR and once by a vision model, and diffs the two readings into Markdown. Where they disagree, the page keeps both (`==[model reading]==[^ocrmd-n]`, with a footnote) and digits are never settled on their own. bookstore takes that work as it is: it reads ocrmd's exports and speaks its destination contract, and it never imports ocrmd itself.

## Getting a book in

1. In ocrmd, scan the book as a document, and put its ISBN, title and author in the document's `document.yaml`. They are what ties the document to a bookstore book. Run the model pass (`ocrmd verify`) so pages get their chapter headings and the cross-check, then build and export:

   ```bash
   ocrmd verify --doc mansfield && ocrmd build && ocrmd export --doc mansfield --format json
   ```

2. Attach the export to the book:

   ```bash
   bookstore text import ~/scans/export/mansfield/mansfield.json --book 42    # or --isbn 0192500155
   BOOKSTORE_OCRMD_ROOT=~/scans bookstore text import --doc mansfield          # find the export under ocrmd's root
   bookstore text import --doc mansfield --create                             # no such book yet: create it through intake
   ```

   Without `--book` or `--isbn`, the book is found through the document's ISBN, an earlier import of the same document, or a title and author close enough that there is no doubt. When several books could be the one, the command lists them and asks. The web app's book page takes the same export ("Attach pages"), and so does `POST /api/v1/books/{id}/text`. Importing a document again replaces its pages.

3. Or send pages one at a time from ocrmd. Add bookstore as a destination in `ocrmd.toml`:

   ```toml
   [[sinks]]
   name = "bookstore"
   url = "http://127.0.0.1:8040/api/v1/integrations/ocrmd"
   ```

   Every page in ocrmd's web UI, and its phone app's review screen, then has a Send button. From a terminal, run `ocrmd send --doc mansfield --page 4 --to bookstore -o book=42`. bookstore answers with what it did: added, updated, or unchanged when the same reading arrives twice. It also says whether the page is a copyright page and which ISBNs it prints, and warns when the page has no model pass yet. This is the quickest way to get a copyright page in: photograph that one page with the phone, then send it.

`bookstore text show 42` lists what came in, `bookstore text read 42 --chapter 1` prints a chapter, and `bookstore text remove 42 mansfield` detaches a document.

The integration is staff-only, like the rest of the API: ocrmd's destination must send an API key (`bookstore apikey issue EMAIL ocrmd`) as `Authorization: Bearer bk_…` or `X-API-Key: bk_…`. Envelope version 1 is the one accepted. A page that cannot be tied to one book (by the book id or ISBN in its options, the document's ISBN, an earlier import of the document, or a title and author that leave no doubt) is refused with the reason (422), and so is a region rather than a whole page.

The code is the library app: `src/bookstore/library/services.py` (exports, chapters, the copyright page, search inside), `api.py` (the endpoints and ocrmd's destination) and the `bookstore text` command (`library/management/commands/text.py`).

## What is kept

| Table | Holds |
| --- | --- |
| `book_texts` | One scanned document per row: its book, its ocrmd slug, ocrmd's catalogue entry, the page count, and the copyright-page facts |
| `book_pages` | Each page: ocrmd's Markdown as written (`markdown`); a plain version for search and embeddings (the `text` column, the model's `body`, with each disagreement read as the model's reading, and the footnotes, figure references, heading marks and bold marks dropped); its page label, chapter, section, verification status, agreement, unresolved count, and role (`copyright`, `contents`) |
| `book_pages.search_vector` | A full-text vector over the plain text and, weighted above it, the chapter (Postgres's `english` configuration): a generated column the database keeps in step, with a GIN index |
| `book_chapters` | Runs of pages under one chapter heading, with page ranges and word counts. The pages before the first heading are the front matter |
| `page_embeddings` | Each readable page's embedding, for search by meaning and Ask |

These tables are the library app's models (`src/bookstore/library/models.py`), in the shop's Postgres database. Merging two books moves the text, and deleting a book removes it. Every import, page and removal writes an event (`book.text_imported`, `book.text_page_received`, `book.text_removed`).

Chapters come from ocrmd's model pass, which reads a page's chapter heading, and `ocrmd build`, which carries it across pages without one. An OCR-only scan has no chapters: it is all front matter until `ocrmd verify` runs. A page sent through Send carries no chapter, because ocrmd's envelope does not include one. A later full import fills it in.

## The copyright page

A page is a copyright page when it shows at least two of: a © or "Copyright", "All rights reserved", "ISBN", "Library of Congress", "Printed in", "First published", or cataloging-in-publication data. bookstore reads from it:

| Fact | Read from |
| --- | --- |
| ISBNs, each with its binding when the line names one ("(cloth)", "pbk.") | Every valid ISBN-10 or ISBN-13 on the page |
| Copyright years | The years after ©, "(c)" or "Copyright" |
| Edition and printing statements | "Second impression 1975", "First edition", "Book club edition" |
| Printing | The printer's key: in "10 9 8 7 6 5 4 3 2", the lowest number left is the printing |
| LCCN | "Library of Congress Catalog Card Number", "LCCN" |
| Printed in | "Printed in Great Britain" |

**An ISBN counts only when both readings agreed on it.** ocrmd marks every disagreement, and a disputed digit sits inside a mark, so marked text is ignored when ISBNs are read. The page must also be `verified`, `reviewed` or `flagged`; on a `flagged` page everything outside the marks is agreed. An ISBN from an OCR-only page is shown as unchecked and never used.

The agreed ISBNs and the page's text join the card's evidence when `bookstore enrich` (or the import itself, when the mirror is configured) ranks the book's editions ([openlibrary-mirror.md](openlibrary-mirror.md#editions-from-the-card)):

- an edition whose ISBN is printed in the copy gains 0.5 ("ISBN … is printed in the copy");
- an edition whose publisher the copyright page names counts as publisher evidence, when no card says otherwise.

Either kind of evidence lets the top edition be **probable**. Two printed ISBNs, a cloth and a paper, still need the usual 0.1 lead to choose between them. As with cards, a probable edition never becomes `books.isbn13` by itself: a person confirms it on the book page.

## Finding things inside the books

- **Words:** `bookstore text search huntingdon`, `GET /api/v1/search/inside?q=` (`&book=` for one book), or Search with "words inside the books" in the web app. Every word must appear, matched by its English stem ("captivate" finds "captivated"), and the best pages come first, a match in the chapter heading counting for more. Quoted phrases, `or` and `-word` work as in a web search. A snippet marks the matched words.
- **Meaning:** `bookstore embed` embeds every readable page as well as the books (`--no-pages` skips them). It skips illegible, suspect and blank pages, and it only re-embeds pages whose text changed. Then use `bookstore text search --meaning`, or `GET /api/v1/search/inside?mode=meaning`.
- **Ask:** questions draw on pages too, by meaning where pages are embedded and by words. Up to three passages per book go to the model with their page labels, and the answer comes back with the passages from the books it cited.
- **The book page** gets an "Inside the book" panel: the copyright-page facts, how well the pages were read, the chapters with a Read button each, a search box for this book, and a page reader.
- **MCP:** `search_inside_books(query, book_id, mode)`, `book_contents(book_id)` and `read_book_pages(book_id, start, end, chapter)`, ten pages at a time.
- **The graph:** `graph sync-shop` adds `(:Chapter {title, first_page, last_page, pages, words})-[:CHAPTER_OF]->(:ShopBook)`.

## Keeping it private

The text of a book belongs to its publisher. bookstore keeps it for the shop's own finding and answering:

- the CSV exports and the graph carry chapter titles and page counts, never text;
- the reader serves 20 pages at a time, and the MCP tools 10;
- the Ask prompt tells the model to quote briefly and cite the page.

Every endpoint that serves the text is staff-only: a staff account's session, or an API key. The MCP server opens the database read-only.

Page images stay in ocrmd. A destination receives the text and a link back to the photograph, never the photograph itself: that is ocrmd's rule, so that a receiver cannot re-read a page with a single pass and overrule the cross-check. ocrmd sends page images to the vision model it is configured with (Claude by default); without credentials it runs OCR only, and nothing leaves the machine.
