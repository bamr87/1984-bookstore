"""Language models: a local Ollama for embeddings and chat (``BOOKSTORE_OLLAMA_URL``), and the Claude API
for chat (``BOOKSTORE_CHAT_PROVIDER=anthropic`` with ``ANTHROPIC_API_KEY``).

Embeddings always come from Ollama: the vectors in the database are its model's, and a question has to
be embedded by the same one. Chat comes from the provider the settings name. ``Assistant`` puts the two
together behind the interface ``library.ai`` uses (``embed``, ``chat``, ``embed_model``, ``chat_model``),
so a question can still be answered, retrieving by words alone, when Ollama is off.

Every chat call logs its model and tokens in and out (UPS-OPS-16), never the prompt or a key. Inside
``metered()`` the calls are also counted for the caller: the public Ask charges them to the month's budget.
Nothing here runs unless its URL or key is set. The models are named in settings, never in code.
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import hashlib
import logging
import threading
from dataclasses import dataclass
from typing import Any, Iterator

import httpx

from ..conf import Settings
from .errors import Unavailable

log = logging.getLogger("bookstore.llm")
DOC_PREFIX = "search_document: "     # nomic-embed-text is trained with task prefixes
QUERY_PREFIX = "search_query: "
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2026-10-21"     # the Messages API version this client is written to
ANTHROPIC_MAX_TOKENS = 2048          # an answer is a few sentences; the cap bounds what one call can cost
ANTHROPIC_EFFORT = "low"             # questions about a catalog need little deliberation


class AIUnavailable(Unavailable):
    """The model is switched off or failed: the API answers 503 ``ai.unavailable``."""

    def __init__(self, message: str):
        super().__init__(message, code="ai.unavailable")


@dataclass(frozen=True)
class Reply:
    """One chat call: what the model wrote and what it cost in tokens."""

    text: str
    model: str
    provider: str
    tokens_in: int = 0
    tokens_out: int = 0
    stop_reason: str | None = None


_meter: contextvars.ContextVar[list[Reply] | None] = contextvars.ContextVar("llm_meter", default=None)


@contextlib.contextmanager
def metered() -> Iterator[list[Reply]]:
    """Collect every chat call made inside the block (in this thread or task), whichever client made it."""
    calls: list[Reply] = []
    token = _meter.set(calls)
    try:
        yield calls
    finally:
        _meter.reset(token)


def _record(reply: Reply) -> Reply:
    log.info("chat", extra={"provider": reply.provider, "model": reply.model, "tokens_in": reply.tokens_in,
                            "tokens_out": reply.tokens_out, "stop_reason": reply.stop_reason})
    calls = _meter.get()
    if calls is not None:
        calls.append(reply)
    return reply


class Ollama:
    def __init__(self, settings: Settings, client: httpx.Client | None = None):
        if not settings.ollama_url:
            raise AIUnavailable("AI is off: set BOOKSTORE_OLLAMA_URL (e.g. http://127.0.0.1:11434)")
        self.url = settings.ollama_url.rstrip("/")
        self.embed_model = settings.embed_model
        self.chat_model = settings.chat_model
        self.client = client or httpx.Client(timeout=180)

    def embed(self, texts: list[str], *, query: bool = False) -> list[list[float]]:
        prefix = QUERY_PREFIX if query else DOC_PREFIX
        prefixed = [prefix + t for t in texts] if "nomic" in self.embed_model else texts
        try:
            resp = self.client.post(f"{self.url}/api/embed", json={"model": self.embed_model, "input": prefixed, "keep_alive": "30m"})
            resp.raise_for_status()
            return resp.json()["embeddings"]
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            raise AIUnavailable(f"embedding failed: {exc}") from exc

    def complete(self, system: str, user: str, *, schema: dict | None = None, temperature: float = 0.2) -> Reply:
        body: dict[str, Any] = {"model": self.chat_model, "stream": False, "think": False, "keep_alive": "30m",
                                "options": {"temperature": temperature, "num_ctx": 8192},
                                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        if schema:
            body["format"] = schema
        try:
            resp = self.client.post(f"{self.url}/api/chat", json=body)
            resp.raise_for_status()
            data = resp.json()
            text = data["message"]["content"]
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            raise AIUnavailable(f"the chat model failed: {exc}") from exc
        return _record(Reply(text=text, model=self.chat_model, provider="ollama", tokens_in=int(data.get("prompt_eval_count") or 0),
                             tokens_out=int(data.get("eval_count") or 0), stop_reason=data.get("done_reason")))

    def chat(self, system: str, user: str, *, schema: dict | None = None, temperature: float = 0.2) -> str:
        return self.complete(system, user, schema=schema, temperature=temperature).text

    def close(self) -> None:
        self.client.close()


def strict_schema(schema: dict) -> dict:
    """``schema`` as structured outputs want it: every object closed to properties it does not name."""
    out = copy.deepcopy(schema)

    def close(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("type") == "object":
                node.setdefault("additionalProperties", False)
            for value in node.values():
                close(value)
        elif isinstance(node, list):
            for value in node:
                close(value)

    close(out)
    return out


class Anthropic:
    """Chat through the Claude API's Messages endpoint, over plain HTTP like the Ollama client.

    A reply asked for with a schema comes back as JSON that fits it (structured outputs). Effort is low
    and ``max_tokens`` capped: an answer about the catalog is a few sentences, and the cap bounds what one
    question can cost. A declined request (``stop_reason`` ``refusal``) comes back as an empty reply, which
    ``library.ai.ask`` reads as no answer; its tokens are still counted, because they are still billed."""

    def __init__(self, settings: Settings, client: httpx.Client | None = None):
        if not settings.anthropic_api_key:
            raise AIUnavailable("the Claude API is off: set ANTHROPIC_API_KEY")
        self._key = settings.anthropic_api_key
        self.chat_model = settings.chat_model
        self.client = client or httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0))

    def complete(self, system: str, user: str, *, schema: dict | None = None, temperature: float | None = None) -> Reply:
        # temperature is accepted for the shared interface and not sent: this API version fixes sampling
        body: dict[str, Any] = {"model": self.chat_model, "max_tokens": ANTHROPIC_MAX_TOKENS, "system": system,
                                "messages": [{"role": "user", "content": user}], "output_config": {"effort": ANTHROPIC_EFFORT}}
        if schema:
            body["output_config"]["format"] = {"type": "json_schema", "schema": strict_schema(schema)}
        headers = {"x-api-key": self._key, "anthropic-version": ANTHROPIC_VERSION, "content-type": "application/json"}
        try:
            resp = self.client.post(ANTHROPIC_URL, json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise AIUnavailable(f"the chat model could not be reached: {type(exc).__name__}") from exc
        if resp.status_code != 200:
            try:
                kind = (resp.json().get("error") or {}).get("type") or "error"
            except (ValueError, AttributeError):
                kind = "error"
            raise AIUnavailable(f"the chat model failed: HTTP {resp.status_code} {kind}")
        try:
            data = resp.json()
            usage = data.get("usage") or {}
            tokens_in = sum(int(usage.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            stop = data.get("stop_reason")
            text = "" if stop == "refusal" else "".join(b.get("text", "") for b in data.get("content") or [] if b.get("type") == "text")
        except (ValueError, AttributeError, TypeError) as exc:
            raise AIUnavailable(f"the chat model's reply could not be read: {exc}") from exc
        return _record(Reply(text=text, model=data.get("model") or self.chat_model, provider="anthropic", tokens_in=tokens_in,
                             tokens_out=int(usage.get("output_tokens") or 0), stop_reason=stop))

    def chat(self, system: str, user: str, *, schema: dict | None = None, temperature: float | None = None) -> str:
        return self.complete(system, user, schema=schema).text

    def close(self) -> None:
        self.client.close()


_anthropic: dict[tuple[str, str], Anthropic] = {}
_anthropic_lock = threading.Lock()


def anthropic(settings: Settings) -> Anthropic:
    """The shared Claude API client for these settings (one connection pool per process). Raises
    ``AIUnavailable`` without a key."""
    if not settings.anthropic_api_key:
        raise AIUnavailable("the Claude API is off: set ANTHROPIC_API_KEY")
    key = (hashlib.sha256(settings.anthropic_api_key.encode()).hexdigest(), settings.chat_model)
    with _anthropic_lock:
        client = _anthropic.get(key)
        if client is None:
            client = _anthropic[key] = Anthropic(settings)
    return client


class Assistant:
    """Embeddings from Ollama (when it is on) and chat from another provider, behind the one interface
    ``library.ai`` takes. Without Ollama, ``embed`` raises ``AIUnavailable``, which every search by meaning
    already catches: a question is then answered from what full-text search finds."""

    def __init__(self, settings: Settings, *, embedder: Ollama | None, chatter: Ollama | Anthropic):
        self.embedder = embedder
        self.chatter = chatter
        self.embed_model = settings.embed_model
        self.chat_model = chatter.chat_model

    def embed(self, texts: list[str], *, query: bool = False) -> list[list[float]]:
        if self.embedder is None:
            raise AIUnavailable("embeddings are off: set BOOKSTORE_OLLAMA_URL")
        return self.embedder.embed(texts, query=query)

    def complete(self, system: str, user: str, *, schema: dict | None = None, temperature: float = 0.2) -> Reply:
        return self.chatter.complete(system, user, schema=schema, temperature=temperature)

    def chat(self, system: str, user: str, *, schema: dict | None = None, temperature: float = 0.2) -> str:
        return self.complete(system, user, schema=schema, temperature=temperature).text

    def close(self) -> None:
        """The providers are shared by the process; their owners close them."""
