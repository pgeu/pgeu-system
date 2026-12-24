from types import SimpleNamespace

from django.test import SimpleTestCase

from .jinjafunc import render_jinja_template


class RegistrationConfirmationTemplateTests(SimpleTestCase):
    def test_phone_error_is_associated_with_its_labelled_input(self):
        reg = SimpleNamespace(
            regtype=SimpleNamespace(require_phone=True, regtype='General'), phone='', address='',
        )
        rendered = render_jinja_template('confreg/regform_confirm.html', {
            'reg': reg, 'totalcost': 0, 'totalwithvat': 0, 'phone_error': True,
        })
        self.assertIn('<label for="registration-phone">Phone number</label>', rendered)
        self.assertIn('aria-describedby="registration-phone-help registration-phone-error"', rendered)
        self.assertIn('aria-invalid="true"', rendered)
        self.assertIn('id="registration-phone-error">Enter a phone number', rendered)
