"""Logging: human lines in development, JSON lines when ``LOG_FORMAT=json`` (UPS-OPS-10), with a
redaction filter for the token shapes the fleet and this shop use (UPS-OPS-12)."""

from __future__ import annotations

import contextvars
import json
import logging
import re
from datetime import UTC, datetime

from .. import SLUG, __version__

request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)

_SECRETS = re.compile(
    r"(sk-ant-[\w-]+|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w+|AIza[\w-]{30,}"   # the fleet's token prefixes
    r"|sk_(?:live|test)_\w+|rk_(?:live|test)_\w+|whsec_\w+"                       # Stripe keys and webhook secrets
    r"|shp(?:at|ca|pa|ss)_\w+|bk_[0-9a-f]{8}_[\w-]+"                               # Shopify tokens, this shop's API keys
    r"|v\^1\.1#i\^1#[\w#^.\-+/=]+)"                                                 # eBay user tokens (base64 after the prefix)
)
_STANDARD = set(vars(logging.makeLogRecord({}))) | {"request_id"}


def redact(text: str) -> str:
    return _SECRETS.sub("[redacted]", text)


class RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not getattr(record, "request_id", None):
            record.request_id = request_id_var.get()
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            "level": record.levelname,
            "msg": redact(record.getMessage()),
            "logger": record.name,
            "request_id": getattr(record, "request_id", None),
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
