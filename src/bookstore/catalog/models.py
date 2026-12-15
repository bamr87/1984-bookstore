"""The catalog: one row per book (an edition when its ISBN is known, else a work), its authors, subjects,
tags and collections, the editions its evidence points to, and its embedding.

Table names are the ones the shop has always had (``books``, ``authors`` ...), so the SQL in analytics,
the graph export and the MCP server's schema read the same.
"""

from __future__ import annotations

from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.search import SearchVectorField
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone
from pgvector.django import VectorField

BINDINGS = ("paperback", "hardcover", "mass_market", "trade_paperback", "library_binding", "board", "spiral", "other")


class Book(models.Model):
    isbn13 = models.CharField(max_length=13, unique=True, null=True, blank=True)
    isbn10 = models.CharField(max_length=10, null=True, blank=True)
    title = models.TextField()
    subtitle = models.TextField(null=True, blank=True)
    sort_title = models.TextField(db_index=True)
    publisher = models.TextField(null=True, blank=True)
    published_year = models.IntegerField(null=True, blank=True)
    pages = models.IntegerField(null=True, blank=True)
    language = models.CharField(max_length=20, null=True, blank=True)
    binding = models.CharField(max_length=40, null=True, blank=True)
    description = models.TextField(null=True, blank=True)
    cover_url = models.TextField(null=True, blank=True)
    work_key = models.CharField(max_length=64, null=True, blank=True, db_index=True)
    source = models.CharField(max_length=40, default="manual")
    confidence = models.FloatField(null=True, blank=True)
    verified = models.BooleanField(default=False)
    edition_count = models.IntegerField(null=True, blank=True)   # how many editions Open Library knows of its work
    # Rewritten by catalog.services.reindex from the book, its authors, subjects and tags (weights A-D).
    search_vector = SearchVectorField(null=True, editable=False)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)

    authors = models.ManyToManyField("Author", through="BookAuthor", related_name="books")
    subjects = models.ManyToManyField("Subject", through="BookSubject", related_name="books")

    class Meta:
        db_table = "books"
        indexes = [
            GinIndex(fields=["search_vector"], name="books_search"),
            GinIndex(fields=["title"], name="books_title_trgm", opclasses=["gin_trgm_ops"]),
            models.Index(fields=["created_at"], name="books_created"),
            models.Index(fields=["published_year"], name="books_year"),
        ]

    def __str__(self) -> str:
        return self.title


class Author(models.Model):
    name = models.TextField()
    sort_name = models.TextField()

    class Meta:
        db_table = "authors"
        constraints = [models.UniqueConstraint(Lower("name"), name="authors_name_ci")]
        indexes = [GinIndex(fields=["name"], name="authors_name_trgm", opclasses=["gin_trgm_ops"])]

    def __str__(self) -> str:
        return self.name


class BookAuthor(models.Model):
    book = models.ForeignKey(Book, on_delete=models.CASCADE, related_name="book_authors")
    author = models.ForeignKey(Author, on_delete=models.PROTECT, related_name="book_authors")
    position = models.IntegerField(default=0)

    class Meta:
        db_table = "book_authors"
        ordering = ["position"]
        constraints = [models.UniqueConstraint(fields=["book", "author"], name="book_authors_unique")]

    def __str__(self) -> str:
        return f"{self.book_id}: {self.author_id}"


class Subject(models.Model):
    name = models.TextField()

    class Meta:
        db_table = "subjects"
        constraints = [models.UniqueConstraint(Lower("name"), name="subjects_name_ci")]

    def __str__(self) -> str:
        return self.name


class BookSubject(models.Model):
    book = models.ForeignKey(Book, on_delete=models.CASCADE, related_name="book_subjects")
    subject = models.ForeignKey(Subject, on_delete=models.PROTECT, related_name="book_subjects")

    class Meta:
        db_table = "book_subjects"
        constraints = [models.UniqueConstraint(fields=["book", "subject"], name="book_subjects_unique")]

    def __str__(self) -> str:
        return f"{self.book_id}: {self.subject_id}"


class Tag(models.Model):
    """The shop's own labels on a book. The inventory cards' shelf sections are tags."""

    book = models.ForeignKey(Book, on_delete=models.CASCADE, related_name="tags")
    tag = models.TextField()

    class Meta:
        db_table = "tags"
        constraints = [models.UniqueConstraint("book", Lower("tag"), name="tags_book_tag_ci")]
        indexes = [models.Index(Lower("tag"), name="tags_tag_ci")]

    def __str__(self) -> str:
        return self.tag


class Collection(models.Model):
    name = models.TextField()
    description = models.TextField(null=True, blank=True)
    public = models.BooleanField(default=True)   # shown on the storefront
    created_at = models.DateTimeField(default=timezone.now)
    books = models.ManyToManyField(Book, through="CollectionBook", related_name="collections")

    class Meta:
        db_table = "collections"
        constraints = [models.UniqueConstraint(Lower("name"), name="collections_name_ci")]

    def __str__(self) -> str:
        return self.name


class CollectionBook(models.Model):
    collection = models.ForeignKey(Collection, on_delete=models.CASCADE, related_name="entries")
    book = models.ForeignKey(Book, on_delete=models.CASCADE, related_name="collection_entries")
    added_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "collection_books"
        constraints = [models.UniqueConstraint(fields=["collection", "book"], name="collection_books_unique")]

    def __str__(self) -> str:
        return f"{self.collection_id}: {self.book_id}"


class BookEdition(models.Model):
    """An edition a book's evidence points to (an inventory card's publisher, binding, date and code against
    Open Library's editions). Probable, not certain: ``books.isbn13`` changes only when a person confirms one."""

    book = models.ForeignKey(Book, on_delete=models.CASCADE, related_name="editions")
    edition_key = models.CharField(max_length=64)
    rank = models.IntegerField()
    score = models.FloatField()
    probable = models.BooleanField(default=False)
    confirmed = models.BooleanField(default=False)
    isbn13 = models.CharField(max_length=13, null=True, blank=True, db_index=True)
    isbn10 = models.CharField(max_length=10, null=True, blank=True)
    title = models.TextField(null=True, blank=True)
    publisher = models.TextField(null=True, blank=True)
    published_year = models.IntegerField(null=True, blank=True)
    physical_format = models.TextField(null=True, blank=True)
    pages = models.IntegerField(null=True, blank=True)
    series = models.TextField(null=True, blank=True)
    lc_class = models.TextField(null=True, blank=True)
    dewey = models.TextField(null=True, blank=True)
    cover_url = models.TextField(null=True, blank=True)
    evidence = models.JSONField(null=True, blank=True)
    resolved_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "book_editions"
        ordering = ["rank"]
        constraints = [models.UniqueConstraint(fields=["book", "edition_key"], name="book_editions_unique")]

    def __str__(self) -> str:
        return f"{self.edition_key} ({self.rank})"


class BookEmbedding(models.Model):
    """A book's embedding (unit length) for search by meaning and related books, with the model and a hash
    of the text it was made from, so a changed book is embedded again."""

    book = models.OneToOneField(Book, primary_key=True, on_delete=models.CASCADE, related_name="embedding")
    model = models.CharField(max_length=100)
    dims = models.IntegerField()
    vector = VectorField()
    text_hash = models.CharField(max_length=64)
    embedded_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "book_embeddings"

    def __str__(self) -> str:
        return f"{self.book_id} ({self.model})"
