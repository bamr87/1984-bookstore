"""``/api/v1``: each app's ``api.py`` contributes its ``urlpatterns``; the OpenAPI document and its docs
page are served here too (UPS-BE-12)."""

from importlib import import_module

from django.urls import path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

from ..accounts.permissions import IsStaff

API_MODULES = (
    "bookstore.catalog.api",
    "bookstore.catalog.search_api",
    "bookstore.inventory.api",
    "bookstore.sales.api",
    "bookstore.channels.api",
    "bookstore.intake.api",
    "bookstore.market.api",
    "bookstore.library.api",
    "bookstore.analytics.api",
)

urlpatterns = [
    path("openapi.json", SpectacularAPIView.as_view(permission_classes=[IsStaff]), name="openapi"),
    path("docs", SpectacularSwaggerView.as_view(url_name="openapi", permission_classes=[IsStaff]), name="api-docs"),
]
for module in API_MODULES:
    urlpatterns += import_module(module).urlpatterns
