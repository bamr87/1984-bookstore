"""``bookstore apikey``: keys for machines (the MCP server, ocrmd's Send, scripts)."""

from __future__ import annotations

import typer
from django.contrib.auth import get_user_model
from django.utils import timezone
from django_typer.management import Typer

from ...models import ApiKey

app = Typer(help="API keys: each acts as a staff account, and is shown once, when it is made.", no_args_is_help=True)


@app.command("issue")
def issue(email: str = typer.Argument(..., help="The staff account the key acts as"),
          name: str = typer.Argument(..., help="What it is for, e.g. ocrmd or mcp")) -> None:
    """Make a key and print it (only now: the shop keeps a hash)."""
    user = get_user_model().objects.filter(email__iexact=email, is_staff=True, is_active=True).first()
    if user is None:
        raise typer.BadParameter(f"no active staff account {email}")
    _key, text = ApiKey.issue(user, name)
    typer.echo(text)


@app.command("list")
def list_keys() -> None:
    """Every key, with its owner and when it was last used."""
    for key in ApiKey.objects.select_related("user").order_by("-created_at"):
        state = "revoked" if key.revoked_at else (f"used {key.last_used_at:%Y-%m-%d}" if key.last_used_at else "never used")
        typer.echo(f"bk_{key.prefix}_…  {key.name:20} {key.user.email:35} {state}")


@app.command("revoke")
def revoke(prefix: str = typer.Argument(..., help="The 8 characters after bk_")) -> None:
    """Stop a key working at once."""
    count = ApiKey.objects.filter(prefix=prefix.removeprefix("bk_")[:8], revoked_at__isnull=True).update(revoked_at=timezone.now())
    if not count:
        raise typer.BadParameter(f"no active key bk_{prefix}")
    typer.echo(f"bk_{prefix[:8]}_…: revoked")
