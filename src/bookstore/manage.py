"""The ``bookstore`` command: Django's management commands, with the shop's own (``bookstore scan``,
``bookstore review list``, ``bookstore market collect`` ...) beside ``migrate`` and ``createsuperuser``."""

from __future__ import annotations

import os
import sys


def main(argv: list[str] | None = None) -> None:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "bookstore.settings")
    from django.core.management import execute_from_command_line

    execute_from_command_line(["bookstore", *(sys.argv[1:] if argv is None else argv)])


if __name__ == "__main__":
    main()
