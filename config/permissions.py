import os
from secrets import compare_digest

from django.conf import settings

from rest_framework.permissions import BasePermission


class OptionalAPIKey(BasePermission):
    """Open for local development. When OPSHUB_API_KEY is set, require X-API-Key."""

    def has_permission(self, request, view):
        expected = os.getenv('OPSHUB_API_KEY', '').strip()
        if not expected:
            return not settings.OPSHUB_HARDENED_RUNTIME
        supplied = request.headers.get('X-API-Key', '')
        return (len(supplied) <= 4096 and len(expected) <= 4096
                and compare_digest(supplied.encode('utf-8'), expected.encode('utf-8')))
