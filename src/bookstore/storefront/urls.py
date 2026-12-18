"""The storefront and library at the site's root (included last by ``bookstore.urls``)."""

from django.contrib.sitemaps import views as sitemap_views
from django.urls import path
from django.views.decorators.cache import cache_page

from . import views
from .sitemaps import SITEMAPS

app_name = "storefront"
urlpatterns = [
    path("", views.home, name="home"),
    path("books/", views.books, name="books"),
    path("search/", views.books, name="search"),
    path("books/<int:book_id>/", views.book, name="book-short"),
    path("books/<int:book_id>/notify/", views.notify, name="notify"),       # before the slug, which "notify" would match
    path("books/<int:book_id>/card/<int:scan_id>/", views.card_image, name="card-image"),
    path("books/<int:book_id>/<slug:slug>/", views.book, name="book"),
    path("authors/<int:author_id>/", views.author, name="author-short"),
    path("authors/<int:author_id>/<slug:slug>/", views.author, name="author"),
    path("subjects/<int:subject_id>/", views.subject, name="subject-short"),
    path("subjects/<int:subject_id>/<slug:slug>/", views.subject, name="subject"),
    path("collections/<int:collection_id>/", views.collection, name="collection-short"),
    path("collections/<int:collection_id>/<slug:slug>/", views.collection, name="collection"),
    path("library/inside/", views.inside, name="inside"),
    path("ask/", views.ask, name="ask"),
    path("cart/", views.cart, name="cart"),
    path("cart/add/", views.cart_add, name="cart-add"),
    path("cart/remove/", views.cart_remove, name="cart-remove"),
    path("cart/ship-to/", views.cart_country, name="cart-country"),
    path("checkout/", views.begin_checkout, name="checkout"),
    path("checkout/success/", views.checkout_success, name="checkout-success"),
    path("orders/<str:token>/", views.order_status, name="order"),
    path("account/", views.account, name="account"),
    path("account/wants/<int:want_id>/remove/", views.account_want_remove, name="account-want-remove"),
    path("wants/confirm/<str:token>/", views.want_confirm, name="want-confirm"),
    path("wants/stop/<str:token>/", views.want_stop, name="want-stop"),
    path("webhooks/stripe", views.stripe_webhook, name="stripe-webhook"),
    path("robots.txt", views.robots, name="robots"),
    path("sitemap.xml", cache_page(3600)(sitemap_views.index), {"sitemaps": SITEMAPS, "sitemap_url_name": "storefront:sitemap"},
         name="sitemap-index"),
    path("sitemap-<section>.xml", cache_page(3600)(sitemap_views.sitemap), {"sitemaps": SITEMAPS}, name="sitemap"),
]
