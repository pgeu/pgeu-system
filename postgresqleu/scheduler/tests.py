from datetime import timedelta
from select import select as select_socket
from types import SimpleNamespace
from unittest.mock import patch

from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase
from django.utils import timezone

from .management.commands.scheduled_jobs_runner import Command
from .models import ScheduledJob, SchedulerConfig


class ScheduledJobsRunnerTests(TransactionTestCase):
    def test_empty_schedule_waits_and_notices_new_jobs(self):
        SchedulerConfig.objects.update_or_create(pk=1, defaults={'hold_all_jobs': False})
        ScheduledJob.objects.update(enabled=False)
        ScheduledJob.objects.create(app='scheduler', command='undated_job', description='Undated job')
        command = Command()
        waits = []
        sender = connection.copy()
        self.addCleanup(sender.close)

        def notify_when_enabled(readers, writers, errors, timeout):
            waits.append(timeout)
            if len(waits) == 1:
                ScheduledJob.objects.create(app='scheduler', command='synthetic_job', description='Synthetic job',
                                            nextrun=timezone.now() + timedelta(seconds=30))
                with sender.cursor() as cursor:
                    cursor.execute('NOTIFY pgeu_scheduled_job')
                ready = select_socket(readers, writers, errors, 5)
                self.assertEqual(ready[0], readers)
                return ready
            raise StopIteration

        with patch.object(command, 'run_pending_jobs') as run, patch(
            'postgresqleu.scheduler.management.commands.scheduled_jobs_runner.select.select', side_effect=notify_when_enabled,
        ):
            with self.assertRaises(StopIteration):
                command.inner_handle()

        self.assertEqual(run.call_count, 2)
        self.assertEqual(waits[0], 600)
        self.assertIn(waits[1], range(25, 32))


class SchedulerNotificationTests(SimpleTestCase):
    @patch('postgresqleu.scheduler.management.commands.scheduled_jobs_runner.select.select')
    @patch('postgresqleu.scheduler.management.commands.scheduled_jobs_runner.connection')
    def test_buffered_notification_skips_waiting_on_the_socket(self, connection, select):
        connection.connection = SimpleNamespace(notifies=[object()])
        Command().wait_for_notification(600)
        select.assert_not_called()
