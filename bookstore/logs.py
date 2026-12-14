"""Logging: human lines in development, JSON lines when ``LOG_FORMAT=json`` (UPS-OPS-10), with a
redaction filter for the token shapes the fleet uses (UPS-OPS-12)."""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime

from . import SLUG, __version__

_SECRETS = re.compile(r"(sk-ant-[\w-]+|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w+|AIza[\w-]{30,})")
_STANDARD = set(vars(logging.makeLogRecord({})))


def redact(text: str) -> str:
    return _SECRETS.sub("[redacted]", text)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            "level": record.levelname,
            "msg": redact(record.getMessage()),
            "logger": record.name,
            "app": SLUG,
            "version": __version__,
        }
        for key, value in vars(record).items():
            if key not in _STANDARD and not key.startswith("_"):
                entry[key] = redact(value) if isinstance(value, str) else value
        if record.exc_info:
            entry["exc"] = redact(self.formatException(record.exc_info))
        return json.dumps(entry, default=str)


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def setup(level: str = "INFO", fmt: str = "text") -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter() if fmt == "json" else RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger("bookstore")
    root.handlers[:] = [handler]
    root.setLevel(level)
    root.propagate = False
