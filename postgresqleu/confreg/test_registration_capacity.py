from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import date, timedelta
from threading import Event
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connections
from django.http import HttpResponse
from django.test import RequestFactory, TransactionTestCase
from django.utils import timezone

from .models import Conference, ConferenceRegistration, ConferenceSeries, RegistrationType, RegistrationWaitlistEntry
from .views import confirmreg


class RegistrationCapacityTests(TransactionTestCase):
    def setUp(self):
        series = ConferenceSeries.objects.create(name='Test series')
        self.conference = Conference.objects.create(
            series=series, urlname='capacity', conferencename='Capacity', attendees_before_waitlist=1,
            startdate=date(2030, 1, 1), enddate=date(2030, 1, 2),
        )
        regtype = RegistrationType.objects.create(conference=self.conference, regtype='General')
        self.registrations = []
        for name in ('first', 'second'):
            user = User.objects.create_user(username=name, email=name + '@example.test')
            self.registrations.append(ConferenceRegistration.objects.create(
                conference=self.conference, regtype=regtype, attendee=user, registrator=user, email=user.email,
                created=timezone.now(), regtoken=user.username.ljust(64, '0'), idtoken=user.username, publictoken=user.username,
            ))

    def confirm(self, user):
        request = RequestFactory().post('/events/capacity/register/confirm/', {'submit': 'Confirm and finish'})
        request.user = user
        return confirmreg(request, self.conference.urlname)

    def test_two_registrations_cannot_confirm_the_last_place(self):
        first, second = [registration.attendee for registration in self.registrations]
        first_saved = Event()
        second_started = Event()
        release_first = Event()

        def notify(registration):
            if registration.attendee_id == first.pk:
                first_saved.set()
                if not release_first.wait(10):
                    raise TimeoutError('First registration was not released')

        def confirm(user):
            try:
                if user.pk == second.pk:
                    second_started.set()
                return self.confirm(user)
            finally:
                connections.close_all()

        with patch('postgresqleu.confreg.views.notify_reg_confirmed', side_effect=notify), patch(
            'postgresqleu.confreg.views.render_conference_response',
            side_effect=lambda request, conf, page, template, context: HttpResponse(template),
        ), ThreadPoolExecutor(max_workers=2) as threads:
            first_result = threads.submit(confirm, first)
            try:
                self.assertTrue(first_saved.wait(5))
                second_result = threads.submit(confirm, second)
                self.assertTrue(second_started.wait(5))
                with self.assertRaises(TimeoutError):
                    second_result.result(timeout=1)
            finally:
                release_first.set()
            self.assertEqual(first_result.result(timeout=5).status_code, 302)
            self.assertEqual(second_result.result(timeout=5).content, b'confreg/offer_waitlist.html')

        self.assertEqual(ConferenceRegistration.objects.filter(conference=self.conference, payconfirmedat__isnull=False).count(), 1)

    @patch('postgresqleu.confreg.views.notify_reg_confirmed')
    def test_existing_waitlist_offer_and_confirmed_retry_keep_their_behavior(self, notify):
        first, second = self.registrations
        first.payconfirmedat = timezone.now()
        first.save(update_fields=['payconfirmedat'])
        RegistrationWaitlistEntry.objects.create(
            registration=second, offeredon=timezone.now(), offerexpires=timezone.now() + timedelta(hours=1),
        )

        self.assertEqual(self.confirm(first.attendee).status_code, 302)
        notify.assert_not_called()
        self.assertEqual(self.confirm(second.attendee).status_code, 302)
        second.refresh_from_db()
        self.assertIsNotNone(second.payconfirmedat)
        notify.assert_called_once_with(second)
