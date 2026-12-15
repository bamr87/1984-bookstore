# Sales channels

> How the shop's stock is listed on Shopify, eBay, AbeBooks and Biblio: what each channel needs and where to get it, what happens when a copy sells, how a copy sold twice is handled, the webhook addresses to register, and what a person still does by hand.

## What the channels do

Every copy that is on the shelf, priced and catalogued is listed on each channel that is switched on: one listing per copy, at its ticket price, with its grade, jacket, edition, signature and condition notes. The shop's own notes on a copy are never sent anywhere.

When a copy leaves the shelf for any reason (held on a till ticket or a web checkout, sold anywhere, reserved by hand, withdrawn), its listings are ended on every channel at once. When it comes back (a ticket abandoned, a sale refunded and restocked), it is listed again. A change of price or description updates every listing.

Orders from the channels become orders in the shop, exactly like a till sale: the same order record, the same steps, the same audit trail. When an order from Shopify, eBay or AbeBooks is shipped here with its carrier and tracking number, the tracking is sent back to that channel.

A channel is on only when all of its settings are set. `bookstore channels status` (or `GET /api/v1/channels`) shows, for each channel, whether it is on and, if not, exactly which settings are missing. To switch a channel off without removing its keys, name it in `BOOKSTORE_CHANNELS_PAUSED` (for example `BOOKSTORE_CHANNELS_PAUSED=ebay`).

## Shopify

**What you need.** A Shopify store and an app on it with Admin API access. Since 1 January 2026 Shopify no longer lets you make a custom app inside the Shopify admin. Make one in the Shopify Dev Dashboard instead, in the same organization as the store, give it the scopes below, install it on the store, and copy its Client ID and Client secret from its settings. A custom app made in the admin before 2026 still works: use its Admin API access token (it starts `shpat_`) instead of the client pair.

**Scopes.** `write_products`, `write_inventory`, `read_locations`, `read_orders` and `write_merchant_managed_fulfillment_orders`. Add `write_publications` if you want new products published to your sales channels automatically. Orders carry the buyer's name and address, which Shopify calls protected customer data: request that access in the app's settings (Access requests), or those fields arrive empty.

**Settings.**

| Setting | What it is |
| --- | --- |
| `BOOKSTORE_SHOPIFY_STORE_DOMAIN` | The store's `name.myshopify.com` (not a custom domain) |
| `BOOKSTORE_SHOPIFY_CLIENT_ID`, `BOOKSTORE_SHOPIFY_CLIENT_SECRET` | The Dev Dashboard app's pair; the shop then fetches a 24-hour token itself |
| `BOOKSTORE_SHOPIFY_ADMIN_TOKEN` | Or a legacy custom app's Admin API token |
| `BOOKSTORE_SHOPIFY_WEBHOOK_SECRET` | The secret webhooks are signed with: the app's client secret (it defaults to `BOOKSTORE_SHOPIFY_CLIENT_SECRET`) |
| `BOOKSTORE_SHOPIFY_LOCATION_ID` | The location the copies are stocked at (its number, from Settings > Locations, or its `gid://shopify/Location/...`) |
| `BOOKSTORE_SHOPIFY_PUBLICATION_IDS` | Optional: the sales channels (for example the Online Store) a new product is published to |
| `BOOKSTORE_SHOPIFY_API_VERSION` | The Admin API version, `2026-10` by default; Shopify supports each version for a year |

**How a copy appears.** One product per copy, whose handle is the copy's SKU, with one variant carrying the SKU, the price and a quantity of 1 at your location. Its title names the book, the author, the publisher and year, and the binding; the description lists the condition, the jacket, the edition, the signature and the notes. Products are tagged `1984-bookstore`, which is how the reconcile run recognises the shop's own. When a copy leaves the shelf its product is archived and its quantity set to 0.

**Orders.** Register three webhooks, all pointing at `https://<your site>/webhooks/shopify`, in JSON: `orders/create`, `orders/cancelled` and `refunds/create`. Registered on the app (its configuration in the Dev Dashboard), they are signed with the app's client secret, which is the default for `BOOKSTORE_SHOPIFY_WEBHOOK_SECRET`. Registered in the store's Settings > Notifications > Webhooks instead, they are signed with the key that page shows: put that key in `BOOKSTORE_SHOPIFY_WEBHOOK_SECRET`. A cancelled order is refunded and cancelled here, its copies back on the shelf; a refund is recorded here, its copies back on the shelf or, when Shopify did not restock them, withdrawn. Shopify's test orders are ignored, so they never sell a copy.

## eBay

**What you need.** An eBay seller account with business policies turned on, and an eBay developer account with an application keyset (developer.ebay.com > Application keys). The same keyset can serve the market's price lookups (`BOOKSTORE_EBAY_CLIENT_ID` and `BOOKSTORE_EBAY_CLIENT_SECRET`).

**The seller's token.** In the developer portal, under User Tokens, set up a redirect (RuName) and sign in as the shop's eBay seller account with the scopes `sell.inventory` and `sell.fulfillment`. The answer includes a refresh token that lasts about 18 months; it goes in `BOOKSTORE_EBAY_REFRESH_TOKEN`. It stops working sooner if the seller changes their eBay password or revokes access; `bookstore channels status` then shows the refusal, and a new one is made the same way.

**Settings.**

| Setting | What it is |
| --- | --- |
| `BOOKSTORE_EBAY_ENV` | `production`, or `sandbox` to try it against eBay's sandbox first |
| `BOOKSTORE_EBAY_CLIENT_ID`, `BOOKSTORE_EBAY_CLIENT_SECRET` | The application keyset |
| `BOOKSTORE_EBAY_REFRESH_TOKEN` | The seller's refresh token |
| `BOOKSTORE_EBAY_FULFILLMENT_POLICY_ID`, `BOOKSTORE_EBAY_PAYMENT_POLICY_ID`, `BOOKSTORE_EBAY_RETURN_POLICY_ID` | The ids of the seller's shipping, payment and return policies (Seller Hub > Account > Business policies) |
| `BOOKSTORE_EBAY_MERCHANT_LOCATION_KEY` | The key of the seller's inventory location (made once with eBay's Inventory API, or by the seller's listing tool) |
| `BOOKSTORE_EBAY_CATEGORY_ID` | The category listings go in: `261186`, Books, on eBay US |
| `BOOKSTORE_EBAY_MARKETPLACE` | `EBAY_US` |
| `BOOKSTORE_EBAY_VERIFICATION_TOKEN`, `BOOKSTORE_EBAY_NOTIFICATION_ENDPOINT` | For the account deletion notifications below |

**How a copy appears.** A fixed-price listing, quantity 1, in the books category, with the book's title, author, format, publisher, year and language as item specifics, its ISBN, its cover picture, and the copy's grade as eBay's book condition: New, Like New (the shop's "fine"), Very Good, Good, or Acceptable (the shop's "fair" and "poor"). The condition notes go in eBay's condition description. eBay needs at least one picture to publish a listing. A book with an ISBN may get eBay's stock picture from its catalog; one with neither an ISBN eBay knows nor an https cover is refused, and the refusal shows in `bookstore channels status`. When a copy leaves the shelf its listing is ended; if it comes back, the same offer is published again as a new listing.

**Orders.** Polled every 5 minutes. eBay collects and pays US sales tax itself, so an eBay order here records the shop's share: the items, less discounts, plus shipping. An order eBay cancels is refunded and cancelled here.

**Account deletion notifications.** eBay requires every application with production keys to answer its marketplace account deletion notifications. In the developer portal (Alerts & Notifications), enter the address `https://<your site>/webhooks/ebay/account-deletion` and a verification token of 32 to 80 letters, digits, underscores or hyphens; put the same token in `BOOKSTORE_EBAY_VERIFICATION_TOKEN`, and the same address in `BOOKSTORE_EBAY_NOTIFICATION_ENDPOINT` (it defaults to `BOOKSTORE_SITE_URL` + `/webhooks/ebay/account-deletion`, and must match what eBay has exactly). The shop keeps no eBay user ids or user names, so a notification has nothing further to erase; an eBay order keeps the buyer's shipping name and address as the sales record the law requires.

## AbeBooks

**What you need.** An AbeBooks seller account, and an API key: in your account, API Key Management (abebooks.com/servlet/ApiKey), make a classic key and authorise it for the Inventory Update API and the Order Update API.

**Settings.** `BOOKSTORE_ABEBOOKS_USERNAME` (the seller account's user name) and `BOOKSTORE_ABEBOOKS_API_KEY`.

**How a copy appears.** A book whose id at AbeBooks is the copy's SKU, with its author, title, publisher, year, keywords, price, binding, condition, jacket, first edition, signed, description, ISBN, weight and picture. When a copy leaves the shelf the book is deleted there.

**Orders.** Polled every 5 minutes. AbeBooks takes the buyer's card when you mark the order shipped, which the shop does when you record the shipment here with its carrier and tracking. AbeBooks asks sellers to ship within 48 hours and cancels a card order not processed within 96. A Seller Direct order (paid to you directly) is accepted automatically when every book on it could be taken, and stays unpaid here until you record the payment.

**Not confirmed with AbeBooks.** Their published documentation leaves a few details open; each is in one small function in `src/bookstore/channels/abebooks.py`, named for what it assumes, so it is a one-line change if AbeBooks answers differently: the Order Update API's port (10003 on one page, 10027 on another), the answer to deleting a book that is not there (read as "already gone"), the capitalisation of order statuses, and which server error codes are worth retrying.

## Biblio

Biblio has no listing API. The shop sends Biblio a file of its stock over FTP.

**What you need.** A Biblio bookseller account. The FTP user name and password are on BiblioDirect > Inventory > Upload Settings (they are not your website login).

**Settings.**

| Setting | What it is |
| --- | --- |
| `BOOKSTORE_BIBLIO_HOST` | `ftp.biblio.com` |
| `BOOKSTORE_BIBLIO_USER`, `BOOKSTORE_BIBLIO_PASSWORD` | The FTP user and password |
| `BOOKSTORE_BIBLIO_PROTOCOL` | `ftps` (FTP over TLS: the password stays private; the default), or `ftp` (plain: the password crosses the internet in clear). `sftp` needs the paramiko package, which is not installed, so it is refused with a clear error. |
| `BOOKSTORE_BIBLIO_FORMAT` | `tsv` (tab-delimited, the default) or `uiee` |

**How the file works.** Each file carries every copy that may be listed (quantity 1) and every Biblio listing that must end (quantity 0). Biblio merges it by SKU: new rows are added, changed rows updated, rows with quantity 0 removed. A file goes within a minute of a copy changing, and once a day in any case. `bookstore channels sync biblio --purge` sends a file that replaces your whole inventory at Biblio, which Biblio suggests every few months.

**The first file.** Biblio reads your first file's column headings and builds a filter for them, which takes about a day; tell Biblio's bookseller support it is coming. The columns are `SKU, Status, Author, Title, Subtitle, Publisher, Publication Date, Edition, ISBN, Binding, Condition, Jacket Condition, DJ, Signed, First Edition, Description, Keywords, Language, Pages, Weight, Quantity, Price, Image URL`; Status is `A` to list and `D` to remove, and the yes/no columns are `Yes` and `No`. In UIEE, a SKU's hyphens become underscores (UIEE allows only letters, digits and underscores); an order entered with either form finds the copy.

**Orders.** Biblio emails each order and shows it in BiblioDirect's Orders tab. A person enters it here: `POST /api/v1/channels/biblio/orders`, or `bookstore channels import-order biblio --order-id 1005-8000000-3000000 --sku 000123-01 --shipping 4.00 --name ... --line1 ... --city ... --country ...` (`--sku SKU=PRICE` when it sold for other than its ticket). Entering it ends the copy's listings everywhere. Mark it shipped on Biblio yourself; Biblio expires an order not processed within three business days.

## When a copy sells

1. The copy is held for the order the moment it is rung up at the till, put in a web checkout, or taken by a channel's order, and its listings on every channel are ended at once, before the sale is even finished.
2. If the sale goes through, the copy is sold and stays off every channel. If it does not (a ticket abandoned, a checkout that runs out), the copy goes back on the shelf and is listed again.
3. Ending a listing is the urgent direction. A channel that does not answer is tried again with backoff (1, 2, 4 ... up to 60 minutes apart, for about three hours), the failure shows on the listing, and the reconcile run every 15 minutes finishes whatever is left.

## When a copy has sold twice

A used book is one copy, so two buyers can reach for it at once on two channels. The database lets only one of them have it. When a channel sends an order for a copy that has already gone, the shop does not drop it silently: the order is made with the books that could be taken, and flagged for a person with the reason, naming each SKU that had gone (for example "000123-01 had already gone (copy 000123-01 is sold; cannot sell it)"). If nothing on it could be taken, the order is flagged and cancelled here. Either way, a person cancels the missing books on the channel and refunds the buyer there; the error log records it too.

Flagged orders show in `bookstore orders list --attention`, in `GET /api/v1/orders?needs_attention=true`, and as a count per channel in `bookstore channels status`.

## The reconcile run

Every 15 minutes the worker reconciles each channel that is on: every copy that may be listed is listed (and at its current price and description), every listing whose copy has gone is ended, failed ends are finished, and, where the channel can say (Shopify and eBay), any listing it still shows live for a copy that has gone is ended, even one this shop has no record of. A listing the channel refused keeps its error and is tried again less often each time (15 minutes, doubling, at most once a day) until something changes. Webhooks that failed are tried again too. `bookstore channels reconcile` runs it now.

## Webhook addresses to register

| Channel | Address | What |
| --- | --- | --- |
| Shopify | `https://<your site>/webhooks/shopify` | Topics `orders/create`, `orders/cancelled`, `refunds/create`, JSON |
| eBay | `https://<your site>/webhooks/ebay/account-deletion` | Marketplace account deletion notifications, with your verification token |

Both must be reachable over https from the internet. Shopify's webhooks are refused unless their signature matches your app's secret, and a delivery Shopify sends twice is processed once.

## What is not automated

- Biblio's orders, which come by email: a person enters them, and marks them shipped on Biblio.
- Cancelling or refunding on a channel the books an order could not take: the shop flags the order, a person acts on the channel.
- Refunds on eBay and AbeBooks, and AbeBooks cancellations: record them here with the order's refund step (`POST /api/v1/orders/{id}/refund`). Shopify's refunds and cancellations, and eBay's cancellations, come in by themselves.
- Making the accounts, keys, business policies, the eBay inventory location and the webhook registrations: the steps above, once.

## Commands and API

| Command | API | What |
| --- | --- | --- |
| `bookstore channels status` | `GET /api/v1/channels` | Each channel: on or off (and what it needs), listings by status, last runs, errors |
| | `GET /api/v1/listings?channel=&status=` | The listings, with their ids, addresses and errors |
| `bookstore channels sync CHANNEL [--sku SKU]` | `POST /api/v1/channels/{channel}/sync` | Bring every listing on a channel in step now |
| | `POST /api/v1/listings/{id}/retry` | Try one listing again |
| `bookstore channels reconcile [CHANNEL]` | | The reconcile run, now |
| `bookstore channels poll ebay` | | Bring in eBay's (or AbeBooks') new orders now |
| `bookstore channels feed uiee` | | Every listable copy as a UIEE (or `tsv`) file, for any other marketplace |
| `bookstore channels import-order biblio ...` | `POST /api/v1/channels/biblio/orders` | Enter a Biblio order |

Any staff account can see the channels; syncing, retrying and entering an order need a manager or the owner.
