"""``bookstore serve``: run the web app and the API under uvicorn (ASGI)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from django.conf import settings
from django_typer.management import Typer

from .... import NAME, __version__

app = Typer(help="Run the web app and the API (http://127.0.0.1:8040).")


@app.command()
def serve(
    host: Annotated[str, typer.Option(help="Interface to listen on.")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="Port.", envvar="PORT")] = 8040,
    reload: Annotated[bool, typer.Option("--reload", help="Restart when the code changes (development).")] = False,
) -> None:
    """Run the web app and the API (http://127.0.0.1:8040). In production, behind a reverse proxy, after
    ``bookstore collectstatic``."""
    import uvicorn

    db = settings.DATABASES["default"]
    typer.echo(f"{NAME} {__version__} on http://{host}:{port}/staff/  (database: {db['NAME']} on {db.get('HOST') or 'localhost'})")
    package = Path(__file__).resolve().parents[3]
    uvicorn.run("bookstore.asgi:application", host=host, port=port, reload=reload, reload_dirs=[str(package)] if reload else None,
                log_level="warning", proxy_headers=settings.SHOP.behind_proxy)
