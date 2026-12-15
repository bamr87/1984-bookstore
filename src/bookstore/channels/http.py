"""HTTP for the channels: every call has a timeout, transient failures are retried a few times with backoff,
and errors carry the provider's message but never a credential.

Two kinds of failure, because they are handled differently:

- ``TransientError``: the provider is busy or unreachable (a timeout, 429, 5xx). The same request may work
  later, so the task retries it with backoff, and the reconcile run finishes it if every retry fails.
- ``ProviderError``: the provider refused the request (bad data, a missing policy, an unknown SKU). Trying
  again changes nothing; the error is recorded on the listing or the order for a person.

Tests never touch the network: they set ``TRANSPORT`` to an ``httpx.MockTransport`` (see
tests/fixtures_channels.py), so the real request building and response parsing still run.
"""

from __future__ import annotations

import time
from typing import Any

import httpx

from ..conf import current
from ..core.logs import redact

TRANSPORT: httpx.BaseTransport | None = None   # tests answer every request from a fake
sleep = time.sleep                              # tests make backoff instant
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
ATTEMPTS = 3


class ProviderError(Exception):
    """A channel refused a request. ``codes`` are the provider's own error codes, when it gave any."""

    def __init__(self, provider: str, message: str, *, status: int | None = None, codes: tuple[str, ...] = ()):
        self.provider, self.status, self.codes = provider, status, tuple(str(c) for c in codes)
        super().__init__(redact(f"{provider}: {message}")[:1000])


class TransientError(ProviderError):
    """A channel is busy or unreachable; the same request may work later."""


def client(base_url: str = "", headers: dict[str, str] | None = None) -> httpx.Client:
    """A client with the shop's timeout (``BOOKSTORE_HTTP_TIMEOUT``) and User-Agent, and no redirects: a
    provider that redirects an API call is misconfigured, and following it could send a token elsewhere."""
    settings = current()
    timeout = httpx.Timeout(settings.http_timeout, connect=min(10.0, settings.http_timeout))
    return httpx.Client(base_url=base_url, headers={"User-Agent": settings.user_agent, **(headers or {})}, timeout=timeout,
                        transport=TRANSPORT, follow_redirects=False)


def _wait(attempt: int, response: httpx.Response | None) -> float:
    retry_after = response.headers.get("Retry-After") if response is not None else None
    if retry_after and retry_after.isdigit():
        return min(float(retry_after), 30.0)
    return min(0.5 * 2 ** attempt, 8.0)


def send(http: httpx.Client, method: str, url: str, *, provider: str, idempotent: bool = True, **kwargs: Any) -> httpx.Response:
    """One request, retried on a transient failure. A request that changes something and is not idempotent
    (``idempotent=False``) is retried only when it surely never arrived (the connection failed) or was
    refused unprocessed (429): after a timeout it may have worked, so the caller reads the state again."""
    last: TransientError | None = None
    for attempt in range(ATTEMPTS):
        response = None
        try:
            response = http.request(method, url, **kwargs)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            last = TransientError(provider, f"could not connect ({type(exc).__name__})")
        except httpx.TimeoutException as exc:
            last = TransientError(provider, f"timed out ({type(exc).__name__})")
            if not idempotent:
                raise last from exc
        except httpx.TransportError as exc:
            last = TransientError(provider, f"connection failed ({type(exc).__name__})")
            if not idempotent:
                raise last from exc
        else:
            if response.status_code not in RETRY_STATUSES:
                return response
            last = TransientError(provider, f"answered {response.status_code}: {snippet(response)}", status=response.status_code)
            if not idempotent and response.status_code != 429:
                raise last
        if attempt < ATTEMPTS - 1:
            sleep(_wait(attempt, response))
    assert last is not None
    raise last


def snippet(response: httpx.Response, limit: int = 300) -> str:
    """The start of a response body for an error message, redacted (a provider may echo what it was sent)."""
    try:
        text = response.text
    except Exception:  # noqa: BLE001 - an undecodable body is not worth failing over
        return "(unreadable body)"
    return redact(" ".join(text.split()))[:limit]
