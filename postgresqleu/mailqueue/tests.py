from datetime import timedelta
from io import StringIO
from smtplib import SMTPRecipientsRefused
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from .models import QueuedMail


class MailQueueTests(TestCase):
    @patch('postgresqleu.mailqueue.management.commands.send_queued_mail.smtplib.SMTP')
    def test_rejected_email_does_not_block_the_next_message(self, smtp):
        due = timezone.now()
        first = QueuedMail.objects.create(sender='sender@example.test', receiver='first@example.test',
                                          fullmsg='First', sendtime=due - timedelta(seconds=1))
        second = QueuedMail.objects.create(sender='sender@example.test', receiver='second@example.test', fullmsg='Second', sendtime=due)
        smtp.return_value.sendmail.side_effect = [SMTPRecipientsRefused({}), {}]

        with self.assertRaisesMessage(CommandError, 'remain for retry'):
            call_command('send_queued_mail', stderr=StringIO())

        self.assertTrue(QueuedMail.objects.filter(pk=first.pk).exists())
        self.assertFalse(QueuedMail.objects.filter(pk=second.pk).exists())
        self.assertEqual(smtp.return_value.sendmail.call_count, 2)
        self.assertEqual(smtp.return_value.close.call_count, 2)

    @patch('postgresqleu.mailqueue.management.commands.send_queued_mail.smtplib.SMTP')
    def test_accepted_email_is_removed_when_socket_close_fails(self, smtp):
        mail = QueuedMail.objects.create(sender='sender@example.test', receiver='recipient@example.test', fullmsg='Accepted')
        smtp.return_value.sendmail.return_value = {}
        smtp.return_value.close.side_effect = OSError('socket close failed')

        call_command('send_queued_mail')

        self.assertFalse(QueuedMail.objects.filter(pk=mail.pk).exists())
        smtp.return_value.sendmail.assert_called_once()
