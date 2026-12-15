from django.apps import AppConfig


class EnrichConfig(AppConfig):
    name = "bookstore.enrich"
    label = "enrich"
    verbose_name = "Enrichment: metadata providers and their cache"
