from django.urls import include, path
from apps.core.views import health
from apps.dashboard.views import root
from apps.dashboard.workflow_views import gateway_stop_state
from config.readiness import ready

urlpatterns = [
    path('', root, name='root'),
    path('readyz/', ready, name='ready'),
    path('ui/', include('apps.dashboard.urls')),
    path('api/health/', health),
    path('api/remediation/stop-state/', gateway_stop_state),
    path('api/', include('apps.core.urls')), 
    path('api/mcp/', include('apps.mcp.urls')),
    path('api/knowledge/', include('apps.knowledge.urls')),
    path('api/audit/', include('apps.audit.urls')),
    path('api/incidents/', include('apps.incidents.urls')),
]
