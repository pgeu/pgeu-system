import json
from datetime import date, datetime, timedelta, timezone as datetime_timezone
from pathlib import Path

import reportlab

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import RequestFactory, TestCase
from django.utils import timezone

from .checkin import CHECKIN_SEARCH_LIMIT, api as checkin_api
from .forms import ConferenceRegistrationForm
from .models import Conference, ConferenceAdditionalOption, ConferenceRegistration, ConferenceSeries, ConferenceSession
from .models import PendingAdditionalOrder, RegistrationType, Room, Speaker, Track
from .pdfschedule import build_complete_pdf_schedule, build_linear_pdf_schedule


class RegistrationQueryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username='scanner', email='scanner@example.test')
        series = ConferenceSeries.objects.create(name='Test series')
        cls.conference = Conference.objects.create(
            series=series, urlname='queries', conferencename='Queries', checkinactive=True,
            startdate=date(2030, 1, 1), enddate=date(2030, 1, 2),
        )
        cls.regtype = RegistrationType.objects.create(conference=cls.conference, regtype='General')

    def test_checkin_search_bounds_results_and_queries(self):
        confirmed = timezone.now()
        registrations = ConferenceRegistration.objects.bulk_create([
            ConferenceRegistration(
                conference=self.conference, regtype=self.regtype, registrator=self.user,
                attendee=self.user if index == 0 else None, firstname=f'Match {index:02d}',
                email=f'{index}@example.test', created=confirmed, payconfirmedat=confirmed,
                regtoken=f'{index:064x}', idtoken=f'id-{index}', publictoken=f'public-{index}',
            ) for index in range(CHECKIN_SEARCH_LIMIT + 2)
        ])
        self.conference.checkinprocessors.add(registrations[0])
        request = RequestFactory().get('/unused', {'search': 'match'})

        with self.assertNumQueries(6):
            response = checkin_api(request, self.conference.urlname, registrations[0].regtoken, 'search')

        payload = json.loads(response.content)
        self.assertTrue(payload['truncated'])
        self.assertEqual(len(payload['regs']), CHECKIN_SEARCH_LIMIT)
        self.assertEqual(payload['regs'][0]['type'], 'General')

        request = RequestFactory().get('/unused')
        response = checkin_api(request, self.conference.urlname, registrations[0].regtoken, 'search')
        self.assertEqual(json.loads(response.content), {'regs': [], 'truncated': False})

    def test_option_validation_batches_counts_and_preserves_conflicts(self):
        options = ConferenceAdditionalOption.objects.bulk_create([
            ConferenceAdditionalOption(conference=self.conference, name=f'Option {index}', maxcount=10)
            for index in range(8)
        ])
        form = ConferenceRegistrationForm(self.user, instance=ConferenceRegistration(conference=self.conference))
        form.cleaned_data = {'additionaloptions': ConferenceAdditionalOption.objects.filter(conference=self.conference)}
        with self.assertNumQueries(4):
            self.assertEqual(len(form.clean_additionaloptions()), len(options))

        options[0].mutually_exclusive.add(options[1])
        form.cleaned_data = {'additionaloptions': ConferenceAdditionalOption.objects.filter(conference=self.conference)}
        with self.assertRaisesMessage(ValidationError, 'cannot be ordered at the same time'):
            form.clean_additionaloptions()

    def test_option_capacity_counts_reserved_and_unpaid_but_excludes_paid_orders(self):
        option = ConferenceAdditionalOption.objects.create(conference=self.conference, name='Limited', maxcount=2)
        booked = ConferenceRegistration.objects.create(
            conference=self.conference, registrator=self.user, created=timezone.now(),
            regtoken='r' * 64, idtoken='booked', publictoken='booked',
        )
        booked.additionaloptions.add(option)
        paid = PendingAdditionalOrder.objects.create(reg=booked, createtime=timezone.now(), payconfirmedat=timezone.now())
        paid.options.add(option)
        pending = PendingAdditionalOrder.objects.create(reg=booked, createtime=timezone.now())
        pending.options.add(option)
        form = ConferenceRegistrationForm(self.user, instance=ConferenceRegistration(conference=self.conference))
        form.cleaned_data = {'additionaloptions': ConferenceAdditionalOption.objects.filter(pk=option.pk)}

        with self.assertRaisesMessage(ValidationError, 'no longer available'):
            form.clean_additionaloptions()

        pending.delete()
        self.assertEqual(list(form.clean_additionaloptions()), [option])

    def test_schedule_pdf_queries_are_bounded_in_both_layouts(self):
        track = Track.objects.create(conference=self.conference, trackname='General')
        room = Room.objects.create(conference=self.conference, roomname='Main room')
        speaker = Speaker.objects.create(fullname='Lee & <A>', speakertoken='s' * 64)
        start = datetime(2030, 1, 1, 9, tzinfo=datetime_timezone.utc)
        font = Path(reportlab.__file__).parent / 'fonts' / 'Vera.ttf'

        for index in range(5):
            session = ConferenceSession.objects.create(
                conference=self.conference, title='Schedules & <notes>', track=track, room=room, status=1,
                starttime=start + timedelta(hours=index), endtime=start + timedelta(hours=index, minutes=45),
            )
            session.speaker.add(speaker)
            if index not in (0, 4):
                continue

            with self.settings(REGISTER_FONTS=[('DejaVu Serif', str(font))]):
                with self.assertNumQueries(2):
                    linear = build_linear_pdf_schedule(self.conference, room, [track], None, False, 'a4', 'p', '%Y-%m-%d')
                with self.assertNumQueries(2):
                    complete = build_complete_pdf_schedule(self.conference, [track], None, False, 'a4', 'p', 1, '%Y-%m-%d')
            self.assertTrue(linear.content.startswith(b'%PDF'))
            self.assertTrue(complete.content.startswith(b'%PDF'))
