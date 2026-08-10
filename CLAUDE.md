# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

**Fourmizzz Auto Tracker v2** is a Django + Celery web scraping application that monitors player statistics (hunting field, trophies, vacation/MV status) from the Fourmizzz browser game across servers s1–s4, and sends Discord notifications on detected changes.

## Development Commands

**Package manager:** UV (not pip or poetry)

```bash
# Install dependencies
uv sync

# Run Django dev server (from tracker/)
uv run python manage.py runserver

# Run Celery worker with beat scheduler (from tracker/)
uv run celery -A tracker worker --loglevel=INFO --beat

# Run migrations (from tracker/)
uv run python manage.py migrate

# Lint
uv run flake8 tracker/          # max-line-length=120
uv run isort tracker/           # force_single_line=True
```

**Infrastructure (PostgreSQL + RabbitMQ):**
```bash
docker compose up -d            # dev
docker compose -f docker-compose.prod.yml -p fourmizzz_auto_tracker_v2 up -d --build  # prod
```

**Production deployment** is handled by Jenkins (Jenkinsfile) on the `production` branch.

## Architecture

### Components

| Component | Location | Role |
|-----------|----------|------|
| Django app | `tracker/scraper/` | Models, views, admin, forms |
| Celery tasks | `tracker/scraper/tasks.py` | Scheduling and orchestration only |
| Matching rules | `tracker/scraper/matching.py` | Pure correlation logic — no Django, no HTTP, no DB |
| Report building | `tracker/scraper/reporting.py` | Snapshots → `MovementReport` rows → Discord payloads |
| Web scraper | `tracker/scraper/web_agent.py` | HTTP scraping of fourmizzz.fr, plus session/login handling |
| Celery config | `tracker/tracker/celery.py` | Beat schedule, broker config |
| Discord bot | `discord/main.py` | aiohttp server (port 5000), posts notifications |
| Nginx | `docker/nginx/` | Reverse proxy, serves static files on port 8080 |

### The game minute is the pipeline's key

**The game resolves movements once per minute.** A change observed at `14:46:04` or at `14:46:54` was
computed by the game at `14:46:00`. Everything keys on that minute — never on a scrape timestamp.

**The ranking page is a cached view refreshing at unpredictable intervals** (observed: 5 to 15
minutes, never knowable in advance). So one `RankingSnapshot` diff aggregates every game minute since
the previous refresh, and the two sources play different roles:

- `PrecisionSnapshot` (player profile, every minute) — exact timing, and the *only* source for players
  below the deepest scanned ranking page.
- `RankingSnapshot` (ranking pages, every minute) — the only source for counterparts who are not
  tracked players.

**Hunting field is normally conserved** between attacker and defender, but *solo movements* exist
(gain or loss with no counterpart). **Trophies always come from an interaction, but the amounts are
asymmetric.** So a leftover `residual` on a report is an ordinary outcome to be stated, never an error
to be hidden.

### Data Flow

1. **Celery Beat** triggers periodic tasks on schedule
2. **Precision snapshot tasks** scrape player pages → store `PrecisionSnapshot` with diffs and
   `covers_from` (the window the diffs actually span)
3. **Ranking snapshot tasks** open a `RankingSweep` for the current minute *before* fanning out, then
   attach every `RankingSnapshot` to it and auto-adjust the page count
4. **MV check task** polls for vacation status changes
5. **`process_sweep`** runs when a sweep closes and builds one `MovementReport` per
   (player, field, ranking interval)
6. **`deliver_reports`** POSTs undelivered reports to the Discord bot at `:5000/post`
7. **`audit_pending_snapshots`** forces a verdict on movements no sweep ever explained
8. **Discord bot** creates per-server/alliance forum threads and sends rich embed messages

### Invariants worth preserving

These are asserted by the tests in `tracker/scraper/tests/` and are the point of the design:

- A report covers **exactly one ranking interval**. Never batch several intervals into one report —
  that is the bug this pipeline was rebuilt to make impossible. Resolving a multi-interval batch
  against only its newest ranking row silently dropped every earlier movement.
- A report's **body sums to its `target_diff`** by construction, because the body is the precision
  snapshots inside the interval that the target's ranking row closes.
- A `MATCHED` report **balances**: `target_diff + Σ matched diffs == 0`.
- Counterparts are restricted to the **opposite sign** of the target. Mixing signs let `(+50, −79)`
  "explain" a `+29` target.
- **No `PrecisionSnapshot` with a non-zero diff stays `PENDING`** past the watchdog threshold.
- A report is durable **before** anything is sent; `delivered_at` is stamped only after Discord
  accepts it. Never post from inside report building.

### Celery Task Schedule

| Task | Interval | Priority |
|------|----------|----------|
| `check-mv-players` | 5 seconds | 9 |
| `take-precision-snapshots` | 1 minute | 8 |
| `take-ranking-snapshots` | 1 minute | 4 |
| `deliver-reports` | 1 minute | 3 |
| `audit-pending-snapshots` | 5 minutes | 2 |
| `clean-old-snapshots` | Daily 00:00 | 2 |

`process_sweep` is **not** on the beat schedule — it is chained from `update_n_scanned_pages` when a
sweep closes. A timer would have to ask "what is unprocessed?", which is what produced multi-interval
batches in the first place.

### Key Models (`tracker/scraper/models.py`)

- `FourmizzzServer` — server name (s1–s4), game credentials (`username`/`password`), `cookies` (tracker-managed jar), `last_login_attempt`, `n_scanned_pages`
- `AllianceTarget` — alliance to monitor, linked to server
- `PlayerTarget` — player to track, linked to server + alliance, `mv` (vacation) flag, `last_precision_scrape`
- `RankingSweep` — one scrape of the whole ranking, keyed by the game `minute` it represents; carries
  `complete` and `hunting_field_floor`
- `PrecisionSnapshot` — player stats with diffs, `covers_from`, and `status` (`pending` / `reported` /
  `baseline`)
- `RankingSnapshot` — ranking rows with diffs, `sweep`, and `previous` (the row the diffs were computed
  against)
- `MovementReport` — one (player, field, interval) verdict: `target_diff`, `residual`, `status`, the
  precision snapshots it explains, the matched ranking rows, corroborating precision snapshots, and
  delivery state

### Environment Files

- `postgres.env` — DB credentials
- `rabbitmq.env` — AMQP broker credentials
- `django.env` — Django secret key and allowed hosts
- `discord.env` — Discord bot token

## Notes

- Tests live in `tracker/scraper/tests/`: `test_matching.py` is pure and needs no database,
  `test_reporting.py` exercises the ORM. Run with `uv run python manage.py test scraper`. Their
  fixtures are real cases pulled from the tracker's own Postgres — keep them, they are the regression
  suite for the movement-loss bug.
- `manage.py reprocess_snapshots --since ... [--dry-run]` rebuilds reports over a past window. Use
  `--dry-run` first: without it, a backfill posts every historical movement to Discord.
- **All game requests must go through `web_agent.fetch()`.** It is the single place that detects an
  expired session and logs back in. A bare `requests.get` bypasses that and resurrects the original
  bug (the expired-session page reaching BeautifulSoup as an `AttributeError`).
- Session renewal is coordinated with a Postgres row lock plus a compare-and-swap on
  `last_login_attempt`, so one expiry causes one login rather than one per running task. The CAS
  cannot key on the cookie: the game runs PHP 5.3, which accepts a client-supplied `PHPSESSID`, so a
  successful re-login usually returns the *same* session id (deliberately — it keeps the tracker's
  session shared with the browser session it was seeded from).
- When saving a `FourmizzzServer` outside `web_agent`, always pass `update_fields`; a bare `save()`
  can write back a stale cookie jar and undo another worker's refresh. The same now applies to
  `PlayerTarget`: a bare `save()` can write back a stale `last_precision_scrape` and erase the
  coverage stamp a precision task just made.
- A snapshot is written **only when a value changed**, so "no row" cannot distinguish "nothing moved"
  from "the scrape failed". That is what `PlayerTarget.last_precision_scrape` /
  `PrecisionSnapshot.covers_from` and `RankingSweep.complete` exist for. Do not add a code path that
  skips them, or coverage holes become invisible again.
- PHP serialises every request sharing a `PHPSESSID` on the session file lock, so the tracker's own
  traffic (a ranking sweep is ~100 requests/minute, the MV check every 3s) queues against itself.
  That is why a login reusing the current session id can time out; `_login` falls back to a
  cookie-less login, which starts an uncontended session at the cost of no longer sharing with the
  browser. Keep `LOGIN_TIMEOUT` x 2 comfortably under `CELERY_TASK_TIME_LIMIT`: both attempts run
  while the row lock is held.
- Celery broker: RabbitMQ via AMQP; result backend: `django-db`
- Timezone: `Europe/Brussels`; task time limit: 30 seconds
- Snapshot retention: 3 days (cleaned by `clean-old-snapshots`; use `timezone.now()`, not
  `datetime.now()` — the columns are tz-aware under `USE_TZ`)
- Ranking page count auto-scales based on the lowest tracked player's hunting field.
  `update_n_scanned_pages` re-fans-out while probing, so it must thread `sweep_pk` through every
  branch — the extra pages belong to the *same* sweep, and only the terminal branch closes it.
- A page task that raises never reports, so its sweep keeps `complete=False` and `finished_at=NULL`.
  That is deliberate: an unclosed sweep is a queryable hole, and `audit_pending_snapshots` is the
  backstop for the movements it left unexplained.
- The Discord bot (`discord/`) is a separate Python project with its own `pyproject.toml` and UV lockfile
