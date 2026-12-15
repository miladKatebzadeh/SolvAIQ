import uuid

from django.conf import settings
from django.db import models


class DiagnosticJob(models.Model):
    class Status(models.TextChoices):
        QUEUED = 'queued', 'Queued'
        RUNNING = 'running', 'Running'
        COMPLETE = 'complete', 'Complete'
        FAILED = 'failed', 'Failed'

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    incident = models.ForeignKey('incidents.Incident', null=True, blank=True, on_delete=models.PROTECT)
    parent = models.ForeignKey('self', null=True, blank=True, on_delete=models.SET_NULL)
    question = models.CharField(max_length=4000)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.QUEUED)
    result = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    # Dispatch reservation and execution lease for the Celery backend.
    attempts = models.PositiveSmallIntegerField(default=0)
    dispatch_after = models.DateTimeField(null=True, blank=True)
    dispatch_token = models.UUIDField(null=True, blank=True, editable=False)
    lease_expires_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        constraints = [
            models.UniqueConstraint(fields=['owner'], condition=models.Q(status__in=['queued', 'running']),
                name='dashboard_one_active_diagnostic_per_user'),
        ]
        indexes = [
            models.Index(fields=['status', 'created_at'], name='dashboard_diag_queue_idx'),
            models.Index(fields=['status', 'dispatch_after'], name='dashboard_diag_dispatch_idx'),
            models.Index(fields=['status', 'lease_expires_at'], name='dashboard_diag_lease_idx'),
        ]


class RemediationPlan(models.Model):
    class State(models.TextChoices):
        PROPOSED = 'proposed', 'Awaiting review'
        APPROVED = 'approved', 'Approved for manual work'
        REJECTED = 'rejected', 'Rejected'
        EXPIRED = 'expired', 'Expired'
        CANCELLED = 'cancelled', 'Cancelled'
        INVALIDATED = 'invalidated', 'Invalidated by changed evidence'
        MANUAL = 'manual', 'Manual work in progress'
        VERIFY = 'verify', 'Awaiting independent verification'
        PASSED = 'verification_passed', 'Human verification passed'
        FAILED = 'verification_failed', 'Human verification failed'

    job = models.OneToOneField(DiagnosticJob, on_delete=models.PROTECT, related_name='remediation_plan')
    incident = models.ForeignKey('incidents.Incident', on_delete=models.PROTECT)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='remediation_plans')
    state = models.CharField(max_length=24, choices=State.choices, default=State.PROPOSED)
    scope = models.JSONField()
    report_snapshot = models.JSONField()
    steps = models.TextField()
    rollback = models.TextField()
    verification = models.TextField()
    digest = models.CharField(max_length=64)
    schema_version = models.PositiveSmallIntegerField(default=1)
    policy_snapshot = models.JSONField(default=dict, blank=True)
    action_snapshot = models.JSONField(default=list, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        indexes = [models.Index(fields=['state', 'expires_at'], name='dashboard_plan_expiry_idx')]
        permissions = [
            ('review_remediationplan', 'Can approve or reject remediation plans'),
            ('verify_remediationplan', 'Can independently verify manual remediation'),
        ]
        constraints = [models.UniqueConstraint(fields=['incident'],
            condition=models.Q(state__in=['proposed', 'approved', 'manual', 'verify']),
            name='dashboard_one_active_plan_per_incident')]


class PlanEvent(models.Model):
    ai_rating = models.CharField(max_length=12, default='', blank=True)
    plan = models.ForeignKey(RemediationPlan, on_delete=models.PROTECT, related_name='events')
    actor = models.CharField(max_length=160)
    actor_id_snapshot = models.CharField(max_length=64, blank=True)
    from_state = models.CharField(max_length=24, blank=True)
    to_state = models.CharField(max_length=24)
    note = models.TextField(blank=True)
    digest = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'pk']


class IsolatedRun(models.Model):
    """One explicit grant and at most one attempt per approved plan."""
    plan = models.OneToOneField(RemediationPlan, on_delete=models.PROTECT, related_name='isolated_run')
    approval = models.OneToOneField(PlanEvent, on_delete=models.PROTECT)
    status = models.CharField(max_length=16, default='ready')
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    results = models.JSONField(default=list, blank=True)


class RecoveryCheck(models.Model):
    """Bounded observation window following a human outcome report."""
    plan = models.OneToOneField(RemediationPlan, on_delete=models.PROTECT, related_name='recovery')
    report = models.OneToOneField(PlanEvent, on_delete=models.PROTECT)
    status = models.CharField(max_length=20, default='pending')
    reason = models.CharField(max_length=160, default='Waiting for post-report telemetry.')
    checked_at = models.DateTimeField(db_index=True)
    deadline = models.DateTimeField()
    samples = models.JSONField(default=list, blank=True)
    baseline = models.CharField(max_length=64, blank=True)


class RemediationRehearsal(models.Model):
    """One simulation grant per plan. Never a live execution authorization."""
    plan = models.OneToOneField(RemediationPlan, on_delete=models.PROTECT, related_name='rehearsal')
    approval = models.OneToOneField(PlanEvent, on_delete=models.PROTECT)
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    plan_digest = models.CharField(max_length=64)
    target = models.JSONField()
    revision = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    simulated_at = models.DateTimeField(null=True, blank=True)
    result = models.JSONField(default=dict, blank=True)

    class Meta:
        permissions = [
            ('review_remediationrehearsal', 'Can grant a remediation simulation'),
            ('run_remediationrehearsal', 'Can consume a remediation simulation grant'),
        ]


class RemediationPreflight(models.Model):
    """Single read-only live observation attempt, never a dispatch grant."""
    rehearsal = models.OneToOneField(RemediationRehearsal, on_delete=models.PROTECT, related_name='preflight')
    revision = models.CharField(max_length=64)
    status = models.CharField(max_length=16, default='started')
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()
    observation = models.JSONField(default=dict, blank=True)

    class Meta:
        permissions = [('run_remediationpreflight', 'Can request one live read-only target observation')]


class RemediationDispatch(models.Model):
    """Independent live grant and permanent one-shot fence until reconciliation exists."""
    plan = models.OneToOneField(RemediationPlan, on_delete=models.PROTECT, related_name='dispatch')
    preflight = models.OneToOneField(RemediationPreflight, on_delete=models.PROTECT)
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    revision = models.CharField(max_length=64)
    request_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    resource = models.CharField(max_length=255)
    container_id = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    claimed_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=16, default='ready')

    class Meta:
        permissions = [
            ('review_remediationdispatch', 'Can grant one live restart request'),
            ('run_remediationdispatch', 'Can dispatch one approved live restart request'),
        ]
        constraints = [
            models.UniqueConstraint(fields=['resource'], condition=models.Q(claimed_at__isnull=False),
                name='dashboard_dispatch_resource_once'),
            models.UniqueConstraint(fields=['container_id'], condition=models.Q(claimed_at__isnull=False),
                name='dashboard_dispatch_container_once'),
        ]


class RecoveryEscalation(models.Model):
    """Immutable failure snapshot and one independent acknowledgement; no action grant."""
    dispatch = models.OneToOneField(RemediationDispatch, on_delete=models.PROTECT, related_name='escalation')
    reason = models.CharField(max_length=32)
    snapshot = models.JSONField()
    revision = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.TextField(blank=True)

    class Meta:
        permissions = [('review_recoveryescalation', 'Can acknowledge live recovery escalation')]


class RemediationStopControl(models.Model):
    """Singleton live dispatch interlock; missing row means stopped."""
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    stopped = models.BooleanField(default=True)
    epoch = models.UUIDField(default=uuid.uuid4, editable=False)
    resume_requested_at = models.DateTimeField(null=True, blank=True)
    resume_requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        null=True, blank=True, related_name='+')

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(id=1), name='dashboard_stop_singleton')]
        permissions = [
            ('stop_remediation', 'Can stop secure remediation and request resumption'),
            ('resume_remediation', 'Can independently approve secure remediation resumption'),
        ]


class CompensationCase(models.Model):
    """Human-only handoff for an irreversible live restart."""
    escalation = models.OneToOneField(RecoveryEscalation, on_delete=models.PROTECT, related_name='compensation')
    snapshot = models.JSONField()
    proposal = models.TextField()
    revision = models.CharField(max_length=64)
    state = models.CharField(max_length=20, default='proposed')
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    expires_at = models.DateTimeField()
    report = models.TextField(blank=True)
    review_note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        permissions = [
            ('review_compensationcase', 'Can review a manual compensation proposal'),
            ('verify_compensationcase', 'Can independently review compensation evidence'),
        ]


class ControlledConfigChange(models.Model):
    """One bounded reversible setting change; no external provider execution."""
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    approver = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    rollback_approver = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    verifier = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    snapshot = models.JSONField()
    revision = models.CharField(max_length=64)
    state = models.CharField(max_length=24, default='proposed')
    expected_version = models.PositiveBigIntegerField()
    epoch = models.UUIDField()
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        permissions = [
            ('run_configrollback', 'Can propose and apply a bounded configuration change or restore'),
            ('review_configrollback', 'Can independently grant a configuration change or restore'),
            ('verify_configrollback', 'Can independently verify a configuration restore'),
        ]


class HealingAssessment(models.Model):
    """Latest advisory evaluation; audit retains material decision changes."""
    incident = models.OneToOneField('incidents.Incident', on_delete=models.PROTECT, related_name='healing_assessment')
    snapshot = models.JSONField(default=dict)
    decision = models.CharField(max_length=24)
    digest = models.CharField(max_length=64)
    evaluated_at = models.DateTimeField()

    class Meta:
        permissions = [('view_healing_policy', 'Can view self-healing policy assessments')]
