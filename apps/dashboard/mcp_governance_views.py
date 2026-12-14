from datetime import timedelta

from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Count
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_safe

from apps.audit.models import MCPCallEvent
from .views import operator_view


@operator_view
@require_safe
def governance(request):
    if not request.user.has_perm('audit.view_mcpcallevent'):
        raise PermissionDenied
    recent = MCPCallEvent.objects.filter(created_at__gte=timezone.now()-timedelta(hours=24))
    counts = {row['phase']: row['total'] for row in recent.values('phase').annotate(total=Count('id'))}
    rows = recent
    phase = request.GET.get('phase', '')
    if phase in ('started', 'success', 'denied', 'error'):
        rows = rows.filter(phase=phase)
    else:
        phase = ''
    page = Paginator(rows, 50).get_page(request.GET.get('page'))
    return render(request, 'dashboard/mcp_governance.html', {'page': page, 'phase': phase, 'counts': counts})
