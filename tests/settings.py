"""The test settings: the real ones, without a shell's BOOKSTORE_* or a checkout's .env (they configure a
real shop: its database, the local Open Library, Ollama), with APP_ENV=test. DATABASE_URL is kept: it
names the throwaway Postgres `tools/test.sh` starts."""

import os

for _key in [k for k in os.environ if k.startswith("BOOKSTORE_") or k in ("REDIS_URL", "SENTRY_DSN", "GOOGLE_BOOKS_API_KEY", "NEO4J_PASSWORD", "ANTHROPIC_API_KEY")]:
    del os.environ[_key]
os.environ["APP_ENV"] = "test"
os.environ["BOOKSTORE_REQUEST_INTERVAL"] = "0"

from bookstore.settings import *  # noqa: E402,F403
