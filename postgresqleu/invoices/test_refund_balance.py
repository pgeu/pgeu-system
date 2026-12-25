from concurrent.futures import ThreadPoolExecutor, TimeoutError
from decimal import Decimal
from threading import Event
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connections, transaction
from django.test import TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone

from .models import Invoice, InvoiceRefund
from .util import InvoiceManager, InvoiceWrapper, RefundBalanceError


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
                        with self.assertRaisesMessage(RefundBalanceError, error):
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
        with patch.object(InvoiceManager, 'refund_invoice', side_effect=RefundBalanceError('Balance changed')):
            response = self.client.post(
                '/invoiceadmin/{}/refund/'.format(invoice.pk),
                {'amount': 10, 'reason': 'Fixture', 'submit': 'Confirm and flag as refunded'},
            )
        self.assertContains(response, 'Balance changed')
        self.assertFalse(invoice.invoicerefund_set.exists())
