"""Rebuild movement reports over a past window.

Two uses: recovering after the tracker was offline, and checking a change in the matching rules
against data already captured. ``--dry-run`` reports what would be built without writing or sending
anything, which is the safe way to compare before and after.
"""

import datetime

from django.core.management.base import BaseCommand
from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone
from scraper.models import MovementReport
from scraper.models import PlayerTarget
from scraper.models import PrecisionSnapshot
from scraper.models import RankingSweep
from scraper.reporting import FIELDS
from scraper.reporting import build_reports_for_sweep
from scraper.reporting import close_abandoned_snapshots


class Command(BaseCommand):
    help = "Rebuild MovementReports for the sweeps in a time window."

    def add_arguments(self, parser):
        parser.add_argument(
            "--since",
            required=True,
            help="ISO timestamp to start from, e.g. 2026-08-10T12:00 (server timezone if naive).",
        )
        parser.add_argument(
            "--until",
            help="ISO timestamp to stop at. Defaults to now.",
        )
        parser.add_argument(
            "--server",
            help="Limit to one server by name, e.g. s4.",
        )
        parser.add_argument(
            "--player",
            help="Limit the abandoned-snapshot pass to one player by name.",
        )
        parser.add_argument(
            "--close-abandoned",
            action="store_true",
            help="Also force a verdict on movements no sweep in the window explained.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Roll everything back at the end and only print what would have happened.",
        )

    def handle(self, *args, **options):
        since = self._parse(options["since"], "since")
        until = self._parse(options["until"], "until") if options["until"] else timezone.now()
        if until <= since:
            raise CommandError("--until must be after --since")

        sweeps = RankingSweep.objects.filter(
            minute__gte=since, minute__lte=until
        ).select_related("server")
        if options["server"]:
            sweeps = sweeps.filter(server__name=options["server"])
        sweeps = list(sweeps.order_by("minute"))

        if options["dry_run"]:
            # A single transaction rolled back at the end: report building writes rows, and a dry run
            # must leave the database exactly as it found it.
            try:
                with transaction.atomic():
                    self._run(sweeps, since, until, options)
                    raise _Rollback()
            except _Rollback:
                self.stdout.write(self.style.WARNING("Dry run: nothing was written."))
        else:
            self._run(sweeps, since, until, options)

    def _run(self, sweeps, since, until, options):
        self.stdout.write(f"{len(sweeps)} sweep(s) between {since} and {until}")

        incomplete = [sweep for sweep in sweeps if not sweep.complete]
        if incomplete:
            self.stdout.write(
                self.style.WARNING(
                    f"{len(incomplete)} sweep(s) are incomplete; reports covering them will be "
                    "flagged as gaps."
                )
            )

        built = 0
        for sweep in sweeps:
            reports = build_reports_for_sweep(sweep)
            built += len(reports)
            for report in reports:
                self.stdout.write(
                    f"  {sweep.minute:%Y-%m-%d %H:%M} {report.player.name} {report.field} "
                    f"{report.status} target={report.target_diff:+d} residual={report.residual:+d}"
                )

        closed = 0
        if options["close_abandoned"]:
            players = PlayerTarget.objects.all()
            if options["player"]:
                players = players.filter(name=options["player"])
            if options["server"]:
                players = players.filter(server__name=options["server"])
            for player in players.select_related("server", "alliance"):
                for field in FIELDS:
                    report = close_abandoned_snapshots(player, field, cutoff=until)
                    if report is None:
                        continue
                    closed += 1
                    self.stdout.write(
                        f"  forced {player.name} {field} {report.status} "
                        f"target={report.target_diff:+d}"
                    )

        still_pending = (
            PrecisionSnapshot.objects.filter(
                status=PrecisionSnapshot.Status.PENDING,
                time__gte=since,
                time__lte=until,
            )
            .exclude(hunting_field_diff=0, trophies_diff=0)
            .count()
        )
        undelivered = MovementReport.objects.filter(delivered_at__isnull=True).count()

        self.stdout.write(
            self.style.SUCCESS(
                f"{built} report(s) built, {closed} forced closed. "
                f"{still_pending} movement(s) still pending in the window, "
                f"{undelivered} report(s) awaiting delivery."
            )
        )

    def _parse(self, value, name):
        try:
            parsed = datetime.datetime.fromisoformat(value)
        except ValueError as error:
            raise CommandError(f"--{name} is not a valid ISO timestamp: {value!r} ({error})")
        if timezone.is_naive(parsed):
            parsed = timezone.make_aware(parsed)
        return parsed


class _Rollback(Exception):
    """Sentinel used to unwind the dry-run transaction."""
