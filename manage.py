#!/usr/bin/env python
"""Django's usual entry point; the installed ``bookstore`` command is the same thing."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from bookstore.manage import main  # noqa: E402

main()
