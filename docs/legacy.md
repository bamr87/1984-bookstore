# The 2023 pipeline

> Where 1984 Bookstore came from: the inventory-card scripts in it-journey, how they were restored, and what their output taught the rebuild.

## History

| Date | it-journey commit | What happened |
| --- | --- | --- |
| 2023-11-25 | `ca8f5102` | "Added book inventory scripts and data": `_data/bookstore/` and four CSVs |
| 2023-11-27 | `2213db4f` | "bookstore updates": the CSVs moved into `_data/bookstore/` |
| 2024-03-07 | `7d79c3fd` | "moved bookstore to quests": the folder moved to `pages/_quests/bookstore/` |
| 2024-05-11 | `a52bf064` | "Major cleanup": the folder moved to `pages/_quests/lvl_0010/bookstore/` |
| 2024-05-28 | `7da8c3cd` | "clean up": the two-row trial `output.csv` emptied |
| 2025-07-22 | `b0915204` | Deleted, in a commit that added a settings script |

The restore was done with `git filter-repo` on a clone of it-journey at `7d79c3fd`. It kept only those paths and mapped each of them to `legacy/`. The two commits up to that point only moved files that were otherwise unchanged, so they became empty and dropped out. The later copy under `lvl_0010/` was byte-identical apart from the emptied `output.csv`, so nothing that was ever committed is missing. The first commit survives here with its original author and date. Everything since then is the rebuild.

## What the scripts did

1. `json-extractor.py` walked a folder of Google Document AI results, one JSON file per photographed **inventory card**, and wrote every `book_title` and `book_author` entity to `combined_output.csv`.
2. `book-data-clean.py` folded those into one title and author per card (`cleaned_output.csv`).
3. `book-data-verify.py` searched Open Library with each title and author and took the first hit's first title, first author and first ISBN (`verified_output.csv`: 3,508 cards, 2,204 with an ISBN).

## What the data showed

The one surviving Document AI file (`legacy/test/…/pg_2379.json`) explains the source. Its text reads `3.50 / Austen, Jane / Mansfield Park / paper / Brit / Penguin / Penguin / 41% / 3-84 / 2 / 9.84`: a used-bookstore inventory card with a price, author, title, binding, section, publisher, a markup, a date and a quantity. The rebuild treats these as cards (`scan/card.py`) and keeps every line.

The output has four kinds of error, and each one became a rule in [intake.md](intake.md):

| Seen in the data | Example | Rule in the rebuild |
| --- | --- | --- |
| Cut-off titles | `field Park` where the card says "Mansfield Park" | The card text repairs the title (`repair_title`); a partial title is never a certain match |
| Swapped fields | `- Avon` as the title and `Watership Down` as the author | Every candidate is also scored the other way round |
| Misreadings | `Fride &prejudice.` | Calibrated fuzzy scores, and a pass over the author's other works |
| Guessed ISBNs | the first edition of the first search hit, e.g. `8203086489` for "Fride &prejudice." | Work matches carry no ISBN; a legacy ISBN is only a hint, checked against the title and author |

## Where the cards are

The card collection itself was never committed. Git only ever held one card, `pg_2379.json`. Each Document AI result embeds a PNG scan of its card (2623 × 1524 pixels), so the JSON files are the digitized cards.

- **What it was:** about 4,214 card images named `pg_1` to `pg_4214`, run through a custom Document AI extractor with `book_title` and `book_author` labels as a batch job. `2adbb1321d218103` is the batch's output folder. 3,508 cards produced a title or an author, and the other 706 numbers never appear in the CSVs: they are blank, the backs of cards, or cards where nothing was extracted.
- **Where the scripts read it:** `json-extractor.py` walked `_data\bookstore\test` in the it-journey clone on the Windows machine where it ran. `git mv` moves only tracked files, so if that clone still exists, the untracked JSON files are probably still at that original path.
- **Where Document AI kept it:** batch processing reads its input from a Google Cloud Storage bucket and writes its output to one. Unless they were deleted, the images and the JSON results are still in the bucket of the Google Cloud project that ran the extractor, along with the extractor's labelled training set.
- **What survives without it:** every title and author entity, by file name, in `combined_output.csv`. The price, quantity, binding and date on each card are not in it: they are in the JSON files, and in the photos below. `bookstore import docai <folder>` reads those files directly, so finding the folder brings all of it back.

The photos of the cards survive as `book-inventory-combined.pdf`: 4,214 pages, one card each, in the same order (`pg_2379.json` is page 2379). [`tools/digitize/`](../tools/digitize/README.md) reads them again from the images, with tesseract and a small vision LLM. That recovers what the 2023 run never kept: the publisher, source, list price, binding, section, discount, cost, receipts and the 1980–84 inventory counts. Each card's arithmetic (list price less the discount is the cost) checks the reading, and the output imports with `bookstore import cards`.

## Re-running it

`bookstore import legacy` records all 3,508 cards as scans, and `bookstore process` matches them. That takes about an hour at the default one request a second, and it can be run in batches with `--limit`. In a trial on the first 30 cards, the certain matches were accepted automatically. *Pride and Prejudice* was recovered from `Fride &prejudice.`, and *Ending Up* was confirmed by its old ISBN. Everything uncertain went to review with ranked candidates.
