from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command, CommandError
from django.test import TestCase


class BootstrapAdminTests(TestCase):
    def run_bootstrap(self, username='', password=''):
        out = StringIO()
        with patch.dict('os.environ', {
            'OPSHUB_BOOTSTRAP_ADMIN_USERNAME': username,
            'OPSHUB_BOOTSTRAP_ADMIN_PASSWORD': password,
        }):
            call_command('bootstrap_admin', stdout=out)
        return out.getvalue()

    def test_no_configuration_is_safe(self):
        self.run_bootstrap()
        self.assertFalse(get_user_model().objects.exists())

    def test_creates_initial_admin_and_never_resets_it(self):
        password = 'long-private-test-password!'
        self.assertNotIn(password, self.run_bootstrap('milad', password))
        user = get_user_model().objects.get(username='milad')
        self.assertTrue(user.is_staff and user.is_superuser and user.is_active)
        self.assertTrue(user.check_password(password))
        before = user.password
        self.run_bootstrap('milad', 'another-test-password!')
        self.run_bootstrap('second', 'another-test-password!')
        user.refresh_from_db()
        self.assertEqual(user.password, before)
        self.assertEqual(get_user_model().objects.count(), 1)

    def test_incomplete_or_example_credentials_are_rejected(self):
        for username, password in [('milad', ''), ('', 'long-private-test-password!'),
                                   ('milad', 'short'), ('milad', 'REPLACE_WITH_EXAMPLE_PASSWORD')]:
            with self.subTest(username=username), self.assertRaises(CommandError):
                self.run_bootstrap(username, password)
        self.assertFalse(get_user_model().objects.exists())

    def test_existing_regular_user_is_not_promoted(self):
        user = get_user_model().objects.create_user(username='milad', password='old')
        with self.assertRaises(CommandError):
            self.run_bootstrap('milad', 'long-private-test-password!')
        user.refresh_from_db()
        self.assertFalse(user.is_staff or user.is_superuser)
        self.assertTrue(user.check_password('old'))

    def test_existing_inactive_admin_is_not_replaced(self):
        get_user_model().objects.create_superuser(username='old', password='old', is_active=False)
        self.run_bootstrap('new', 'long-private-test-password!')
        self.assertEqual(get_user_model().objects.count(), 1)
