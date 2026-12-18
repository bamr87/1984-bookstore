"""The public Ask: answers from the catalog with the books cited, on Ollama or the Claude API (the provider
switch), retrieving by words when there are no embeddings; a per-client rate limit, a question length cap,
and a monthly budget past which no model is called."""

# ruff: noqa: F811 - the fixtures imported below are named again by the tests that use them
from __future__ import annotations

import json

import httpx
import pytest
from django.test import override_settings

from bookstore.conf import ConfigError, Settings, load_settings
from bookstore.core import llm
from bookstore.library import ai
from bookstore.storefront import ask as asking
from bookstore.storefront.models import AskUsage

from .fixtures_market import ai_on, fake_ollama, ollama  # noqa: F401
from .fixtures_storefront import FakeClaude, claude, store  # noqa: F401

FRESH_CACHE = override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "ask-tests"}})


@pytest.fixture(autouse=True)
def _fresh_limits():
    with FRESH_CACHE:
        from django.core.cache import cache

        cache.clear()
        yield


def test_ask_answers_on_the_claude_api_and_charges_the_month(client, store, claude):
    response = client.post("/ask/", {"question": "Which comedy of manners do you have?"})
    html = response.content.decode()
    assert response.status_code == 200 and f'<a href="/books/{store["emma"]}/emma/">Emma</a>' in html and "a comedy of manners" in html
    (request,) = claude.requests
    body = json.loads(request.content)
    assert request.headers["x-api-key"] == "sk-ant-test" and request.headers["anthropic-version"] == llm.ANTHROPIC_VERSION
    assert body["model"] == "claude-haiku-5-5" and body["max_tokens"] == llm.ANTHROPIC_MAX_TOKENS and "temperature" not in body
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert body["output_config"]["format"]["schema"]["additionalProperties"] is False
    usage = AskUsage.objects.get(month=asking.month_of())
    assert (usage.requests, usage.tokens_in, usage.tokens_out) == (1, 1200, 80)
    assert usage.cost_microcents == 1200 * 10 + 80 * 50 and usage.cost_cents == 1   # 0.016 cents, rounded up
    assert "sk-ant-test" not in html


def test_ask_retrieves_by_words_without_embeddings(client, store, claude, settings):
    assert settings.SHOP.ollama_url is None
    client.post("/ask/", {"question": "Highbury manners"})
    prompt = json.loads(claude.requests[0].content)["messages"][0]["content"]
    assert f"[{store['emma']}] Emma" in prompt   # found by full-text search; Ollama is off


def test_ask_on_ollama_through_the_provider_switch(client, store, ai_on, fake_ollama):
    response = client.post("/ask/", {"question": "a comedy of manners in Highbury"})
    assert response.status_code == 200 and "/api/chat" in fake_ollama.calls and "Emma" in response.content.decode()
    assert AskUsage.objects.get().requests == 1


def test_the_provider_setting_picks_the_chat_model():
    base = {"APP_ENV": "test"}
    claude_on = load_settings({**base, "BOOKSTORE_CHAT_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "sk-ant-x"})
    assert (claude_on.chat_provider, claude_on.chat_model, claude_on.ask_price_in, claude_on.ask_price_out) == ("anthropic", "claude-haiku-5-5", 10, 50)
    local = load_settings(base)
    assert (local.chat_provider, local.chat_model, local.ask_price_in, local.ask_price_out) == ("ollama", "qwen3:8b", 0, 0)
    assert load_settings({**base, "BOOKSTORE_ASK_MONTHLY_BUDGET": "25"}).ask_budget_cents == 2500
    with pytest.raises(ConfigError, match="BOOKSTORE_CHAT_PROVIDER"):
        load_settings({**base, "BOOKSTORE_CHAT_PROVIDER": "gpt"})
    assert isinstance(ai.ollama(Settings(chat_provider="anthropic", anthropic_api_key="sk-ant-x")).chatter, llm.Anthropic)
    assert isinstance(ai.ollama(Settings(chat_provider="ollama", ollama_url="http://ollama.test")), llm.Ollama)
    with pytest.raises(llm.AIUnavailable, match="ANTHROPIC_API_KEY"):
        ai.ollama(Settings(chat_provider="anthropic"))
    without = llm.Assistant(Settings(), embedder=None, chatter=llm.Anthropic(Settings(anthropic_api_key="k")))
    with pytest.raises(llm.AIUnavailable, match="embeddings are off"):
        without.embed(["anything"])


def test_ask_rests_once_the_month_is_spent_and_calls_no_model(client, store, claude, settings):
    settings.SHOP = settings.SHOP.override(ask_budget_cents=500)
    AskUsage.objects.create(month=asking.month_of(), requests=9000, cost_microcents=500 * asking.MICRO, cost_cents=500)
    response = client.post("/ask/", {"question": "Which comedy of manners do you have?"})
    html = response.content.decode()
    assert "resting until" in html and "The Records Department reopens on the first." in html and "<textarea" not in html
    assert claude.requests == [] and AskUsage.objects.get().requests == 9000
    assert "resting until" in client.get("/ask/").content.decode()
    settings.SHOP = settings.SHOP.override(ask_budget_cents=0)   # no budget: Ask stays closed
    AskUsage.objects.all().delete()
    assert "resting until" in client.post("/ask/", {"question": "anything at all"}).content.decode() and claude.requests == []


def test_ask_is_rate_limited_per_client(client, store, claude, settings):
    settings.SHOP = settings.SHOP.override(ask_limit_hour=2, ask_limit_day=20)
    codes = [client.post("/ask/", {"question": "comedy of manners"}).status_code for _ in range(3)]
    assert codes == [200, 200, 429] and len(claude.requests) == 2
    limited = client.post("/ask/", {"question": "comedy of manners"})
    assert limited.status_code == 429 and int(limited["Retry-After"]) > 0 and b"Too many requests" in limited.content
    assert client.post("/ask/", {"question": "comedy of manners"}, REMOTE_ADDR="10.1.1.1").status_code == 200


def test_behind_the_proxy_the_client_is_the_right_most_forwarded_address(client, store, claude, settings):
    settings.SHOP = settings.SHOP.override(ask_limit_hour=1, behind_proxy=True)
    assert client.post("/ask/", {"question": "comedy of manners"}, HTTP_X_FORWARDED_FOR="1.1.1.1, 203.0.113.7").status_code == 200
    # the left-most entry is whatever the client sent: changing it does not make a new client
    assert client.post("/ask/", {"question": "comedy of manners"}, HTTP_X_FORWARDED_FOR="9.9.9.9, 203.0.113.7").status_code == 429
    assert client.post("/ask/", {"question": "comedy of manners"}, HTTP_X_FORWARDED_FOR="203.0.113.8").status_code == 200


def test_questions_are_capped_and_cost_nothing_when_refused(client, store, claude):
    assert client.post("/ask/", {"question": "x" * (asking.QUESTION_MAX + 1)}).status_code == 422
    assert client.post("/ask/", {"question": "  "}).status_code == 422
    assert claude.requests == [] and not AskUsage.objects.exists()


def test_a_model_that_is_down_or_declines_is_said_plainly(client, store, claude):
    claude.status = 529
    response = client.post("/ask/", {"question": "comedy of manners"})
    assert response.status_code == 503 and b"Ask is not available right now" in response.content
    claude.status, claude.stop_reason = 200, "refusal"
    response = client.post("/ask/", {"question": "comedy of manners"})
    assert response.status_code == 200 and b"No answer this time." in response.content
    usage = AskUsage.objects.get()
    assert usage.requests == 2 and usage.tokens_in == 1200   # a declined answer is still billed, so still counted


def test_the_anthropic_client_reports_usage_and_errors_without_its_key():
    fake = FakeClaude()
    client = llm.Anthropic(Settings(anthropic_api_key="sk-ant-secret", chat_model="claude-haiku-5-5"),
                           client=httpx.Client(transport=httpx.MockTransport(fake.handler)))
    with llm.metered() as calls:
        text = client.chat("system", "[7] A book\n\nQuestion: what?", schema=ai.ASK_SCHEMA)
    assert json.loads(text)["book_ids"] == [7] and [(c.provider, c.tokens_in, c.tokens_out) for c in calls] == [("anthropic", 1200, 80)]
    fake.status = 401
    with pytest.raises(llm.AIUnavailable) as err:
        client.chat("system", "hello")
    assert "401" in str(err.value) and "sk-ant-secret" not in str(err.value)
