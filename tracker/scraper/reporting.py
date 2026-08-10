"""Building :class:`MovementReport` rows from snapshots, and rendering them for Discord.

The matching rules live in ``matching.py`` and know nothing about Django. This module is the bridge:
it reads snapshots, applies those rules to one ranking interval at a time, and persists the verdict.
Nothing here talks to Discord — ``deliver_reports`` does that from the stored rows, so a delivery
failure can never lose or duplicate a report.
"""

import datetime
from typing import Dict
from typing import Iterable
from typing import List
from typing import Optional
from typing import Sequence

from django.db import transaction
from django.utils import timezone
from scraper.matching import Interval
from scraper.matching import Move
from scraper.matching import corroborations
from scraper.matching import find_matches
from scraper.matching import game_minute
from scraper.models import MovementReport
from scraper.models import PlayerTarget
from scraper.models import PrecisionSnapshot
from scraper.models import RankingSnapshot
from scraper.models import RankingSweep
from scraper.web_agent import get_player_alliance

FIELDS = (MovementReport.Field.HUNTING_FIELD, MovementReport.Field.TROPHIES)

TITLES = {
    MovementReport.Field.HUNTING_FIELD: "Mouvement de Tdc",
    MovementReport.Field.TROPHIES: "Mouvement de Trophées",
}
COLORS = {
    MovementReport.Field.HUNTING_FIELD: "80ff00",
    MovementReport.Field.TROPHIES: "ffd700",
}

ONE_MINUTE = datetime.timedelta(minutes=1)

# How far back an interval may reach before listing its minutes stops being worth it. An interval
# longer than this is an outage, and the report says so rather than enumerating hours of minutes.
MAX_INTERVAL_MINUTES_CHECKED = 240


class AllianceResolver:
    """Resolves a player's alliance, cheaply and without ever aborting a report.

    Rendering used to make one live HTTP request per line, so a session expiring mid-message killed
    the task after it had already posted part of its output. Tracked players carry their alliance
    already; everyone else is fetched at most once and falls back to "unknown" on failure.
    """

    def __init__(self):
        self._cache: Dict[tuple, Optional[str]] = {}

    def prime(self, players: Iterable[PlayerTarget]) -> None:
        for player in players:
            if player.alliance_id is not None:
                self._cache[(player.server_id, player.name)] = player.alliance.name

    def get(self, server, player_name: str) -> Optional[str]:
        key = (server.pk, player_name)
        if key not in self._cache:
            try:
                self._cache[key] = get_player_alliance(server, player_name)
            except Exception:
                # An unreachable game server must not cost us the report; the link is decoration.
                self._cache[key] = None
        return self._cache[key]


def _thousands(value: int, signed: bool = False) -> str:
    template = "{:+,}" if signed else "{:,}"
    return template.format(value).replace(",", " ")


def _snapshot_minute(snapshot: PrecisionSnapshot) -> Optional[datetime.datetime]:
    return game_minute(snapshot.time)


def _row_minute(row: RankingSnapshot) -> Optional[datetime.datetime]:
    """The game minute a ranking row observes.

    The sweep's minute, not the row's insert time: a sweep that runs long or starts late would
    otherwise scatter one observation across two minutes.
    """
    if row.sweep_id is not None:
        return game_minute(row.sweep.minute)
    return game_minute(row.time)


def interval_for_row(row: RankingSnapshot) -> Interval:
    """The game minutes a ranking row's diffs cover: after the previous reading, up to this one."""
    previous = row.previous
    return Interval(
        start=_row_minute(previous) if previous is not None else None,
        end=_row_minute(row),
    )


def _precision_move(snapshot: PrecisionSnapshot, field: str) -> Move:
    return Move(
        key=snapshot.pk,
        subject=snapshot.player.name,
        diff=getattr(snapshot, f"{field}_diff"),
        minute=_snapshot_minute(snapshot),
    )


def _ranking_move(row: RankingSnapshot, field: str) -> Move:
    return Move(
        key=row.pk,
        subject=row.player_name,
        diff=getattr(row, f"{field}_diff"),
        minute=_row_minute(row),
    )


def uncovered_minutes(
    server, interval: Interval, limit: int = MAX_INTERVAL_MINUTES_CHECKED
) -> List[datetime.datetime]:
    """Minutes inside the interval with no complete ranking sweep.

    This is what makes an outage visible. An interval whose ranking coverage has holes cannot be
    matched honestly, because the counterpart's movement may simply never have been observed.
    """
    if interval.start is None:
        return []

    covered = set(
        RankingSweep.objects.filter(
            server=server,
            complete=True,
            minute__gt=interval.start,
            minute__lte=interval.end,
        ).values_list("minute", flat=True)
    )

    missing = []
    minute = interval.start + ONE_MINUTE
    checked = 0
    while minute <= interval.end and checked < limit:
        if minute not in covered:
            missing.append(minute)
        minute += ONE_MINUTE
        checked += 1
    return missing


def _has_precision_hole(snapshots: Sequence[PrecisionSnapshot]) -> bool:
    """True when a snapshot's diff spans more than the one minute it should.

    ``covers_from`` is the previous successful scrape, so a wider window means scrapes were missed and
    the movement shown is an aggregate of several game minutes.
    """
    for snapshot in snapshots:
        if snapshot.covers_from is None:
            continue
        if snapshot.time - snapshot.covers_from > 2 * ONE_MINUTE:
            return True
    return False


def _pending_body(
    player: PlayerTarget, field: str, interval: Optional[Interval]
) -> List[PrecisionSnapshot]:
    """The player's not-yet-reported movements for this field inside the interval."""
    candidates = (
        PrecisionSnapshot.objects.filter(
            player=player, status=PrecisionSnapshot.Status.PENDING
        )
        .exclude(**{f"{field}_diff": 0})
        .select_related("player", "player__server", "player__alliance")
    )
    body = []
    for snapshot in candidates:
        if interval is not None and not interval.contains(_snapshot_minute(snapshot)):
            continue
        # A snapshot with movement in both fields belongs to two reports and stays PENDING until both
        # exist, so PENDING alone does not prove this field is unreported. Redundant today — the
        # status filter above and the per-anchor uniqueness constraint each already prevent a second
        # report — but kept because the failure it guards against, an interval widening back over
        # settled data, is silent when it happens.
        if snapshot.reports.filter(field=field).exists():
            continue
        body.append(snapshot)
    return body


def _settle_snapshot_statuses(snapshots: Iterable[PrecisionSnapshot]) -> None:
    """Mark a snapshot reported once every field it moved in has a report."""
    for snapshot in snapshots:
        needed = {
            field for field in FIELDS if getattr(snapshot, f"{field}_diff") != 0
        }
        covered = set(snapshot.reports.values_list("field", flat=True))
        if needed and needed <= covered:
            PrecisionSnapshot.objects.filter(pk=snapshot.pk).update(
                status=PrecisionSnapshot.Status.REPORTED
            )


def _candidate_moves(
    sweep: RankingSweep, field: str, include_previous_sweep: bool = False
) -> List[Move]:
    sweeps = [sweep.pk]
    if include_previous_sweep:
        previous = (
            RankingSweep.objects.filter(server_id=sweep.server_id, minute__lt=sweep.minute)
            .order_by("-minute")
            .first()
        )
        if previous is not None:
            sweeps.append(previous.pk)

    rows = (
        RankingSnapshot.objects.filter(sweep_id__in=sweeps)
        .exclude(**{f"{field}_diff": 0})
        .select_related("sweep")
    )
    return [_ranking_move(row, field) for row in rows]


def _corroborating_snapshots(
    body: Sequence[PrecisionSnapshot], field: str
) -> List[PrecisionSnapshot]:
    """Other tracked players whose precision movement exactly cancels one of ours, same minute.

    Supporting detail only: the ranking stays the matcher. For players below the scanned pages this is
    the only evidence there is, since the ranking can never explain their movements.
    """
    if not body:
        return []

    minutes = {_snapshot_minute(snapshot) for snapshot in body}
    server_id = body[0].player.server_id
    others = (
        PrecisionSnapshot.objects.filter(player__server_id=server_id)
        .exclude(player_id__in={snapshot.player_id for snapshot in body})
        .exclude(**{f"{field}_diff": 0})
        .select_related("player", "player__server", "player__alliance")
    )
    others = [
        snapshot for snapshot in others if _snapshot_minute(snapshot) in minutes
    ]

    body_moves = [_precision_move(snapshot, field) for snapshot in body]
    other_moves = [_precision_move(snapshot, field) for snapshot in others]
    matched_keys = {
        move.key
        for moves in corroborations(body_moves, other_moves).values()
        for move in moves
    }
    return [snapshot for snapshot in others if snapshot.pk in matched_keys]


@transaction.atomic
def _create_report(
    player: PlayerTarget,
    field: str,
    interval: Interval,
    body: Sequence[PrecisionSnapshot],
    target_diff: int,
    status: str,
    sweep: Optional[RankingSweep] = None,
    target_snapshot: Optional[RankingSnapshot] = None,
    matched_rows: Sequence[RankingSnapshot] = (),
    corroborating: Sequence[PrecisionSnapshot] = (),
    residual: int = 0,
    note: str = "",
) -> Optional[MovementReport]:
    """Persist one report. Returns ``None`` if an equivalent one already exists.

    The uniqueness constraint is on the newest snapshot in the report, so a retry after a crash lands
    on the same anchor and is refused rather than producing a second Discord message.
    """
    anchor = max(body, key=lambda snapshot: (snapshot.time, snapshot.pk))

    report, created = MovementReport.objects.get_or_create(
        player=player,
        field=field,
        anchor_precision_snapshot=anchor,
        defaults={
            "interval_start_minute": interval.start,
            "interval_end_minute": interval.end,
            "sweep": sweep,
            "target_snapshot": target_snapshot,
            "target_diff": target_diff,
            "residual": residual,
            "status": status,
            "note": note,
        },
    )
    if not created:
        return None

    report.precision_snapshots.set(body)
    report.matched_ranking_snapshots.set(matched_rows)
    report.corroborating_precision_snapshots.set(corroborating)
    return report


def build_report_for_row(
    row: RankingSnapshot,
    player: PlayerTarget,
    field: str,
    sweep: RankingSweep,
) -> Optional[MovementReport]:
    """Build the report for the one interval this ranking row closes."""
    target_diff = getattr(row, f"{field}_diff")
    if target_diff == 0:
        return None

    interval = interval_for_row(row)
    body = _pending_body(player, field, interval)
    if not body:
        # The ranking moved but precision never saw it — the profile scrape was missing for the whole
        # interval. Nothing to anchor a report on; the sweep's coverage record carries the hole.
        return None

    missing = uncovered_minutes(player.server, interval)
    body_sum = sum(getattr(snapshot, f"{field}_diff") for snapshot in body)
    corroborating = _corroborating_snapshots(body, field)

    if missing:
        return _create_report(
            player=player,
            field=field,
            interval=interval,
            body=body,
            target_diff=target_diff,
            status=MovementReport.Status.GAP,
            sweep=sweep,
            target_snapshot=row,
            corroborating=corroborating,
            residual=target_diff,
            note=(
                f"Suivi incomplet: {len(missing)} minute(s) sans classement entre "
                f"{timezone.localtime(missing[0]):%d/%m/%Y %H:%M} et "
                f"{timezone.localtime(missing[-1]):%d/%m/%Y %H:%M}. "
                "Aucune correspondance recherchée."
            ),
        )

    outcome = find_matches(
        target_diff,
        _candidate_moves(sweep, field),
        exclude_subject=row.player_name,
    )
    if outcome.residual != 0:
        # The ranking cache can refresh mid-sweep, which would split a pair across two sweeps. Never
        # observed in the captured data, but cheap to rule out before declaring a movement solo.
        outcome = find_matches(
            target_diff,
            _candidate_moves(sweep, field, include_previous_sweep=True),
            exclude_subject=row.player_name,
        )

    matched_rows = list(
        RankingSnapshot.objects.filter(
            pk__in=[move.key for move in outcome.matched]
        ).select_related("sweep")
    )

    notes = []
    if body_sum != target_diff:
        status = MovementReport.Status.PARTIAL
        notes.append(
            f"Les mouvements horodatés totalisent {_thousands(body_sum, signed=True)} alors que le "
            f"classement indique {_thousands(target_diff, signed=True)}: des snapshots de précision "
            "manquent sur cet intervalle."
        )
    elif not outcome.matched:
        status = MovementReport.Status.UNMATCHED
        notes.append(
            "Aucune contrepartie trouvée dans le classement: mouvement solo, ou contrepartie "
            "hors des pages suivies."
        )
    elif outcome.ambiguous:
        status = MovementReport.Status.AMBIGUOUS
        notes.append(
            "Plusieurs combinaisons expliquent ce mouvement; celle affichée n'est pas certaine."
        )
    else:
        status = MovementReport.Status.MATCHED

    if _has_precision_hole(body):
        notes.append(
            "Un des mouvements couvre plus d'une minute: des scrapes de précision ont été manqués, "
            "l'horodatage est approximatif."
        )
    if outcome.truncated:
        notes.append(
            f"Recherche limitée aux {outcome.considered} plus gros mouvements du classement."
        )
    if outcome.hit_subset_size_cap:
        notes.append(
            "Aucune combinaison trouvée dans la limite de taille de recherche; une coalition plus "
            "large est possible."
        )
    if not sweep.complete:
        notes.append(
            f"Classement partiel: {sweep.n_pages_ok}/{sweep.n_pages_requested} pages récupérées."
        )

    return _create_report(
        player=player,
        field=field,
        interval=interval,
        body=body,
        target_diff=target_diff,
        status=status,
        sweep=sweep,
        target_snapshot=row,
        matched_rows=matched_rows,
        corroborating=corroborating,
        residual=outcome.residual,
        note=" ".join(notes),
    )


def build_untrackable_report(
    player: PlayerTarget, field: str, sweep: RankingSweep
) -> Optional[MovementReport]:
    """Report a player whose hunting field sits below the deepest scanned ranking page.

    The ranking will never explain their movements, so the report carries the timestamped moves and
    whatever corroboration other tracked players provide.
    """
    previous_report = (
        MovementReport.objects.filter(player=player, field=field)
        .order_by("-interval_end_minute")
        .first()
    )
    interval = Interval(
        start=previous_report.interval_end_minute if previous_report else None,
        end=sweep.minute,
    )

    body = _pending_body(player, field, interval)
    if not body:
        return None

    target_diff = sum(getattr(snapshot, f"{field}_diff") for snapshot in body)
    corroborating = _corroborating_snapshots(body, field)

    return _create_report(
        player=player,
        field=field,
        interval=interval,
        body=body,
        target_diff=target_diff,
        status=MovementReport.Status.UNTRACKABLE,
        sweep=sweep,
        corroborating=corroborating,
        residual=target_diff,
        note="Tdc trop faible pour être traqué dans le classement.",
    )


def close_abandoned_snapshots(
    player: PlayerTarget, field: str, cutoff: datetime.datetime
) -> Optional[MovementReport]:
    """Force a verdict on movements the ranking never explained.

    Reached when no ranking row ever closed an interval over them: the cache stalled, the player left
    the scanned pages, or the tracker was down. One aggregated report per player covers the whole
    stale span, so a long outage produces one message rather than one per minute.
    """
    body = [
        snapshot
        for snapshot in _pending_body(player, field, interval=None)
        if snapshot.time < cutoff
    ]
    if not body:
        return None

    previous_report = (
        MovementReport.objects.filter(player=player, field=field)
        .order_by("-interval_end_minute")
        .first()
    )
    newest = max(body, key=lambda snapshot: (snapshot.time, snapshot.pk))
    interval = Interval(
        start=previous_report.interval_end_minute if previous_report else None,
        end=_snapshot_minute(newest),
    )

    target_diff = sum(getattr(snapshot, f"{field}_diff") for snapshot in body)
    corroborating = _corroborating_snapshots(body, field)
    missing = uncovered_minutes(player.server, interval)

    if missing:
        status = MovementReport.Status.GAP
        note = (
            f"Suivi interrompu: {len(missing)} minute(s) sans classement entre "
            f"{timezone.localtime(missing[0]):%d/%m/%Y %H:%M} et "
            f"{timezone.localtime(missing[-1]):%d/%m/%Y %H:%M}. "
            "Mouvement rapporté sans correspondance."
        )
    else:
        status = MovementReport.Status.UNMATCHED
        note = (
            "Le classement n'a jamais reflété ce mouvement dans le délai imparti: contrepartie hors "
            "des pages suivies, mouvement solo, ou rafraîchissement du classement trop lent."
        )

    report = _create_report(
        player=player,
        field=field,
        interval=interval,
        body=body,
        target_diff=target_diff,
        status=status,
        corroborating=corroborating,
        residual=target_diff,
        note=note,
    )
    _settle_snapshot_statuses(body)
    return report


def build_reports_for_sweep(sweep: RankingSweep) -> List[MovementReport]:
    """Turn everything this sweep closed into reports — one per (player, field, interval)."""
    tracked = {
        player.name: player
        for player in PlayerTarget.objects.filter(
            server_id=sweep.server_id
        ).select_related("server", "alliance")
    }
    rows = list(
        RankingSnapshot.objects.filter(sweep=sweep)
        .select_related("sweep", "previous", "previous__sweep")
        .filter(player_name__in=tracked.keys())
    )

    reports = []
    touched: Dict[int, PrecisionSnapshot] = {}
    matched_players = set()

    for field in FIELDS:
        for row in rows:
            player = tracked[row.player_name]
            report = build_report_for_row(row, player, field, sweep)
            if report is None:
                continue
            matched_players.add(player.pk)
            reports.append(report)
            for snapshot in report.precision_snapshots.all():
                touched[snapshot.pk] = snapshot

    # Players the ranking cannot reach: report them now rather than leaving them for the watchdog, so
    # their latency stays at one sweep. Only players with unreported movement are worth checking —
    # scanning every tracked player here cost one query each, on every sweep.
    if sweep.hunting_field_floor:
        awaiting = (
            PrecisionSnapshot.objects.filter(
                player__server_id=sweep.server_id,
                status=PrecisionSnapshot.Status.PENDING,
            )
            .exclude(hunting_field_diff=0, trophies_diff=0)
            .exclude(player_id__in=matched_players)
            .order_by("player_id", "-time")
            .distinct("player_id")
            .select_related("player", "player__server", "player__alliance")
        )
        for latest in awaiting:
            if latest.hunting_field >= sweep.hunting_field_floor:
                continue
            for field in FIELDS:
                report = build_untrackable_report(latest.player, field, sweep)
                if report is None:
                    continue
                reports.append(report)
                for snapshot in report.precision_snapshots.all():
                    touched[snapshot.pk] = snapshot

    _settle_snapshot_statuses(touched.values())
    return reports


def _format_move(
    resolver: AllianceResolver,
    server,
    player_name: str,
    value: int,
    diff: int,
    when: Optional[datetime.datetime] = None,
) -> str:
    alliance_name = resolver.get(server, player_name)
    alliance = (
        ""
        if alliance_name is None
        else f"([{alliance_name}](http://{server.name}.fourmizzz.fr/classementAlliance.php?alliance={alliance_name}))"
    )
    line = (
        f"[{player_name}](http://{server.name}.fourmizzz.fr/Membre.php?Pseudo={player_name})"
        f"{alliance}: {_thousands(value - diff)} -> {_thousands(value)} "
        f"({_thousands(diff, signed=True)})\n"
    )
    if when is not None:
        line = timezone.localtime(when).strftime("%d/%m/%Y %H:%M \n") + line
    return line


def render_report(report: MovementReport) -> Dict:
    """Render a stored report into ``send_message`` keyword arguments."""
    player = report.player
    server = player.server
    field = report.field
    resolver = AllianceResolver()
    resolver.prime([player])

    body = list(
        report.precision_snapshots.select_related(
            "player", "player__server", "player__alliance"
        )
    )
    resolver.prime([snapshot.player for snapshot in body])

    description = "Mouvements de la cible:\n"
    for snapshot in sorted(body, key=lambda s: (s.time, s.pk)):
        description += _format_move(
            resolver,
            server,
            snapshot.player.name,
            getattr(snapshot, field),
            getattr(snapshot, f"{field}_diff"),
            when=snapshot.time,
        )

    description += "\nMouvements correspondants:\n"
    matched = list(report.matched_ranking_snapshots.all())
    if matched:
        for row in matched:
            description += _format_move(
                resolver,
                server,
                row.player_name,
                getattr(row, field),
                getattr(row, f"{field}_diff"),
            )
    else:
        description += "*Aucune*\n"

    corroborating = list(
        report.corroborating_precision_snapshots.select_related(
            "player", "player__server", "player__alliance"
        )
    )
    if corroborating:
        resolver.prime([snapshot.player for snapshot in corroborating])
        description += "\nConfirmé par les cibles suivies:\n"
        for snapshot in sorted(corroborating, key=lambda s: (s.time, s.pk)):
            description += _format_move(
                resolver,
                server,
                snapshot.player.name,
                getattr(snapshot, field),
                getattr(snapshot, f"{field}_diff"),
                when=snapshot.time,
            )

    if report.residual:
        description += f"\nReste inexpliqué: {_thousands(report.residual, signed=True)}\n"

    if report.note:
        description += f"\n*{report.note}*\n"

    return {
        "category": server.name,
        "forum": player.alliance.name if player.alliance else player.name,
        "thread": player.name,
        "title": TITLES[field],
        "description": description,
        "color": COLORS[field],
        "silent": field == MovementReport.Field.HUNTING_FIELD,
    }
