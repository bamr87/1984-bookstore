"""The task queue: Celery on Redis (``REDIS_URL``). Without Redis, tasks run in-process as they are called
(``CELERY_TASK_ALWAYS_EAGER``), which is what tests and a laptop get.

Run a worker with ``celery -A bookstore worker`` and the schedule with ``celery -A bookstore beat``.
"""

import os

from celery import Celery

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "bookstore.settings")

app = Celery("bookstore")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()
