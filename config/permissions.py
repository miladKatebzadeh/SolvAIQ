import os
from secrets import compare_digest

from rest_framework.permissions import BasePermission


def matches(request, variable, header):
    expected = os.getenv(variable, '').strip()
    supplied = request.headers.get(header, '')
    return (32 <= len(expected) <= 4096 and not expected.startswith('REPLACE_')
            and len(supplied) <= 4096
            and compare_digest(supplied.encode('utf-8'), expected.encode('utf-8')))


class OptionalAPIKey(BasePermission):
    """The historical class name is retained for existing imports."""

    def has_permission(self, request, view):
        return matches(request, 'OPSHUB_API_KEY', 'X-API-Key')


def admin_key(request):
    return (matches(request, 'OPSHUB_ADMIN_KEY', 'X-OpsHub-Admin-Key')
            and os.environ['OPSHUB_ADMIN_KEY'].strip() != os.getenv('OPSHUB_API_KEY', '').strip())


class ToolAdmin(OptionalAPIKey):
    def has_permission(self, request, view):
        return super().has_permission(request, view) and admin_key(request)


class SettingsAdmin(OptionalAPIKey):
    def has_permission(self, request, view):
        # Hosted requests have already passed RuntimeBoundary's workspace binding.
        return super().has_permission(request, view) and (
            bool(os.getenv('OPSHUB_WORKSPACE_ID')) or admin_key(request))
