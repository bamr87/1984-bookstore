"""``bookstore staff``: the people who work the shop, and their roles."""

from __future__ import annotations

import secrets

import typer
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django_typer.management import Typer

from ...models import ROLES

app = Typer(help="Staff accounts and their roles (Owner, Manager, Clerk, Cataloguer).", no_args_is_help=True)


@app.command("add")
def add(email: str = typer.Argument(..., help="Their email address: it is how they sign in"),
        role: str = typer.Option("Clerk", help=f"One of: {', '.join(ROLES)}"),
        name: str = typer.Option("", help="Their name, for receipts and the audit trail")) -> None:
    """Make a staff account (or give an existing one a role). Prints a first password when it makes one."""
    if role not in ROLES:
        raise typer.BadParameter(f"role must be one of: {', '.join(ROLES)}")
    users = get_user_model()
    user = users.objects.filter(email__iexact=email).first()
    password = None
    if user is None:
        password = secrets.token_urlsafe(14)
        user = users.objects.create_user(email, password, name=name, is_staff=True, is_superuser=role == "Owner")
    else:
        user.is_staff = True
        user.save(update_fields=["is_staff"])
    user.groups.add(Group.objects.get(name=role))
    typer.echo(f"{user.email}: {', '.join(user.roles)}")
    if password:
        typer.echo(f"first password (shown once; they should change it): {password}")


@app.command("list")
def list_staff() -> None:
    """Everyone with a staff account."""
    for user in get_user_model().objects.filter(is_staff=True).order_by("email"):
        typer.echo(f"{user.email:40} {', '.join(user.roles) or '-':30} {'active' if user.is_active else 'disabled'}")


@app.command("disable")
def disable(email: str) -> None:
    """Stop an account signing in (its history stays)."""
    count = get_user_model().objects.filter(email__iexact=email).update(is_active=False)
    if not count:
        raise typer.BadParameter(f"no account {email}")
    typer.echo(f"{email}: disabled")
