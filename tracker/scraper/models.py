from django.db import models

from scraper.web_agent import get_alliance_members


class FourmizzzServer(models.Model):
    name = models.fields.CharField(
        max_length=100,
        choices=[("s1", "s1"), ("s2", "s2"), ("s3", "s3"), ("s4", "s4")],
        unique=True,
    )
    username = models.fields.CharField(
        max_length=100,
        help_text="Your Fourmizzz account name, used to log in to the game.",
    )
    password = models.fields.CharField(
        max_length=100,
        blank=True,
        default="",
        help_text="The password of that Fourmizzz account. Used to log back in when the game session expires.",
    )
    cookies = models.JSONField(
        default=dict,
        editable=False,
        help_text="Cookie jar managed by the tracker. Do not edit by hand.",
    )
    last_login_attempt = models.fields.DateTimeField(
        null=True,
        blank=True,
        editable=False,
    )
    n_scanned_pages = models.fields.IntegerField(
        verbose_name="Number of scanned pages", default=100
    )

    def __str__(self):
        return f"{self.name}"


class AllianceTarget(models.Model):
    name = models.CharField(max_length=100)
    server = models.ForeignKey(FourmizzzServer, on_delete=models.CASCADE)

    class Meta:
        unique_together = ("server", "name")

    def save(self, *args, **kwargs):
        super(AllianceTarget, self).save(*args, **kwargs)

        player_names = get_alliance_members(self.server, self.name)

        player_targets = []
        for player_name in player_names:
            player_target = PlayerTarget(
                alliance=self,
                server=self.server,
                name=player_name,
            )
            player_targets.append(player_target)

        PlayerTarget.objects.bulk_create(player_targets)

    def __str__(self) -> str:
        return f"{self.name} ({self.server})"


class PlayerTarget(models.Model):
    name = models.fields.CharField(max_length=100)
    server = models.ForeignKey(FourmizzzServer, on_delete=models.CASCADE)
    alliance = models.ForeignKey(
        AllianceTarget,
        on_delete=models.CASCADE,  # This will delete PlayerTargets when their AllianceTarget is deleted
        null=True,  # Allow AllianceTarget to be optional
        blank=True,
        editable=False,  # Make PlayerTargets not editable by the user
    )
    mv = models.fields.BooleanField(default=False)
    # A PrecisionSnapshot is written only when something changed, so without this stamp a failed
    # scrape is indistinguishable from "nothing moved" and coverage holes stay invisible.
    last_precision_scrape = models.fields.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="Last successful profile scrape.",
    )

    class Meta:
        unique_together = ("server", "name")

    def __str__(self) -> str:
        return f"{self.name} ({self.server.name})"


class RankingSweep(models.Model):
    """One scrape of the whole ranking, identified by the game minute it represents.

    The game resolves movements once per minute, so the minute is the pipeline's key. Rows are tagged
    with the minute the sweep *represents*, never with their insert time: a sweep that starts late or
    straddles :00 (observed: 17:18:42 -> 17:19:10) would otherwise scatter its rows across two
    buckets. Tagging by intent also makes "which minutes were never covered" a query, which is what
    guarantees no minute is left untracked.
    """

    server = models.ForeignKey(FourmizzzServer, on_delete=models.CASCADE)
    minute = models.fields.DateTimeField(help_text="The game minute this sweep observes.")
    started_at = models.fields.DateTimeField(auto_now_add=True)
    finished_at = models.fields.DateTimeField(null=True, blank=True)
    n_pages_requested = models.fields.IntegerField(default=0)
    n_pages_ok = models.fields.IntegerField(default=0)
    # Players below this floor are absent from the scanned pages, so the ranking can never explain
    # their movements. Rows are written only on change, so it cannot be derived from the sweep's own
    # snapshots — the page tasks report it as they go.
    hunting_field_floor = models.fields.PositiveBigIntegerField(
        null=True,
        blank=True,
        help_text="Lowest hunting field reached by the scanned pages.",
    )
    complete = models.fields.BooleanField(default=False)

    class Meta:
        unique_together = ("server", "minute")
        ordering = ["minute"]
        indexes = [models.Index(fields=["server", "minute"])]

    def __str__(self) -> str:
        return f"{self.server.name} @ {self.minute:%Y-%m-%d %H:%M}"


class PrecisionSnapshot(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        REPORTED = "reported", "Reported"
        BASELINE = "baseline", "Baseline"

    time = models.fields.DateTimeField(auto_now_add=True)
    player = models.ForeignKey(PlayerTarget, on_delete=models.CASCADE, editable=False)
    hunting_field = models.fields.PositiveBigIntegerField(editable=False)
    trophies = models.fields.IntegerField(editable=False)
    hunting_field_diff = models.fields.BigIntegerField(editable=False, default=0)
    trophies_diff = models.fields.IntegerField(editable=False, default=0)
    # The diffs cover (covers_from, time]. A window wider than a minute means scrapes were missed, so
    # the movement shown aggregates several game minutes and its timestamp is approximate.
    covers_from = models.fields.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="Previous successful scrape; the diffs cover the span since then.",
    )
    status = models.fields.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )

    class Meta:
        ordering = ["time", "pk"]
        indexes = [models.Index(fields=["player", "time"])]

    def __str__(self) -> str:
        return f"{self.player.name} @ {self.time:%Y-%m-%d %H:%M}"


class RankingSnapshot(models.Model):
    time = models.fields.DateTimeField(auto_now_add=True)
    server = models.ForeignKey(FourmizzzServer, on_delete=models.CASCADE)
    sweep = models.ForeignKey(
        RankingSweep,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        editable=False,
        related_name="snapshots",
    )
    previous = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        editable=False,
        related_name="+",
        help_text="The row these diffs were computed against.",
    )
    player_name = models.fields.CharField(max_length=100, editable=False)
    hunting_field = models.fields.PositiveBigIntegerField(editable=False)
    trophies = models.fields.IntegerField(editable=False)
    hunting_field_diff = models.fields.BigIntegerField(editable=False, default=0)
    trophies_diff = models.fields.IntegerField(editable=False, default=0)

    class Meta:
        ordering = ["time", "pk"]
        indexes = [models.Index(fields=["server", "player_name", "time"])]

    def __str__(self) -> str:
        return f"{self.player_name} @ {self.time:%Y-%m-%d %H:%M}"


class MovementReport(models.Model):
    """One movement report: a player's diff over one ranking interval, and what explains it.

    The unit is deliberately (player, field, interval) and never "everything unprocessed for this
    player": the original bug was a batch spanning several intervals being resolved against only the
    newest one. Because the body is the precision snapshots inside the interval, the body sum equals
    ``target_diff`` by construction, and ``residual`` states whatever the matched counterparts do not
    explain.
    """

    class Field(models.TextChoices):
        HUNTING_FIELD = "hunting_field", "Hunting field"
        TROPHIES = "trophies", "Trophies"

    class Status(models.TextChoices):
        MATCHED = "matched", "Matched"
        AMBIGUOUS = "ambiguous", "Ambiguous"
        PARTIAL = "partial", "Partial"
        UNMATCHED = "unmatched", "Unmatched"
        UNTRACKABLE = "untrackable", "Untrackable"
        GAP = "gap", "Gap"

    player = models.ForeignKey(PlayerTarget, on_delete=models.CASCADE)
    field = models.fields.CharField(max_length=16, choices=Field.choices)
    interval_start_minute = models.fields.DateTimeField(null=True, blank=True)
    interval_end_minute = models.fields.DateTimeField()
    sweep = models.ForeignKey(
        RankingSweep, on_delete=models.SET_NULL, null=True, blank=True
    )
    target_snapshot = models.ForeignKey(
        RankingSnapshot,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # The dedup key, rather than target_snapshot: that one is NULL for untrackable and gap reports,
    # and Postgres treats NULLs as distinct, so a uniqueness constraint on it would not bite.
    anchor_precision_snapshot = models.ForeignKey(
        PrecisionSnapshot,
        on_delete=models.CASCADE,
        related_name="+",
        help_text="Newest precision snapshot in this report.",
    )
    precision_snapshots = models.ManyToManyField(
        PrecisionSnapshot, related_name="reports"
    )
    matched_ranking_snapshots = models.ManyToManyField(
        RankingSnapshot, related_name="matched_in", blank=True
    )
    corroborating_precision_snapshots = models.ManyToManyField(
        PrecisionSnapshot, related_name="corroborates", blank=True
    )
    target_diff = models.fields.BigIntegerField()
    residual = models.fields.BigIntegerField(default=0)
    status = models.fields.CharField(
        max_length=16, choices=Status.choices, db_index=True
    )
    note = models.fields.TextField(
        blank=True, default="", help_text="Annotation shown in the message."
    )
    created_at = models.fields.DateTimeField(auto_now_add=True)
    delivered_at = models.fields.DateTimeField(null=True, blank=True, db_index=True)
    delivery_attempts = models.fields.IntegerField(default=0)
    last_error = models.fields.TextField(blank=True, default="")

    class Meta:
        ordering = ["interval_end_minute", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["player", "field", "anchor_precision_snapshot"],
                name="uniq_report_per_anchor",
            )
        ]

    def __str__(self) -> str:
        return f"{self.player.name} {self.field} {self.status} @ {self.interval_end_minute:%Y-%m-%d %H:%M}"
