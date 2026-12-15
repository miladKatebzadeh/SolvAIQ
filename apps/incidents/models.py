from django.db import models


class Incident(models.Model):
    class Source(models.TextChoices):
        DOCKER = 'docker', 'Docker'
        JENKINS = 'jenkins', 'Jenkins'
        PROMETHEUS = 'prometheus', 'Prometheus'
        ALERTMANAGER = 'alertmanager', 'Alertmanager'

    class Severity(models.TextChoices):
        CRITICAL = 'critical', 'Critical'
        HIGH = 'high', 'High'
        MEDIUM = 'medium', 'Medium'
        LOW = 'low', 'Low'

    class Status(models.TextChoices):
        OPEN = 'open', 'Open'
        ACKNOWLEDGED = 'acknowledged', 'Acknowledged'
        INVESTIGATING = 'investigating', 'Investigating'
        RESOLVED = 'resolved', 'Resolved'

    fingerprint = models.CharField(max_length=64, unique=True)
    source = models.CharField(max_length=20, choices=Source.choices)
    resource = models.CharField(max_length=255)
    title = models.CharField(max_length=240)
    description = models.TextField(blank=True, default='')
    severity = models.CharField(max_length=12, choices=Severity.choices, default=Severity.MEDIUM)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.OPEN)
    owner = models.CharField(max_length=150, blank=True, default='')
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField()
    resolved_at = models.DateTimeField(null=True, blank=True)
    occurrence_count = models.PositiveIntegerField(default=1)
    last_occurrence_key = models.CharField(max_length=255, blank=True, default='')
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-last_seen', '-id']
        indexes = [
            models.Index(fields=['source', 'status'], name='inc_source_status_idx'),
            models.Index(fields=['status', 'severity'], name='inc_status_severity_idx'),
            models.Index(fields=['last_seen'], name='inc_last_seen_idx'),
        ]

    def __str__(self):
        return f'[{self.severity}] {self.title}'


class IncidentEvent(models.Model):
    class EventType(models.TextChoices):
        HANDOFF = 'handoff', 'Handoff'
        CREATED = 'created', 'Created'
        OCCURRENCE = 'occurrence', 'New occurrence'
        REOPENED = 'reopened', 'Reopened'
        RESOLVED = 'resolved', 'Resolved'
        STATUS_CHANGED = 'status_changed', 'Status changed'

    incident = models.ForeignKey(Incident, related_name='events', on_delete=models.CASCADE)
    event_type = models.CharField(max_length=24, choices=EventType.choices)
    actor = models.CharField(max_length=160, default='system')
    message = models.TextField(blank=True, default='')
    payload = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'id']
        indexes = [
            models.Index(fields=['incident', 'created_at'], name='inc_event_created_idx'),
        ]

    def __str__(self):
        return f'{self.incident_id}: {self.event_type}'


class MLSignalRecord(models.Model):
    """Immutable signal snapshot with a separately reviewed decision."""
    class State(models.TextChoices):
        PENDING = 'pending', 'Pending'
        PROMOTED = 'promoted', 'Promoted'
        DISMISSED = 'dismissed', 'Dismissed'

    signal_id = models.CharField(max_length=64, primary_key=True)
    resource = models.CharField(max_length=255)
    kind = models.CharField(max_length=32)
    observed_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    snapshot = models.JSONField()
    captured_at = models.DateTimeField(auto_now_add=True)
    state = models.CharField(max_length=12, choices=State.choices, default=State.PENDING)
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_actor = models.CharField(max_length=160, blank=True, default='')
    incident = models.ForeignKey(Incident, related_name='ml_signals',
        on_delete=models.PROTECT, null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['state', 'expires_at'], name='mlsig_state_exp_idx'),
            models.Index(fields=['resource', '-observed_at'], name='mlsig_resource_time_idx'),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(expires_at__gt=models.F('observed_at')),
                name='mlsig_positive_lifetime'),
            models.CheckConstraint(condition=(
                models.Q(state='pending', decided_at__isnull=True, incident__isnull=True) |
                models.Q(state='dismissed', decided_at__isnull=False, incident__isnull=True) |
                models.Q(state='promoted', decided_at__isnull=False, incident__isnull=False)),
                name='mlsig_decision_consistent'),
        ]
