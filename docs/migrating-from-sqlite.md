# Moving the shop from SQLite to Postgres

> The cutover runbook: how to bring a shop's SQLite database (1984 Bookstore 0.1, the FastAPI app) into the Postgres database the Django app runs on, check that everything arrived, and fall back if it does not.

The move is one command, `bookstore import_sqlite PATH`, run once. It opens the SQLite file read-only, copies every table into Postgres keeping every id, turns the old sales into orders, rebuilds the search index, checks every count against the file, and commits only if nothing it found would lose data. It is one transaction: it lands whole or not at all. It is one-way: nothing written in Postgres afterwards finds its way back to the file.

On the shop's own file (58 MB: 3,380 books, 64,035 audit events, 9,832 market quotes, 2,846 embeddings) the import takes about 10 seconds.

## What it carries over

Every table of the old schema: books, authors, subjects, tags, collections, shelf locations, copies, sales, the audit trail, scans and their second opinions, the provider cache, editions, embeddings, the text from inside the books (texts, pages, chapters, page embeddings), market quotes, the ISBNs that price each book, values and rarity.

Ids are kept: book 1207 is still book 1207, copy SKUs and shelf labels still match, saved links and cursors still work, and the audit trail still points at the right rows. After the import each id sequence is moved past the largest id, so the next book, copy, order or event gets a new number.

Each old sale becomes a fulfilled order of one line, numbered by its channel and its old sale id (`S-000042` for a till sale, `W-` web, `E-` eBay, `A-` AbeBooks, `B-` Biblio, `SH-` Shopify, `O-` anything else, with the old channel name kept in the order's channel data). The order and its line keep the sale's id, so the audit trail's `sale_id` finds them, and the sale's events are linked to the order. A sale with a price gets a payment (`legacy-sale-<id>`, by the channel's method: Stripe for the web store, the marketplace for a marketplace, "other" at the till, since the old app did not record cash or card). A returned sale's line is inactive, its price is refunded, and its order shows as refunded.

Some values change form on the way, on purpose: dates become UTC timestamps (the old app wrote UTC throughout), 0 and 1 become false and true, JSON kept as text becomes JSON, embedding blobs become vectors, and an empty string in a column that may be empty becomes empty (NULL). The new columns the old app never had (a copy's condition notes, jacket, first edition, signed, weight; a collection's public flag) start at their defaults. The import writes one audit event of its own, `import.sqlite`, with the counts.

## Before the day

Check the file's schema version. The importer reads schema 8 and refuses anything else.

```bash
sqlite3 -readonly /srv/shop/bookstore.db 'PRAGMA user_version'    # must print 8
```

If it prints a smaller number, upgrade the file with the 0.1 release, which migrates a database when it opens it: back the file up first, then run `bookstore --db /srv/shop/bookstore.db init` with that release installed. It prints the new schema version.

Make the new database and its tables, and leave it empty: `bookstore migrate` with `DATABASE_URL` pointing at it. The importer refuses a database that already holds shop data (see `--replace` below).

Rehearse: copy last night's backup of the SQLite file to a scratch machine, point `DATABASE_URL` at a scratch Postgres, and run the whole cutover there once. Note how long it took and what the report said.

## The cutover

1. Stop every writer. The old app (`bookstore serve`), the MCP server, anything on a timer (market collection, rematching), ocrmd's Send, scripts. The import reads a consistent file only if nobody is writing to it.

2. Back up the SQLite file with SQLite's own backup, which is consistent even with a write-ahead log beside it, and make the copy read-only.

   ```bash
   sqlite3 /srv/shop/bookstore.db ".backup /srv/shop/backups/bookstore-before-postgres.db"
   chmod a-w /srv/shop/backups/bookstore-before-postgres.db
   ```

3. Back up the new database, even if it is empty, so you can put it back exactly as it was.

   ```bash
   pg_dump --format=custom --file=/srv/shop/backups/postgres-before-import.dump "$DATABASE_URL"
   ```

4. Dry run. It reads, converts, inserts and checks everything, then rolls it all back. It prints a line per table as it goes, then the report.

   ```bash
   bookstore import_sqlite /srv/shop/bookstore.db --dry-run
   ```

   Read the report (below). Exit status 0 means a real run would import everything. Do not go on past an exit status of 2.

5. Run it for real, keeping the report.

   ```bash
   bookstore import_sqlite /srv/shop/bookstore.db --json > /srv/shop/backups/import-report.json
   echo $?
   ```

6. Check the result. The exit status should be 0, and the report's `ok` true. Then look with your own eyes: open the staff app, search for a few books you know, look a copy up by its SKU, open one of the old sales as an order, and compare the number of books, copies in stock and last month's sales with what the old app showed (`bookstore report summary` and `bookstore report sales` in the 0.1 release, run against the backup).

7. Point the app at Postgres: set `DATABASE_URL` in its environment (or `.env`) and start it.

8. Keep the old file as the fallback, read-only, and leave it alone: `chmod a-w /srv/shop/bookstore.db`. Nothing in the new app reads it.

## Reading the report

The report starts with one line saying what happened (imported, a dry run, or rolled back), then a table: each new table, what it came from, how many rows the file says should arrive, how many did, and `ok` or `MISMATCH`. Orders, order lines, payments and refunds are counted from the old sales (a payment for every sale with a price, a refund for every returned one). The last row counts the books with a search vector.

Then come the problems, one line per kind, with how many times it happened and the first few rows it happened at (ids, never the data itself):

- An *error* rolls the whole import back. It marks something the shop could lose without noticing: a copy of a book that is not in the file, a sale of a copy that is not in the file, a negative sale price, a key (a SKU, an edition key) too long for its new column, a row of the catalog, stock, sales or audit trail that Postgres refuses.
- A *warning* was fixed or left out, and the import went on. Fixed: a NUL character removed (Postgres text cannot hold one), bytes that were not UTF-8 replaced, a date that was not a date (left empty, or set to the time of the import where one is required), text that was not JSON (kept as a JSON string), a free-text value longer than its new column (cut to fit), a negative ticket price on a copy (cleared, so it cannot be sold until it is priced again). Left out: a row pointing at something that is gone (a link to a missing book or author), an embedding of the wrong size or holding NaN, a row the shop can rebuild that cannot be read.
- Names that the old app kept apart and Postgres treats as one (it ignores case in every alphabet; SQLite ignored it only from A to Z, so `Émile Zola` and `émile zola` were two authors) are merged into the lower id, and their links follow.
- A copy the old app sold twice without a return between: the latest sale stays active, the earlier one is kept but inactive, and its order is marked for attention.

The exit status says what to do next: 0, everything arrived; 1, it was imported but some rows were left out (each is in the problems), so decide whether that is acceptable; 2, nothing was imported (it refused, or it found errors and rolled back).

## If it goes wrong

*It refused (status 2, "not imported: ...").* The message says why: the wrong schema (upgrade the file as above), a damaged file (restore it from a backup), or a target that already holds shop data. If that data is a previous attempt you mean to throw away, run again with `--replace`, which empties every shop table first, in the same transaction as the import, and lists what it emptied. Never use `--replace` once the shop has taken orders on Postgres: it empties them too.

*It found errors (status 2, with a report).* Nothing was written. Fix the rows the report names in a copy of the file, never the original, then dry-run the copy and import it.

```bash
cp /srv/shop/backups/bookstore-before-postgres.db /srv/shop/fixing.db && chmod u+w /srv/shop/fixing.db
sqlite3 /srv/shop/fixing.db "SELECT id, book_id, sku FROM copies WHERE book_id NOT IN (SELECT id FROM books)"
bookstore import_sqlite /srv/shop/fixing.db --dry-run
```

*Counts do not match (status 1).* The import committed; the rows left out are listed. Embeddings, editions and market quotes can be made again by the app. If a left-out row matters, fix it in a copy of the file as above and import again with `--replace` (before the shop opens on Postgres).

*It stopped half way* (the machine went down, the command was killed). The transaction never committed, so the database is as it was. Run it again.

*The new app misbehaves after the switch.* Stop it, put the old app back on a writable copy of the SQLite backup (`cp` it, `chmod u+w` the copy, `bookstore --db` that copy with the 0.1 release), and start it. The import is one-way: anything sold or catalogued on Postgres since the switch must be entered again by hand. To retry the move later, restore the Postgres dump (`pg_restore --clean --dbname="$DATABASE_URL" /srv/shop/backups/postgres-before-import.dump`) and start the cutover again from step 1.

## Notes

- The importer only ever reads the file. Reading a file in SQLite's write-ahead-log mode, SQLite may create its empty `-wal` and `-shm` companions beside it; they hold no data and the file itself is not changed.
- The text-search index has a limit (about 1 MB of distinct words per book). A book whose description is bigger still arrives whole, without a search vector, and is reported; a page of book text that big is left out and reported.
- For a local dataset to develop against, use `bookstore seed` instead: a small made-up shop of public-domain classics (`--books N` for fewer; it refuses a catalog that is not empty unless `--force`, which adds only the books it lacks).
