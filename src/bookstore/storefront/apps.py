from django.apps import AppConfig


class StorefrontConfig(AppConfig):
    name = "bookstore.storefront"
    label = "storefront"
    verbose_name = "Storefront: the public store and library, checkout, accounts and the want list"

    def ready(self) -> None:
        """Plug the web store into the services every channel shares: Stripe gives back the money of a web
        order a person refunds, a shipped web order emails its buyer, and a copy coming into stock tells the
        people who wanted it. Staff accounts count as verified addresses (the owner made them)."""
        from django.contrib.auth import get_user_model
        from django.db.models.signals import post_save

        from .. import celery  # noqa: F401 - the shop's Celery app, so tasks queued from a page use its settings
        from ..inventory import services as inventory
        from ..sales import services as sales
        from . import accounts, checkout, wants

        sales.REFUND_PROVIDERS.setdefault("stripe", checkout.stripe_refund)
        if checkout.shipped not in sales.FULFILMENT_TRIGGERS:
            sales.FULFILMENT_TRIGGERS.append(checkout.shipped)
        if wants.copy_changed not in inventory.CHANGE_TRIGGERS:
            inventory.CHANGE_TRIGGERS.append(wants.copy_changed)
        post_save.connect(accounts.staff_address_verified, sender=get_user_model(), dispatch_uid="storefront.staff_address_verified")
