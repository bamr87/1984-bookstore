from django.apps import AppConfig


class ChannelsConfig(AppConfig):
    name = "bookstore.channels"
    label = "channels"
    verbose_name = "Sales channels: listings on Shopify, eBay, AbeBooks and Biblio, and their orders"

    def ready(self) -> None:
        from django.db.models.signals import post_save

        from .. import celery  # noqa: F401 - the shop's Celery app becomes current, so a task's .delay() uses its settings
        from ..inventory.services import CHANGE_TRIGGERS
        from . import hooks

        if hooks.copy_changed not in CHANGE_TRIGGERS:
            CHANGE_TRIGGERS.append(hooks.copy_changed)
        post_save.connect(hooks.shipment_saved, sender="sales.Shipment", dispatch_uid="channels-push-fulfilment")
