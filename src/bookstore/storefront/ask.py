"""The public Ask: a question answered from the shop's own catalog, with the books it cites.

Ask costs money on every answer, so it is fenced three ways. A question is at most ``QUESTION_MAX``
characters. Each client may ask ``BOOKSTORE_ASK_LIMIT_HOUR`` questions an hour and
``BOOKSTORE_ASK_LIMIT_DAY`` a day. And once the month's spend reaches ``BOOKSTORE_ASK_MONTHLY_BUDGET``, Ask
rests until the first of the next month and makes no model call at all. Spend is counted from the tokens
each answer used (``core.llm.metered``) at ``BOOKSTORE_ASK_PRICE_IN``/``_OUT`` cents per million, in
``AskUsage``. Answers already under way when the budget is reached may cross it by their own cost.

Retrieval needs no embeddings: without Ollama, ``library.ai.ask`` finds books and pages by their words.
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from ..conf import Settings
from ..core import llm
from ..library import ai
from .models import AskUsage

QUESTION_MIN, QUESTION_MAX = 3, 500
MICRO = 1_000_000        # cost_microcents per cent
_CITE = re.compile(r"\[(\d+)\]")


class AskError(ValueError):
    """A question that cannot be asked (too short, too long)."""


def month_of(now: dt.datetime | None = None) -> dt.date:
    today = timezone.localdate(now or timezone.now())
    return today.replace(day=1)


def next_month(month: dt.date) -> dt.date:
    return (month.replace(day=28) + dt.timedelta(days=4)).replace(day=1)


def spent_microcents(month: dt.date | None = None) -> int:
    return AskUsage.objects.filter(month=month or month_of()).values_list("cost_microcents", flat=True).first() or 0


def resting(settings: Settings, month: dt.date | None = None) -> bool:
    """True once the month's spend has reached the budget (a budget of 0 keeps Ask closed)."""
    return spent_microcents(month) >= settings.ask_budget_cents * MICRO


def record(settings: Settings, calls: list[llm.Reply], *, month: dt.date | None = None) -> AskUsage:
    """Add one answer and the tokens its calls used to the month, at today's prices."""
    tokens_in = sum(c.tokens_in for c in calls)
    tokens_out = sum(c.tokens_out for c in calls)
    cost = tokens_in * settings.ask_price_in + tokens_out * settings.ask_price_out
    month = month or month_of()
    with transaction.atomic():
        AskUsage.objects.get_or_create(month=month)
        AskUsage.objects.filter(month=month).update(requests=F("requests") + 1, tokens_in=F("tokens_in") + tokens_in,
                                                     tokens_out=F("tokens_out") + tokens_out, cost_microcents=F("cost_microcents") + cost,
                                                     updated_at=timezone.now())
        usage = AskUsage.objects.select_for_update().get(month=month)
        usage.cost_cents = -(-usage.cost_microcents // MICRO)
        usage.save(update_fields=["cost_cents"])
    return usage


def clean(question: str | None) -> str:
    text = " ".join((question or "").split())
    if len(text) < QUESTION_MIN:
        raise AskError("Ask a question of a few words.")
    if len(text) > QUESTION_MAX:
        raise AskError(f"Keep the question under {QUESTION_MAX} characters.")
    return text


def answer(settings: Settings, question: str) -> dict[str, Any]:
    """Answer ``question`` (already cleaned) and charge its tokens to the month, whatever happens after the
    model was called. Raises ``AIUnavailable`` when no model can answer."""
    client = ai.ollama(settings)
    with llm.metered() as calls:
        try:
            result = ai.ask(client, question)
        finally:
            record(settings, calls)
    return result


def cited_text(answer_text: str, books: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
    """The answer as runs of text, each ``[12]`` citation of a cited book turned into a link to it."""
    out, at = [], 0
    for m in _CITE.finditer(answer_text or ""):
        book = books.get(int(m.group(1)))
        if book is None:
            continue
        if m.start() > at:
            out.append({"text": answer_text[at:m.start()]})
        out.append({"text": book["title"], "book": book})
        at = m.end()
    if at < len(answer_text or ""):
        out.append({"text": answer_text[at:]})
    return out
