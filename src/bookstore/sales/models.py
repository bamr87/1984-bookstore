"""Orders from every channel: the till, the web store, Shopify and the book marketplaces.

An order holds lines, one per copy. A copy is on at most one *active* line at a time (a partial unique
index), so the database itself refuses to sell one book twice, whichever channels race for it. A line stops
being active when its order is cancelled or the copy comes back.

Status is the order's life (``open`` while it is being made, ``placed`` once it is committed, ``fulfilled``
once the buyer has the books, or ``cancelled``); ``payment_status`` is its money, kept apart because a
marketplace order is paid before it ships and a till sale is paid and handed over at once.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone


class Channel(models.TextChoices):
    STORE = "store", "Shop (till)"
    WEB = "web", "Web store"
    SHOPIFY = "shopify", "Shopify"
    EBAY = "ebay", "eBay"
    ABEBOOKS = "abebooks", "AbeBooks"
    BIBLIO = "biblio", "Biblio"
    OTHER = "other", "Other"


class OrderStatus(models.TextChoices):
    OPEN = "open", "Open"
    PLACED = "placed", "Placed"
    FULFILLED = "fulfilled", "Fulfilled"
    CANCELLED = "cancelled", "Cancelled"


class PaymentStatus(models.TextChoices):
    UNPAID = "unpaid", "Unpaid"
    PAID = "paid", "Paid"
    PARTIALLY_REFUNDED = "partially_refunded", "Partially refunded"
    REFUNDED = "refunded", "Refunded"


class Fulfilment(models.TextChoices):
    CARRY_OUT = "carry_out", "Handed over at the till"
    PICKUP = "pickup", "Pick up in the shop"
    SHIP = "ship", "Shipped"


class PaymentMethod(models.TextChoices):
    CASH = "cash", "Cash"
    CARD = "card", "Card (shop terminal)"
    STRIPE = "stripe", "Stripe"
    SHOPIFY = "shopify", "Shopify"
    EBAY = "ebay", "eBay"
    ABEBOOKS = "abebooks", "AbeBooks"
    BIBLIO = "biblio", "Biblio"
    CHECK = "check", "Check"
    STORE_CREDIT = "store_credit", "Store credit"
    OTHER = "other", "Other"


class Customer(models.Model):
    """A buyer: a web store account, a guest who checked out with an email, or a regular at the till."""

    email = models.EmailField(null=True, blank=True)
    name = models.CharField(max_length=200, blank=True)
    phone = models.CharField(max_length=40, blank=True)
    user = models.OneToOneField(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="customer")
    accepts_marketing = models.BooleanField(default=False)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "customers"
        constraints = [models.UniqueConstraint(Lower("email"), name="customers_email_ci", condition=Q(email__isnull=False))]

    def __str__(self) -> str:
        return self.name or self.email or f"customer {self.pk}"


class Order(models.Model):
    number = models.CharField(max_length=40, unique=True)          # "S-000123": the channel's letter and the id
    channel = models.CharField(max_length=20, choices=Channel.choices, db_index=True)
    external_id = models.CharField(max_length=120, null=True, blank=True)   # the channel's own order id
    status = models.CharField(max_length=20, choices=OrderStatus.choices, default=OrderStatus.OPEN, db_index=True)
    payment_status = models.CharField(max_length=20, choices=PaymentStatus.choices, default=PaymentStatus.UNPAID)
    fulfilment = models.CharField(max_length=20, choices=Fulfilment.choices, default=Fulfilment.CARRY_OUT)
    customer = models.ForeignKey(Customer, null=True, blank=True, on_delete=models.SET_NULL, related_name="orders")
    email = models.EmailField(null=True, blank=True)
    name = models.CharField(max_length=200, blank=True)
    phone = models.CharField(max_length=40, blank=True)
    shipping_address = models.JSONField(null=True, blank=True)     # {name, line1, line2, city, region, postal_code, country}
    currency = models.CharField(max_length=3, default="USD")
    subtotal_cents = models.IntegerField(default=0)
    discount_cents = models.IntegerField(default=0)
    shipping_cents = models.IntegerField(default=0)
    tax_cents = models.IntegerField(default=0)
    total_cents = models.IntegerField(default=0)
    checkout_ref = models.CharField(max_length=200, null=True, blank=True, unique=True)   # a Stripe Checkout Session id
    hold_expires_at = models.DateTimeField(null=True, blank=True)  # an open order's copies are released after this
    needs_attention = models.BooleanField(default=False)           # e.g. a marketplace sold a copy that had already gone
    attention_reason = models.TextField(blank=True)
    note = models.TextField(blank=True)                            # the shop's own note
    channel_data = models.JSONField(null=True, blank=True)         # what the channel sent, kept for reference
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)
    placed_at = models.DateTimeField(null=True, blank=True, db_index=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    fulfilled_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "orders"
        ordering = ["-id"]
        constraints = [
            models.UniqueConstraint(fields=["channel", "external_id"], condition=Q(external_id__isnull=False), name="orders_channel_external_unique"),
            models.CheckConstraint(condition=Q(total_cents__gte=0), name="orders_total_nonnegative"),
        ]
        indexes = [models.Index(fields=["status", "hold_expires_at"], name="orders_open_holds", condition=Q(status="open"))]

    def __str__(self) -> str:
        return self.number


class OrderLine(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="lines")
    copy = models.ForeignKey("inventory.Copy", on_delete=models.PROTECT, related_name="order_lines")
    book = models.ForeignKey("catalog.Book", on_delete=models.PROTECT, related_name="order_lines")
    sku = models.CharField(max_length=40)
    title = models.TextField()
    price_cents = models.IntegerField()
    cost_cents = models.IntegerField(null=True, blank=True)       # the copy's cost when it sold: margin stays true after a reprice
    tax_cents = models.IntegerField(default=0)
    active = models.BooleanField(default=True)                    # false once the order is cancelled or the copy comes back
    returned_at = models.DateTimeField(null=True, blank=True)
    refund_cents = models.IntegerField(default=0)

    class Meta:
        db_table = "order_lines"
        constraints = [
            models.UniqueConstraint(fields=["copy"], condition=Q(active=True), name="order_lines_one_active_per_copy"),
            models.CheckConstraint(condition=Q(price_cents__gte=0), name="order_lines_price_nonnegative"),
        ]

    def __str__(self) -> str:
        return f"{self.order.number} {self.sku}"


class Payment(models.Model):
    """Money received for an order. A provider's reference is unique per method, so a webhook delivered
    twice records one payment."""

    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="payments")
    method = models.CharField(max_length=20, choices=PaymentMethod.choices)
    amount_cents = models.IntegerField()
    tendered_cents = models.IntegerField(null=True, blank=True)   # cash handed over
    change_cents = models.IntegerField(null=True, blank=True)
    reference = models.CharField(max_length=200, null=True, blank=True)
    received_at = models.DateTimeField(default=timezone.now)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        db_table = "payments"
        constraints = [
            models.UniqueConstraint(fields=["method", "reference"], condition=Q(reference__isnull=False), name="payments_reference_unique"),
            models.CheckConstraint(condition=Q(amount_cents__gt=0), name="payments_amount_positive"),
        ]

    def __str__(self) -> str:
        return f"{self.method} {self.amount_cents}"


class Refund(models.Model):
    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="refunds")
    amount_cents = models.IntegerField()
    method = models.CharField(max_length=20, choices=PaymentMethod.choices)
    reference = models.CharField(max_length=200, null=True, blank=True)
    reason = models.TextField(blank=True)
    line_ids = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        db_table = "refunds"
        constraints = [
            models.UniqueConstraint(fields=["method", "reference"], condition=Q(reference__isnull=False), name="refunds_reference_unique"),
            models.CheckConstraint(condition=Q(amount_cents__gt=0), name="refunds_amount_positive"),
        ]

    def __str__(self) -> str:
        return f"refund {self.amount_cents}"


class Shipment(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="shipments")
    carrier = models.CharField(max_length=60)
    service = models.CharField(max_length=60, blank=True)
    tracking_number = models.CharField(max_length=120, blank=True)
    cost_cents = models.IntegerField(null=True, blank=True)
    shipped_at = models.DateTimeField(default=timezone.now)
    delivered_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        db_table = "shipments"

    def __str__(self) -> str:
        return f"{self.carrier} {self.tracking_number}"
