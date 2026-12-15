from django.apps import AppConfig


class AnalyticsConfig(AppConfig):
    name = "bookstore.analytics"
    label = "analytics"
    verbose_name = "Analytics: reports on stock and sales"
