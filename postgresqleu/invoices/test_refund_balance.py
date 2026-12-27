from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import date
from decimal import Decimal
from threading import Event
from unittest.mock import PropertyMock, patch

from django.contrib.auth.models import User
from django.db import connections, transaction
from django.test import TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone

from postgresqleu.confreg.models import BulkPayment, Conference, ConferenceSeries
from postgresqleu.confsponsor.models import Sponsor, SponsorshipLevel

from .models import Invoice, InvoiceRefund
from .util import InvoiceManager, InvoiceWrapper, RefundValidationError


class RefundBalanceTests(TransactionTestCase):
    def create_invoice(self, vat=20):
        return Invoice.objects.create(
            invoicedate=timezone.now(), duedate=timezone.now(), paidat=timezone.now(),
            total_amount=100, total_vat=vat,
        )

    def create_conference(self):
        return Conference.objects.create(
            series=ConferenceSeries.objects.create(name='Test series'), urlname='example',
            startdate=date(2030, 1, 1), enddate=date(2030, 1, 2),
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

    def test_django_admin_only_changes_the_reason(self):
        invoice = self.create_invoice(vat=0)
        self.client.force_login(User.objects.create_superuser(username='refund-manager'))
        refund = InvoiceRefund.objects.create(
            invoice=invoice, amount=60, vatamount=0, issued=timezone.now(), payment_reference='fixture',
        )
        self.assertEqual(self.client.get('/admin/django/invoices/invoicerefund/add/').status_code, 403)
        url = '/admin/django/invoices/invoicerefund/{}/change/'.format(refund.pk)
        admin_form = self.client.get(url).context['adminform'].form
        self.assertEqual(self.client.post(url, {
            'reason': 'Record updated', '_validator': admin_form['_validator'].value(), '_save': 'Save',
        }).status_code, 302)
        refund.refresh_from_db()
        self.assertEqual(refund.reason, 'Record updated')
        self.assertEqual(refund.amount, 60)
        self.assertEqual(refund.payment_reference, 'fixture')
        self.assertIsNotNone(refund.issued)
        self.assertEqual(self.client.get('/admin/django/invoices/invoicerefund/{}/delete/'.format(refund.pk)).status_code, 403)

    def test_sponsorship_remains_visible_if_refund_is_rejected(self):
        invoice = self.create_invoice(vat=0)
        conference = self.create_conference()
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

    def test_staff_can_still_cancel_a_pending_invoice(self):
        invoice = self.create_invoice(vat=0)
        invoice.paidat = None
        invoice.save(update_fields=['paidat'])
        user = User.objects.create_superuser(username='refund-manager')
        self.client.force_login(user)
        BulkPayment.objects.create(conference=self.create_conference(), invoice=invoice, user=user, numregs=2)
        with patch.object(InvoiceWrapper, 'email_cancellation'):
            response = self.client.post(
                '/events/admin/example/pendinginvoices/{}/cancel/'.format(invoice.pk),
                {'reason': 'Duplicate invoice', 'submit': 'Confirm and cancel invoice'},
            )
        self.assertRedirects(response, '/events/admin/example/pendinginvoices/', fetch_redirect_response=False)
        invoice.refresh_from_db()
        self.assertTrue(invoice.deleted)

    def test_bulk_refund_checks_order_again_after_form_validation(self):
        user = User.objects.create_superuser(username='refund-manager')
        self.client.force_login(user)
        invoice = self.create_invoice(vat=0)
        order = BulkPayment.objects.create(conference=self.create_conference(), invoice=invoice, user=user, numregs=2)
        select_for_update = Invoice.objects.select_for_update

        def lock_invoice(*args, **kwargs):
            # Simulate the order disappearing while the confirmed request waits for the invoice.
            BulkPayment.objects.filter(pk=order.pk).delete()
            return select_for_update(*args, **kwargs)

        with patch.object(Invoice.objects, 'select_for_update', side_effect=lock_invoice), \
                patch.object(InvoiceManager, 'refund_invoice') as refund:
            response = self.client.post(
                '/events/admin/example/multiregs/{}/refund/'.format(order.pk),
                {'amount': 10, 'submit': 'Confirm and refund'},
            )
        self.assertRedirects(response, '/events/admin/example/multiregs/', fetch_redirect_response=False)
        refund.assert_not_called()
