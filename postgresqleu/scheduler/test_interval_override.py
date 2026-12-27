from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.test import RequestFactory, TestCase
from django.utils import timezone

from .forms import ScheduledJobForm
from .management.commands.scheduled_jobs_runner import Command
from .models import ScheduledJob
from .util import reschedule_job


class IntervalOverrideTests(TestCase):
    def setUp(self):
        self.job = ScheduledJob(
            app='postgresqleu.scheduler', command='interval_test', description='Fixture',
            scheduled_interval=timedelta(minutes=30), enabled=True,
        )

    def test_override_form_preserves_unset_and_positive_values(self):
        request = RequestFactory().post('/unused')
        for value, expected in (('-00:00:30', None), ('', None), ('00:00:00', timedelta(0)), ('00:00:30', timedelta(seconds=30))):
            with self.subTest(value=value):
                initial = ScheduledJobForm(request, None, instance=self.job)
                form = ScheduledJobForm(request, None, instance=self.job, data={
                    'app': self.job.app, 'command': self.job.command, 'description': self.job.description,
                    '_validator': initial['_validator'].value(), 'enabled': 'on', 'override_interval': value,
                })
                if value.startswith('-'):
                    self.assertFalse(form.is_valid())
                    self.assertIn('override_interval', form.errors)
                else:
                    self.assertTrue(form.is_valid(), form.errors)
                    self.assertEqual(form.cleaned_data['override_interval'], expected)

    def test_next_run_respects_overrides_and_fallback(self):
        self.job.lastrun = timezone.now()
        for override in (None, timedelta(0), timedelta(seconds=-30), timedelta(seconds=30)):
            with self.subTest(override=override):
                self.job.override_interval = override
                reschedule_job(self.job, save=False)
                expected_interval = override if override and override > timedelta(0) else self.job.scheduled_interval
                self.assertEqual(self.job.nextrun, self.job.lastrun + expected_interval)

    def test_worker_reschedules_a_legacy_negative_override(self):
        ScheduledJob.objects.update(enabled=False)
        now = timezone.now()
        self.job.nextrun = now - timedelta(minutes=1)
        self.job.override_interval = timedelta(seconds=-30)
        self.job.save()
        with patch('django.utils.timezone.now', return_value=now):
            with patch('postgresqleu.scheduler.management.commands.scheduled_jobs_runner.load_command_class',
                       return_value=SimpleNamespace(ScheduledJob=object())):
                command = Command()
                with patch.object(command, 'run_job', side_effect=[True, RuntimeError('Second run')]) as run_job:
                    command.run_pending_jobs()
        self.job.refresh_from_db()
        run_job.assert_called_once()
        self.assertEqual(self.job.nextrun, now + self.job.scheduled_interval)
        self.assertTrue(self.job.enabled)

    def test_worker_can_wait_after_a_trigger_only_job_with_a_legacy_override(self):
        class WaitReached(Exception):
            pass

        ScheduledJob.objects.update(enabled=False)
        now = timezone.now()
        self.job.scheduled_interval = None
        self.job.nextrun = now - timedelta(minutes=1)
        self.job.override_interval = timedelta(seconds=-30)
        self.job.save()
        command = Command()
        with patch('django.utils.timezone.now', return_value=now), \
                patch('postgresqleu.scheduler.management.commands.scheduled_jobs_runner.load_command_class',
                      return_value=SimpleNamespace(ScheduledJob=object())), \
                patch.object(command, 'run_job', return_value=True) as run_job, \
                patch.object(command, 'wait_for_notification', side_effect=WaitReached) as wait:
            with self.assertRaises(WaitReached):
                command.inner_handle()
        self.job.refresh_from_db()
        run_job.assert_called_once()
        wait.assert_called_once_with(600)
        self.assertIsNone(self.job.nextrun)
        self.assertTrue(self.job.enabled)
