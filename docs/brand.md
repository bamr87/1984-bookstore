# The 1984 Bookstore brand

> The name, the story, the voice, the colours, the type and the marks of 1984 Bookstore, and where each may and may not be used.

## The story

In 1984 the shop's typed records stopped and its books went into storage. The inventory cards run from 1978 to 1984: 3,483 of them, typed when each book came in and annotated when it sold. Those books are now coming back onto the market, one matched card at a time.

The name plays off George Orwell's *Nineteen Eighty-Four*. In the novel the Ministry of Truth rewrote its records and sent the old ones down the memory hole. Here the records survived, and they bring the books back: the memory hole, reversed. The review queue turns the novel's "rectification" around too. There it falsified a record; here it corrects one.

The data backs the story. Receipts on the cards stop in 1984, so matching, edition ranking and pricing only consider what was in print by then ([intake.md](intake.md)), and the shop's base price is $19.84 ([market-value.md](market-value.md)). The digitized cards hold fourteen Orwell titles and no card for *Nineteen Eighty-Four* itself.

## Names

| Where | Name | Notes |
| --- | --- | --- |
| Screens, prose, the API title, the MCP server's title, the CLI's `--version`, ocrmd's destination list | **1984 Bookstore** | `bookstore.NAME` |
| The repository, the distribution (`pyproject.toml`), log records' `app`, the User-Agent sent to Open Library, `/version`'s `name`, the MCP server's name, the fleet labels and the image in `compose.yml` | **`1984-bookstore`** | `bookstore.SLUG` |
| The Python package, the `bookstore` and `bookstore-mcp` commands, the `BOOKSTORE_*` variables, `bookstore://schema`, `bookstore.db`, the `bookstore-data` volume | **`bookstore`**, unchanged | A Python name, a shell variable and a URI scheme cannot start with a digit, and the scripts that run the catalog call these names |

"The shop" and "a bookstore" stay ordinary words in prose.

## Voice

**Tagline:** Back from the memory hole.

**Footer:** The past is in stock · Old is new · Reading is freedom. These are the Party's three slogans turned around, set in capitals by the stylesheet (the markup keeps normal case, so screen readers read words, not letters).

The brand's voice lives in the frame around the controls, never in them. The people at the till and in the review queue need plain words, and so do buyers and spreadsheets.

| Themed | Plain |
| --- | --- |
| The masthead (wordmark and tagline), the footer, the page title and description, the social image | Navigation labels, buttons, form labels, `aria` text |
| Empty, loading and not-found states, and section subtitles such as Review's "Records awaiting rectification" | Condition grades, prices, statuses, error messages from the API, CSV exports, API fields |

A themed line always follows a plain one and is never the only words that say what happened: "No books match." comes first, then "Not every record is back from the memory hole yet." The aside is set in the typewriter face (`.wink`, the `wink()` helper in `app.js`). `tests/test_brand.py` fails if a navigation label changes.

The novel's coined words are free to use: memory hole, rectification, vaporized, unperson, Newspeak, doublethink, Records Department, Ministry of Truth. Point the jokes at the shop's own records, never at its customers.

## Colours

Every colour is a design token under the fleet's names (UPS-FE-01, UPS-FE-02), defined once in `src/bookstore/core/static/brand/tokens.css`, the only stylesheet with colour literals. Light mode is newsprint, ink and the Party's red; dark mode is the telescreen.

| Token | Light | Dark | Used for |
| --- | --- | --- | --- |
| `--fleet-color-bg` | `#f3eee2` | `#121512` | the page |
| `--fleet-color-bg-elevated` | `#fbf8f1` | `#1b1f1b` | the masthead, cards, tables, the footer |
| `--fleet-color-ink` | `#1a1917` | `#e9e6dc` | text, the redaction bar |
| `--fleet-color-ink-muted` | `#57524a` | `#a4a99f` | secondary text, the tagline, asides |
| `--fleet-color-border` | `#d6cdb9` | `#353c35` | rules and outlines |
| `--fleet-color-primary` | `#1a1917` | `#e9e6dc` | buttons, the current section, pressed toggles |
| `--fleet-color-on-primary` | `#fbf8f1` | `#121512` | text on primary, accent and danger |
| `--fleet-color-accent` | `#a8201a` | `#ff6a5c` | the masthead's top rule, the bar's red edge, focus rings, subtitles, bars in charts, rarity |
| `--fleet-color-success` | `#2b5f31` | `#7cc489` | values, confident matches |
| `--fleet-color-warning` | `#7a4f00` | `#e2b55a` | readings that need a check |
| `--fleet-color-danger` | `#a01c1c` | `#ff8a80` | the review count, failures |

Controls take the primary colour (ink), not the red, so the red stays a highlight. Every text pair the stylesheet uses passes WCAG AA (4.5:1) in both modes, and most pass AAA; `tests/test_brand.py` checks them, and fails if a colour literal appears outside the token block.

## Type

- **Body:** the system sans (`--fleet-font-sans`), as before.
- **Records and asides:** a typewriter face, `--fleet-font-mono`, with `"Courier New", Courier` ahead of the fleet's mono stack, because the cards were typed. It sets the inventory card panel, SKUs, card text in the review queue, the tagline, the footer and every aside. These are system fonts: no webfont is loaded (UPS-FE-05).
- **The wordmark** is drawn, not set (below).

## The marks

All the marks are drawn by `tools/brand/build.py` from one set of block letters on a 6 × 10 grid, with stencil-cut corners. They need no font file and no licence, and look the same everywhere. Edit the script, never its output, then run it:

```bash
python tools/brand/build.py            # favicon, README wordmarks, the header's inline wordmark
python tools/brand/build.py --social   # also src/bookstore/core/static/brand/social.png (needs Chrome or Chromium)
```

`tests/test_brand.py` fails while any generated file is stale.

| Mark | File | What it is |
| --- | --- | --- |
| Wordmark | inline in `index.html`, between the `wordmark` comments | "1984" reversed out of a black redaction bar, lifted off a red one, then BOOKSTORE. Coloured by the tokens, so it follows light and dark. On hover the bar lifts a little further; not under `prefers-reduced-motion` |
| README wordmark | `docs/brand/wordmark-light.svg`, `docs/brand/wordmark-dark.svg` | The same, with literal colours, chosen by `<picture>` |
| Favicon | `src/bookstore/core/static/brand/favicon.svg` | An inventory card with its red header rule, and the bar with "84" |
| Social image | `src/bookstore/core/static/brand/social.png` | 1200 × 630: the stacked wordmark, the tagline and the footer's slogans |

The motif is the redaction bar: a record blacked out, and now lifting.

## What not to do

- **Don't quote the novel.** *Nineteen Eighty-Four* is in the public domain in the UK and the EU, but under copyright in the United States until 2045. Use its title, its coined words and our own lines, not its passages.
- **Don't use "Big Brother"** as a name for anything: it is a registered television brand. No watching eye, no Big Brother face or poster.
- **Don't borrow anyone's cover or poster:** not the Secker & Warburg, Penguin or Signet editions, not the 1984 film's poster, not Apple's "1984" advertisement.
- **Check before signage.** Nobody has yet searched for shops or trademarks named "1984 Bookstore" in the shop's market; do that before printing anything.

## Later

These features would make the story visible on every book. They are planned and not built:

1. A "Shelved 8-84 · Released 2026" stamp on each carded book, from its card's last receipt.
2. A "Printed by 1984" badge on carded books only (books brought in since are not held to it).
3. A count in Insights of the books back on the market.
4. A want-list collection for the book that did not come back: "Fourteen Orwells came back. *Nineteen Eighty-Four* didn't."
