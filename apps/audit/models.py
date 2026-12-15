from django.db import models

class AuditEvent(models.Model):
    actor = models.CharField(max_length=160, default='system')
    action = models.CharField(max_length=80)
    resource_type = models.CharField(max_length=80)
    resource_id = models.CharField(max_length=120, blank=True)
    payload = models.JSONField(default=dict, blank=True)
    outcome = models.CharField(max_length=20, default='success')
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering = ['-created_at']


class MCPCallEvent(models.Model):
    """Separate append-only event stream; no exposure through legacy AuditEvent API."""
    id = models.UUIDField(primary_key=True, editable=False)
    call_id = models.UUIDField()
    request_id = models.UUIDField(null=True)
    client_id = models.CharField(max_length=128)
    tool = models.CharField(max_length=40)
    incident_id = models.BigIntegerField(null=True)
    phase = models.CharField(max_length=12, choices=[
        ('started', 'Started'), ('success', 'Success'), ('denied', 'Denied'), ('error', 'Error')])
    reason = models.CharField(max_length=40, blank=True)
    duration_ms = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField()

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(fields=['-created_at'], name='mcp_event_time_idx'),
            models.Index(fields=['client_id', '-created_at'], name='mcp_event_client_idx'),
            models.Index(fields=['call_id'], name='mcp_event_call_idx'),
        ]
