from django.conf import settings
from .workflow import enabled


def workflow(request):
    return {'workflow_enabled': enabled(), 'intelligence_enabled': enabled() and
        settings.OPSHUB_ML_INCIDENT_ENABLED and settings.OPSHUB_INTELLIGENCE_DASHBOARD_ENABLED}
