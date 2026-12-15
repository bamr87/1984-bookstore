# AI, the graph and the MCP server

> How every book becomes reachable by AI: the Neo4j graph of Open Library and the shop, embeddings for search by meaning, the MCP server for assistants, the app's Ask and related-books features, and local front covers.

## The parts

| Part | Built from | Used by |
| --- | --- | --- |
| Open Library mirror (SQLite) | Open Library's data dumps ([openlibrary-mirror.md](openlibrary-mirror.md)) | Matching, enrichment, the MCP server's search tools |
| Graph (Neo4j) | The mirror and the shop's catalog, via `bookstore graph export` | The MCP server's graph tools: related works, read-only Cypher, vector search |
| Shop embeddings (Postgres `book_embeddings`, pgvector) | Each catalogued book's text, embedded by a local Ollama | The app: search by meaning, related books, Ask |
| Work embeddings (Neo4j vector index) | The shop's works, their authors' others, and the most-published works | The MCP server's `semantic_search` |
| Page embeddings (Postgres `page_embeddings`, pgvector) | Pages scanned inside the shop's books with ocrmd ([book-text.md](book-text.md)) | Search inside the books by meaning, Ask's passages, `search_inside_books` |
| Covers | Open Library's cover images, by id | The app, offline |

Everything runs locally: Ollama serves `nomic-embed-text` (768-dimension embeddings) and a chat model (`qwen3:8b` by default), and Neo4j runs in a container. Each part is optional, and a missing part is reported rather than failing the rest: the API answers 503 (`ai.unavailable`) when Ollama is off.

Ask's answers can come from the Claude API instead of the local chat model: `BOOKSTORE_CHAT_PROVIDER=anthropic` with `ANTHROPIC_API_KEY`, and `BOOKSTORE_CHAT_MODEL` naming a Claude model (`claude-haiku-5-5` when empty). The workbench's Ask, `bookstore ask`, the MCP server and the public Ask all follow it; embeddings stay on Ollama, and without Ollama a question is answered from what full-text search finds. The public Ask's limits and monthly cost cap are in [storefront.md](storefront.md).

The code: `src/bookstore/library/ai.py` (embeddings, search by meaning, related books, Ask; the Ollama client is `core/llm.py`), `src/bookstore/graph.py` (the export, the shop's layer, the graph's queries), `src/bookstore/mcp/` (the MCP server) and the `bookstore embed`, `bookstore ask` and `bookstore graph` commands (`library/management/commands/`).

## The graph

```text
(:Author)-[:WROTE {position}]->(:Work)<-[:EDITION_OF]-(:Edition)-[:PUBLISHED_BY]->(:Publisher)
(:Work)-[:ABOUT]->(:Subject)                (:Edition)-[:IN_SERIES {number}]->(:Series)
(:ShopBook {value_cents, value_basis, rarity, rarity_score})-[:IS_WORK]->(:Work)
(:ShopBook)-[:PROBABLE_EDITION {score, rank, probable, confirmed}]->(:Edition)
(:Card)-[:DESCRIBES]->(:ShopBook)           (:ShopBook)-[:SHELVED_IN]->(:Section)
(:Chapter)-[:CHAPTER_OF]->(:ShopBook)
```

Node ids are Open Library's numbers as strings, the way the bulk importer stores them: work `OL66530W` is `(:Work {id: "66530"})`. Publishers and series are merged by name with the legal words removed ("Inc.", "Ltd."), and a series is split from its number ("Midland books ; MB 22" is the series *Midland books*, number *MB 22*). Names over 200 characters are left out: Open Library holds some spam pasted into the publisher field, up to 50 KB of it. A work keeps at most 25 subjects.

Built from the 2026-11-30 dump, the graph holds 125.8 million nodes and 238.8 million relationships in a 43 GB store. The export takes about 20 minutes and the bulk import about 12 on a 32-thread workstation. It has exact-match indexes on ids, ISBNs, author names, work titles and publisher, subject and series names; full-text indexes over titles, authors, subjects and publishers; and the vector index.

```bash
bookstore graph export /data/graph                                   # Open Library as CSVs for neo4j-admin
tools/graph/load_neo4j.sh /data/graph /data/neo4j                    # bulk import, start on 127.0.0.1:17474 / 17687
export BOOKSTORE_NEO4J_URI=bolt://127.0.0.1:17687 BOOKSTORE_NEO4J_PASSWORD=...   # from ~/.config/bookstore/neo4j.env
bookstore graph schema                                               # lookup, full-text and vector indexes
bookstore graph sync-shop                                            # the shop's books, cards and sections; rerun after changes
bookstore graph embed --min-editions 20                              # the vector index (needs BOOKSTORE_OLLAMA_URL)
```

The Open Library part is read from the mirror's SQLite file and the shop's part from its Postgres database. The loader runs `neo4j-admin database import full` in a container, then starts Neo4j with its password in a mode-600 file. It skips dangling relationships (an edition whose work is not in the dump) and duplicate nodes. Open Library is imported once a month, when the dumps change. The shop's few thousand nodes change daily, so `graph sync-shop` rewrites that layer through the driver in seconds instead (`graph export --shop` puts it in the bulk import instead). `graph embed` embeds the shop's works first, then the other works of their authors, then every work published in at least `--min-editions` editions, most-published first. Embedding every one of the tens of millions of works would take days on one GPU, and most of them are one-edition records.

## The MCP server

`bookstore-mcp` speaks MCP over stdio. It reads the same settings as the app (`DATABASE_URL` and the `BOOKSTORE_*` variables), sets Django up itself, and opens the shop's database read-only: every transaction it starts is `READ ONLY`, so no tool can change the shop. Every tool is read-only:

| Tool | Answers from |
| --- | --- |
| `search_books(title, author, text)` | The mirror's full-text index: every work in Open Library |
| `book_by_isbn(isbn)` | The mirror: the edition, its work, and whether the shop has it |
| `work_details(work_id)`, `work_editions(work_id, publisher, before_year, format)`, `author_works(author)` | The mirror |
| `related_works(work_id)` | The graph: same authors, shared subjects, with reasons |
| `semantic_search(query, shop_only)` | The graph's vector index (or the shop's embeddings without a graph) |
| `graph_query(cypher, params)` | The graph, in a read-only session; write clauses are refused |
| `shop_search(query)`, `shop_book(book_id)`, `ask_shop(question)` | The shop's catalog, its cards and probable editions; Ask's answer includes the passages it drew on |
| `search_inside_books(query, book_id, mode)`, `book_contents(book_id)`, `read_book_pages(book_id, start, end, chapter)` | Text scanned inside the shop's books: pages by words or meaning, chapters and copyright-page facts, up to 10 pages at a time |
| `book_market_value(book_id)`, `market_summary(limit)` | What the shop's books are worth: a book's estimated value with its basis, confidence and the open-market prices behind it, and its signs of rarity; the catalog's totals, the books worth most and the ones that read rare ([market-value.md](market-value.md)) |

The resource `bookstore://schema` describes the data for the assistant: what the mirror holds, the shop's counts, the shop's Postgres tables and columns (made from the models, so it never goes stale), and the graph's schema. To use it from Claude Code on another machine, run it over ssh:

```bash
claude mcp add books -- ssh gpu-host 'cd ~/dev/bookstore && set -a && . ./.env && .venv/bin/bookstore-mcp'
```

## In the app

With `BOOKSTORE_OLLAMA_URL` set and `bookstore embed` run:

- **Search by meaning.** The search box's *Match: meaning* ranks books by how close their embedding is to the query's (`GET /api/v1/search/semantic`). Postgres finds the nearest by cosine distance (pgvector), comparing only vectors from the same model, so a change of `BOOKSTORE_EMBED_MODEL` never mixes two models' vectors.
- **Related in the shop.** Each book page lists the shop's books with the same authors (3 points each), shared subjects (fewer points for common subjects), the same shelf sections (1 each) and close embeddings (up to 3) (`GET /api/v1/books/{id}/related`).
- **Ask.** The chat model receives the books most relevant to a question, by meaning and by words, and answers from those alone, citing them by id. A citation of a book it was not given is dropped (`POST /api/v1/ask`, `bookstore ask`). The API takes 10 questions an hour from each account (the `ask` throttle); more get 429 with `Retry-After`.

A book's text for embedding is its title, authors, first year, publisher, subjects, shelf sections and description. `bookstore embed` embeds only books whose text has changed since the last run.

## Covers

`bookstore covers fetch DIR` downloads the front cover (sizes M and L) of every catalogued book and of the editions its card points to, from `covers.openlibrary.org`, keyed by Open Library's cover id. With `BOOKSTORE_COVERS=DIR` the app serves them at `/covers/` and hands out those paths in place of Open Library's URLs. A book with no cover at Open Library keeps the placeholder.

Open Library's whole cover archive is about 6 TB on archive.org (`covers_00NN` items of originals, `olcovers*` items with ready-made sizes), so it is not copied. The mirror and the graph keep every work's and edition's cover id, so any book's cover is `https://covers.openlibrary.org/b/id/{cover_id}-{S|M|L}.jpg`.
