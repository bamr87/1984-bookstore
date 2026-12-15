"""Text from inside the books, scanned with ocrmd: each document, its pages (ocrmd's Markdown and a plain
version, with a full-text vector the database keeps in step), its chapters, what its copyright page says,
and an embedding per page for search by meaning and questions."""

from __future__ import annotations

from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.search import SearchVector, SearchVectorField
from django.db import models
from django.utils import timezone
from pgvector.django import VectorField


class BookText(models.Model):
    book = models.ForeignKey("catalog.Book", on_delete=models.CASCADE, related_name="texts")
    source = models.CharField(max_length=40)
    document = models.CharField(max_length=200)
    meta = models.JSONField(default=dict)
    facts = models.JSONField(default=dict)       # the copyright page: printed ISBN, edition, printing, publisher
    pages = models.IntegerField(default=0)
    imported_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "book_texts"
        constraints = [models.UniqueConstraint(fields=["source", "document"], name="book_texts_unique")]

    def __str__(self) -> str:
        return f"{self.source}:{self.document}"


class BookPage(models.Model):
    text = models.ForeignKey(BookText, on_delete=models.CASCADE, related_name="page_rows")
    sequence = models.IntegerField()
    page_id = models.CharField(max_length=80, null=True, blank=True)
    page_label = models.CharField(max_length=40, null=True, blank=True)
    chapter = models.TextField(null=True, blank=True)
    section = models.TextField(null=True, blank=True)
    status = models.CharField(max_length=20, default="unverified")
    agreement = models.FloatField(null=True, blank=True)
    unresolved = models.IntegerField(default=0)
    role = models.CharField(max_length=40, null=True, blank=True)
    markdown = models.TextField(default="")
    body = models.TextField(default="", db_column="text")   # the plain text (the column keeps its old name, `text`)
    search_vector = models.GeneratedField(
        expression=SearchVector("body", weight="B", config="english") + SearchVector("chapter", weight="A", config="english"),
        output_field=SearchVectorField(), db_persist=True,
    )

    class Meta:
        db_table = "book_pages"
        ordering = ["sequence"]
        constraints = [models.UniqueConstraint(fields=["text", "sequence"], name="book_pages_unique")]
        indexes = [GinIndex(fields=["search_vector"], name="book_pages_search")]

    def __str__(self) -> str:
        return f"{self.text_id} p{self.sequence}"


class BookChapter(models.Model):
    text = models.ForeignKey(BookText, on_delete=models.CASCADE, related_name="chapters")
    ordinal = models.IntegerField()
    title = models.TextField()
    first_sequence = models.IntegerField()
    last_sequence = models.IntegerField()
    first_label = models.CharField(max_length=40, null=True, blank=True)
    last_label = models.CharField(max_length=40, null=True, blank=True)
    pages = models.IntegerField()
    words = models.IntegerField()

    class Meta:
        db_table = "book_chapters"
        ordering = ["ordinal"]
        constraints = [models.UniqueConstraint(fields=["text", "ordinal"], name="book_chapters_unique")]

    def __str__(self) -> str:
        return self.title


class PageEmbedding(models.Model):
    page = models.OneToOneField(BookPage, primary_key=True, on_delete=models.CASCADE, related_name="embedding", db_column="page_row_id")
    model = models.CharField(max_length=100)
    dims = models.IntegerField()
    vector = VectorField()
    text_hash = models.CharField(max_length=64)
    embedded_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "page_embeddings"

    def __str__(self) -> str:
        return f"page {self.page_id} ({self.model})"
