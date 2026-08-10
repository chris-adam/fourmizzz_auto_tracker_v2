"""Integration tests for report building.

These exercise the real ORM, because the defects being guarded against were all about which rows get
selected: the interval a report covers, whether a snapshot can be reported twice, and whether one is
ever left behind. The fixtures are the cases reproduced from the tracker's own database.
"""

import datetime
from unittest import mock

from django.test import TestCase
from scraper.models import FourmizzzServer
from scraper.models import MovementReport
from scraper.models import PlayerTarget
from scraper.models import PrecisionSnapshot
from scraper.models import RankingSnapshot
from scraper.models import RankingSweep
from scraper.reporting import build_reports_for_sweep
from scraper.reporting import close_abandoned_snapshots
from scraper.reporting import render_report

HUNTING_FIELD = MovementReport.Field.HUNTING_FIELD


def at(hour, minute, second=0):
    return datetime.datetime(
        2026, 8, 10, hour, minute, second, tzinfo=datetime.timezone.utc
    )


class ReportingTestCase(TestCase):
    """Shared fixture helpers. Times are forced past auto_now_add so scenarios can be replayed."""

    def setUp(self):
        self.server = FourmizzzServer.objects.create(name="s4", username="tracker")
        patcher = mock.patch("scraper.reporting.get_player_alliance", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def player(self, name):
        return PlayerTarget.objects.create(server=self.server, name=name)

    def sweep(self, minute, floor=1000, complete=True, pages=1):
        return RankingSweep.objects.create(
            server=self.server,
            minute=minute,
            finished_at=minute,
            n_pages_requested=pages,
            n_pages_ok=pages if complete else 0,
            hunting_field_floor=floor,
            complete=complete,
        )

    def precision(
        self,
        player,
        hunting_field,
        hunting_field_diff,
        when,
        trophies=0,
        trophies_diff=0,
        status=PrecisionSnapshot.Status.PENDING,
        covers_from=None,
    ):
        snapshot = PrecisionSnapshot.objects.create(
            player=player,
            hunting_field=hunting_field,
            hunting_field_diff=hunting_field_diff,
            trophies=trophies,
            trophies_diff=trophies_diff,
            status=status,
            covers_from=covers_from,
        )
        PrecisionSnapshot.objects.filter(pk=snapshot.pk).update(time=when)
        snapshot.refresh_from_db()
        return snapshot

    def ranking(
        self,
        sweep,
        player_name,
        hunting_field,
        hunting_field_diff=0,
        previous=None,
        trophies=0,
        trophies_diff=0,
    ):
        row = RankingSnapshot.objects.create(
            server=self.server,
            sweep=sweep,
            previous=previous,
            player_name=player_name,
            hunting_field=hunting_field,
            hunting_field_diff=hunting_field_diff,
            trophies=trophies,
            trophies_diff=trophies_diff,
        )
        RankingSnapshot.objects.filter(pk=row.pk).update(time=sweep.minute)
        row.refresh_from_db()
        return row

    def assertConserved(self, report):
        """A matched report must balance: the target and its counterparts cancel out."""
        matched = sum(
            getattr(row, f"{report.field}_diff")
            for row in report.matched_ranking_snapshots.all()
        )
        self.assertEqual(
            report.target_diff + matched,
            0,
            f"{report} does not balance: target {report.target_diff}, matched {matched}",
        )

    def assertBodyExplainsTarget(self, report):
        """The timestamped moves shown must account for exactly the diff being explained."""
        body = sum(
            getattr(snapshot, f"{report.field}_diff")
            for snapshot in report.precision_snapshots.all()
        )
        self.assertEqual(body, report.target_diff, f"{report} body does not match target")


class TwoIntervalsInOneWindowTests(ReportingTestCase):
    """The reported bug: two ranking refreshes inside one processing window.

    The old pipeline batched both of the target's movements into one message but resolved them against
    only the newest ranking row, so the earlier counterpart was silently dropped and the reported sums
    did not balance.
    """

    def setUp(self):
        super().setUp()
        self.target = self.player("ipodtouch56")
        self.paddy = self.player("Paddy")
        self.zorg = self.player("Zorg")

        self.sweep_before = self.sweep(at(8, 8))
        self.sweep_first = self.sweep(at(8, 9))
        self.sweep_second = self.sweep(at(8, 10))

        self.baseline = self.ranking(self.sweep_before, "ipodtouch56", 205783)
        self.first_row = self.ranking(
            self.sweep_first, "ipodtouch56", 242321, 36538, previous=self.baseline
        )
        self.ranking(self.sweep_first, "Zorg", 500000, -36538)
        self.second_row = self.ranking(
            self.sweep_second, "ipodtouch56", 271552, 29231, previous=self.first_row
        )
        self.ranking(self.sweep_second, "Paddy", 116925, -29231)

        self.precision(self.target, 242321, 36538, at(8, 9, 4))
        self.precision(self.target, 271552, 29231, at(8, 10, 4))

    def test_each_refresh_produces_its_own_report(self):
        build_reports_for_sweep(self.sweep_first)
        build_reports_for_sweep(self.sweep_second)

        reports = MovementReport.objects.filter(
            player=self.target, field=HUNTING_FIELD
        ).order_by("interval_end_minute")
        self.assertEqual(
            [report.target_diff for report in reports], [36538, 29231]
        )

    def test_both_reports_balance(self):
        build_reports_for_sweep(self.sweep_first)
        build_reports_for_sweep(self.sweep_second)

        reports = MovementReport.objects.filter(player=self.target, field=HUNTING_FIELD)
        self.assertEqual(len(reports), 2)
        for report in reports:
            self.assertEqual(report.status, MovementReport.Status.MATCHED)
            self.assertEqual(report.residual, 0)
            self.assertConserved(report)
            self.assertBodyExplainsTarget(report)

    def test_the_earlier_counterpart_is_not_dropped(self):
        build_reports_for_sweep(self.sweep_first)
        build_reports_for_sweep(self.sweep_second)

        by_target = {
            report.target_diff: report
            for report in MovementReport.objects.filter(
                player=self.target, field=HUNTING_FIELD
            )
        }
        self.assertEqual(
            [row.player_name for row in by_target[36538].matched_ranking_snapshots.all()],
            ["Zorg"],
        )
        self.assertEqual(
            [row.player_name for row in by_target[29231].matched_ranking_snapshots.all()],
            ["Paddy"],
        )

    def test_each_movement_appears_in_exactly_one_report(self):
        build_reports_for_sweep(self.sweep_first)
        build_reports_for_sweep(self.sweep_second)

        for snapshot in PrecisionSnapshot.objects.filter(player=self.target):
            self.assertEqual(snapshot.reports.filter(field=HUNTING_FIELD).count(), 1)

    def test_every_movement_reaches_a_terminal_state(self):
        build_reports_for_sweep(self.sweep_first)
        build_reports_for_sweep(self.sweep_second)

        self.assertFalse(
            PrecisionSnapshot.objects.filter(
                player=self.target, status=PrecisionSnapshot.Status.PENDING
            ).exists()
        )

    def test_rebuilding_a_sweep_does_not_duplicate_reports(self):
        build_reports_for_sweep(self.sweep_first)
        build_reports_for_sweep(self.sweep_second)
        before = MovementReport.objects.count()

        build_reports_for_sweep(self.sweep_first)
        build_reports_for_sweep(self.sweep_second)

        self.assertEqual(MovementReport.objects.count(), before)

    def test_the_message_states_both_sides(self):
        build_reports_for_sweep(self.sweep_first)
        report = MovementReport.objects.get(player=self.target, target_diff=36538)

        payload = render_report(report)
        self.assertIn("Mouvements de la cible:", payload["description"])
        self.assertIn("+36 538", payload["description"])
        self.assertIn("Zorg", payload["description"])
        self.assertNotIn("Reste inexpliqué", payload["description"])
        self.assertEqual(payload["title"], "Mouvement de Tdc")


class CollapsedRefreshTests(ReportingTestCase):
    """One ranking refresh covering several game minutes — the common, benign case.

    Verified in the tracker's database: precision saw +296 323 519 at 14:46 and +622 334 796 at 14:47,
    and the ranking reported a single +918 658 315 once its cache refreshed at 14:48.
    """

    def setUp(self):
        super().setUp()
        self.gainer = self.player("Samuel_Colt")
        self.loser = self.player("Krasus")

        self.sweep_before = self.sweep(at(14, 45))
        for minute in (at(14, 46), at(14, 47)):
            self.sweep(minute)
        self.sweep_after = self.sweep(at(14, 48))

        gainer_baseline = self.ranking(self.sweep_before, "Samuel_Colt", 629479713)
        loser_baseline = self.ranking(self.sweep_before, "Krasus", 1481617599)
        self.ranking(
            self.sweep_after,
            "Samuel_Colt",
            1548138028,
            918658315,
            previous=gainer_baseline,
        )
        self.ranking(
            self.sweep_after, "Krasus", 562959284, -918658315, previous=loser_baseline
        )

        self.precision(self.gainer, 925803232, 296323519, at(14, 46, 4))
        self.precision(self.gainer, 1548138028, 622334796, at(14, 47, 6))
        self.precision(self.loser, 1185294080, -296323519, at(14, 46, 4))
        self.precision(self.loser, 562959284, -622334796, at(14, 47, 6))

    def test_one_report_covers_both_game_minutes(self):
        build_reports_for_sweep(self.sweep_after)

        report = MovementReport.objects.get(player=self.gainer, field=HUNTING_FIELD)
        self.assertEqual(report.precision_snapshots.count(), 2)
        self.assertEqual(report.target_diff, 918658315)
        self.assertBodyExplainsTarget(report)

    def test_both_sides_are_matched_and_balance(self):
        build_reports_for_sweep(self.sweep_after)

        for report in MovementReport.objects.filter(field=HUNTING_FIELD):
            self.assertEqual(report.status, MovementReport.Status.MATCHED)
            self.assertEqual(report.residual, 0)
            self.assertConserved(report)

    def test_the_message_keeps_the_exact_timestamps(self):
        build_reports_for_sweep(self.sweep_after)
        report = MovementReport.objects.get(player=self.gainer, field=HUNTING_FIELD)

        description = render_report(report)["description"]
        self.assertIn("+296 323 519", description)
        self.assertIn("+622 334 796", description)
        self.assertIn("Krasus", description)


class BelowTheRankingWindowTests(ReportingTestCase):
    """Players under the deepest scanned page.

    ``LeZiZ`` and ``vivi86`` sit around 8 000 hunting field against a page-100 floor of ~13 100, so the
    ranking can never explain them. Their exact counterpart is nonetheless visible in precision data.
    """

    def setUp(self):
        super().setUp()
        self.gainer = self.player("LeZiZ")
        self.loser = self.player("vivi86")
        self.current_sweep = self.sweep(at(12, 26), floor=13106)

        self.precision(self.gainer, 8854, 820, at(12, 26, 4))
        self.precision(self.loser, 3282, -820, at(12, 26, 4))

    def test_they_are_reported_rather_than_left_pending(self):
        build_reports_for_sweep(self.current_sweep)

        report = MovementReport.objects.get(player=self.gainer, field=HUNTING_FIELD)
        self.assertEqual(report.status, MovementReport.Status.UNTRACKABLE)
        self.assertFalse(
            PrecisionSnapshot.objects.filter(
                status=PrecisionSnapshot.Status.PENDING
            ).exists()
        )

    def test_the_exact_counterpart_is_attached_as_corroboration(self):
        build_reports_for_sweep(self.current_sweep)

        report = MovementReport.objects.get(player=self.gainer, field=HUNTING_FIELD)
        self.assertEqual(
            [
                snapshot.player.name
                for snapshot in report.corroborating_precision_snapshots.all()
            ],
            ["vivi86"],
        )

    def test_the_message_shows_the_counterpart_and_the_reason(self):
        build_reports_for_sweep(self.current_sweep)
        report = MovementReport.objects.get(player=self.gainer, field=HUNTING_FIELD)

        description = render_report(report)["description"]
        self.assertIn("Confirmé par les cibles suivies:", description)
        self.assertIn("vivi86", description)
        self.assertIn("Tdc trop faible", description)


class CoverageGapTests(ReportingTestCase):
    """An interval containing minutes no complete sweep covered."""

    def setUp(self):
        super().setUp()
        self.target = self.player("golgotha")
        self.sweep_before = self.sweep(at(10, 0))
        # 10:01 to 10:04 were never swept: the tracker was down.
        self.sweep_after = self.sweep(at(10, 5))

        baseline = self.ranking(self.sweep_before, "golgotha", 9000000)
        self.ranking(
            self.sweep_after, "golgotha", 6387034, -2612966, previous=baseline
        )
        self.ranking(self.sweep_after, "someone", 3000000, 2612966)

        self.precision(self.target, 6387034, -2612966, at(10, 3, 4))

    def test_the_report_is_flagged_rather_than_matched(self):
        build_reports_for_sweep(self.sweep_after)

        report = MovementReport.objects.get(player=self.target, field=HUNTING_FIELD)
        self.assertEqual(report.status, MovementReport.Status.GAP)

    def test_no_match_is_claimed_over_a_gap(self):
        build_reports_for_sweep(self.sweep_after)

        report = MovementReport.objects.get(player=self.target, field=HUNTING_FIELD)
        self.assertEqual(report.matched_ranking_snapshots.count(), 0)
        self.assertEqual(report.residual, -2612966)

    def test_the_message_states_the_outage_window(self):
        build_reports_for_sweep(self.sweep_after)
        report = MovementReport.objects.get(player=self.target, field=HUNTING_FIELD)

        description = render_report(report)["description"]
        self.assertIn("Suivi incomplet", description)
        self.assertIn("Reste inexpliqué", description)

    def test_the_movement_still_reaches_a_terminal_state(self):
        build_reports_for_sweep(self.sweep_after)

        self.assertFalse(
            PrecisionSnapshot.objects.filter(
                status=PrecisionSnapshot.Status.PENDING
            ).exists()
        )


class SoloMovementTests(ReportingTestCase):
    """Hunting field can move with no counterpart at all; that is legitimate, not an error."""

    def setUp(self):
        super().setUp()
        self.target = self.player("acer")
        self.sweep_before = self.sweep(at(9, 0))
        self.current_sweep = self.sweep(at(9, 1))

        baseline = self.ranking(self.sweep_before, "acer", 1000000)
        self.ranking(self.current_sweep, "acer", 1005000, 5000, previous=baseline)

        self.precision(self.target, 1005000, 5000, at(9, 1, 4))

    def test_it_is_reported_as_unmatched_with_the_full_residual(self):
        build_reports_for_sweep(self.current_sweep)

        report = MovementReport.objects.get(player=self.target, field=HUNTING_FIELD)
        self.assertEqual(report.status, MovementReport.Status.UNMATCHED)
        self.assertEqual(report.residual, 5000)

    def test_the_message_explains_why_nothing_matched(self):
        build_reports_for_sweep(self.current_sweep)
        report = MovementReport.objects.get(player=self.target, field=HUNTING_FIELD)

        description = render_report(report)["description"]
        self.assertIn("*Aucune*", description)
        self.assertIn("mouvement solo", description)

    def test_a_same_sign_candidate_is_never_used_as_a_counterpart(self):
        """Mixing signs let (+50, -79) 'explain' a +29 target in the old matcher."""
        self.ranking(self.current_sweep, "wrong_way", 700000, 2000)
        self.ranking(self.current_sweep, "also_wrong", 400000, -7000)
        build_reports_for_sweep(self.current_sweep)

        report = MovementReport.objects.get(player=self.target, field=HUNTING_FIELD)
        self.assertEqual(report.matched_ranking_snapshots.count(), 0)


class WatchdogTests(ReportingTestCase):
    """Nothing may sit unreported forever, which is what the old silent deferral did for three days."""

    def setUp(self):
        super().setUp()
        self.target = self.player("muddler4")
        self.stale = self.precision(self.target, 500000, 152480, at(1, 0, 4))

    def test_an_abandoned_movement_is_forced_to_a_verdict(self):
        report = close_abandoned_snapshots(self.target, HUNTING_FIELD, cutoff=at(2, 0))

        self.assertIsNotNone(report)
        self.assertEqual(report.status, MovementReport.Status.UNMATCHED)
        self.assertEqual(report.residual, 152480)
        self.stale.refresh_from_db()
        self.assertEqual(self.stale.status, PrecisionSnapshot.Status.REPORTED)

    def test_movements_younger_than_the_cutoff_are_left_alone(self):
        self.assertIsNone(
            close_abandoned_snapshots(self.target, HUNTING_FIELD, cutoff=at(0, 30))
        )
        self.stale.refresh_from_db()
        self.assertEqual(self.stale.status, PrecisionSnapshot.Status.PENDING)

    def test_it_does_not_re_report_what_a_sweep_already_explained(self):
        close_abandoned_snapshots(self.target, HUNTING_FIELD, cutoff=at(2, 0))
        self.assertIsNone(
            close_abandoned_snapshots(self.target, HUNTING_FIELD, cutoff=at(2, 0))
        )
        self.assertEqual(MovementReport.objects.count(), 1)

    def test_a_long_outage_yields_one_aggregated_report(self):
        self.precision(self.target, 600000, 100000, at(1, 5, 4))
        self.precision(self.target, 700000, 100000, at(1, 30, 4))

        report = close_abandoned_snapshots(self.target, HUNTING_FIELD, cutoff=at(2, 0))

        self.assertEqual(report.precision_snapshots.count(), 3)
        self.assertEqual(report.target_diff, 152480 + 200000)
        self.assertEqual(MovementReport.objects.count(), 1)


class EnteringTheRankingWindowTests(ReportingTestCase):
    """A player climbing into the scanned pages gets a ranking row with no predecessor.

    That makes the interval open-ended, so it reaches back over movements an earlier report already
    covered. Without a guard the older movement is reported twice and the report stops balancing.
    """

    def setUp(self):
        super().setUp()
        self.climber = self.player("climber")
        self.donor = self.player("donor")

        self.early_sweep = self.sweep(at(12, 0), floor=13106)
        self.later_sweep = self.sweep(at(12, 1), floor=200)

        # First movement happens while still below the scanned pages.
        self.precision(self.climber, 500, 500, at(12, 0, 4))
        build_reports_for_sweep(self.early_sweep)

        # Now they show up in the ranking for the first time, so the row has no previous.
        self.ranking(self.later_sweep, "climber", 800, 300, previous=None)
        self.ranking(self.later_sweep, "donor", 400, -300)
        self.precision(self.climber, 800, 300, at(12, 1, 4))

    def test_the_already_reported_movement_is_not_pulled_in_again(self):
        build_reports_for_sweep(self.later_sweep)

        report = MovementReport.objects.filter(
            player=self.climber, field=HUNTING_FIELD
        ).latest("interval_end_minute")
        self.assertEqual(report.target_diff, 300)
        self.assertBodyExplainsTarget(report)
        self.assertEqual(report.status, MovementReport.Status.MATCHED)

    def test_no_movement_ends_up_in_two_reports_for_the_same_field(self):
        build_reports_for_sweep(self.later_sweep)

        for snapshot in PrecisionSnapshot.objects.filter(player=self.climber):
            self.assertLessEqual(
                snapshot.reports.filter(field=HUNTING_FIELD).count(),
                1,
                f"{snapshot} was reported more than once",
            )


class PrecisionHoleTests(ReportingTestCase):
    """A precision scrape that was missed makes the timestamps approximate; the report must say so."""

    def setUp(self):
        super().setUp()
        self.target = self.player("tomelouan")
        self.sweep_before = self.sweep(at(17, 44))
        self.current_sweep = self.sweep(at(17, 45))

        baseline = self.ranking(self.sweep_before, "tomelouan", 2000000)
        self.ranking(
            self.current_sweep, "tomelouan", 1360557, -639443, previous=baseline
        )
        self.ranking(self.current_sweep, "muddler4", 900000, 639443)

        # covers_from is 9 minutes back: the profile scrape had been failing.
        self.precision(
            self.target,
            1360557,
            -639443,
            at(17, 45, 11),
            covers_from=at(17, 36, 11),
        )

    def test_the_gap_in_ranking_coverage_takes_precedence(self):
        report = build_reports_for_sweep(self.current_sweep)
        report = MovementReport.objects.get(player=self.target, field=HUNTING_FIELD)
        # The interval is only (17:44, 17:45], which is covered, so the precision hole is what shows.
        self.assertIn("plus d'une minute", report.note)

    def test_the_movement_is_still_matched_and_reported(self):
        build_reports_for_sweep(self.current_sweep)

        report = MovementReport.objects.get(player=self.target, field=HUNTING_FIELD)
        self.assertEqual(report.residual, 0)
        self.assertEqual(
            [row.player_name for row in report.matched_ranking_snapshots.all()],
            ["muddler4"],
        )


class TrophyTests(ReportingTestCase):
    """Trophies keep exact-sum matching; an asymmetric exchange is reported, not dropped."""

    def setUp(self):
        super().setUp()
        self.target = self.player("Trojan")
        self.sweep_before = self.sweep(at(12, 30))
        self.current_sweep = self.sweep(at(12, 31))

        baseline = self.ranking(
            self.sweep_before, "Trojan", 1000000, trophies=500
        )
        self.ranking(
            self.current_sweep,
            "Trojan",
            1000000,
            0,
            previous=baseline,
            trophies=513,
            trophies_diff=13,
        )
        self.precision(
            self.target,
            1000000,
            0,
            at(12, 31, 4),
            trophies=513,
            trophies_diff=13,
        )

    def test_an_unmatched_trophy_movement_is_still_reported(self):
        build_reports_for_sweep(self.current_sweep)

        report = MovementReport.objects.get(
            player=self.target, field=MovementReport.Field.TROPHIES
        )
        self.assertEqual(report.status, MovementReport.Status.UNMATCHED)
        self.assertEqual(report.residual, 13)
        self.assertEqual(render_report(report)["title"], "Mouvement de Trophées")

    def test_no_hunting_field_report_is_created_when_it_did_not_move(self):
        build_reports_for_sweep(self.current_sweep)

        self.assertFalse(
            MovementReport.objects.filter(field=HUNTING_FIELD).exists()
        )

    def test_the_movement_reaches_a_terminal_state(self):
        build_reports_for_sweep(self.current_sweep)

        self.assertFalse(
            PrecisionSnapshot.objects.filter(
                status=PrecisionSnapshot.Status.PENDING
            ).exists()
        )
