# The storefront and library

> The public side of 1984 Bookstore: the pages customers see, what is public and what is not, the cart and Stripe Checkout, shipping rates, customer accounts and staff two-factor, Ask with its limits and monthly cost cap, the want list, and the emails.

## The public pages

The whole library is public: every catalogued book has a page, whether or not a copy is in stock today. The pages are rendered by the server and work without JavaScript; the site loads none. They live in `src/bookstore/storefront/`.

| Address | What it shows |
| --- | --- |
| `/` | New arrivals (copies received most recently, in stock), rare finds (books that read rare, with a copy in stock), the public collections, the shop's sections (the tags from the inventory cards), and a search box |
| `/books/`, `/search/?q=` | Every book, or those a search finds, 24 to a page, with filters to narrow by section, subject, author, decade, binding and collection, and "in stock only" and "rare books". The search box takes the same words as the staff workbench (`author:austen`, `year:1900-1950`, an ISBN), less the internal ones |
| `/books/<id>/<title>/` | One book: cover, title, authors, subjects, description, publisher and year, its edition (confirmed, or probable from the card's evidence), its inventory card, its rarity, the copies for sale with their condition, jacket, first edition, signature, notes and price, and related books. A book with no copy in stock offers "Notify me". Any other address for the book (`/books/<id>/`, an old title) redirects to this one |
| `/authors/<id>/<name>/`, `/subjects/<id>/<name>/`, `/collections/<id>/<name>/` | The books of an author, a subject or a public collection |
| `/library/inside/?q=` | Search inside the scanned books: snippets only (below) |
| `/ask/` | Ask a question about the books (below) |
| `/cart/`, `/checkout/success/`, `/orders/<link>/` | The cart, the page after payment, and an order's own page, reached by the signed link in its emails |
| `/account/` | A signed-in customer's orders and want list, and links to their email addresses, password and two-factor settings |
| `/robots.txt`, `/sitemap.xml` | Robots are kept out of the staff pages, the admin, the API, the cart, checkout, accounts, search results and Ask; the sitemap lists every book, author, subject and public collection on `BOOKSTORE_SITE_URL` |

Each book page carries schema.org JSON-LD (a `Book`, with an `Offer` for each copy for sale), Open Graph tags and its canonical address, so search engines and link previews read it correctly. Not-found, server-error, too-many-requests and expired-form pages wear the shop's frame.

The brand's voice stays in the frame (the masthead, the footer, empty and not-found states, section subtitles): prices, conditions, buttons and messages about money are plain ([brand.md](brand.md)).

## What is public and what is not

Public: the catalog (titles, authors, subjects, descriptions, publishers, editions and their evidence), the copies for sale with their buyer-facing details and prices, rarity as a plain label, the public collections, the shop's sections, and the inventory cards themselves (the shop's own records from 1978 to 1984: the typed fields and, when the shop keeps the digitized pages in `BOOKSTORE_CARD_IMAGES`, the card's image).

Not public: market values and their history (the shop's pricing), costs, shelf locations, the staff's notes on copies, private collections, a card's cost and supplier fields, the review queue, other people's orders, and every staff page. The public pages pick each field they show by name, so a field added to the catalog later does not appear on them by accident.

Text from inside the books is public as snippets only. The scanned pages belong to the books' publishers; the shop keeps them for finding and answering, not for reading online. A search inside the books shows at most 3 snippets of about 30 words from a book, from its best-matching pages, and never more than half of a short page; 20 books to a page of results, 10 pages at most. It is rate-limited per visitor (30 searches a minute, 600 a day), so the text cannot be pulled out by many small searches. Ask may quote a few words from a page; it never shows whole passages.

## Checkout and Stripe

Buying online uses Stripe Checkout: the buyer pays on Stripe's own page, so card details never reach the shop's server. Until all three Stripe keys are set, checkout is closed: books show no Add to cart button and the cart says "Checkout is not open yet."

What happens when someone buys:

1. Books go into a cart kept in the visitor's session. Nothing is held while a book sits in a cart: each copy is unique and may sell at the till or on another channel first; the cart says so and drops it.
2. Check out opens a web order (`W-000123`, the channel `web`) and holds each copy on it, so no other channel can sell it. If a copy has gone meanwhile, the buyer goes back to the cart with a plain message and whatever was held is let go. The shop then opens a Stripe Checkout Session: a line for each copy, the shipping options priced for the order, Stripe Tax if it is on, the buyer's email if they are signed in, and the order's number and id for Stripe to send back. The session lasts `BOOKSTORE_CHECKOUT_HOLD_MINUTES`, at least 30 minutes (Stripe's shortest); the order holds its copies a few minutes longer, so a payment made at the last moment still finds its books. Only card payments are offered (Apple Pay and Google Pay included), because they settle at once.
3. Stripe tells the shop the outcome at `/webhooks/stripe`. A paid session sets the order's shipping and tax as Stripe charged them, records the buyer's name, email and address, records the payment (with Stripe's payment id), places the order and emails the confirmation. An expired session cancels the order and its copies go back on the shelf. Each event is handled once, however often Stripe delivers it.
4. The success page reads the order, not Stripe's redirect, so a buyer who closes the tab still gets their books, and one who lands on the page early sees "being confirmed" until the webhook arrives.

When something does not fit, the shop keeps the money on record and flags the order for a person (`needs_attention`, listed by `bookstore orders list --attention` and by the API's `GET /api/v1/orders?needs_attention=true`): a payment for an order that was cancelled meanwhile (its hold ran out before Stripe's message arrived), a payment for an order whose copy has gone, or an amount that does not match the order. The payment's Stripe id and amount are kept on the order's flag and in the admin's Stripe events. Refund it on Stripe, or sell the books by hand.

Refunds made by staff on a web order, from the workbench, the API or a return at the till, go back through Stripe first: the shop asks Stripe to refund the payment, and records the refund with Stripe's refund id only once Stripe has made it. If Stripe refuses, nothing is refunded and the error says why. A refund made in the Stripe Dashboard instead is recorded when Stripe reports it (money only) and the order is flagged, because only a person knows whether the books came back.

### Setting up Stripe

1. In the Stripe Dashboard, copy the secret and publishable keys (Developers, API keys) into `BOOKSTORE_STRIPE_SECRET_KEY` and `BOOKSTORE_STRIPE_PUBLISHABLE_KEY`. Test keys (`sk_test_`, `pk_test_`) try everything without taking money.
2. Add a webhook endpoint (Developers, Webhooks) at `<BOOKSTORE_SITE_URL>/webhooks/stripe`, for these events: `checkout.session.completed`, `checkout.session.async_payment_succeeded`, `checkout.session.async_payment_failed`, `checkout.session.expired` and `charge.refunded`. Copy its signing secret (`whsec_...`) into `BOOKSTORE_STRIPE_WEBHOOK_SECRET`.
3. For sales tax, turn on Stripe Tax in the Dashboard (the shop's origin address, where it is registered to collect, and "Books" as the default product tax code), then set `BOOKSTORE_STRIPE_TAX=true`. Prices on the site are before tax; Stripe adds it on its page.
4. Set `BOOKSTORE_SHIP_COUNTRIES` (default `US`) and add at least one shipping rate (below).
5. Restart the app. Production refuses to start with only some of the three keys set.

The keys and the webhook secret are secrets: they go in the server's `.env` or secret store, never in git, and the logs redact them.

## Shipping rates

Shipping rates are set in the admin (`/admin/`, Storefront, Shipping rates). Each has a name the buyer sees ("Media Mail"), a price per order plus a price for each book (Media Mail at 4.00 plus 1.00 a book: 6.00 for two books), an optional delivery estimate in business days, the countries it serves (empty: every country in `BOOKSTORE_SHIP_COUNTRIES`), whether it is active, and its place in the list. Stripe offers at most five at checkout. When the shop ships to more than one country, the cart asks where to ship first, and Stripe then collects an address in that country only and offers that country's rates.

## Accounts and staff two-factor

Everyone signs in at `/accounts/login/` with an email address (django-allauth). Customers sign up at `/accounts/signup/` and must confirm their address from an email before they can sign in. A customer's account page lists the orders placed with any of their confirmed addresses, and their want list.

Staff accounts are made by the owner (`bookstore staff add you@example.com --role Clerk`) and their address counts as confirmed. Staff sign in at the same door and land on the workbench; the admin's own sign-in page sends them there too.

With `BOOKSTORE_STAFF_MFA` on (the default in production), a staff member without an authenticator app is sent to set one up (`/accounts/2fa/`) before the workbench, the till, the admin or the API (by session) will open; allauth asks for their password once more first. From then on, signing in asks for the app's six-digit code, and recovery codes stand in for a lost phone. API keys are not affected.

## Ask

Ask answers a question from the shop's own catalog and the pages scanned inside its books, and names the books it used, each linked to its page. It retrieves books by meaning when Ollama and the embeddings are there, and by their words when they are not, so it works without Ollama.

The answering model is chosen by `BOOKSTORE_CHAT_PROVIDER`. The public Ask is a commercial service, so in production it uses the Claude API: `BOOKSTORE_CHAT_PROVIDER=anthropic` with `ANTHROPIC_API_KEY`, an API key from the Claude Console (an organization's key, not a Claude subscription's sign-in), and `BOOKSTORE_CHAT_MODEL` naming the model (`claude-haiku-5-5` when empty). The staff workbench's Ask, `bookstore ask` and the MCP server follow the same setting. Embeddings stay on Ollama. Questions and the catalog text retrieved for them are sent to the provider to be answered.

Ask is fenced three ways, because every answer costs money:

- A question is at most 500 characters.
- Each visitor (each address) may ask `BOOKSTORE_ASK_LIMIT_HOUR` questions an hour (5) and `BOOKSTORE_ASK_LIMIT_DAY` a day (20). Behind the shop's reverse proxy, set `BOOKSTORE_BEHIND_PROXY=true` so the visitor's own address is used (the right-most `X-Forwarded-For` entry, which the proxy adds); the limits are kept in Redis, so every worker shares them.
- Each answer's tokens are counted, priced at `BOOKSTORE_ASK_PRICE_IN` and `BOOKSTORE_ASK_PRICE_OUT` cents per million tokens (Claude Haiku 5.5's list price, 10 and 50, by default on the Claude API; 0 on a local Ollama), and added to the month's total (the admin's "Ask usage"). Once the month's spend reaches `BOOKSTORE_ASK_MONTHLY_BUDGET` dollars (10 by default), Ask says it is resting until the first of the next month and calls no model at all. Answers already under way when the budget is reached may cross it by their own cost. A budget of 0 keeps Ask closed.

Each answer's model and tokens in and out are also written to the log.

## The want list

A book with no copy in stock offers "Notify me". A visitor's address goes on the book's list once they confirm it from the email sent to it (so nobody can sign someone else up); a signed-in customer's confirmed address goes on at once. When a copy of the book comes into stock (received, returned, or let go by a checkout that was never paid), everyone confirmed on the list who has not been told is emailed once. Each email has a link to come off the list, and customers can remove entries from their account page.

## Emails

The shop sends, each as plain text and HTML, through the mail server in `BOOKSTORE_EMAIL_URL` from `BOOKSTORE_EMAIL_FROM`:

- the order confirmation, when a web order is paid: the books, the amounts, the address, and a link to the order's page;
- "on its way", when a web order is marked shipped with its carrier and tracking number (the workbench's or the API's fulfil step);
- the want list's "confirm your address", and "a copy is in";
- allauth's own: confirm your address, reset your password, two-factor changes.

The order and want-list emails are sent by the task worker (Celery), so a page or Stripe's webhook never waits on the mail server; without Redis they are sent as they happen. A link to an order's page is signed: it opens that order only, cannot be altered, and lasts a little over a year. The page shows where the books are going by city, not street.

## Settings

| Variable | Default | What it does |
| --- | --- | --- |
| `BOOKSTORE_STRIPE_SECRET_KEY`, `BOOKSTORE_STRIPE_PUBLISHABLE_KEY`, `BOOKSTORE_STRIPE_WEBHOOK_SECRET` | empty | Stripe; checkout opens once all three are set |
| `BOOKSTORE_STRIPE_TAX` | `false` | Stripe Tax works out sales tax at checkout |
| `BOOKSTORE_SHIP_COUNTRIES` | `US` | Where the shop ships (two-letter codes, comma-separated) |
| `BOOKSTORE_CHECKOUT_HOLD_MINUTES` | `30` | How long a checkout holds its copies (Stripe's minimum is 30) |
| `BOOKSTORE_STAFF_MFA` | on in production | Staff need an authenticator app |
| `BOOKSTORE_CHAT_PROVIDER` | `ollama` | `ollama` or `anthropic` |
| `ANTHROPIC_API_KEY` | empty | The Claude API key, for `anthropic` |
| `BOOKSTORE_CHAT_MODEL` | `qwen3:8b`, or `claude-haiku-5-5` on `anthropic` | The model that answers |
| `BOOKSTORE_ASK_MONTHLY_BUDGET` | `10` | Dollars a month Ask may spend |
| `BOOKSTORE_ASK_PRICE_IN`, `BOOKSTORE_ASK_PRICE_OUT` | `10`, `50` on `anthropic`; `0` on `ollama` | Cents per million tokens in and out |
| `BOOKSTORE_ASK_LIMIT_HOUR`, `BOOKSTORE_ASK_LIMIT_DAY` | `5`, `20` | Questions per visitor |
| `BOOKSTORE_BEHIND_PROXY` | `false` | Trust the reverse proxy's `X-Forwarded-For` for a visitor's address |
| `BOOKSTORE_SITE_URL` | | The public address: Stripe's return pages, email links, the sitemap |

## For developers

The web store is the channel `web` and changes orders only through `sales.services`, which lock rows and write the audit trail. It plugs into two hooks there: `REFUND_PROVIDERS` (a payment method's callable that gives money back and returns the provider's refund id; `refund` calls it before recording a refund nobody has made yet) and `FULFILMENT_TRIGGERS` (callables run with the order id after `fulfil` commits). It listens to `inventory.services.CHANGE_TRIGGERS` for the want list. Its own records are `ShippingRate`, `StripeEvent` (each webhook event handled, with what it said about money), `AskUsage` (a month's questions, tokens and spend) and `WantedBook`. The chat providers are in `core/llm.py`: `Ollama`, `Anthropic` (the Messages API over HTTP, with structured output, a capped `max_tokens` and low effort), and `Assistant`, which pairs Ollama's embeddings with another provider's chat; `llm.metered()` counts the tokens of the calls made inside it.

Tests fake Stripe at its SDK calls and sign webhook payloads with Stripe's scheme, and fake the Claude API and Ollama with httpx's MockTransport (`tests/fixtures_storefront.py`).
