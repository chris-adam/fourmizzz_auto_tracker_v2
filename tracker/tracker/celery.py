import os
from datetime import timedelta

from celery import Celery
from celery.schedules import crontab
from kombu import Queue

# Set the default Django settings module for the 'celery' program.
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tracker.settings")

app = Celery("tracker")

# Using a string here means the worker doesn't have to serialize
# the configuration object to child processes.
# - namespace='CELERY' means all celery-related configuration keys
#   should have a `CELERY_` prefix.
app.config_from_object("django.conf:settings", namespace="CELERY")

# Load task modules from all registered Django apps.
app.autodiscover_tasks()

app.conf.beat_schedule = {
    "check-mv-players": {
        "task": "scraper.tasks.check_mv_players",
        "schedule": timedelta(seconds=5),
        "options": {
            "expires": 5,
            "priority": 9,  # highest priority
        },
    },
    "take-precision-snapshots-of-targets-every-minute": {
        "task": "scraper.tasks.take_precision_snapshots",
        "schedule": crontab(minute="*"),
        "options": {
            "countdown": 4,
            "expires": 45,
            "priority": 8,  # very high priority
        },
    },
    "take-ranking-snapshots-every-minute": {
        "task": "scraper.tasks.take_ranking_snapshots",
        "schedule": crontab(minute="*"),
        "options": {
            "countdown": 5,
            "expires": 45,
            "priority": 4,  # middle priority
        },
    },
    # Reports are built when a sweep closes, not on a timer: a timer asks "what is unprocessed?" and
    # produces batches spanning several ranking intervals, which is what caused movements to be
    # dropped. This entry only retries reports Discord has not accepted yet.
    "deliver-reports-every-minute": {
        "task": "scraper.tasks.deliver_reports",
        "schedule": crontab(minute="*"),
        "options": {
            "expires": 55,
            "priority": 3,
        },
    },
    # Backstop for movements no sweep ever explained, so nothing can sit unreported indefinitely.
    "audit-pending-snapshots-every-5-minutes": {
        "task": "scraper.tasks.audit_pending_snapshots",
        "schedule": crontab(minute="*/5"),
        "options": {
            "expires": 240,
            "priority": 2,  # low priority
        },
    },
    "clean-old-snapshots-every-day": {
        "task": "scraper.tasks.clean_old_snapshots",
        "schedule": crontab(hour="0", minute="0"),
        "options": {
            "expires": 240,
            "priority": 2,  # low priority
        },
    },
    "backend_cleanup": {
        "task": "celery.backend_cleanup",
        "schedule": crontab(hour="1", minute="0"),
        "options": {
            "priority": 2,  # low priority
        },
    },
}

app.conf.task_default_queue = "default"

app.conf.task_queues = (
    Queue("default"),
    Queue("mv"),
)

app.conf.task_routes = {
    "scraper.tasks.check_mv_players": {"queue": "mv"},
    "scraper.tasks.check_mv_player": {"queue": "mv"},
}
