"""1984 Bookstore (the ``bookstore`` package): catalog, inventory, sales and an online store and library
for a shop of books, on Django and Postgres."""

NAME = "1984 Bookstore"      # the display name: pages, the CLI, the API title, the MCP server
SLUG = "1984-bookstore"      # the short name: the repository, the distribution, logs, the User-Agent

__version__ = "0.1.0"  # x-release-please-version


def __getattr__(name: str):
    # `celery -A bookstore` looks for `bookstore.celery_app`; loading it lazily keeps `import bookstore` light.
    if name == "celery_app":
        from .celery import app

        return app
    raise AttributeError(name)
