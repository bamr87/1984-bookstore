"""The site: operations endpoints, the JSON API (``/api/v1``), the webhooks of Stripe and the sales channels
(``/webhooks/``), the staff workbench (``/staff/``), the admin back office (``/admin/``), accounts
(``/accounts/``, allauth) and, at the root, the storefront and library."""

from allauth.account import views as account_views
from allauth.account.decorators import secure_admin_login
from django.conf import settings
from django.contrib import admin
from django.urls import include, path

from .channels import webhooks
from .core import views as ops

admin.site.site_header = "1984 Bookstore: back office"
admin.site.site_title = "1984 Bookstore"
admin.site.index_title = "Records"
# The admin signs in at the one door, so email verification and staff two-factor apply there too.
admin.site.login = secure_admin_login(admin.site.login)

urlpatterns = [
    path("healthz", ops.healthz, name="healthz"),
    path("readyz", ops.readyz, name="readyz"),
    path("version", ops.version, name="version"),
    path("api/v1/", include("bookstore.api.urls")),
    path("webhooks/shopify", webhooks.shopify_webhook, name="webhook-shopify"),
    path("webhooks/ebay/account-deletion", webhooks.ebay_account_deletion, name="webhook-ebay-account-deletion"),
    path("admin/", admin.site.urls),
    # allauth's sign-in and sign-out, also under the names the staff pages have always used
    path("accounts/login/", account_views.login, name="login"),
    path("accounts/logout/", account_views.logout, name="logout"),
    path("accounts/", include("allauth.urls")),
    path("staff/till/", include("bookstore.sales.urls")),
    path("staff/", include("bookstore.staff.urls")),
    path("covers/", include("bookstore.enrich.urls")),
    path("", include("bookstore.storefront.urls")),
]

handler404 = "bookstore.storefront.views.not_found"
handler500 = "bookstore.storefront.views.server_error"

if settings.DEBUG:
    from django.conf.urls.static import static

    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
