from django.test import TestCase
from django.utils import timezone

from postgresqleu.accounting.models import Account, AccountClass, AccountGroup

from .forms import RefundForm
from .models import Invoice, VatRate


class RefundVatFormTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        group = AccountGroup.objects.create(name='VAT', accountclass=AccountClass.objects.create(name='Liabilities'))
        account = Account.objects.create(num=100, name='VAT', group=group)
        cls.rate = VatRate.objects.create(name='Standard VAT', shortname='VAT', vatpercent=20, vataccount=account)
        cls.invoice = Invoice.objects.create(
            invoicedate=timezone.now(), duedate=timezone.now(), total_amount=100, total_vat=10,
        )

    def test_removed_rate_remains_a_field_error(self):
        rate_id = self.rate.pk
        self.rate.delete()
        for submit in ('Flag as refunded', 'Confirm and flag as refunded'):
            with self.subTest(submit=submit):
                form = RefundForm(self.invoice, data={'amount': 10, 'reason': 'Correction', 'vatrate': rate_id, 'submit': submit})
                self.assertFalse(form.is_valid())
                self.assertEqual(form.errors.as_data()['vatrate'][0].code, 'invalid_choice')

    def test_review_and_confirmation_with_a_current_or_empty_rate(self):
        for rate in ('', self.rate.pk):
            for submit, should_confirm in (('Flag as refunded', False), ('Confirm and flag as refunded', True)):
                with self.subTest(rate=rate, submit=submit):
                    form = RefundForm(self.invoice, data={'amount': 10, 'reason': 'Correction', 'vatrate': rate, 'submit': submit})
                    self.assertTrue(form.is_valid(), form.errors)
                    self.assertEqual(form.is_confirm(), not should_confirm)
                    self.assertEqual(form.is_confirmed(), should_confirm)
