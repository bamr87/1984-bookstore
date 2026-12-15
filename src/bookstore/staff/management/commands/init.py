"""``bookstore init``: create (or upgrade) the database, then say what to do next."""

from __future__ import annotations

import typer
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django_typer.management import Typer

from .... import NAME, __version__

app = Typer(help="Create (or upgrade) the database, then say what to do next.")


@app.command()
def init() -> None:
    """Create (or upgrade) the database: apply every migration, then say what to do next."""
    call_command("migrate", interactive=False, verbosity=0)
    db = settings.DATABASES["default"]
    typer.echo(f"{NAME} {__version__}: database {db['NAME']} on {db.get('HOST') or 'localhost'}:{db.get('PORT') or 5432} is up to date")
    steps = []
    if not get_user_model().objects.filter(is_staff=True, is_active=True).exists():
        steps.append("bookstore staff add you@example.com --role Owner   # a first staff account (it prints a password)")
    steps += ["bookstore serve                                     # the staff app at http://127.0.0.1:8040/staff/",
              "bookstore import cards PATH --process               # bring the digitized inventory cards in"]
    typer.echo("next:\n" + "\n".join(f"  {step}" for step in steps))
