from datetime import date

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from .models import Conference, ConferenceFeedbackAnswer, ConferenceFeedbackQuestion, ConferenceRegistration, ConferenceSeries


class ConferenceFeedbackTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        attendee = User.objects.create_user(username='attendee')
        conference = Conference.objects.create(
            series=ConferenceSeries.objects.create(name='Test series'), urlname='feedback',
            startdate=date(2030, 1, 1), enddate=date(2030, 1, 2), feedbackopen=True,
        )
        ConferenceRegistration.objects.create(
            conference=conference, attendee=attendee, registrator=attendee, created=timezone.now(),
            regtoken='r' * 64, idtoken='fixture', publictoken='fixture',
        )
        cls.attendee = attendee
        cls.url = '/events/feedback/feedback/conference/'
        cls.rating = ConferenceFeedbackQuestion.objects.create(
            conference=conference, question='How useful was the event?', sortkey=1,
        )
        cls.choice = ConferenceFeedbackQuestion.objects.create(
            conference=conference, question='What was your main interest?', newfieldset='About the event',
            sortkey=2, isfreetext=True, textchoices='Talks;Tutorials',
        )
        cls.comment = ConferenceFeedbackQuestion.objects.create(
            conference=conference, question='Any comments?', sortkey=3, isfreetext=True,
        )

    def setUp(self):
        self.client.force_login(self.attendee)

    def test_questions_name_their_radio_groups_and_text_field(self):
        response = self.client.get(self.url)
        self.assertContains(response, '<legend class="feedbackRowHead">How useful was the event?</legend>', html=True)
        self.assertContains(response, '<legend class="feedbackRowHead">What was your main interest?</legend>', html=True)
        self.assertContains(response, 'aria-describedby="id_question_{}_helptext"'.format(self.choice.pk))
        self.assertContains(response, '<label for="id_question_{}">Any comments?</label>'.format(self.comment.pk), html=True)
        self.assertEqual(response.content.count(b'<fieldset'), response.content.count(b'</fieldset>'))

    def test_error_description_and_valid_submission(self):
        choice_field = 'question_{}'.format(self.choice.pk)
        rating_field = 'question_{}'.format(self.rating.pk)
        response = self.client.post(self.url, {choice_field: 'Talks'})
        self.assertContains(response, 'aria-describedby="id_{}_error"'.format(rating_field))
        self.assertContains(response, 'id="id_{}_error"'.format(rating_field))
        self.assertFalse(ConferenceFeedbackAnswer.objects.exists())

        response = self.client.post(self.url, {choice_field: 'Talks', rating_field: '4'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(ConferenceFeedbackAnswer.objects.get(question=self.rating).rateanswer, 4)
        self.assertEqual(ConferenceFeedbackAnswer.objects.get(question=self.choice).textanswer, 'Talks')
