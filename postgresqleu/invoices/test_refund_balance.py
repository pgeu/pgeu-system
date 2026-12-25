from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import date
from decimal import Decimal
from threading import Event
from unittest.mock import PropertyMock, patch

from django.contrib.auth.models import User
from django.db import connections, transaction
from django.test import TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone

from postgresqleu.confreg.models import Conference, ConferenceSeries
from postgresqleu.confsponsor.models import Sponsor, SponsorshipLevel

from .models import Invoice, InvoiceRefund
from .util import InvoiceManager, InvoiceWrapper, RefundValidationError


class RefundBalanceTests(TransactionTestCase):
    def create_invoice(self, vat=20):
        return Invoice.objects.create(
            invoicedate=timezone.now(), duedate=timezone.now(), paidat=timezone.now(),
            total_amount=100, total_vat=vat,
        )

    @skipUnlessDBFeature('has_select_for_no_key_update')
    def test_refund_attempts_serialize_on_net_and_vat_limits(self):
        for amount, vat, error in ((60, 0, 'amount excluding VAT'), (20, 15, 'remaining VAT')):
            with self.subTest(amount=amount, vat=vat):
                invoice = self.create_invoice()
                first_written = Event()
                second_started = Event()
                release_first = Event()

                def refund(first):
                    try:
                        with transaction.atomic():
                            current = Invoice.objects.get(pk=invoice.pk)
                            if not first:
                                second_started.set()
                            refund = InvoiceManager().refund_invoice(current, 'Fixture', Decimal(amount), Decimal(vat), None)
                            if first:
                                first_written.set()
                                if not release_first.wait(10):
                                    raise TimeoutError('First refund was not released')
                            return refund.pk
                    finally:
                        connections['default'].close()

                with patch.object(InvoiceWrapper, 'email_refund_sent'), patch('postgresqleu.invoices.util.send_simple_mail'):
                    with ThreadPoolExecutor(max_workers=2) as workers:
                        first = workers.submit(refund, True)
                        try:
                            self.assertTrue(first_written.wait(10))
                            second = workers.submit(refund, False)
                            self.assertTrue(second_started.wait(10))
                            with self.assertRaises(TimeoutError):
                                second.result(timeout=0.25)
                        finally:
                            release_first.set()
                        first.result(timeout=10)
                        with self.assertRaisesMessage(RefundValidationError, error):
                            second.result(timeout=10)

                    self.assertEqual(list(invoice.invoicerefund_set.values_list('amount', 'vatamount')), [(amount, vat)])
                    InvoiceManager().refund_invoice(invoice, 'Remaining balance', Decimal(10), Decimal(5), None)
                    self.assertEqual(invoice.invoicerefund_set.count(), 2)

    def test_refund_and_history_roll_back_if_local_delivery_fails(self):
        invoice = self.create_invoice()
        with patch.object(InvoiceWrapper, 'email_refund_sent', side_effect=RuntimeError('Fixture')):
            with self.assertRaisesMessage(RuntimeError, 'Fixture'):
                InvoiceManager().refund_invoice(invoice, 'Fixture', Decimal(10), Decimal(0), None)
        self.assertFalse(InvoiceRefund.objects.filter(invoice=invoice).exists())
        self.assertFalse(invoice.invoicehistory_set.exists())

    def test_staff_form_displays_a_balance_change_after_validation(self):
        invoice = self.create_invoice(vat=0)
        user = User.objects.create_superuser(username='refund-manager')
        self.client.force_login(user)
        with patch.object(InvoiceManager, 'refund_invoice', side_effect=RefundValidationError('Balance changed')):
            response = self.client.post(
                '/invoiceadmin/{}/refund/'.format(invoice.pk),
                {'amount': 10, 'reason': 'Fixture', 'submit': 'Confirm and flag as refunded'},
            )
        self.assertContains(response, 'Balance changed')
        self.assertFalse(invoice.invoicerefund_set.exists())

    def test_staff_confirmation_rejects_a_changed_refund_method(self):
        invoice = self.create_invoice(vat=0)
        user = User.objects.create_superuser(username='refund-manager')
        self.client.force_login(user)
        with patch.object(Invoice, 'can_autorefund', new_callable=PropertyMock, side_effect=[False, True]):
            response = self.client.post(
                '/invoiceadmin/{}/refund/'.format(invoice.pk),
                {'amount': 10, 'reason': 'Fixture', 'submit': 'Confirm and flag as refunded'},
            )
        self.assertContains(response, 'The refund method changed.')
        self.assertFalse(invoice.invoicerefund_set.exists())

    def test_django_admin_applies_the_same_balance_rule(self):
        invoice = self.create_invoice(vat=0)
        self.client.force_login(User.objects.create_superuser(username='refund-manager'))
        data = {'invoice': invoice.pk, 'amount': 60, 'vatamount': 0, '_save': 'Save'}
        url = '/admin/django/invoices/invoicerefund/add/'
        self.assertEqual(self.client.post(url, data).status_code, 302)
        response = self.client.post(url, data)
        self.assertContains(response, 'The refund exceeds the remaining amount excluding VAT')
        self.assertEqual(invoice.invoicerefund_set.count(), 1)

        refund = invoice.invoicerefund_set.get()
        url = '/admin/django/invoices/invoicerefund/{}/change/'.format(refund.pk)
        self.assertEqual(self.client.post(url, {**data, 'amount': 90}).status_code, 302)
        response = self.client.post(url, {**data, 'amount': 110})
        self.assertContains(response, 'The refund exceeds the remaining amount excluding VAT')
        refund.refresh_from_db()
        self.assertEqual(refund.amount, 90)

    def test_sponsorship_remains_visible_if_refund_is_rejected(self):
        invoice = self.create_invoice(vat=0)
        conference = Conference.objects.create(
            series=ConferenceSeries.objects.create(name='Test series'), urlname='example',
            startdate=date(2030, 1, 1), enddate=date(2030, 1, 2),
        )
        level = SponsorshipLevel.objects.create(
            conference=conference, levelname='Sponsor', urlname='sponsor', levelcost=100, paymentdueby=conference.enddate,
        )
        sponsor = Sponsor.objects.create(
            conference=conference, name='Synthetic sponsor', level=level, invoice=invoice, signupat=timezone.now(),
        )
        user = User.objects.create_superuser(username='refund-manager')
        self.client.force_login(user)
        with patch.object(InvoiceManager, 'refund_invoice', side_effect=RefundValidationError('Balance changed')):
            response = self.client.post(
                '/events/sponsor/admin/example/{}/refund/'.format(sponsor.pk),
                {'refundamount': '0', 'cancelmethod': '0', 'confirm': 'on'},
            )
        self.assertContains(response, 'Balance changed')
        self.assertNotContains(response, 'Canceled and removed sponsor')
        self.assertTrue(Sponsor.objects.filter(pk=sponsor.pk, invoice=invoice).exists())
