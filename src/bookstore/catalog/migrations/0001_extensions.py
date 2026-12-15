# The Postgres extensions the catalog needs: trigram matching for typo-tolerant search, unaccent for
# names with diacritics, and pgvector for embeddings.
from django.contrib.postgres.operations import TrigramExtension, UnaccentExtension
from django.db import migrations
from pgvector.django import VectorExtension


class Migration(migrations.Migration):
    initial = True
    dependencies = []
    operations = [TrigramExtension(), UnaccentExtension(), VectorExtension()]
