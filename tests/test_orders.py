"""Orders and the till: the lifecycle every channel shares, the money, holds, refunds, permissions, and the
one rule that matters most: a copy is sold once."""

import threading
from datetime import timedelta

import pytest
from django.db import connection
from django.test import override_settings
from django.utils import timezone

from bookstore.catalog import services as catalog
from bookstore.conf import current
from bookstore.inventory import services as inventory
from bookstore.inventory.models import Copy
from bookstore.sales import services as sales
from bookstore.sales.models import Order, OrderLine, Payment
from bookstore.sales.services import SalesError


@pytest.fixture
def shelf():
    emma = catalog.add_book(title="Emma", authors=["Jane Austen"], isbn="9780141439587")
    waves = catalog.add_book(title="The Waves", authors=["Virginia Woolf"])
    a, b = inventory.receive(emma, quantity=2, price_cents=1250, cost_cents=300)
    (w,) = inventory.receive(waves, price_cents=800, cost_cents=200)
    return {"emma": emma, "waves": waves, "a": a["sku"], "b": b["sku"], "w": w["sku"]}


def taxed(rate: int):
    return override_settings(SHOP=current().override(pos_tax_basis_points=rate))


def test_a_till_sale_from_ticket_to_receipt(shelf):
    with taxed(825):
        order = sales.open_order()
        assert order.number == f"S-{order.id:06d}" and order.status == "open" and order.hold_expires_at > timezone.now()
        sales.add_copy(order.id, shelf["a"])
        order = sales.add_copy(order.id, shelf["w"])
        assert order.subtotal_cents == 2050 and order.tax_cents == 169 and order.total_cents == 2219   # 8.25% of 20.50, half up
        assert Copy.objects.get(sku=shelf["a"]).status == "reserved" and Copy.objects.get(sku=shelf["a"]).hold_order_id == order.id
        order = sales.set_discount(order.id, 250)
        assert order.tax_cents == 149 and order.total_cents == 1949 and sum(order.lines.values_list("tax_cents", flat=True)) == 149
        with pytest.raises(SalesError, match="due"):
            sales.complete(order.id)
        payment = sales.record_payment(order.id, "cash", tendered_cents=2000)
        assert payment.amount_cents == 1949 and payment.change_cents == 51
        order = sales.complete(order.id)
    assert order.status == "fulfilled" and order.payment_status == "paid" and order.placed_at and order.fulfilled_at
    assert set(Copy.objects.filter(sku__in=[shelf["a"], shelf["w"]]).values_list("status", flat=True)) == {"sold"}
    assert Copy.objects.get(sku=shelf["a"]).hold_order_id is None
    receipt = sales.receipt(order.id)
    assert receipt["change_cents"] == 51 and [line["sku"] for line in receipt["lines"]] == [shelf["a"], shelf["w"]]


def test_lines_come_off_an_open_ticket_and_go_back_on_the_shelf(shelf):
    order = sales.open_order()
    sales.add_copy(order.id, shelf["a"])
    with pytest.raises(SalesError, match="already on this order"):
        sales.add_copy(order.id, shelf["a"])
    line = order.lines.get()
    order = sales.remove_line(order.id, line.id)
    assert order.total_cents == 0 and Copy.objects.get(sku=shelf["a"]).status == "in_stock"
    with pytest.raises(SalesError, match="nothing on it"):
        sales.place(order.id)


def test_a_copy_on_one_ticket_cannot_go_on_another(shelf):
    first, second = sales.open_order(), sales.open_order()
    sales.add_copy(first.id, shelf["a"])
    with pytest.raises(SalesError, match=f"held for order {first.number}"):
        sales.add_copy(second.id, shelf["a"])
    with pytest.raises(SalesError):
        inventory.sell(shelf["a"])
    inventory.reserve(shelf["b"], "for Ms. Bennet")      # reserved by hand: the till can still sell it
    assert sales.add_copy(second.id, shelf["b"]).subtotal_cents == 1250


@pytest.mark.django_db(transaction=True)
def test_two_channels_racing_for_one_copy_sell_it_once(shelf):
    """Two connections add the same copy at the same moment: the row lock and the unique active line let one
    through and refuse the other."""
    orders = [sales.open_order().id, sales.open_order(channel="ebay").id]
    barrier, results = threading.Barrier(2), []

    def grab(order_id: int) -> None:
        try:
            barrier.wait()
            sales.add_copy(order_id, shelf["w"])
            results.append("ok")
        except SalesError as exc:
            results.append(str(exc))
        finally:
            connection.close()

    threads = [threading.Thread(target=grab, args=(o,)) for o in orders]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("ok") == 1 and any("held for order" in r for r in results), results
    assert OrderLine.objects.filter(copy__sku=shelf["w"], active=True).count() == 1


def test_payments_by_card_are_idempotent_by_reference(shelf):
    order = sales.open_order(channel="web")
    sales.add_copy(order.id, shelf["a"])
    first = sales.record_payment(order.id, "stripe", reference="pi_123")
    again = sales.record_payment(order.id, "stripe", reference="pi_123")
    assert first.id == again.id and Payment.objects.count() == 1
    other = sales.open_order(channel="web")
    sales.add_copy(other.id, shelf["w"])
    with pytest.raises(SalesError, match="already belongs"):
        sales.record_payment(other.id, "stripe", reference="pi_123")
    with pytest.raises(SalesError, match="more than"):
        sales.record_payment(other.id, "card", amount_cents=99999)


def test_shipping_orders_need_a_carrier_and_record_the_shipment(shelf):
    order = sales.open_order(channel="web", email="Reader@Example.com", name="A Reader")
    assert order.fulfilment == "ship" and order.customer.email == "reader@example.com"
    sales.add_copy(order.id, shelf["a"])
    with_shipping = Order.objects.get(id=order.id)
    sales.set_amounts(with_shipping, shipping_cents=450, tax_cents=100)
    sales.record_payment(order.id, "stripe")
    sales.place(order.id)
    with pytest.raises(SalesError, match="carrier"):
        sales.fulfil(order.id)
    order = sales.fulfil(order.id, carrier="USPS", service="Media Mail", tracking_number="9400")
    assert order.status == "fulfilled" and order.shipments.get().tracking_number == "9400" and order.total_cents == 1800


def test_cancel_puts_books_back_but_only_once_money_is_refunded(shelf):
    order = sales.open_order()
    sales.add_copy(order.id, shelf["a"])
    sales.record_payment(order.id, "card")
    with pytest.raises(SalesError, match="refund it first"):
        sales.cancel(order.id, reason="changed their mind")
    sales.place(order.id)
    sales.refund(order.id)
    order = sales.cancel(order.id, reason="changed their mind")
    assert order.status == "cancelled" and Copy.objects.get(sku=shelf["a"]).status == "in_stock"
    assert not OrderLine.objects.filter(order=order, active=True).exists()


def test_partial_refunds_by_line_restock_or_withdraw(shelf):
    with taxed(1000):
        order = sales.open_order()
        for sku in (shelf["a"], shelf["b"], shelf["w"]):
            sales.add_copy(order.id, sku)
        sales.record_payment(order.id, "card")
        order = sales.complete(order.id)
    assert order.total_cents == 3630
    a_line, b_line = order.lines.get(sku=shelf["a"]), order.lines.get(sku=shelf["b"])
    sales.refund(order.id, line_ids=[a_line.id])                                   # price + its tax share
    sales.refund(order.id, line_ids=[b_line.id], restock=False, reason="damaged")
    order.refresh_from_db()
    assert order.payment_status == "partially_refunded" and sales.paid_cents(order) == 880
    assert Copy.objects.get(sku=shelf["a"]).status == "in_stock" and Copy.objects.get(sku=shelf["b"]).status == "withdrawn"
    a_line.refresh_from_db()
    assert a_line.refund_cents == 1375 and not a_line.active and a_line.returned_at
    with pytest.raises(SalesError, match="come back already"):
        sales.refund(order.id, line_ids=[a_line.id])
    with pytest.raises(SalesError, match="more than"):
        sales.refund(order.id, amount_cents=10000)


def test_expired_holds_release_their_copies_or_flag_paid_tickets(shelf):
    stale, paid = sales.open_order(), sales.open_order()
    sales.add_copy(stale.id, shelf["a"])
    sales.add_copy(paid.id, shelf["w"])
    sales.record_payment(paid.id, "card", amount_cents=100)
    Order.objects.filter(id__in=[stale.id, paid.id]).update(hold_expires_at=timezone.now() - timedelta(minutes=1))
    assert sales.release_expired_holds() == {"released": 1, "flagged": 1}
    assert Copy.objects.get(sku=shelf["a"]).status == "in_stock" and Order.objects.get(id=stale.id).status == "cancelled"
    flagged = Order.objects.get(id=paid.id)
    assert flagged.needs_attention and flagged.status == "open" and Copy.objects.get(sku=shelf["w"]).status == "reserved"
    assert sales.release_expired_holds() == {"released": 0, "flagged": 0}
    assert not sales.resolve(paid.id, "refunded by phone").needs_attention


def test_a_quick_sale_and_return_are_orders_too(shelf):
    order = sales.quick_sale(shelf["w"], channel="ebay")
    assert order.number.startswith("E-") and order.payments.get().method == "ebay" and order.status == "fulfilled"
    line = sales.return_copy(shelf["w"])
    assert line.refund_cents == 800 and Order.objects.get(id=order.id).payment_status == "refunded"


def test_till_lookup_by_sku_or_isbn(shelf):
    assert [c["sku"] for c in sales.till_lookup(shelf["w"])] == [shelf["w"]]
    assert [c["sku"] for c in sales.till_lookup("978-0-14-143958-7")] == [shelf["a"], shelf["b"]]
    assert sales.till_lookup("9780000000002") == [] and sales.till_lookup("") == []


# -- over the API ----------------------------------------------------------------------------------
def test_the_till_over_the_api(api, shelf):
    order = api.post("/api/v1/orders", {}, format="json").json()
    assert order["channel"] == "store" and order["fulfilment"] == "carry_out"
    found = api.get("/api/v1/till/lookup", {"code": shelf["a"]}).json()["items"]
    order = api.post(f"/api/v1/orders/{order['id']}/lines", {"ref": found[0]["sku"]}, format="json").json()
    order = api.post(f"/api/v1/orders/{order['id']}/lines", {"ref": shelf["w"], "price": "6.00"}, format="json").json()
    assert order["subtotal_cents"] == 1850 and order["lines"][1]["price_cents"] == 600
    order = api.post(f"/api/v1/orders/{order['id']}/discount", {"percent": "10"}, format="json").json()
    assert order["discount_cents"] == 185 and order["due_cents"] == 1665
    order = api.post(f"/api/v1/orders/{order['id']}/payments", {"method": "cash", "tendered": "20"}, format="json").json()
    assert order["payments"][0]["change_cents"] == 335 and order["due_cents"] == 0
    order = api.post(f"/api/v1/orders/{order['id']}/complete", format="json").json()
    assert order["status"] == "fulfilled" and order["payment_status"] == "paid"
    listed = api.get("/api/v1/orders", {"status": "fulfilled"}).json()["items"]
    assert [o["number"] for o in listed] == [order["number"]]
    assert api.get(f"/api/v1/orders/{order['number']}").json()["id"] == order["id"]


def test_refunds_need_a_manager(api, as_user, manager, cataloguer, shelf):
    order = api.post("/api/v1/orders", {}, format="json").json()
    api.post(f"/api/v1/orders/{order['id']}/lines", {"ref": shelf["a"]}, format="json")
    api.post(f"/api/v1/orders/{order['id']}/payments", {"method": "card"}, format="json")
    api.post(f"/api/v1/orders/{order['id']}/complete", format="json")
    denied = api.post(f"/api/v1/orders/{order['id']}/refund", {}, format="json")
    assert denied.status_code == 403 and denied.json()["error"]["code"] == "auth.forbidden"
    assert api.post(f"/api/v1/copies/{shelf['a']}/return", {}, format="json").status_code == 403
    line_id = str(Order.objects.get(id=order["id"]).lines.get().id)
    refunded = as_user(manager).post(f"/api/v1/orders/{order['id']}/refund", {"line_ids": [line_id]}, format="json")
    assert refunded.status_code == 200 and refunded.json()["payment_status"] == "refunded"
    reader = as_user(cataloguer)
    assert reader.get(f"/api/v1/orders/{order['id']}").status_code == 200
    assert reader.post("/api/v1/orders", {}, format="json").status_code == 403


def test_order_errors_answer_in_the_envelope(api, shelf):
    assert api.get("/api/v1/orders/999999").json()["error"]["code"] == "resource.not_found"
    order = api.post("/api/v1/orders", {}, format="json").json()
    bad = api.post(f"/api/v1/orders/{order['id']}/discount", {"amount": "1", "percent": "5"}, format="json")
    assert bad.status_code == 422
    assert api.post(f"/api/v1/orders/{order['id']}/complete", format="json").json()["error"]["code"] == "sales.conflict"


def test_the_till_page_and_receipt(client, staff, cataloguer, shelf):
    assert client.get("/staff/till/").status_code == 302                         # sign in first
    client.force_login(cataloguer)
    assert client.get("/staff/till/").status_code == 200                         # any staff can open it; the API decides what they can do
    client.force_login(staff)
    assert 'href="/staff/till/"' in client.get("/staff/").content.decode()   # the workbench links to the till
    page = client.get("/staff/till/")
    policy = page["Content-Security-Policy"]
    nonce = policy.split("'nonce-")[1].split("'")[0]
    assert f'nonce="{nonce}"' in page.content.decode() and "csrftoken" in page.cookies
    assert 'data-can-refund="false"' in page.content.decode()
    order = sales.quick_sale(shelf["w"])
    receipt = client.get(f"/staff/till/receipt/{order.id}/").content.decode()
    assert order.number in receipt and "8.00" in receipt
