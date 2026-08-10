import datetime
from typing import Dict
from typing import List
from typing import Tuple

from celery import chain
from celery import group
from django.db.models import F
from django.utils import timezone
from scraper.models import FourmizzzServer
from scraper.models import MovementReport
from scraper.models import PlayerTarget
from scraper.models import PrecisionSnapshot
from scraper.models import RankingSnapshot
from scraper.models import RankingSweep
from scraper.reporting import FIELDS
from scraper.reporting import build_reports_for_sweep
from scraper.reporting import close_abandoned_snapshots
from scraper.reporting import render_report
from scraper.utils import send_error
from scraper.utils import send_message
from scraper.web_agent import fetch

from tracker.celery import app

# How long a movement may wait for the ranking to explain it before the watchdog reports it anyway.
# The ranking cache refreshes unpredictably — observed between 5 and 15 minutes — so this has to be
# comfortably longer than a slow refresh, or ordinary movements would be reported as unmatched.
PENDING_SNAPSHOT_TIMEOUT_MINUTES = 25

SNAPSHOT_RETENTION_DAYS = 3

# --- MV


@app.task
def check_mv_players():
    mv_players = PlayerTarget.objects.filter(mv=True)
    subtasks = [
        check_mv_player.si(pk) for pk in mv_players.values_list("pk", flat=True)
    ]
    return group(subtasks).delay()


@app.task
def check_mv_player(mv_player_pk: int):
    mv_player = PlayerTarget.objects.get(pk=mv_player_pk)
    soup = fetch(mv_player.server, f"Membre.php?Pseudo={mv_player.name}")
    mv = "Joueur en vacances" in soup.find("div", {"class": "boite_membre"}).text
    if mv_player.mv and not mv:
        mv_player.mv = False
        # Only this field: a bare save() would write back a stale last_precision_scrape and undo the
        # coverage stamp a precision task just made.
        mv_player.save(update_fields=["mv"])
        send_message(
            category=mv_player.server.name,
            forum=mv_player.alliance.name or mv_player.name,
            thread=mv_player.name,
            title=f"{mv_player.name} n'est plus en vacances !!!",
            description=datetime.datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
            color="03b2f8",
        )


# --- Precision snapshots


@app.task
def take_player_precision_snapshot(player_pk: int) -> Tuple[int, int]:
    player = PlayerTarget.objects.get(pk=player_pk)
    soup = fetch(player.server, f"Membre.php?Pseudo={player.name}")
    try:
        cell = soup.select_one(
            "#centre > center > div:nth-child(2) > div:nth-child(3) > table > tr:nth-child(2) > td:nth-child(2)"
        )
        hunting_field = int(cell.text.replace(" ", ""))
    except AttributeError:
        send_error(
            category=player.server.name,
            thread="take_player_precision_snapshot",
            title=f"Could not find hunting field for player: {player.name}",
        )
        raise
    trophies = int(
        soup.find("table", {"class": "tableau_score"})
        .find_all("tr")[4]
        .find_all("td")[1]
        .text.replace(" ", "")
    )
    mv = "Joueur en vacances" in soup.find("div", {"class": "boite_membre"}).text
    if not player.mv and mv:
        player.mv = True
        player.save(update_fields=["mv"])
        send_message(
            category=player.server.name,
            forum=player.alliance.name or player.name,
            thread=player.name,
            title=f"{player.name} est en vacances",
            description=timezone.localtime(timezone.now()).strftime("%d/%m/%Y %H:%M:%S"),
            color="03b2f8",
        )

    # A snapshot is written only when something changed, so on its own the series cannot distinguish
    # "nothing moved" from "the scrape failed". covers_from records the window each diff actually
    # spans, which is what makes a coverage hole detectable instead of invisible.
    covers_from = player.last_precision_scrape
    scraped_at = timezone.now()

    last_player_snapshot = PrecisionSnapshot.objects.filter(player=player).last()
    # If this is the first player snapshot
    if last_player_snapshot is None:
        PrecisionSnapshot(
            hunting_field=hunting_field,
            trophies=trophies,
            player=player,
            covers_from=covers_from,
            status=PrecisionSnapshot.Status.BASELINE,
        ).save()
    # If the player has a different hunting_field or trophies, save a snapshot awaiting a report
    elif (
        last_player_snapshot.hunting_field != hunting_field
        or last_player_snapshot.trophies != trophies
    ):
        PrecisionSnapshot(
            hunting_field=hunting_field,
            hunting_field_diff=hunting_field - last_player_snapshot.hunting_field,
            trophies=trophies,
            trophies_diff=trophies - last_player_snapshot.trophies,
            player=player,
            covers_from=covers_from,
            status=PrecisionSnapshot.Status.PENDING,
        ).save()

    PlayerTarget.objects.filter(pk=player.pk).update(last_precision_scrape=scraped_at)


@app.task
def take_precision_snapshots() -> None:
    # Take both precision and ranking snapshots
    take_snapshot_subtasks = []
    for player_target in PlayerTarget.objects.iterator():
        take_snapshot_subtasks.append(
            take_player_precision_snapshot.si(player_target.pk)
        )

    return group(take_snapshot_subtasks).delay()


# --- Ranking snapshots


@app.task
def take_page_ranking_snapshot(server_pk: int, sweep_pk: int, page: int) -> Dict:
    server = FourmizzzServer.objects.get(pk=server_pk)
    soup = fetch(server, f"classement2.php?page={page}&typeClassement=terrain")
    table = soup.find("table", {"class": "tab_triable"})
    if table is None:  # Page does not exist
        # Still a successful scrape: probing past the end of the ranking is how the page count is
        # tuned, so it must not make the sweep look incomplete.
        RankingSweep.objects.filter(pk=sweep_pk).update(n_pages_ok=F("n_pages_ok") + 1)
        return {
            "server_pk": server_pk,
            "sweep_pk": sweep_pk,
            "page": page,
            "hunting_field": 0,
            "trophies": 0,
        }

    ranking_snapshots = list()
    lowest_hunting_field = 0
    lowest_trophies = 0
    for row in table.find_all("tr")[1:]:
        _, player_name, hunting_field, _, _, trophies = row.find_all("td")
        player_name = player_name.find("a").text
        hunting_field = int(hunting_field.text.replace(" ", ""))
        trophies = int(trophies.text.replace(" ", ""))
        # The ranking is ordered by hunting field, so the last row of the page is its floor.
        lowest_hunting_field = hunting_field
        lowest_trophies = trophies

        # Exclude this sweep: a player whose rank shifts across a page boundary mid-sweep is scraped
        # twice, and diffing the second reading against the first would report a spurious zero.
        last_player_snapshot = (
            RankingSnapshot.objects.filter(server=server, player_name=player_name)
            .exclude(sweep_id=sweep_pk)
            .last()
        )
        if last_player_snapshot is None:
            ranking_snapshots.append(
                RankingSnapshot(
                    server=server,
                    sweep_id=sweep_pk,
                    player_name=player_name,
                    hunting_field=hunting_field,
                    trophies=trophies,
                )
            )
        elif (
            last_player_snapshot.hunting_field != hunting_field
            or last_player_snapshot.trophies != trophies
        ):
            ranking_snapshots.append(
                RankingSnapshot(
                    server=server,
                    sweep_id=sweep_pk,
                    previous=last_player_snapshot,
                    player_name=player_name,
                    hunting_field=hunting_field,
                    hunting_field_diff=hunting_field
                    - last_player_snapshot.hunting_field,
                    trophies=trophies,
                    trophies_diff=trophies - last_player_snapshot.trophies,
                )
            )

    RankingSnapshot.objects.bulk_create(ranking_snapshots)
    RankingSweep.objects.filter(pk=sweep_pk).update(n_pages_ok=F("n_pages_ok") + 1)

    return {
        "server_pk": server_pk,
        "sweep_pk": sweep_pk,
        "page": page,
        "hunting_field": lowest_hunting_field,
        "trophies": lowest_trophies,
    }


def _record_sweep_page_floor(sweep_pk: int, results: List[Dict]) -> None:
    """Keep the sweep's hunting field floor at the lowest value any of its pages reached.

    Rows are written only on change, so the floor cannot be derived from the sweep's own snapshots —
    it has to come from the pages as they are scraped. Two conditional updates rather than a read
    followed by a write, because page results arrive from a callback that may run more than once per
    sweep while the page count is being probed.
    """
    floors = [result["hunting_field"] for result in results if result.get("hunting_field")]
    if not floors:
        return
    lowest = min(floors)
    RankingSweep.objects.filter(pk=sweep_pk, hunting_field_floor__isnull=True).update(
        hunting_field_floor=lowest
    )
    RankingSweep.objects.filter(pk=sweep_pk, hunting_field_floor__gt=lowest).update(
        hunting_field_floor=lowest
    )


def _probe_more_pages(server_pk: int, sweep_pk: int, pages: Tuple[int, ...]):
    """Queue extra pages into the *same* sweep while the page count is being tuned."""
    RankingSweep.objects.filter(pk=sweep_pk).update(
        n_pages_requested=F("n_pages_requested") + len(pages)
    )
    return chain(
        group(
            [
                take_page_ranking_snapshot.si(server_pk, sweep_pk, i_page)
                for i_page in pages
            ]
        ),
        update_n_scanned_pages.s(),
    ).delay()


@app.task
def update_n_scanned_pages(ranking_snapshot_results: List[Dict]):
    server_pk = ranking_snapshot_results[0]["server_pk"]
    sweep_pk = ranking_snapshot_results[0]["sweep_pk"]
    server = FourmizzzServer.objects.get(pk=server_pk)

    _record_sweep_page_floor(sweep_pk, ranking_snapshot_results)

    tracked_hunting_fields = list(
        PrecisionSnapshot.objects.filter(player__server=server)
        .order_by("player", "-time")
        .distinct("player")
        .values_list("hunting_field", flat=True)
    )
    if not tracked_hunting_fields:
        # Nothing tracked yet, so there is no depth to tune against. Close the sweep anyway.
        return _close_sweep(sweep_pk)
    lowest_current_hunting_field = min(tracked_hunting_fields)

    last_page = ranking_snapshot_results[-1]["page"]
    # A single-page result set has no penultimate page to compare against; treat it as adjacent so
    # the "already probing" branch is skipped rather than raising IndexError.
    penultimate_page = (
        ranking_snapshot_results[-2]["page"]
        if len(ranking_snapshot_results) > 1
        else last_page - 1
    )
    current_lowest_hunting_field_from_ranking_page = ranking_snapshot_results[-1][
        "hunting_field"
    ]

    # We should increase the number of scanned ranking pages
    if (
        current_lowest_hunting_field_from_ranking_page
        > lowest_current_hunting_field // 3
    ):
        return _probe_more_pages(server_pk, sweep_pk, (last_page, 2 * last_page))
    # We're already in the process of increasing the number of pages
    elif last_page - penultimate_page != 1:
        penultimate_current_lowest_hunting_field_from_ranking_page = (
            ranking_snapshot_results[-2]["hunting_field"]
        )
        # The target page amount is in between our two limits
        if (
            penultimate_current_lowest_hunting_field_from_ranking_page
            > lowest_current_hunting_field // 3
        ):
            return _probe_more_pages(
                server_pk,
                sweep_pk,
                ((last_page + penultimate_page) // 2, last_page),
            )
        # We overshoot the limit and should lower our limits
        else:
            return _probe_more_pages(
                server_pk,
                sweep_pk,
                (
                    penultimate_page - (last_page - penultimate_page) // 2,
                    penultimate_page,
                ),
            )

    # We should decrease the number of scanned ranking pages
    new_page = last_page
    for ranking_page_result in ranking_snapshot_results[::-1]:
        lowest_hunting_field_from_ranking_page = ranking_page_result["hunting_field"]
        if lowest_hunting_field_from_ranking_page < lowest_current_hunting_field // 3:
            new_page -= 1

    # Set hard limit to 100 pages because of hardware limitations
    new_page = max(1, min(100, new_page))
    server.n_scanned_pages = new_page
    # Only this field: a bare save() would write back a possibly stale cookie jar and undo a
    # session refresh another worker just made.
    server.save(update_fields=["n_scanned_pages"])

    return _close_sweep(sweep_pk)


def _close_sweep(sweep_pk: int):
    """Seal the sweep and hand it to the matcher.

    ``complete`` is the honest record of whether every requested page came back. A page task that
    raises never reports, so its sweep stays ``complete=False`` with ``finished_at`` unset — a
    queryable hole rather than a silent one, which is what ``audit_pending_snapshots`` looks for.
    """
    sweep = RankingSweep.objects.get(pk=sweep_pk)
    sweep.finished_at = timezone.now()
    sweep.complete = sweep.n_pages_ok >= sweep.n_pages_requested
    sweep.save(update_fields=["finished_at", "complete"])

    return process_sweep.delay(sweep_pk)


@app.task
def take_ranking_snapshots() -> None:
    take_snapshot_subtasks = []
    for server in FourmizzzServer.objects.iterator():
        # The sweep is created before fan-out and carries the minute it *represents*, so every row it
        # writes shares one key even when the sweep starts late or runs across :00. get_or_create
        # keeps a doubled beat from opening a second sweep for the same minute.
        sweep, created = RankingSweep.objects.get_or_create(
            server=server,
            minute=timezone.now().replace(second=0, microsecond=0),
            defaults={"n_pages_requested": server.n_scanned_pages},
        )
        if not created:
            continue

        take_snapshot_subtasks.append(
            chain(
                group(
                    [
                        take_page_ranking_snapshot.si(server.pk, sweep.pk, i_page)
                        for i_page in range(1, server.n_scanned_pages + 1)
                    ]
                ),
                update_n_scanned_pages.s(),
            )
        )
    return group(take_snapshot_subtasks).delay()


# --- Process snapshots


@app.task
def process_sweep(sweep_pk: int) -> int:
    """Build the reports for everything this sweep closed, then hand them to delivery.

    One report per (player, field, ranking interval). The old pipeline asked "what is unprocessed?" on
    a timer, which produced batches spanning several intervals and resolved only the newest — the bug
    this replaces. Driving off the sweep means the batch concept no longer exists.
    """
    sweep = RankingSweep.objects.select_related("server").get(pk=sweep_pk)
    reports = build_reports_for_sweep(sweep)
    if reports:
        deliver_reports.delay()
    return len(reports)


@app.task
def deliver_reports() -> int:
    """Post every report that has not reached Discord yet.

    Delivery is separated from report building so the two can fail independently: a report is durable
    before anything is sent, and ``delivered_at`` is stamped only after Discord accepts it. A crash
    between the two costs a delay, never a duplicate and never a drop.
    """
    delivered = 0
    pending = MovementReport.objects.filter(delivered_at__isnull=True).select_related(
        "player", "player__server", "player__alliance"
    )
    for report in pending:
        try:
            send_message(**render_report(report))
        except Exception as error:
            MovementReport.objects.filter(pk=report.pk).update(
                delivery_attempts=F("delivery_attempts") + 1,
                last_error=str(error)[:2000],
            )
            continue
        MovementReport.objects.filter(pk=report.pk).update(
            delivered_at=timezone.now(),
            delivery_attempts=F("delivery_attempts") + 1,
            last_error="",
        )
        delivered += 1
    return delivered


@app.task
def audit_pending_snapshots() -> int:
    """Force a verdict on movements no sweep ever explained.

    This is what makes "every snapshot ends up in a report" true by construction. Without it, a
    movement whose ranking counterpart never appears — the ranking cache stalling, a player leaving
    the scanned pages, the tracker being down — would sit PENDING until retention deleted it, which is
    exactly how the previous pipeline lost data silently for three days at a time.
    """
    cutoff = timezone.now() - datetime.timedelta(minutes=PENDING_SNAPSHOT_TIMEOUT_MINUTES)
    stale = (
        PrecisionSnapshot.objects.filter(
            status=PrecisionSnapshot.Status.PENDING, time__lt=cutoff
        )
        .exclude(hunting_field_diff=0, trophies_diff=0)
        .select_related("player", "player__server", "player__alliance")
    )

    closed = 0
    for player in {snapshot.player for snapshot in stale}:
        for field in FIELDS:
            if close_abandoned_snapshots(player, field, cutoff) is not None:
                closed += 1

    if closed:
        deliver_reports.delay()
    return closed


@app.task
def clean_old_snapshots() -> None:
    cutoff = timezone.now() - datetime.timedelta(days=SNAPSHOT_RETENTION_DAYS)
    PrecisionSnapshot.objects.filter(time__lt=cutoff).delete()
    RankingSnapshot.objects.filter(time__lt=cutoff).delete()
    RankingSweep.objects.filter(minute__lt=cutoff).delete()
