from django.apps import AppConfig


class InventoryConfig(AppConfig):
    name = "bookstore.inventory"
    label = "inventory"
    verbose_name = "Inventory: copies and where they are"
