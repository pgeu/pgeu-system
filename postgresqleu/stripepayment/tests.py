from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import timedelta
from decimal import Decimal
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.conf import settings
from django.db import connections
from django.test import RequestFactory, SimpleTestCase, TestCase, TransactionTestCase
from django.utils import timezone
from requests.exceptions import RequestException

from postgresqleu.invoices.models import Invoice, InvoicePaymentMethod, InvoiceRefund

from .api import StripeApi, StripeException
from .management.commands.stripe_nightly import Command as StripeNightlyCommand
from .models import StripeCheckout, StripeRefund
from .util import process_stripe_checkout, reconcile_stripe_charge_refunds, reconcile_stripe_refund
from .views import invoicepayment_cancel, invoicepayment_secret


class StripeRefundApiTests(SimpleTestCase):
    def test_refund_listing_follows_the_provider_cursor(self):
        api = StripeApi(SimpleNamespace(config=lambda key: 'synthetic'))
        with patch.object(api, 'secret', side_effect=[
            Mock(json=Mock(return_value={'data': [{'id': 'first'}], 'has_more': True})),
            Mock(json=Mock(return_value={'data': [{'id': 'second'}], 'has_more': False})),
        ]) as request:
            self.assertEqual(list(api.get_charge_refunds('charge')), [{'id': 'first'}, {'id': 'second'}])
        self.assertIn('charge=charge', request.call_args_list[0].args[0])
        self.assertIn('starting_after=first', request.call_args_list[1].args[0])


class StripeRefundReconciliationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.method = InvoicePaymentMethod.objects.create(name='Test Stripe')
        cls.invoice = Invoice.objects.create(
            recipient_name='Synthetic recipient', recipient_email='invoice@example.test', title='Synthetic invoice',
            invoicedate=timezone.now(), duedate=timezone.now(), total_amount=Decimal('30.00'), paidusing=cls.method,
        )

    def create_refund(self, provider_id, amount):
        invoice_refund = InvoiceRefund.objects.create(invoice=self.invoice, amount=amount, vatamount=0, issued=timezone.now())
        refund = StripeRefund.objects.create(
            paymentmethod=self.method, chargeid='synthetic-charge', refundid=provider_id, invoicerefundid=invoice_refund, amount=amount,
        )
        return refund, {
            'id': provider_id, 'charge': refund.chargeid, 'amount': int(amount * 100),
            'currency': settings.CURRENCY_ISO.lower(), 'status': 'succeeded',
        }

    def reconcile(self, payload):
        reconcile_stripe_refund(self.method, SimpleNamespace(config=lambda key: 1), payload)

    @staticmethod
    def complete(invoice_refund_id, *args):
        InvoiceRefund.objects.filter(pk=invoice_refund_id).update(completed=timezone.now())

    @patch('postgresqleu.stripepayment.util.InvoiceManager.complete_refund', side_effect=complete.__func__)
    def test_partial_refunds_with_the_same_amount_are_matched_by_id(self, complete_refund):
        first, first_payload = self.create_refund('first', Decimal('10.00'))
        second, second_payload = self.create_refund('second', Decimal('10.00'))
        self.reconcile(first_payload)
        self.reconcile(second_payload)
        self.reconcile(second_payload)

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertIsNotNone(first.completedat)
        self.assertIsNotNone(second.completedat)
        self.assertEqual([call.args[0] for call in complete_refund.call_args_list], [first.invoicerefundid_id, second.invoicerefundid_id])

    def test_local_bookkeeping_failure_leaves_the_refund_retryable(self):
        refund, payload = self.create_refund('retry', Decimal('10.00'))

        def partial_write(invoice_refund_id, *args):
            self.complete(invoice_refund_id)
            raise RuntimeError('Synthetic bookkeeping failure')

        with patch('postgresqleu.stripepayment.util.InvoiceManager.complete_refund', side_effect=partial_write):
            with self.assertRaises(RuntimeError):
                self.reconcile(payload)
        refund.refresh_from_db()
        self.assertIsNone(refund.completedat)
        self.assertIsNone(refund.invoicerefundid.completed)

    def test_notification_before_local_issue_is_retryable(self):
        invoice_refund = InvoiceRefund.objects.create(invoice=self.invoice, amount=10, vatamount=0)
        with self.assertRaises(StripeException):
            self.reconcile({
                'id': 'not-yet-visible', 'charge': 'synthetic-charge', 'status': 'succeeded',
                'metadata': {'refundid': str(invoice_refund.pk)},
            })

    @patch('postgresqleu.stripepayment.util.InvoiceManager.complete_refund', side_effect=complete.__func__)
    def test_exact_refund_link_survives_invoice_payment_method_reclassification(self, complete_refund):
        refund, payload = self.create_refund('reclassified', Decimal('10.00'))
        Invoice.objects.filter(pk=self.invoice.pk).update(paidusing=None)
        self.reconcile(payload)
        refund.refresh_from_db()
        self.assertIsNotNone(refund.completedat)
        complete_refund.assert_called_once()

    @patch('postgresqleu.stripepayment.util.StripeApi')
    def test_bookkeeping_failure_does_not_skip_other_refunds(self, api):
        first, first_payload = self.create_refund('broken', Decimal('10.00'))
        second, second_payload = self.create_refund('working', Decimal('10.00'))
        api.return_value.get_charge_refunds.return_value = [first_payload, second_payload]

        def bookkeeping(invoice_refund_id, *args):
            self.complete(invoice_refund_id)
            if invoice_refund_id == first.invoicerefundid_id:
                raise RuntimeError('Synthetic bookkeeping failure')

        with patch('postgresqleu.stripepayment.util.InvoiceManager.complete_refund', side_effect=bookkeeping):
            with self.assertRaises(StripeException):
                reconcile_stripe_charge_refunds(self.method, SimpleNamespace(config=lambda key: 1), first.chargeid)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertIsNone(first.invoicerefundid.completed)
        self.assertIsNotNone(second.invoicerefundid.completed)


class StripeCheckoutTests(TransactionTestCase):
    def setUp(self):
        method = InvoicePaymentMethod.objects.create(name='Test Stripe', classname='postgresqleu.util.payment.stripe.Stripe', active=True)
        invoice = Invoice.objects.create(
            recipient_name='Synthetic recipient', recipient_email='invoice@example.test', title='Synthetic invoice',
            invoicedate=timezone.now(), duedate=timezone.now(), total_amount=Decimal('10.00'), recipient_secret='synthetic-invoice',
            finalized=True,
        )
        self.checkout = StripeCheckout.objects.create(
            paymentmethod=method, createdat=timezone.now(), invoiceid=invoice.pk, amount=invoice.total_amount,
            sessionid='synthetic-session', paymentintent='synthetic-intent',
        )

    @patch('postgresqleu.stripepayment.management.commands.stripe_nightly.StripeApi')
    def test_nightly_removes_only_a_checkout_confirmed_expired_and_unpaid(self, api):
        StripeCheckout.objects.filter(pk=self.checkout.pk).update(createdat=timezone.now() - timedelta(hours=49))
        pm = self.checkout.paymentmethod.get_implementation()
        nightly = StripeNightlyCommand()
        lookup = api.return_value.secret

        lookup.side_effect = RequestException('fixture unavailable')
        nightly.expire_sessions(self.checkout.paymentmethod, pm, deadline=float('inf'))
        self.assertTrue(StripeCheckout.objects.filter(pk=self.checkout.pk).exists())
        lookup.side_effect = None

        for session in ({'status': 'complete', 'payment_status': 'paid'}, {'status': 'open', 'payment_status': 'unpaid'}, {'status': 'expired'}):
            with self.subTest(session=session):
                lookup.return_value.json.return_value = session
                nightly.expire_sessions(self.checkout.paymentmethod, pm, deadline=float('inf'))
                self.assertTrue(StripeCheckout.objects.filter(pk=self.checkout.pk).exists())

        lookup.return_value.json.return_value = {'status': 'expired', 'payment_status': 'unpaid'}
        nightly.expire_sessions(self.checkout.paymentmethod, pm, deadline=float('inf'))
        self.assertFalse(StripeCheckout.objects.filter(pk=self.checkout.pk).exists())
        lookup.assert_called_with('checkout/sessions/' + self.checkout.sessionid, timeout=5)

    @patch('postgresqleu.stripepayment.management.commands.stripe_nightly.StripeApi')
    def test_nightly_keeps_checkout_completed_during_provider_lookup(self, api):
        StripeCheckout.objects.filter(pk=self.checkout.pk).update(createdat=timezone.now() - timedelta(hours=49))

        def finish_checkout():
            StripeCheckout.objects.filter(pk=self.checkout.pk).update(completedat=timezone.now())
            return {'status': 'expired', 'payment_status': 'unpaid'}

        api.return_value.secret.return_value.json.side_effect = finish_checkout
        method = self.checkout.paymentmethod
        StripeNightlyCommand().expire_sessions(method, method.get_implementation(), deadline=float('inf'))
        self.checkout.refresh_from_db()
        self.assertIsNotNone(self.checkout.completedat)

    @patch('postgresqleu.stripepayment.management.commands.stripe_nightly.StripeApi')
    def test_nightly_stops_looking_up_old_sessions_when_out_of_time(self, api):
        StripeCheckout.objects.filter(pk=self.checkout.pk).update(createdat=timezone.now() - timedelta(hours=49))
        method = self.checkout.paymentmethod
        StripeNightlyCommand().expire_sessions(method, method.get_implementation(), deadline=0)
        api.return_value.secret.assert_not_called()
        self.assertTrue(StripeCheckout.objects.filter(pk=self.checkout.pk).exists())

    @patch('postgresqleu.stripepayment.util.send_simple_mail')
    @patch('postgresqleu.stripepayment.util.InvoiceManager.process_incoming_payment_for_invoice')
    @patch('postgresqleu.stripepayment.util.StripeApi')
    def test_two_stale_instances_complete_only_once(self, api, process_payment, send_mail):
        first = StripeCheckout.objects.get(pk=self.checkout.pk)
        second = StripeCheckout.objects.get(pk=self.checkout.pk)

        def provider_paid(checkout):
            checkout.completedat = timezone.now()
            checkout.fee = 0
            checkout.save(update_fields=['completedat', 'fee'])
            return True

        api.return_value.update_checkout_status.side_effect = provider_paid
        process_stripe_checkout(first)
        process_stripe_checkout(second)

        api.return_value.update_checkout_status.assert_called_once()
        process_payment.assert_called_once()
        send_mail.assert_called_once()

    def test_returning_from_provider_preserves_pending_reconciliation(self):
        response = invoicepayment_cancel(
            RequestFactory().get('/unused'), self.checkout.paymentmethod_id, self.checkout.invoiceid, 'synthetic-invoice',
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(StripeCheckout.objects.filter(pk=self.checkout.pk, completedat__isnull=True).exists())

    @patch('postgresqleu.stripepayment.views.StripeApi')
    def test_selecting_different_stripe_method_keeps_active_checkout(self, api):
        other = InvoicePaymentMethod.objects.create(name='Other Stripe', classname=self.checkout.paymentmethod.classname, active=True)
        selected_api, checkout_api = Mock(), Mock()
        api.side_effect = [selected_api, checkout_api]
        checkout_api.secret.return_value.json.return_value = {'url': 'https://checkout.example.test/', 'status': 'open'}

        response = invoicepayment_secret(RequestFactory().get('/unused'), other.pk, self.checkout.invoiceid, 'synthetic-invoice')

        self.assertEqual(response.status_code, 409)
        selected_api.secret.assert_not_called()
        checkout_api.secret.assert_called_once_with('checkout/sessions/' + self.checkout.sessionid)
        self.assertTrue(StripeCheckout.objects.filter(pk=self.checkout.pk).exists())

    @patch('postgresqleu.stripepayment.views.StripeApi')
    def test_selecting_different_stripe_method_replaces_expired_checkout(self, api):
        other = InvoicePaymentMethod.objects.create(name='Other Stripe', classname=self.checkout.paymentmethod.classname, active=True)
        selected_api, checkout_api = Mock(), Mock()
        api.side_effect = [selected_api, checkout_api]
        checkout_api.secret.return_value.json.return_value = {'url': None, 'status': 'expired', 'payment_status': 'unpaid'}
        selected_api.secret.return_value.status_code = 200
        selected_api.secret.return_value.json.return_value = {
            'url': 'https://checkout.example.test/', 'id': 'new-session', 'payment_intent': 'new-intent',
        }

        response = invoicepayment_secret(RequestFactory().get('/unused'), other.pk, self.checkout.invoiceid, 'synthetic-invoice')

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, 'https://checkout.example.test/')
        checkout_api.secret.assert_called_once_with('checkout/sessions/' + self.checkout.sessionid)
        self.assertEqual(selected_api.secret.call_args.args[0], 'checkout/sessions')
        checkout = StripeCheckout.objects.get(invoiceid=self.checkout.invoiceid)
        self.assertEqual(checkout.paymentmethod, other)
        self.assertEqual(checkout.sessionid, 'new-session')

    @patch('postgresqleu.stripepayment.views.StripeApi')
    def test_completed_provider_session_is_preserved_during_reconciliation(self, api):
        api.return_value.secret.return_value.json.return_value = {'url': None, 'status': 'complete', 'payment_status': 'paid'}

        response = invoicepayment_secret(
            RequestFactory().get('/unused'), self.checkout.paymentmethod_id, self.checkout.invoiceid, 'synthetic-invoice',
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/invoices/{}/synthetic-invoice/'.format(self.checkout.invoiceid))
        api.return_value.secret.assert_called_once_with('checkout/sessions/' + self.checkout.sessionid)
        self.assertTrue(StripeCheckout.objects.filter(pk=self.checkout.pk, completedat__isnull=True).exists())

    @patch('postgresqleu.stripepayment.util.send_simple_mail')
    @patch('postgresqleu.stripepayment.util.InvoiceManager.process_incoming_payment_for_invoice')
    @patch('postgresqleu.stripepayment.util.StripeApi')
    def test_overlapping_workers_claim_checkout_once(self, api, process_payment, send_mail):
        first_in_provider = Event()
        second_started = Event()
        release_first = Event()

        def provider_paid(checkout):
            if not first_in_provider.is_set():
                first_in_provider.set()
                if not release_first.wait(10):
                    raise TimeoutError('First processor was not released')
            checkout.completedat = timezone.now()
            checkout.fee = 0
            checkout.save(update_fields=['completedat', 'fee'])
            return True

        def run_checkout(started=None):
            try:
                checkout = StripeCheckout.objects.get(pk=self.checkout.pk)
                if started:
                    started.set()
                process_stripe_checkout(checkout)
            finally:
                connections.close_all()

        api.return_value.update_checkout_status.side_effect = provider_paid
        with ThreadPoolExecutor(max_workers=2) as threads:
            first = threads.submit(run_checkout)
            try:
                self.assertTrue(first_in_provider.wait(5))
                second = threads.submit(run_checkout, second_started)
                self.assertTrue(second_started.wait(5))
                with self.assertRaises(TimeoutError):
                    second.result(timeout=1)
            finally:
                release_first.set()
            first.result(timeout=5)
            second.result(timeout=5)

        api.return_value.update_checkout_status.assert_called_once()
        process_payment.assert_called_once()
        send_mail.assert_called_once()
