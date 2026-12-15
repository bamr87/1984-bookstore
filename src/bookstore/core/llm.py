"""Language models: a local Ollama for embeddings and chat (``BOOKSTORE_OLLAMA_URL``).

Nothing here runs unless the URL is set. The models are named in settings, never in code (UPS-OPS-16).
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from ..conf import Settings
from .errors import Unavailable

log = logging.getLogger("bookstore.llm")
DOC_PREFIX = "search_document: "     # nomic-embed-text is trained with task prefixes
QUERY_PREFIX = "search_query: "


class AIUnavailable(Unavailable):
    """The model is switched off or failed: the API answers 503 ``ai.unavailable``."""

    def __init__(self, message: str):
        super().__init__(message, code="ai.unavailable")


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

    def chat(self, system: str, user: str, *, schema: dict | None = None, temperature: float = 0.2) -> str:
        body: dict[str, Any] = {"model": self.chat_model, "stream": False, "think": False, "keep_alive": "30m",
                                "options": {"temperature": temperature, "num_ctx": 8192},
                                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        if schema:
            body["format"] = schema
        try:
            resp = self.client.post(f"{self.url}/api/chat", json=body)
            resp.raise_for_status()
            data = resp.json()
            log.info("chat", extra={"model": self.chat_model, "tokens_in": data.get("prompt_eval_count"), "tokens_out": data.get("eval_count")})
            return data["message"]["content"]
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            raise AIUnavailable(f"the chat model failed: {exc}") from exc

    def close(self) -> None:
        self.client.close()
