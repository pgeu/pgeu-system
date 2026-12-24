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
    def assert_delivery_failure_does_not_block_queue(self, smtp, delivery_error, receiver):
        due = timezone.now()
        first = QueuedMail.objects.create(sender='sender@example.test', receiver=receiver,
                                          fullmsg='First', sendtime=due - timedelta(seconds=1))
        second = QueuedMail.objects.create(sender='sender@example.test', receiver='second@example.test', fullmsg='Second', sendtime=due)
        smtp.return_value.sendmail.side_effect = [delivery_error, {}]
        stderr = StringIO()

        with self.assertRaisesMessage(CommandError, 'remain for retry'):
            call_command('send_queued_mail', stderr=stderr)

        self.assertTrue(QueuedMail.objects.filter(pk=first.pk).exists())
        self.assertFalse(QueuedMail.objects.filter(pk=second.pk).exists())
        self.assertEqual(smtp.return_value.sendmail.call_count, 2)
        self.assertEqual(smtp.return_value.close.call_count, 2)
        self.assertIn(type(delivery_error).__name__, stderr.getvalue())
        self.assertNotIn(receiver, stderr.getvalue())

    @patch('postgresqleu.mailqueue.management.commands.send_queued_mail.smtplib.SMTP')
    def test_rejected_email_does_not_block_the_next_message(self, smtp):
        self.assert_delivery_failure_does_not_block_queue(smtp, SMTPRecipientsRefused({}), 'first@example.test')

    @patch('postgresqleu.mailqueue.management.commands.send_queued_mail.smtplib.SMTP')
    def test_envelope_encoding_failure_does_not_block_the_next_message(self, smtp):
        error = UnicodeEncodeError('ascii', 'ä', 0, 1, 'character cannot be encoded')
        self.assert_delivery_failure_does_not_block_queue(smtp, error, 'first@exämple.test')

    @patch('postgresqleu.mailqueue.management.commands.send_queued_mail.smtplib.SMTP')
    def test_accepted_email_is_removed_when_socket_close_fails(self, smtp):
        mail = QueuedMail.objects.create(sender='sender@example.test', receiver='recipient@example.test', fullmsg='Accepted')
        smtp.return_value.sendmail.return_value = {}
        smtp.return_value.close.side_effect = OSError('socket close failed')

        call_command('send_queued_mail')

        self.assertFalse(QueuedMail.objects.filter(pk=mail.pk).exists())
        smtp.return_value.sendmail.assert_called_once()
