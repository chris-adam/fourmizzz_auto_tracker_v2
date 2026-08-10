# Robust snapshot matching — design

> Status: implemented on branch `robust-snapshot-matching`. See "As built" at the end for what changed
> during implementation and for the verification results.


## Context

Discord movement reports sometimes show a target's hunting-field (HF) moves whose sum does not equal
the sum of the matched counterpart moves — movements are silently lost:

```
Mouvements de la cible:
08/07/2026 08:09  ipodtouch56(HoP): 205 783 -> 242 321 (+36 538)
08/07/2026 08:10  ipodtouch56(HoP): 242 321 -> 271 552 (+29 231)
Mouvements correspondants:
Paddy(HoP): 146 156 -> 116 925 (-29 231)
```

Goals: (1) no lost movements, (2) every `PrecisionSnapshot` reaches a terminal, auditable state and is
always reported to Discord even when nothing matched, (3) the tracker recovers after being offline.

### Domain facts this design rests on

1. **The game resolves movements once per minute.** A move seen at `14:46:04` or `14:46:54` was
   computed at `14:46:00`. The game minute is a real, discrete key — verified: every exactly-cancelling
   pair in the local DB lands in the same `date_trunc('minute')` bucket, and no player ever has two
   precision snapshots in one minute.
2. **The ranking page is a cached view refreshing unpredictably** — 5 min, 15 min, never known. A
   ranking diff aggregates every game minute since the previous refresh.
3. **Precision snapshots are the only source of exact timing**, and the only source for players below
   the scanned pages. Ranking snapshots are the only source for untracked counterparts.
4. **HF is normally conserved**, but **solo movements exist** (no counterpart), rarer. So a non-zero
   residual is legitimate, not an error.
5. **Trophies always come from an interaction but the amounts are asymmetric.**
6. The sweep already runs **every minute** (`tracker/tracker/celery.py:42` is `crontab(minute="*")`,
   `countdown: 5`; worker logs confirm 100 page fetches/minute). Only `process-snapshots` is `*/3`.

## Root cause

`process_snapshots` (`tracker/scraper/tasks.py:466`) hands `process_player_precision_snapshots` **all**
of a player's `processed=False` snapshots. It fires on a `*/3` timer, so a batch spans every ranking
interval that closed in those three minutes. The matcher resolves exactly **one**:

| line | what it does | consequence |
|---|---|---|
| `tasks.py:394` | anchor = `RankingSnapshot…last()`, the player's *most recent* ranking row | only the newest interval is considered |
| `tasks.py:372` | `target = -anchor.<field>_diff` | target covers that one interval |
| `tasks.py:431` | candidates = a 1-minute window off the anchor's **insert time** | counterparts from other intervals invisible |
| `tasks.py:324` | body lists **every** precision snapshot in the batch | body spans several intervals |

One cache refresh per 3-minute window ⇒ one interval ⇒ correct output. Two or more ⇒ every interval
but the last is silently dropped. That is the `ipodtouch56` message: a ranking row for `+36 538`
existed and was never looked at.

Verified in the local DB, the benign case — the ranking collapsing two game minutes into one diff,
exactly as fact 2 predicts, which is why this class of bug is intermittent:

| | 14:46:00 | 14:47:00 | detected 14:48:09 |
|---|---|---|---|
| precision `Samuel_Colt` | `+296 323 519` | `+622 334 796` | — |
| ranking `Samuel_Colt` | — | — | `+918 658 315` |
| precision `Krasus` | `−296 323 519` | `−622 334 796` | — |
| ranking `Krasus` | — | — | `−918 658 315` |

### Secondary defects that also lose or corrupt data

1. **"No snapshot" is ambiguous.** Snapshots are written only on change (`tasks.py:105`,
   `tasks.py:159`) and nothing records that a scrape was *attempted*, so a failed scrape is
   indistinguishable from "nothing moved". Coverage holes are invisible. This blocks goals 2 and 3.
2. **The candidate window is keyed on insert time, not the minute the sweep represents.** Sweeps
   normally take ~1.9 s, but one ran **17:18:42.4 → 17:19:10.3**, straddling `:00` — its rows land in
   two buckets. `time__gt` also strictly excludes `second=0`.
3. **Silent infinite deferral.** `tasks.py:416-428` returns *without* setting `processed`, its Discord
   warning commented out (`FIXME`). The batch retries every 3 min, growing, until
   `clean_old_snapshots` deletes it 3 days later.
4. **Silent drop with `processed=True`.** If `anchor.hunting_field_diff == 0` (anchor exists only
   because trophies changed) or the window holds no other non-zero row, `tasks.py:440-449` sends
   nothing — yet `tasks.py:462` marks the batch processed.
5. **Sign-mixing matches.** `itertools.combinations` (`tasks.py:376`) mixes signs, so `(+50, −79)` can
   "explain" `−29`. No ambiguity check; first hit in `abs_diff DESC` order wins.
6. **Non-idempotent delivery.** The HF message is POSTed at `tasks.py:449`, before the trophies branch
   and before `processed=True`. Any later failure — Discord 500, `SessionExpired` from the per-line
   `get_player_alliance()` call at `tasks.py:300`, or the 30 s `CELERY_TASK_TIME_LIMIT` killing a
   `C(n,3)` search — replays the batch and duplicates the HF message. `requests.post` (`utils.py:35`)
   has no timeout, and only `title` is length-guarded, not `description` (embed limit 4096).
7. **`.last()` means `-pk`, not `-time`** — neither snapshot model has `Meta.ordering`, and
   `bulk_create` from 20 parallel page tasks does not preserve chronology. Also affects the diff
   baseline lookup at `tasks.py:147`.
8. `clean_old_snapshots` (`tasks.py:492`) compares naive `datetime.datetime.now()` to tz-aware columns
   under `USE_TZ=True`.

### Measured facts that shape the design

- **HF conservation:** 19 of the last 25 sweeps sum to exactly `0`; the rest are explained by an
  off-window counterpart (`+295 665 000`, `−33 468 365`) or a solo movement. A stored **residual** is
  therefore a trustworthy "unexplained" signal — and legitimately non-zero.
- **Candidate pool:** 2–15 non-zero rows per sweep (110 in one page-expansion event). The `r < 4` cap
  at `tasks.py:375` is needless; exhaustive enumeration with ambiguity detection is affordable.
- **Tracked-vs-tracked pairs:** 78 of 256 non-zero precision moves have an exactly-cancelling tracked
  counterpart in the same game minute — used as corroboration (see §3).

## Why the proposed `MatchedSnapshots` model is necessary but not sufficient

It gets the right things right: `processed` is an unenforceable boolean conflating "reported",
"silently dropped" and "deferred forever"; a real relation gives a durable home for delivery state and
makes the pipeline re-runnable, a prerequisite for goal 3.

But the bug is not "we forgot to record the match" — **the unit of work is wrong**: one report per
*player batch* instead of one per *ranking interval*. Persisting the match would faithfully record the
same incomplete answer, just queryably. And "processed ⇔ member of a report" cannot be *enforced*
while coverage is untracked (defect 1): with no record of attempted scrapes there is nothing to assert
against. So: keep the model, add the game-minute grid beneath it, and fix the unit of work.

---

## Design

### 1. The game minute as the pipeline's key

Everything keys on the minute the game resolved the movement, never on scrape insert time.

```python
class RankingSweep(models.Model):
    server = FK(FourmizzzServer, CASCADE)
    minute = DateTimeField()                  # the game minute this sweep represents
    started_at / finished_at = DateTimeField(null=True on finished_at)
    n_pages_requested / n_pages_ok = IntegerField()
    hunting_field_floor = PositiveBigIntegerField(null=True)  # lowest HF on the last scanned page
    complete = BooleanField(default=False)
    class Meta:
        unique_together = ("server", "minute")
        ordering = ["minute"]
```

- `take_ranking_snapshots` (`tasks.py:268`) creates the sweep **before** fan-out with the minute it
  represents, and passes `sweep_pk` into every `take_page_ranking_snapshot.si(...)`.
- `RankingSnapshot` gains `sweep = FK(RankingSweep, CASCADE, db_index=True)` and
  `previous = FK("self", SET_NULL, null=True)` — the row its diff was computed against, already looked
  up at `tasks.py:147` and currently thrown away. Storing it removes the `-pk` ordering hazard and
  makes each row's interval exact.
- Rows carry the sweep's **intended** minute, so a late or straddling sweep is harmless, and "which
  minutes were never covered" becomes a query — the guarantee that no minute is left untracked.
- `hunting_field_floor` makes "below the scanned window" a determined fact rather than inferred from
  `last_player_ranking_snapshot is None` (which is wrong for a player who *used* to be in the window).
- `update_n_scanned_pages` (`tasks.py:186`) is already the chord callback; it must thread `sweep_pk`
  through its three recursive re-scan branches so extra pages join the same sweep, and close the sweep
  (`finished_at`, `n_pages_ok`, `complete`, `hunting_field_floor`) only in the terminal branch.
- Pre-migration rows get `sweep = NULL`; 3-day retention removes them without a backfill.

### 2. Track precision coverage so a hole is visible

Add `PlayerTarget.last_precision_scrape`, stamped on every successful scrape, and
`PrecisionSnapshot.covers_from`, set from its value *before* the update. Each snapshot then states the
exact window its diff covers; a window wider than one minute is a **detected** hole rather than an
invisible one. This is what makes defect 1 fixable and goal 2 enforceable.

### 3. Matching — ranking is the matcher, precision corroborates

Per decision: the ranking stays the sole matching source; tracked-counterpart precision data is added
as supporting detail only.

- **Match:** for the target's ranking row `R`, `target = R.<field>_diff`. Candidates are rows in
  `R.sweep`, excluding the target player, **restricted to the opposite sign** (fixes defect 5).
  Exhaustive subset enumeration (2–15 candidates), replacing the `r < 4` cap, with **ambiguity
  detection** when several distinct subsets hit the target exactly.
- **Adjacent-sweep fallback:** if the residual is non-zero, retry including sweeps `minute ± 1` and
  flag the report. The ranking cache can flip mid-sweep, splitting a pair across two sweeps.
- **Trophies keep exact-sum matching** per decision, despite the known asymmetry. The change is that a
  trophy movement that matches nothing is now *reported with its residual*, not silently dropped
  (defect 4).
- **Corroboration:** for each move in the report, if another tracked player has an exactly-cancelling
  precision diff in the same game minute, add its exact, timestamped move as a supporting line. This
  also applies to `UNTRACKABLE` reports, where it is the only information available.
- **Residual** = `target + Σ matched`, always computed and always stated. Non-zero is expected and
  legitimate — solo movement, or a counterpart outside the scanned pages — so it is worded as
  unexplained, never as an error.

### 4. One report per (player, field, interval) — persisted

The interval closed by ranking row `R` is the game minutes `(R.previous.sweep.minute, R.sweep.minute]`
(falling back to `R.previous.time` truncated to the minute when `previous.sweep` is NULL). The body is
the player's `PENDING` precision snapshots whose game minute falls inside it, so **body sum == target
by construction**; a mismatch means the precision series has a hole in the interval and the report is
flagged rather than quietly wrong.

```python
class MovementReport(models.Model):          # the proposed MatchedSnapshots
    class Status(TextChoices):
        MATCHED       # exact, unique subset
        AMBIGUOUS     # exact, several distinct subsets — best reported, flagged
        PARTIAL       # subset found, residual != 0
        UNMATCHED     # nothing found (solo movement or off-window counterpart)
        UNTRACKABLE   # player below the sweep's hunting_field_floor
        GAP           # interval contains an uncovered minute or a precision hole

    player = FK(PlayerTarget, CASCADE)
    field = CharField(choices=[("hunting_field", …), ("trophies", …)])
    interval_start_minute / interval_end_minute = DateTimeField()
    sweep = FK(RankingSweep, SET_NULL, null=True)
    target_snapshot = FK(RankingSnapshot, SET_NULL, null=True, related_name="+")
    anchor_precision_snapshot = FK(PrecisionSnapshot, CASCADE, related_name="+")
    precision_snapshots = M2M(PrecisionSnapshot, related_name="reports")
    matched_ranking_snapshots = M2M(RankingSnapshot, related_name="matched_in")
    corroborating_precision_snapshots = M2M(PrecisionSnapshot, related_name="corroborates")
    target_diff / residual = BigIntegerField()
    status = CharField(choices=Status.choices)
    created_at = DateTimeField(auto_now_add=True)
    delivered_at = DateTimeField(null=True)
    delivery_attempts = IntegerField(default=0)
    last_error = TextField(blank=True)
    class Meta:
        constraints = [UniqueConstraint(
            fields=["player", "field", "anchor_precision_snapshot"],
            name="uniq_report_per_anchor")]
```

`anchor_precision_snapshot` (the newest precision snapshot in the report) is the dedup key rather than
`target_snapshot`, because the latter is NULL for `UNTRACKABLE`/`GAP` and Postgres treats NULLs as
distinct — the constraint would not bite.

`PrecisionSnapshot.processed` is replaced by `status = PENDING | REPORTED | BASELINE` (`BASELINE` for
the first-ever snapshot of a player, today `processed=True` at `tasks.py:102`). This is what lets the
watchdog tell "deferred, retry soon" from "abandoned" — today both are `processed=False`, which is
exactly what let the `tasks.py:416` path drop batches for three days in silence.

### 5. Processing triggered by sweep completion

Replace the `*/3` `process-snapshots` beat entry. `update_n_scanned_pages` chains into
`process_sweep.si(sweep_pk)` in its terminal branch. `process_sweep`:

1. For every `RankingSnapshot` in the sweep whose `player_name` matches a tracked `PlayerTarget`,
   build the report for the interval that row closes.
2. For every tracked player with `PENDING` non-zero snapshots whose current HF is below
   `sweep.hunting_field_floor`, emit an `UNTRACKABLE` report immediately with corroboration — keeping
   their latency at ~1 min instead of waiting for the watchdog.
3. Mark the included snapshots `REPORTED`. Anything left `PENDING` is genuinely awaiting a future cache
   refresh, and the watchdog is its backstop.

One interval per report, always. The multi-interval batch that causes the bug stops existing rather
than being handled, and reports arrive within a minute instead of up to three.

### 6. Idempotent delivery

- `process_sweep` builds report rows only — one transaction per report, **no HTTP**.
- `deliver_reports` POSTs every report with `delivered_at IS NULL`, stamps `delivered_at` on 200, else
  records `last_error` and increments `delivery_attempts`. Chained after `process_sweep` for latency
  **and** on a `crontab(minute="*")` beat entry as a retry sweep. A crash between the stages costs a
  delay, never a duplicate or a drop.
- Cache `get_player_alliance` per `(server, player_name)` for the run and degrade to "no alliance link"
  on failure, so `web_agent.SessionExpired` can no longer abort a report mid-render.
- Add a timeout to `requests.post` (`utils.py:35`) and truncate `description` to 4096 chars.

### 7. Watchdog and outage recovery

`audit_pending_snapshots` (periodic): any `PrecisionSnapshot` still `PENDING` with a non-zero diff and
older than a threshold is force-closed — a report is emitted with `UNMATCHED` or `GAP` plus an explicit
annotation, then the snapshot is marked `REPORTED`. This is the invariant that makes "processed ⇔ in a
report" true by construction rather than by hope.

A gap is now a hole in `RankingSweep.minute` per server, plus any `covers_from` window wider than a
minute. On restart, snapshots whose covering sweeps exist are matched normally — the interval-driven
unit handles a backlog with no special case. Intervals containing an uncovered minute become **one
aggregated `GAP` report per player** stating the outage window, not one per minute.
`manage.py reprocess_snapshots --since <ts> [--player …] [--dry-run]` for deliberate backfill and for
verifying fixes against captured data.

### 8. Extract testable modules

`process_player_precision_snapshots` is 174 lines mixing DB access, matching, formatting and HTTP in
three nested closures — untestable, and the repo has no tests. Split into:

- `scraper/matching.py` — pure: interval computation, sign-constrained candidate filtering, exhaustive
  subset-sum with ambiguity detection, residual, corroboration pairing. No DB, no HTTP.
- `scraper/reporting.py` — build `MovementReport` rows; render a report to a Discord payload.
- `scraper/tasks.py` — thin orchestration.

Build `matching.py` **test-first** (`superpowers:test-driven-development`); the reproduced cases are
ready-made fixtures: `Samuel_Colt`/`Krasus` (two game minutes collapsed into one ranking diff),
`ipodtouch56` (two intervals in one process window — the regression), `LeZiZ`/`vivi86` (below the
window, corroboration only), plus straddling sweep, sign-mixing, ambiguity, solo movement, off-window
counterpart, and a coverage hole.

---

## Execution order

1. **Models + migration `0006`** — `RankingSweep`, `MovementReport`, `RankingSnapshot.sweep`/`previous`,
   `PrecisionSnapshot.status`/`covers_from`, `PlayerTarget.last_precision_scrape`, `Meta.ordering` on
   both snapshot models. Data migration `processed` → `status`.
2. **`matching.py`, test-first** — pure logic, no Django ORM in the tests.
3. **Sweep lifecycle** in `take_ranking_snapshots` / `take_page_ranking_snapshot` /
   `update_n_scanned_pages`, and precision coverage in `take_player_precision_snapshot`.
4. **`reporting.py` + `process_sweep`**, replacing `process_player_precision_snapshots` and
   `process_snapshots`.
5. **`deliver_reports`**, plus the `utils.py` timeout/truncation and the `get_player_alliance` cache.
6. **`audit_pending_snapshots`** and the beat rewiring in `celery.py` (drop `process-snapshots-*/3`,
   add `deliver_reports` and the watchdog).
7. **`reprocess_snapshots`** management command.
8. **`admin.py`** — `MovementReport` and `RankingSweep` admin; `processed` → `status` at
   `admin.py:139,141`.
9. **Docs** — `CLAUDE.md` section on the game-minute grid, the sweep/report models and the invariants;
   design doc committed to `docs/superpowers/specs/2026-08-10-robust-snapshot-matching-design.md`.

## Files touched

| File | Change |
|---|---|
| `tracker/scraper/models.py` | `RankingSweep`, `MovementReport`, new fields, `Meta.ordering` |
| `tracker/scraper/migrations/0006_*` | schema + `processed` → `status` data migration |
| `tracker/scraper/matching.py` | **new** — pure matching |
| `tracker/scraper/reporting.py` | **new** — report construction + Discord rendering |
| `tracker/scraper/tasks.py` | sweep lifecycle, coverage, `process_sweep`, `deliver_reports`, `audit_pending_snapshots`, tz fix at `tasks.py:492` |
| `tracker/scraper/utils.py` | POST timeout, description truncation |
| `tracker/scraper/admin.py` | new admins; `processed` → `status` |
| `tracker/tracker/celery.py` | beat rewiring |
| `tracker/scraper/management/commands/reprocess_snapshots.py` | **new** |
| `tracker/scraper/tests/` | **new** |
| `CLAUDE.md` | document the grid and the invariants |

## Verification

1. `uv run python manage.py migrate`, then `uv run python manage.py test scraper` — the fixtures in §8,
   with the `ipodtouch56` two-interval case as the named regression test.
2. `uv run flake8 tracker/` (max-line-length=120) and `uv run isort tracker/` (force_single_line).
3. Live against the local stack (`fmz_tracker_*`, server s4, 173 tracked players), ~15 min, then assert
   in psql that:
   - every `MovementReport` has `residual = 0` **or** a non-`MATCHED` status;
   - no `PrecisionSnapshot` with a non-zero diff sits `PENDING` past the watchdog threshold;
   - `RankingSweep` has exactly one row per minute per server with `complete = True` and no holes;
   - every `MovementReport` has `delivered_at IS NOT NULL`.
4. `manage.py reprocess_snapshots --since '<start of local data>' --dry-run` — confirm the
   `Samuel_Colt`/`Krasus` interval yields one report with `residual = 0`, and that `LeZiZ`/`vivi86`
   produce an `UNTRACKABLE` report now carrying the exact cancelling counterpart as corroboration.
5. Outage drill: `docker stop fmz_tracker_celery_default`, wait ~10 min, restart. Confirm one `GAP`
   report per affected player stating the outage window, no `PENDING` leftovers, and no duplicated
   Discord messages.
6. Idempotency drill: stop the Discord container, let reports build, restart it, and confirm each
   report is delivered exactly once.

## Decisions taken

| Decision | Choice |
|---|---|
| Scope | Full design |
| Trophies | Keep exact-sum matching; unmatched now reported with residual instead of dropped |
| Precision↔precision | Corroboration only — the ranking stays the sole matcher |
| Coverage | Record intent (sweep per minute, `covers_from`), detect holes, flag as `GAP` |
| Processing trigger | On sweep completion, replacing the `*/3` timer |
| `processed` | Replaced by `status = PENDING \| REPORTED \| BASELINE` |

---

## As built

### Changes made during implementation

- **`PARTIAL` was given a distinct, reachable meaning.** As planned it would have been unreachable,
  since the matcher only ever returns exact coalitions. It now means "a coalition was found but the
  timestamped body does not sum to the target", i.e. a precision scrape was missed inside the interval,
  so the timings shown do not fully account for the movement.
- **The untrackable scan was rewritten for cost.** As first written it queried every tracked player's
  latest snapshot on every sweep — 173 queries per minute, and 714 000 over a three-day backfill. It
  now starts from the snapshots that are actually pending, which is one query.
- **`MovementReport.note`** was added (not in the plan) to carry the human-readable reason a report is
  not a clean match, so the status enum stays machine-readable and the Discord text stays explanatory.
- **`.flake8` gained `per-file-ignores`** for migrations. Django's generator packs `choices` lists onto
  single long lines; `0001_initial.py` already violated the limit for the same reason.
- **`docker/django/entrypoint.sh`** had the same naive-`datetime.now()`-against-tz-aware-column bug as
  `clean_old_snapshots`, and was fixed alongside it.
- **The double-report guard in `_pending_body` is redundant today.** Mutation testing showed removing
  it breaks no test, and no reachable path was found where the `status=PENDING` filter and the
  per-anchor uniqueness constraint do not already prevent a second report. Kept as defence in depth
  because the failure it guards against is silent, and annotated as such.

### Verification performed

Tests: 68 (`uv run python manage.py test scraper`) — 37 pure matching, 31 ORM-level reporting.

The suite was **mutation-tested** to prove it has teeth. Reintroducing each defect makes it fail:

| Defect reintroduced | Result |
|---|---|
| Interval ignores the previous ranking row (the original bug) | 3 failures |
| Opposite-sign constraint dropped | 2 failures |
| Watchdog stops settling snapshot status | 1 failure |
| Double-report guard removed | no failure — see above |

Migration `0006` was applied to a **clone of 438 real precision snapshots**: 173 → `baseline`,
262 → `reported`, 3 → `pending`, and a forward → reverse → forward round trip was lossless.

The whole pipeline was then **replayed over three days of real captured data** (4 133 sweeps,
12 717 ranking rows, 265 movements) in a throwaway database, producing 266 reports:

| Status | Count |
|---|---|
| `unmatched` | 123 |
| `matched` | 97 |
| `untrackable` | 36 |
| `ambiguous` | 7 |
| `partial` | 3 |

All five invariants held with zero violations: matched reports have `residual = 0`; matched reports
balance (`target + Σ matched == 0`); every report body sums to its target; no movement was left
`pending`; no movement was reported twice for the same field.

Spot checks against the cases that motivated the work:

- `Samuel_Colt +918 658 315` and `Krasus −918 658 315` at 14:48 — both `matched`, `residual 0`, from a
  single ranking refresh covering two game minutes.
- `LeZiZ +200` at 12:25 and `+820` at 12:26 — now **two separate reports**, each carrying `vivi86`'s
  exactly-cancelling movement as corroboration. This is the reported bug's shape: the old pipeline
  batched both into one message. 82 of 266 reports carry corroboration.
- `Krasus +295 665 000` at 09:49 — `unmatched` with the full residual stated, the off-window
  counterpart case, rather than a silently wrong match.

Caveats on that replay: sweeps had to be reconstructed for historical rows (which carry no `sweep`),
using each row's own minute and assuming the sweep ran every minute — true per the worker logs. The
`hunting_field_floor` was stood in with the lowest hunting field ever observed, so the `untrackable`
count is approximate, and no `GAP` reports arose because every minute was reconstructed as covered.

### Not yet verified

The live drills in the plan — running the rebuilt stack for ~15 minutes, the outage drill, and the
idempotency drill — have **not** been run. Rebuilding the running containers was blocked by a
permission prompt, so `deliver_reports` has never actually POSTed to the Discord bot, and the
end-to-end path through `take_ranking_snapshots` → `process_sweep` → Discord is unexercised outside
the test suite.
