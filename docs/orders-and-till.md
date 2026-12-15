# Orders and the till

> How a book leaves the shop, from any channel: the order every sale is, the steps it goes through, the money, and the till where a clerk rings it up.

## One order, every channel

Every sale is an order with a line per copy: one rung up at the till, bought on the web store, or sold on Shopify, eBay, AbeBooks or Biblio. The channel is a field on the order and decides its number's letter (`S-000123` at the till, `W-` the web store, `SH-` Shopify, `E-` eBay, `A-` AbeBooks, `B-` Biblio).

A used book is a single copy, so the one rule that matters most is that a copy is sold once. Two things enforce it. Every step that changes a copy locks its row first, and the database allows a copy on one active order line only (a partial unique index on `order_lines`). When two channels reach for the same copy at the same moment, one gets it and the other gets a clear error, and an order a marketplace already took for a copy that has gone is flagged for a person (`needs_attention`).

## The steps

| Step | What happens | Service | API |
| --- | --- | --- | --- |
| Open | An order starts, with a hold that expires (`BOOKSTORE_TILL_HOLD_MINUTES`, 4 hours; a web checkout's `BOOKSTORE_CHECKOUT_HOLD_MINUTES`, 30 minutes) | `open_order` | `POST /orders` |
| Add a copy | The copy is held for the order (status `reserved`); its ticket price, or another, goes on the line | `add_copy` | `POST /orders/{id}/lines` |
| Take a line off | The copy goes back on the shelf | `remove_line` | `DELETE /orders/{id}/lines/{line}` |
| Discount | An amount, or a percent, off the subtotal | `set_discount` | `POST /orders/{id}/discount` |
| Pay | Cash with the change worked out, a card on the shop's terminal, a check, store credit; Stripe and the marketplaces record theirs with their reference | `record_payment` | `POST /orders/{id}/payments` |
| Place | The copies are sold | `place` | `POST /orders/{id}/place` |
| Fulfil | Handed over, picked up, or shipped (a shipment records its carrier and tracking number) | `fulfil` | `POST /orders/{id}/fulfil` |
| Complete | The till's last step: a fully paid ticket is placed and handed over at once | `complete` | `POST /orders/{id}/complete` |
| Cancel | Before the buyer has the books; its copies go back on the shelf. Money taken is refunded first, so the books and the money always agree | `cancel` | `POST /orders/{id}/cancel` |
| Refund | Money back; with lines, those copies come back, on the shelf or withdrawn if damaged | `refund` | `POST /orders/{id}/refund` |

An order's `status` is its life (`open`, `placed`, `fulfilled`, `cancelled`) and its `payment_status` its money (`unpaid`, `paid`, `partially_refunded`, `refunded`), kept apart because a marketplace order is paid before it ships and a till sale is paid and handed over at once.

A hold that runs out gives its copies back: the worker runs `release_expired_holds` every minute (`bookstore orders release-holds` does it by hand). An open order that has taken money is never cancelled by the clock; it is flagged for a person instead.

`bookstore sell SKU` and `POST /copies/{sku}/sell` still sell a copy in one step: an order of one line, placed, paid and handed over. `POST /copies/{sku}/return` refunds the copy's line the way it was paid.

## Money

Money is integer cents everywhere inside, and text such as `"12.50"` at the edges. The till's sales tax is `BOOKSTORE_POS_TAX_RATE` (a percent; 0 for none) on the subtotal after discount, rounded half up. It is spread over the lines in proportion to what each paid, so refunding one line returns its share of the tax. Stripe Tax, Shopify and the marketplaces compute their own tax, which their orders record as given.

Every payment and refund is a row with its method and, for a provider, its reference. A reference is unique per method, so a webhook delivered twice records one payment.

## The till

The till is at `/staff/till/` for any staff account. A clerk scans a SKU from the shelf label, or a book's ISBN (which lists that book's copies on the shelf to pick from), applies a discount (`2.00` or `10%`), takes payment (cash shows the change), and completes the sale. The receipt (`/staff/till/receipt/{order}/`) is laid out for an 80 mm roll printer and prints the shop's address, phone and note from `BOOKSTORE_SHOP_ADDRESS` (lines separated by `|`), `BOOKSTORE_SHOP_PHONE` and `BOOKSTORE_RECEIPT_NOTE`. An open sale survives a reload of the page.

## Who can do what

| Role | Orders |
| --- | --- |
| Owner | Everything |
| Manager | Everything in the shop, refunds and returns included |
| Clerk | Opens sales, adds and removes copies, discounts, takes payment, completes, cancels an unpaid sale; no refunds |
| Cataloguer | Reads orders |

`bookstore staff add EMAIL --role Clerk` makes an account; the roles' permissions are kept in step after every `migrate`.
