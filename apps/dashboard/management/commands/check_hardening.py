from django.core.management.base import BaseCommand, CommandError

from config.hardening import errors


class Command(BaseCommand):
    help = 'Check the non-executing hardened runtime profile; never prints secret values.'

    def handle(self, *args, **options):
        problems = errors()
        if problems:
            raise CommandError('Hardening preflight blocked: ' + ', '.join(problems))
        self.stdout.write('Static hardened runtime checks passed; host/network/DR validation still required.')
