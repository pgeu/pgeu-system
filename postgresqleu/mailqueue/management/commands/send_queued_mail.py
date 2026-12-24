# Script to send off all queued email.
#
# This script is intended to be run frequently from cron. We queue things
# up in the db so that they get automatically rolled back as necessary,
# but once we reach this point we're just going to send all of them one
# by one.
#
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.conf import settings
from django.utils import timezone

import smtplib
from contextlib import suppress

from postgresqleu.mailqueue.models import QueuedMail


class Command(BaseCommand):
    help = 'Send queued mail'

    def handle(self, *args, **options):
        # Grab advisory lock, if available. Lock id is just a random number
        # since we only need to interlock against ourselves.
        with connection.cursor() as curs:
            curs.execute("SELECT pg_try_advisory_lock(72181378)")
            if not curs.fetchone()[0]:
                raise CommandError("Failed to get advisory lock, existing send_queued_mail process stuck?")

        failures = 0
        try:
            for mail in QueuedMail.objects.filter(sendtime__lte=timezone.now()).iterator():
                try:
                    smtp = smtplib.SMTP(getattr(settings, 'SMTPSERVER', 'localhost'), timeout=10)
                    try:
                        smtp.sendmail(mail.sender, mail.receiver, mail.fullmsg.encode('utf-8'))
                    finally:
                        # The delivery result comes from sendmail, even if closing the socket fails.
                        with suppress(OSError):
                            smtp.close()
                except (OSError, UnicodeError) as exc:
                    failures += 1
                    self.stderr.write('Queued mail {} failed: {}'.format(mail.pk, type(exc).__name__))
                    continue
                mail.delete()
        finally:
            with connection.cursor() as curs:
                curs.execute("SELECT pg_advisory_unlock(72181378)")

        if failures:
            raise CommandError('{} queued message(s) remain for retry'.format(failures))
