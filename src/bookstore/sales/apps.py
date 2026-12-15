from django.apps import AppConfig


class SalesConfig(AppConfig):
    name = "bookstore.sales"
    label = "sales"
    verbose_name = "Sales: orders from every channel, payments, refunds and shipments"
