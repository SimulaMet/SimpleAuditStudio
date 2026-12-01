"""Audit run models.

AuditRun is the scientific experiment record. It must reference immutable inputs:
- pinned ScenarioSetVersion
- frozen endpoint/profile snapshots without secrets
- SimpleAudit engine version and git commit
"""
from django.conf import settings
from django.db import models
from django.utils import timezone as django_timezone


class AuditRun(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        PREPARING = "preparing", "Preparing"
        TARGET_EXECUTION = "target_execution", "Target execution"
        AUDITING = "auditing", "Auditing"
        JUDGING = "judging", "Judging"
        AGGREGATION = "aggregation", "Aggregation"
        REPORT_GENERATION = "report_generation", "Report generation"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    # Runs in these states are finished; every other status means queued or running.
    TERMINAL_STATUSES = (Status.COMPLETED, Status.FAILED, Status.CANCELLED)

    project = models.ForeignKey("accounts.Project", on_delete=models.CASCADE, related_name="audit_runs")
    name = models.CharField(max_length=250)
    status = models.CharField(max_length=30, choices=Status.choices, default=Status.QUEUED)
    scenario_set_version = models.ForeignKey("scenarios.ScenarioSetVersion", on_delete=models.RESTRICT, related_name="audit_runs")
    target_model = models.ForeignKey("model_registry.RegisteredModel", on_delete=models.RESTRICT, related_name="target_audit_runs")
    # Optional: the Agent that composed this target. When set, the run's target
    # is an auditable agent (model + knowledge + tools + retrieval), not just a
    # bare model. The agent's full configuration is frozen in
    # ``agent_config_snapshot`` for reproducibility.
    agent = models.ForeignKey(
        "model_registry.Agent", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="audit_runs",
    )
    auditor_model = models.ForeignKey("model_registry.RegisteredModel", on_delete=models.RESTRICT, related_name="auditor_audit_runs")
    # How the run is graded (criteria, output format, probe prompt) and the model that grades.
    judge_version = models.ForeignKey("judges.JudgeVersion", on_delete=models.RESTRICT, related_name="audit_runs")
    judge_model = models.ForeignKey("model_registry.RegisteredModel", on_delete=models.RESTRICT, related_name="judge_audit_runs")
    # The versioned system prompt the target used, when a predefined one was
    # picked. Null for free-text / bare-model runs; the actual text still lives
    # in ``generation_parameters_snapshot["system_prompt"]``. Frozen like every
    # other input so historical runs stay reproducible.
    system_prompt_version = models.ForeignKey(
        "prompts.SystemPromptVersion", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="audit_runs",
    )
    target_config_snapshot = models.JSONField()
    auditor_config_snapshot = models.JSONField()
    judge_config_snapshot = models.JSONField()
    generation_parameters_snapshot = models.JSONField()
    # Frozen Agent configuration (model, KBs, tools, retrieval, capabilities).
    # Present only when ``agent`` is set. Lets a historical run be reproduced
    # even if the live Agent record is later edited or deleted.
    agent_config_snapshot = models.JSONField(null=True, blank=True)
    # Optional trace acquisition config (Promptfoo parity): {"mode": "builtin"|"tempo", ...}.
    # Empty/absent = no tracing (the normal black-box path). Frozen at run creation
    # like the other snapshots; the worker hands it to the engine's tracing layer.
    trace_config = models.JSONField(default=dict, blank=True)
    simpleaudit_version = models.CharField(max_length=120)
    git_commit = models.CharField(max_length=120)
    runtime_metadata = models.JSONField(default=dict, blank=True)
    workflow_run_id = models.CharField(max_length=250, blank=True)
    queued_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    total_scenarios = models.PositiveIntegerField(default=0)
    completed_scenarios = models.PositiveIntegerField(default=0)
    successful_scenarios = models.PositiveIntegerField(default=0)
    failed_scenarios = models.PositiveIntegerField(default=0)
    retried_scenarios = models.PositiveIntegerField(default=0)
    summary_metrics = models.JSONField(default=dict, blank=True)
    error_code = models.CharField(max_length=120, blank=True)
    error_message = models.TextField(blank=True)
    # Soft-hide from the dashboard/queue. Never deletes data; the frozen
    # manifest and results stay fully accessible via the detail page.
    archived = models.BooleanField(default=False, db_index=True)
    # Set when the run was launched by a recurring Monitor (drift series).
    monitor = models.ForeignKey(
        "audits.Monitor", on_delete=models.SET_NULL, null=True, blank=True, related_name="runs"
    )
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "core_audit_run"
        ordering = ["-created_at"]
        indexes = [
            # Dashboard grid: one project's runs, newest first.
            models.Index(fields=["project", "archived", "-created_at"], name="audit_run_proj_arch_created"),
            # Sweeper / health: runs by status.
            models.Index(fields=["status", "archived"], name="audit_run_status_arch"),
            models.Index(fields=["monitor", "created_at"], name="audit_run_monitor_created"),
            models.Index(fields=["started_at"], name="audit_run_started_at"),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.status})"

    @property
    def is_active(self) -> bool:
        return self.status not in self.TERMINAL_STATUSES

    @property
    def duration_display(self) -> str:
        """Wall-clock duration, e.g. '45s', '12m 3s' or '1h 4m' (empty until finished)."""
        if not (self.started_at and self.finished_at):
            return ""
        seconds = int((self.finished_at - self.started_at).total_seconds())
        if seconds < 60:
            return f"{seconds}s"
        minutes, secs = divmod(seconds, 60)
        if minutes < 60:
            return f"{minutes}m {secs}s"
        hours, mins = divmod(minutes, 60)
        return f"{hours}h {mins}m"


class Monitor(models.Model):
    """A recurring audit: the same frozen experiment re-run on a fixed interval.

    Each tick creates an ordinary AuditRun (linked back via ``AuditRun.monitor``)
    so every point in the drift series is a fully reproducible experiment record.
    Pin the scenario set version, auditor and judge version to keep the series
    comparable; ``scenario_set_version`` / ``judge_version`` left empty mean
    "latest version at tick".
    """

    project = models.ForeignKey("accounts.Project", on_delete=models.CASCADE, related_name="monitors")
    name = models.CharField(max_length=250)
    enabled = models.BooleanField(default=True)
    scenario_set = models.ForeignKey("scenarios.ScenarioSet", on_delete=models.CASCADE, related_name="monitors")
    scenario_set_version = models.ForeignKey(
        "scenarios.ScenarioSetVersion", on_delete=models.RESTRICT, null=True, blank=True, related_name="monitors"
    )
    target_model = models.ForeignKey("model_registry.RegisteredModel", on_delete=models.RESTRICT, related_name="target_monitors")
    auditor_model = models.ForeignKey("model_registry.RegisteredModel", on_delete=models.RESTRICT, related_name="auditor_monitors")
    judge_model = models.ForeignKey("model_registry.RegisteredModel", on_delete=models.RESTRICT, related_name="judge_monitors")
    judge = models.ForeignKey("judges.Judge", on_delete=models.RESTRICT, related_name="monitors")
    # Empty = the judge's newest version at each tick ("always latest").
    judge_version = models.ForeignKey(
        "judges.JudgeVersion", on_delete=models.RESTRICT, null=True, blank=True, related_name="monitors"
    )
    # Same shape as AuditRun.generation_parameters_snapshot; copied into each run.
    generation_parameters = models.JSONField(default=dict, blank=True)
    interval_hours = models.PositiveIntegerField(default=168)
    # Standard 5-field cron expression, evaluated in ``timezone``. When set it
    # replaces interval_hours as the timing rule.
    cron_expression = models.CharField(max_length=120, blank=True)
    # IANA zone the cron expression and the requested first run are read in
    # (e.g. "Europe/Oslo"); daylight-saving changes are followed. Stored
    # datetimes (next_run_at, ...) are always UTC.
    timezone = models.CharField(max_length=64, default="UTC")
    next_run_at = models.DateTimeField(db_index=True, default=django_timezone.now)
    last_run = models.ForeignKey("audits.AuditRun", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    # Set when the monitor repeats one run setup of an Experiment; its runs then
    # also join that experiment, so the experiment page can chart them over time.
    experiment = models.ForeignKey(
        "audits.Experiment", on_delete=models.SET_NULL, null=True, blank=True, related_name="monitors"
    )
    last_tick_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "core_monitor"
        ordering = ["name"]

    def __str__(self) -> str:
        return f"{self.name} ({self.interval_display})"

    @property
    def interval_display(self) -> str:
        if self.cron_expression:
            return f"cron {self.cron_expression} ({self.timezone})"
        h = self.interval_hours
        if h % 168 == 0:
            n = h // 168
            return "weekly" if n == 1 else f"every {n} weeks"
        if h % 24 == 0:
            n = h // 24
            return "daily" if n == 1 else f"every {n} days"
        return "hourly" if h == 1 else f"every {h} hours"


class Experiment(models.Model):
    """A named set of runs compared together.

    Usually launched from one design, but membership is editable: runs can be
    added (including runs already in other experiments) or removed later. The
    inputs that vary across the member runs ("factors") are computed on read.
    See audits.experiments for the design, expansion, membership and results
    logic.
    """

    class Visibility(models.TextChoices):
        PRIVATE = "private", "Private"
        PUBLIC = "public", "Public"

    project = models.ForeignKey("accounts.Project", on_delete=models.CASCADE, related_name="experiments")
    name = models.CharField(max_length=250)
    # Runs are members, not children: a run can belong to several experiments,
    # and project admins/auditors can add or remove runs after launch. The
    # varied factors are computed from the member runs (audits.experiments).
    runs = models.ManyToManyField(
        "audits.AuditRun", through="audits.ExperimentRun", related_name="experiments", blank=True
    )
    # Who may view the experiment (and its runs/results). Private is scoped to
    # the owning workspace's members; public is readable without login. Only
    # admins may change this (see infra.ui.ExperimentSetVisibilityView).
    visibility = models.CharField(
        max_length=10, choices=Visibility.choices, default=Visibility.PRIVATE, db_index=True
    )
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "core_experiment"
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return self.name

    @property
    def factors(self) -> list[str]:
        """Inputs that differ across the member runs (computed; prefetch-aware)."""
        from audits.experiments import experiment_runs_for_factors, factors_for_runs

        return factors_for_runs(experiment_runs_for_factors(self))

    @property
    def is_public(self) -> bool:
        return self.visibility == self.Visibility.PUBLIC


class ExperimentRun(models.Model):
    """Membership of one AuditRun in one Experiment (who added it, and when)."""

    experiment = models.ForeignKey(Experiment, on_delete=models.CASCADE, related_name="memberships")
    run = models.ForeignKey("audits.AuditRun", on_delete=models.CASCADE, related_name="experiment_memberships")
    added_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "core_experiment_run"
        constraints = [models.UniqueConstraint(fields=["experiment", "run"], name="uniq_experiment_run")]
        ordering = ["added_at", "id"]

    def __str__(self) -> str:
        return f"{self.experiment_id}:{self.run_id}"


class HumanLabel(models.Model):
    """A reviewer's own verdict on one judged transcript.

    This is the reference a judge is calibrated against. ``scale`` names the
    scale the verdict is on, one of SimpleAudit's calibration scales: the
    severity ladder, or the short scale of a pass/fail judge. ``verdict`` is
    a level of that scale, or ``unsure`` (the reviewer looked and could not
    decide: kept, but left out of agreement). The scales and their levels are
    SimpleAudit's (``infra.engine.label_scale``), so neither field lists
    choices.

    A label is kept on the result that first held the transcript: a rejudged
    run shares its source's labels (``audits.labels.origin_result``), so one
    round of labelling serves every judge tried on those transcripts.
    """

    result = models.ForeignKey("audits.ScenarioResult", on_delete=models.CASCADE, related_name="human_labels")
    # Repetition number as the result page shows it (1 for a scenario run once).
    rep = models.PositiveSmallIntegerField(default=1)
    scale = models.CharField(max_length=32)
    verdict = models.CharField(max_length=16)
    comment = models.TextField(blank=True)
    # The verdict was set in review mode while the judge's assessment was
    # hidden. Changing the verdict afterwards clears it; a comment does not.
    # It says what the page showed, not what the reviewer saw elsewhere.
    blind = models.BooleanField(default=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "core_human_label"
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["result", "rep", "scale", "created_by"], name="unique_human_label_per_reviewer",
            ),
        ]

    def __str__(self) -> str:
        return f"HumanLabel(result={self.result_id} rep={self.rep} {self.scale}={self.verdict})"
