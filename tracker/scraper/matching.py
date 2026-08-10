"""Pure rules for correlating a tracked player's movement with its counterparts.

No Django, no HTTP, no database: everything operates on plain :class:`Move` values so the rules can be
tested directly. Reading snapshots and writing reports is ``reporting.py``'s job.

Three domain facts drive the design:

* The game resolves movements once per minute, so the game minute — not a scrape timestamp — is the
  key everything hangs off.
* The ranking page is a cached view refreshing at unpredictable intervals, so one ranking diff can
  aggregate several game minutes. Each ranking row therefore closes an *interval*, and one report
  covers exactly one interval. Batching several intervals together and resolving only the newest is
  the bug this module exists to make impossible.
* Hunting field is normally conserved between an attacker and a defender, but solo movements exist.
  A leftover residual is therefore an ordinary outcome to be reported, never an error to be hidden.
"""

import datetime
import itertools
from collections import defaultdict
from dataclasses import dataclass
from typing import Any
from typing import Dict
from typing import Iterable
from typing import List
from typing import Optional
from typing import Sequence
from typing import Tuple

# A sweep normally holds 2-15 non-zero rows, but a page-count expansion produced 110 once. Cap the
# pool so the combinatorics stay bounded well inside CELERY_TASK_TIME_LIMIT, and report when the cap
# bites rather than letting a truncated search look exhaustive.
MAX_CANDIDATES = 24

# C(24, 6) is 134_596 sum checks worst case, which is fast. Larger coalitions are rare enough that
# reporting an unexplained residual beats spending minutes proving one exists.
MAX_SUBSET_SIZE = 6


@dataclass(frozen=True)
class Move:
    """One observed change in a tracked quantity.

    ``key`` is opaque to this module — a primary key in production, anything hashable in tests.
    ``subject`` is the player the move belongs to; it is what stops a player being matched against
    themselves when they appear twice in one sweep.
    """

    key: Any
    subject: str
    diff: int
    minute: Optional[datetime.datetime] = None


@dataclass(frozen=True)
class Interval:
    """Game minutes ``(start, end]`` — start exclusive, end inclusive.

    ``start`` is ``None`` for the very first interval, which then reaches back indefinitely.
    """

    start: Optional[datetime.datetime]
    end: datetime.datetime

    def contains(self, minute: Optional[datetime.datetime]) -> bool:
        if minute is None:
            return False
        if self.start is not None and minute <= self.start:
            return False
        return minute <= self.end


@dataclass(frozen=True)
class MatchOutcome:
    """What a search found, including what it could not do.

    ``residual`` is the part of the target no counterpart explains. ``truncated`` and
    ``hit_subset_size_cap`` exist so a bounded search never reads as an exhaustive one.
    """

    matched: Tuple[Move, ...]
    residual: int
    ambiguous: bool = False
    truncated: bool = False
    hit_subset_size_cap: bool = False
    considered: int = 0


def game_minute(
    when: Optional[datetime.datetime],
) -> Optional[datetime.datetime]:
    """Truncate a scrape timestamp to the minute the game resolved the movement in."""
    if when is None:
        return None
    return when.replace(second=0, microsecond=0)


def intervals_for(
    rows: Iterable[Move],
    initial_start: Optional[datetime.datetime] = None,
) -> List[Tuple[Move, Interval]]:
    """Pair each ranking row with the interval its diff covers.

    Row *n* covers everything after row *n-1* up to and including its own minute. ``initial_start``
    carries in the minute of the row preceding this batch, which in production comes from
    ``RankingSnapshot.previous`` and is usually outside the batch.
    """
    ordered = sorted(
        (row for row in rows if row.minute is not None),
        key=lambda row: (game_minute(row.minute), str(row.key)),
    )

    pairs = []
    start = initial_start
    for row in ordered:
        end = game_minute(row.minute)
        pairs.append((row, Interval(start=start, end=end)))
        start = end
    return pairs


def moves_in_interval(
    moves: Iterable[Move], interval: Interval
) -> Tuple[Move, ...]:
    """The moves whose game minute falls inside ``interval``, oldest first.

    Because the interval is bounded by the ranking rows either side of it, the diffs of the moves it
    returns sum to the closing row's diff — the invariant that makes a report's body and its target
    describe the same span of time.
    """
    inside = [move for move in moves if interval.contains(game_minute(move.minute))]
    return tuple(sorted(inside, key=lambda move: (game_minute(move.minute), str(move.key))))


def find_matches(
    target_diff: int,
    candidates: Sequence[Move],
    exclude_subject: Optional[str] = None,
    max_subset_size: int = MAX_SUBSET_SIZE,
    max_candidates: int = MAX_CANDIDATES,
) -> MatchOutcome:
    """Find the counterparts that cancel ``target_diff``.

    Candidates are restricted to the opposite sign, because a counterpart loses what the target gains;
    mixing signs let ``(+50, -79)`` "explain" a ``+29`` target. The smallest coalition wins, and when
    more than one coalition of that size fits, the outcome is flagged ambiguous rather than silently
    picking whichever the iteration order surfaced first.
    """
    if target_diff == 0:
        return MatchOutcome(matched=(), residual=0)

    pool = [
        candidate
        for candidate in candidates
        if candidate.diff != 0
        and (candidate.diff < 0) == (target_diff > 0)
        and candidate.subject != exclude_subject
    ]
    # Deterministic order, largest magnitude first: a stable ordering makes the chosen coalition
    # reproducible, and the biggest movers are the ones worth keeping when the pool is truncated.
    pool.sort(key=lambda move: (-abs(move.diff), move.subject, str(move.key)))

    truncated = len(pool) > max_candidates
    if truncated:
        pool = pool[:max_candidates]

    wanted = -target_diff
    reachable = min(max_subset_size, len(pool))
    for size in range(1, reachable + 1):
        hits: List[Tuple[Move, ...]] = []
        for combo in itertools.combinations(pool, size):
            if len({move.subject for move in combo}) != size:
                # One player cannot be two counterparts; they appear twice only because the ranking
                # shifted them across a page boundary mid-sweep.
                continue
            if sum(move.diff for move in combo) == wanted:
                hits.append(combo)
                if len(hits) > 1:
                    break
        if hits:
            return MatchOutcome(
                matched=hits[0],
                residual=0,
                ambiguous=len(hits) > 1,
                truncated=truncated,
                considered=len(pool),
            )

    return MatchOutcome(
        matched=(),
        residual=target_diff,
        truncated=truncated,
        hit_subset_size_cap=len(pool) > max_subset_size,
        considered=len(pool),
    )


def residual_of(target_diff: int, matched: Iterable[Move]) -> int:
    """What the matched counterparts leave unexplained."""
    return target_diff + sum(move.diff for move in matched)


def corroborations(
    body_moves: Iterable[Move], other_moves: Iterable[Move]
) -> Dict[Any, Tuple[Move, ...]]:
    """Exactly-cancelling moves by other tracked players in the same game minute.

    Supporting detail only — the ranking stays the matcher. This is the sole information available for
    players sitting below the scanned ranking pages, whose movements the ranking can never explain.
    """
    by_minute = defaultdict(list)
    for move in other_moves:
        minute = game_minute(move.minute)
        if move.diff != 0 and minute is not None:
            by_minute[minute].append(move)

    found: Dict[Any, Tuple[Move, ...]] = {}
    for body_move in body_moves:
        minute = game_minute(body_move.minute)
        if body_move.diff == 0 or minute is None:
            continue
        hits = [
            move
            for move in by_minute.get(minute, ())
            if move.diff == -body_move.diff and move.subject != body_move.subject
        ]
        if hits:
            found[body_move.key] = tuple(
                sorted(hits, key=lambda move: (move.subject, str(move.key)))
            )
    return found
