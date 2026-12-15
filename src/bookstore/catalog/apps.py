from django.apps import AppConfig


class CatalogConfig(AppConfig):
    name = "bookstore.catalog"
    label = "catalog"
    verbose_name = "Catalog: books, authors, subjects, tags, collections and editions"
