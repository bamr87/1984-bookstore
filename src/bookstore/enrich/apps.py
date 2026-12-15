from django.apps import AppConfig


class EnrichConfig(AppConfig):
    name = "bookstore.enrich"
    label = "enrich"
    verbose_name = "Enrichment: metadata providers and their cache"

    def ready(self) -> None:
        # With BOOKSTORE_COVERS naming a folder of covers, the API hands out /covers/ paths for the covers it holds.
        from django.conf import settings

        from ..core import api
        from .covers import Localizer

        folder = settings.SHOP.covers_dir
        if folder is not None and folder.is_dir():
            api.cover_localizer = Localizer(folder)
