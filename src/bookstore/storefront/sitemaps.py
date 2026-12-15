"""``/sitemap.xml``: an index of the sitemaps of every book, author, subject and public collection, with the
addresses on ``BOOKSTORE_SITE_URL`` (the request's host can be the proxy's, or anything a client sends)."""

from __future__ import annotations

from urllib.parse import urlparse

from django.contrib.sitemaps import Sitemap
from django.db.models import Count
from django.urls import reverse

from ..catalog.models import Author, Book, Collection, Subject
from ..conf import current
from .public import slug


class _OnSiteUrl(Sitemap):
    limit = 10000

    def get_domain(self, site=None) -> str:
        return urlparse(current().site_url).netloc

    def get_protocol(self, protocol=None) -> str:
        return urlparse(current().site_url).scheme


class Pages(_OnSiteUrl):
    changefreq = "daily"

    def items(self):
        return ["storefront:home", "storefront:books"]   # search, Ask and search inside are kept from robots

    def location(self, item) -> str:
        return reverse(item)


class Books(_OnSiteUrl):
    changefreq = "weekly"

    def items(self):
        return Book.objects.order_by("id").only("id", "title", "updated_at")

    def location(self, item) -> str:
        return reverse("storefront:book", args=[item.id, slug(item.title)])

    def lastmod(self, item):
        return item.updated_at


class Authors(_OnSiteUrl):
    changefreq = "monthly"

    def items(self):
        return Author.objects.order_by("id").only("id", "name")

    def location(self, item) -> str:
        return reverse("storefront:author", args=[item.id, slug(item.name, "author")])


class Subjects(_OnSiteUrl):
    changefreq = "monthly"

    def items(self):
        return Subject.objects.order_by("id").only("id", "name")

    def location(self, item) -> str:
        return reverse("storefront:subject", args=[item.id, slug(item.name, "subject")])


class Collections(_OnSiteUrl):
    changefreq = "weekly"

    def items(self):
        return Collection.objects.filter(public=True).annotate(n=Count("entries")).filter(n__gt=0).order_by("id").only("id", "name")

    def location(self, item) -> str:
        return reverse("storefront:collection", args=[item.id, slug(item.name, "collection")])


SITEMAPS = {"pages": Pages, "books": Books, "authors": Authors, "subjects": Subjects, "collections": Collections}
