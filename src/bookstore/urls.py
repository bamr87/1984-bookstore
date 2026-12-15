"""The site: operations endpoints, the JSON API (``/api/v1``), the sales channels' webhooks
(``/webhooks/``), the staff workbench (``/staff/``), the admin back office (``/admin/``) and, at the root,
the storefront and library."""

from django.conf import settings
from django.contrib import admin
from django.urls import include, path

from .channels import webhooks
from .core import views as ops

admin.site.site_header = "1984 Bookstore: back office"
admin.site.site_title = "1984 Bookstore"
admin.site.index_title = "Records"

urlpatterns = [
    path("healthz", ops.healthz, name="healthz"),
    path("readyz", ops.readyz, name="readyz"),
    path("version", ops.version, name="version"),
    path("api/v1/", include("bookstore.api.urls")),
    path("webhooks/shopify", webhooks.shopify_webhook, name="webhook-shopify"),
    path("webhooks/ebay/account-deletion", webhooks.ebay_account_deletion, name="webhook-ebay-account-deletion"),
    path("admin/", admin.site.urls),
    path("accounts/", include("django.contrib.auth.urls")),
    path("staff/till/", include("bookstore.sales.urls")),
    path("staff/", include("bookstore.staff.urls")),
    path("covers/", include("bookstore.enrich.urls")),
]

if settings.DEBUG:
    from django.conf.urls.static import static

    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
