import uuid

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import MCPCallEvent


@override_settings(OPSHUB_DJANGO_UI_ENABLED=True)
class GovernanceViewTests(TestCase):
    def test_staff_permission_and_escaped_read_only_view(self):
        user = get_user_model().objects.create_user('governance-staff', is_staff=True)
        MCPCallEvent.objects.create(id=uuid.uuid4(), call_id=uuid.uuid4(), client_id='client-a',
            tool='get_incident', phase='denied', reason='tool_policy', created_at=timezone.now())
        path = reverse('dashboard:mcp_governance')
        self.client.force_login(user)
        self.assertEqual(self.client.get(path).status_code,403)
        user.user_permissions.add(Permission.objects.get(codename='view_mcpcallevent'))
        self.assertContains(self.client.get(path+'?phase=denied'),'client-a')
        self.assertNotContains(self.client.get(path+'?phase=success'),'client-a')
        self.assertEqual(self.client.post(path).status_code,405)
