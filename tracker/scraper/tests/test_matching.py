"""Tests for the pure matching layer.

Deliberately free of Django models: everything here is plain data, so the matching rules can be
exercised without a database. The fixtures are real cases pulled from the tracker's own Postgres.
"""

import datetime
import unittest

from scraper.matching import MAX_CANDIDATES
from scraper.matching import MAX_SUBSET_SIZE
from scraper.matching import Move
from scraper.matching import corroborations
from scraper.matching import find_matches
from scraper.matching import game_minute
from scraper.matching import intervals_for
from scraper.matching import moves_in_interval


def at(hour, minute, second=0, microsecond=0):
    return datetime.datetime(
        2026, 8, 10, hour, minute, second, microsecond, tzinfo=datetime.timezone.utc
    )


def move(key, subject, diff, minute=None):
    return Move(key=key, subject=subject, diff=diff, minute=minute)


class GameMinuteTests(unittest.TestCase):
    """The game resolves movements once per minute, so the minute is the pipeline's key."""

    def test_truncates_seconds_and_microseconds(self):
        self.assertEqual(game_minute(at(14, 46, 4, 155838)), at(14, 46))

    def test_moves_late_and_early_in_a_minute_share_a_key(self):
        # A move scraped at 14:46:04 and one scraped at 14:46:54 were both resolved at 14:46:00.
        self.assertEqual(game_minute(at(14, 46, 4)), game_minute(at(14, 46, 54)))

    def test_passing_a_minute_through_is_idempotent(self):
        self.assertEqual(game_minute(at(14, 46)), at(14, 46))

    def test_none_stays_none(self):
        self.assertIsNone(game_minute(None))


class IntervalTests(unittest.TestCase):
    def test_first_row_has_an_open_start(self):
        rows = [move("r1", "ipodtouch56", 36538, at(8, 9))]
        (_, interval), = intervals_for(rows)
        self.assertIsNone(interval.start)
        self.assertEqual(interval.end, at(8, 9))

    def test_each_row_starts_where_the_previous_one_ended(self):
        rows = [
            move("r1", "ipodtouch56", 36538, at(8, 9)),
            move("r2", "ipodtouch56", 29231, at(8, 10)),
        ]
        pairs = intervals_for(rows)
        self.assertEqual([p[1].start for p in pairs], [None, at(8, 9)])
        self.assertEqual([p[1].end for p in pairs], [at(8, 9), at(8, 10)])

    def test_rows_are_ordered_by_minute_regardless_of_input_order(self):
        rows = [
            move("r2", "x", 5, at(8, 10)),
            move("r1", "x", 3, at(8, 9)),
        ]
        pairs = intervals_for(rows)
        self.assertEqual([p[0].key for p in pairs], ["r1", "r2"])

    def test_ipodtouch56_two_refreshes_yield_two_intervals(self):
        """The reported bug: both intervals must survive as separate units of work.

        The old pipeline batched every unprocessed snapshot for a player and resolved it against only
        the newest ranking row, so the +36 538 interval was silently dropped.
        """
        rows = [
            move("r1", "ipodtouch56", 36538, at(8, 9)),
            move("r2", "ipodtouch56", 29231, at(8, 10)),
        ]
        self.assertEqual(len(intervals_for(rows)), 2)

    def test_start_is_exclusive_and_end_inclusive(self):
        rows = [move("r1", "x", 1, at(8, 9)), move("r2", "x", 1, at(8, 12))]
        (_, first), (_, second) = intervals_for(rows)
        self.assertTrue(first.contains(at(8, 9)))
        self.assertFalse(second.contains(at(8, 9)))
        self.assertTrue(second.contains(at(8, 10)))
        self.assertTrue(second.contains(at(8, 12)))
        self.assertFalse(second.contains(at(8, 13)))

    def test_open_start_contains_anything_up_to_the_end(self):
        rows = [move("r1", "x", 1, at(8, 9))]
        (_, interval), = intervals_for(rows)
        self.assertTrue(interval.contains(at(1, 0)))
        self.assertFalse(interval.contains(at(8, 10)))


class MovesInIntervalTests(unittest.TestCase):
    def test_selects_only_the_minutes_inside(self):
        body = [
            move("p1", "ipodtouch56", 36538, at(8, 9)),
            move("p2", "ipodtouch56", 29231, at(8, 10)),
        ]
        rows = [
            move("r1", "ipodtouch56", 36538, at(8, 9)),
            move("r2", "ipodtouch56", 29231, at(8, 10)),
        ]
        (_, first), (_, second) = intervals_for(rows)
        self.assertEqual([m.key for m in moves_in_interval(body, first)], ["p1"])
        self.assertEqual([m.key for m in moves_in_interval(body, second)], ["p2"])

    def test_samuel_colt_two_game_minutes_collapse_into_one_ranking_diff(self):
        """The ranking is a cached view; one refresh can cover several game minutes.

        Verified in the tracker's DB: precision saw +296 323 519 at 14:46 and +622 334 796 at 14:47,
        and the ranking reported a single +918 658 315 once it refreshed at 14:48.
        """
        body = [
            move("p1", "Samuel_Colt", 296323519, at(14, 46)),
            move("p2", "Samuel_Colt", 622334796, at(14, 47)),
        ]
        rows = [
            move("r0", "Samuel_Colt", 1, at(14, 45)),
            move("r1", "Samuel_Colt", 918658315, at(14, 48)),
        ]
        _, interval = intervals_for(rows)[1]
        inside = moves_in_interval(body, interval)
        self.assertEqual([m.key for m in inside], ["p1", "p2"])
        # Body sum equals the ranking target by construction — this is the invariant the whole
        # design rests on.
        self.assertEqual(sum(m.diff for m in inside), 918658315)

    def test_ignores_moves_without_a_minute(self):
        rows = [move("r1", "x", 1, at(8, 9))]
        (_, interval), = intervals_for(rows)
        self.assertEqual(moves_in_interval([move("p1", "x", 1, None)], interval), ())

    def test_orders_by_minute(self):
        rows = [move("r1", "x", 1, at(8, 12))]
        (_, interval), = intervals_for(rows)
        body = [move("p2", "x", 1, at(8, 11)), move("p1", "x", 1, at(8, 10))]
        self.assertEqual([m.key for m in moves_in_interval(body, interval)], ["p1", "p2"])


class FindMatchesTests(unittest.TestCase):
    def test_single_exact_counterpart(self):
        outcome = find_matches(29231, [move("c1", "Paddy", -29231)])
        self.assertEqual([m.key for m in outcome.matched], ["c1"])
        self.assertEqual(outcome.residual, 0)
        self.assertFalse(outcome.ambiguous)

    def test_krasus_mirrors_samuel_colt(self):
        outcome = find_matches(918658315, [move("c1", "Krasus", -918658315)])
        self.assertEqual(outcome.residual, 0)

    def test_ignores_candidates_of_the_same_sign_as_the_target(self):
        """Regression for sign-mixing: (+50, -79) sums to -29 and used to 'explain' a +29 target."""
        outcome = find_matches(29, [move("c1", "A", 50), move("c2", "B", -79)])
        self.assertEqual(outcome.matched, ())
        self.assertEqual(outcome.residual, 29)

    def test_combines_several_counterparts(self):
        candidates = [
            move("c1", "A", -20000),
            move("c2", "B", -9231),
            move("c3", "C", -5),
        ]
        outcome = find_matches(29231, candidates)
        self.assertEqual(sorted(m.key for m in outcome.matched), ["c1", "c2"])
        self.assertEqual(outcome.residual, 0)

    def test_prefers_the_smallest_subset(self):
        candidates = [
            move("c1", "A", -100),
            move("c2", "B", -60),
            move("c3", "C", -40),
        ]
        outcome = find_matches(100, candidates)
        self.assertEqual([m.key for m in outcome.matched], ["c1"])

    def test_flags_ambiguity_when_two_subsets_fit(self):
        candidates = [move("c1", "A", -100), move("c2", "B", -100)]
        outcome = find_matches(100, candidates)
        self.assertTrue(outcome.ambiguous)
        self.assertEqual(outcome.residual, 0)
        self.assertEqual(len(outcome.matched), 1)

    def test_is_deterministic_across_input_orderings(self):
        a = [move("c1", "A", -100), move("c2", "B", -60), move("c3", "C", -40)]
        self.assertEqual(
            [m.key for m in find_matches(100, a).matched],
            [m.key for m in find_matches(100, list(reversed(a))).matched],
        )

    def test_never_uses_the_same_subject_twice(self):
        """A player straddling a page boundary can appear twice in one sweep."""
        candidates = [move("c1", "A", -50), move("c2", "A", -50)]
        outcome = find_matches(100, candidates)
        self.assertEqual(outcome.matched, ())
        self.assertEqual(outcome.residual, 100)

    def test_solo_movement_leaves_the_whole_target_unexplained(self):
        """Hunting field can change with no counterpart at all; that is legitimate, not an error."""
        outcome = find_matches(5000, [])
        self.assertEqual(outcome.matched, ())
        self.assertEqual(outcome.residual, 5000)
        self.assertFalse(outcome.ambiguous)

    def test_off_window_counterpart_leaves_a_residual(self):
        outcome = find_matches(100, [move("c1", "A", -30)])
        self.assertEqual(outcome.matched, ())
        self.assertEqual(outcome.residual, 100)

    def test_zero_target_matches_nothing(self):
        outcome = find_matches(0, [move("c1", "A", -30)])
        self.assertEqual(outcome.matched, ())
        self.assertEqual(outcome.residual, 0)

    def test_negative_target_matches_positive_counterpart(self):
        outcome = find_matches(-918658315, [move("c1", "Samuel_Colt", 918658315)])
        self.assertEqual(outcome.residual, 0)

    def test_reports_the_subset_size_cap_instead_of_hiding_it(self):
        candidates = [move(f"c{i}", f"P{i}", -1) for i in range(MAX_SUBSET_SIZE + 2)]
        outcome = find_matches(MAX_SUBSET_SIZE + 2, candidates)
        self.assertEqual(outcome.matched, ())
        self.assertTrue(outcome.hit_subset_size_cap)

    def test_reports_candidate_truncation_instead_of_hiding_it(self):
        candidates = [move(f"c{i}", f"P{i}", -(i + 1)) for i in range(MAX_CANDIDATES + 5)]
        outcome = find_matches(10**9, candidates)
        self.assertTrue(outcome.truncated)
        self.assertEqual(outcome.considered, MAX_CANDIDATES)

    def test_keeps_the_largest_candidates_when_truncating(self):
        candidates = [move(f"c{i}", f"P{i}", -(i + 1)) for i in range(MAX_CANDIDATES + 5)]
        # The largest magnitude candidate is the last one generated; it must survive truncation.
        biggest = -(MAX_CANDIDATES + 5)
        outcome = find_matches(-biggest, candidates)
        self.assertEqual(outcome.residual, 0)
        self.assertFalse(outcome.ambiguous)

    def test_ignores_zero_diff_candidates(self):
        outcome = find_matches(100, [move("c1", "A", 0), move("c2", "B", -100)])
        self.assertEqual([m.key for m in outcome.matched], ["c2"])
        self.assertEqual(outcome.considered, 1)

    def test_excludes_a_named_subject(self):
        """The target must never be matched against itself."""
        candidates = [move("c1", "ipodtouch56", -100), move("c2", "Paddy", -100)]
        outcome = find_matches(100, candidates, exclude_subject="ipodtouch56")
        self.assertEqual([m.key for m in outcome.matched], ["c2"])


class CorroborationTests(unittest.TestCase):
    def test_lezi_z_and_vivi86_cancel_within_the_game_minute(self):
        """Both are tracked but sit below the scanned ranking pages (HF ~8 000 vs a ~13 100 floor).

        The ranking can never explain their moves, so precision-side corroboration is the only
        information available for them.
        """
        body = [
            move("p1", "LeZiZ", 200, at(12, 25)),
            move("p2", "LeZiZ", 820, at(12, 26)),
        ]
        others = [
            move("q1", "vivi86", -200, at(12, 25)),
            move("q2", "vivi86", -820, at(12, 26)),
        ]
        found = corroborations(body, others)
        self.assertEqual([m.key for m in found["p1"]], ["q1"])
        self.assertEqual([m.key for m in found["p2"]], ["q2"])

    def test_requires_the_same_game_minute(self):
        body = [move("p1", "LeZiZ", 200, at(12, 25))]
        others = [move("q1", "vivi86", -200, at(12, 26))]
        self.assertEqual(corroborations(body, others), {})

    def test_requires_an_exact_cancellation(self):
        body = [move("p1", "LeZiZ", 200, at(12, 25))]
        others = [move("q1", "vivi86", -199, at(12, 25))]
        self.assertEqual(corroborations(body, others), {})

    def test_never_corroborates_a_player_with_themselves(self):
        body = [move("p1", "LeZiZ", 200, at(12, 25))]
        others = [move("p1", "LeZiZ", 200, at(12, 25))]
        self.assertEqual(corroborations(body, others), {})

    def test_reports_every_candidate_when_several_cancel(self):
        body = [move("p1", "A", 100, at(12, 25))]
        others = [
            move("q1", "B", -100, at(12, 25)),
            move("q2", "C", -100, at(12, 25)),
        ]
        self.assertEqual(sorted(m.key for m in corroborations(body, others)["p1"]), ["q1", "q2"])

    def test_ignores_zero_diff_moves(self):
        body = [move("p1", "A", 0, at(12, 25))]
        others = [move("q1", "B", 0, at(12, 25))]
        self.assertEqual(corroborations(body, others), {})


if __name__ == "__main__":
    unittest.main()
