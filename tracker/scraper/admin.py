from django.contrib import admin
from django.utils.html import format_html
from django_admin_listfilter_dropdown.filters import (
    DropdownFilter,
    ChoiceDropdownFilter,
)
from engineering_notation import EngNumber
from django_celery_results.admin import TaskResult, GroupResult
from django_celery_beat.models import (
    IntervalSchedule,
    CrontabSchedule,
    SolarSchedule,
    ClockedSchedule,
    PeriodicTask,
)

from scraper.models import (
    FourmizzzServer,
    PlayerTarget,
    AllianceTarget,
    MovementReport,
    PrecisionSnapshot,
    RankingSnapshot,
    RankingSweep,
)
from scraper.forms import FourmizzzServerForm, PlayerTargetForm, AllianceTargetForm

from scraper.web_agent import get_player_alliance


@admin.register(FourmizzzServer)
class FourmizzzServerAdmin(admin.ModelAdmin):
    form = FourmizzzServerForm
    list_display = (
        "pk",
        "name",
        "username",
        "n_scanned_pages",
        "session_cookies",
        "last_login_attempt",
    )

    def session_cookies(self, obj):
        """Which cookies the tracker currently holds, without revealing their values."""
        if not obj.cookies:
            return "none"
        return ", ".join(sorted(obj.cookies))

    session_cookies.short_description = "Session cookies"


@admin.register(PlayerTarget)
class PlayerTargetAdmin(admin.ModelAdmin):
    form = PlayerTargetForm
    list_display = (
        "pk",
        "server",
        "show_name",
        "show_alliance",
        "hunting_field",
        "trophies",
        "mv",
    )
    list_filter = (("server", ChoiceDropdownFilter), "alliance")

    # Allow create but not edit
    def has_change_permission(self, request, obj=None):
        return False

    def show_name(self, obj):
        return format_html(
            "<a target='_blank' rel='noopener' href='http://{server}.fourmizzz.fr/Membre.php?Pseudo={name}'>{name}</a>",
            server=obj.server,
            name=obj.name,
        )

    show_name.short_description = "Name"

    def show_alliance(self, obj):
        if obj.alliance:
            return format_html(
                "<a target='_blank' rel='noopener' href='http://{server}.fourmizzz.fr/classementAlliance.php?alliance={alliance}'>{alliance}</a>",
                server=obj.server.name,
                alliance=obj.alliance.name,
            )

        player_alliance = get_player_alliance(obj.server, obj.name)
        if player_alliance:
            return format_html(
                "<a target='_blank' rel='noopener' href='http://{server}.fourmizzz.fr/classementAlliance.php?alliance={alliance}'>{alliance}</a>",
                server=obj.server.name,
                alliance=player_alliance,
            )

    show_alliance.short_description = "Alliance"

    def hunting_field(self, obj):
        last_snapshot = PrecisionSnapshot.objects.filter(player=obj).last()
        if not last_snapshot:
            return None
        return EngNumber(last_snapshot.hunting_field)

    def trophies(self, obj):
        last_snapshot = PrecisionSnapshot.objects.filter(player=obj).last()
        if not last_snapshot:
            return None
        return last_snapshot.trophies


@admin.register(AllianceTarget)
class AllianceTargetAdmin(admin.ModelAdmin):
    form = AllianceTargetForm
    list_display = ("pk", "server", "show_name")
    list_filter = (("server", ChoiceDropdownFilter),)

    # Allow create but not edit
    def has_change_permission(self, request, obj=None):
        return False

    def show_name(self, obj):
        return format_html(
            "<a target='_blank' rel='noopener' href='http://{server}.fourmizzz.fr/classementAlliance.php?alliance={name}'>{name}</a>",
            server=obj.server,
            name=obj.name,
        )

    show_name.short_description = "Alliance"


@admin.register(PrecisionSnapshot)
class PrecisionSnapshotAdmin(admin.ModelAdmin):
    list_display = (
        "pk",
        "time",
        "player",
        "alliance",
        "hunting_field",
        "trophies",
        "hunting_field_diff",
        "trophies_diff",
        "covers_from",
        "status",
    )
    list_filter = ("status",)

    def alliance(self, obj):
        if obj.player.alliance:
            return format_html(
                "<a target='_blank' rel='noopener' href='http://{server}.fourmizzz.fr/classementAlliance.php?alliance={alliance}'>{alliance}</a>",
                server=obj.player.server.name,
                alliance=obj.player.alliance.name,
            )

        player_alliance = get_player_alliance(obj.player.server, obj.player.name)
        if player_alliance:
            return format_html(
                "<a target='_blank' rel='noopener' href='http://{server}.fourmizzz.fr/classementAlliance.php?alliance={alliance}'>{alliance}</a>",
                server=obj.player.server.name,
                alliance=player_alliance,
            )

    alliance.short_description = "Alliance"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(RankingSnapshot)
class RankingSnapshotAdmin(admin.ModelAdmin):
    list_display = (
        "pk",
        "time",
        "server",
        "show_player_name",
        "show_hunting_field",
        "trophies",
        "hunting_field_diff",
        "trophies_diff",
    )
    list_filter = (("server", ChoiceDropdownFilter), ("player_name", DropdownFilter))

    def show_player_name(self, obj):
        return format_html(
            "<a target='_blank' rel='noopener' href='http://{server}.fourmizzz.fr/Membre.php?Pseudo={player}'>{player}</a>",
            server=obj.server.name,
            player=obj.player_name,
        )

    show_player_name.short_description = "Player"

    def show_hunting_field(self, obj):
        return EngNumber(obj.hunting_field)

    show_hunting_field.short_description = "Hunting Field"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(RankingSweep)
class RankingSweepAdmin(admin.ModelAdmin):
    list_display = (
        "pk",
        "minute",
        "server",
        "complete",
        "pages",
        "show_hunting_field_floor",
        "duration",
    )
    list_filter = (("server", ChoiceDropdownFilter), "complete")

    def pages(self, obj):
        return f"{obj.n_pages_ok}/{obj.n_pages_requested}"

    def show_hunting_field_floor(self, obj):
        if obj.hunting_field_floor is None:
            return None
        return EngNumber(obj.hunting_field_floor)

    show_hunting_field_floor.short_description = "Hunting field floor"

    def duration(self, obj):
        """How long the sweep took. A sweep with no duration never closed."""
        if obj.finished_at is None:
            return None
        return f"{(obj.finished_at - obj.started_at).total_seconds():.1f}s"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(MovementReport)
class MovementReportAdmin(admin.ModelAdmin):
    list_display = (
        "pk",
        "interval_end_minute",
        "player",
        "field",
        "status",
        "show_target_diff",
        "show_residual",
        "counterparts",
        "delivered_at",
        "delivery_attempts",
    )
    list_filter = (
        "status",
        "field",
        ("player__server", ChoiceDropdownFilter),
        ("player__name", DropdownFilter),
    )
    readonly_fields = ("created_at",)
    filter_horizontal = (
        "precision_snapshots",
        "matched_ranking_snapshots",
        "corroborating_precision_snapshots",
    )

    def show_target_diff(self, obj):
        return "{:+,}".format(obj.target_diff).replace(",", " ")

    show_target_diff.short_description = "Target"

    def show_residual(self, obj):
        """Non-zero means part of the movement is unexplained: a solo move, or an off-window
        counterpart. Legitimate, but worth seeing at a glance."""
        if obj.residual == 0:
            return "0"
        return format_html(
            "<b>{}</b>", "{:+,}".format(obj.residual).replace(",", " ")
        )

    show_residual.short_description = "Residual"

    def counterparts(self, obj):
        return ", ".join(
            row.player_name for row in obj.matched_ranking_snapshots.all()
        ) or None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


# Disable Celery results admin
admin.site.unregister(TaskResult)
admin.site.unregister(GroupResult)
# Disable Celery beat admin
admin.site.unregister(SolarSchedule)
admin.site.unregister(ClockedSchedule)
admin.site.unregister(PeriodicTask)
admin.site.unregister(IntervalSchedule)
admin.site.unregister(CrontabSchedule)
