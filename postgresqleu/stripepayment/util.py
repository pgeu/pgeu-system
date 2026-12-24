from django.conf import settings
from django.db import transaction
from django.utils import timezone

from decimal import Decimal

from postgresqleu.mailqueue.util import send_simple_mail
from postgresqleu.invoices.util import InvoiceManager
from postgresqleu.invoices.models import Invoice, InvoiceRefund
from postgresqleu.util.currency import format_currency

from .models import StripeCheckout, StripeLog, StripeRefund
from .api import StripeApi, StripeException


def checkout_is_expired_and_unpaid(session):
    return isinstance(session, dict) and session.get('status') == 'expired' and session.get('payment_status') == 'unpaid'


def reconcile_stripe_refund(method, pm, provider_refund):
    if provider_refund['status'] != 'succeeded':
        return

    with transaction.atomic():
        refunds = StripeRefund.objects.filter(
            paymentmethod=method, chargeid=provider_refund['charge'], refundid=provider_refund['id'],
        )
        invoice_refund_id = refunds.values_list('invoicerefundid_id', flat=True).first()
        invoice_refunds = InvoiceRefund.objects.select_for_update(of=('self',))
        if invoice_refund_id is None:
            local_id = str((provider_refund.get('metadata') or {}).get('refundid', ''))
            if not local_id.isdecimal() or len(local_id) > 19:
                return
            invoice_refund_id = int(local_id)
            invoice_refunds = invoice_refunds.filter(invoice__paidusing=method)

        # Match the issuer's lock order. Wait for the local link to become visible if issuance is still committing.
        invoice_refund = invoice_refunds.filter(pk=invoice_refund_id).first()
        if invoice_refund is None:
            return
        refund = refunds.select_for_update().filter(invoicerefundid=invoice_refund).first()
        if refund is None:
            raise StripeException('The local refund is not available for reconciliation')

        amount = Decimal(provider_refund['amount']) / 100
        currency = provider_refund['currency'].upper()
        if amount != refund.amount or currency != settings.CURRENCY_ISO.upper():
            raise StripeException('The Stripe refund amount or currency does not match the local refund')

        if refund.completedat:
            if not invoice_refund.completed:
                raise StripeException('A completed Stripe refund requires manual accounting reconciliation')
            return

        if not invoice_refund.completed:
            if not invoice_refund.issued or invoice_refund.fullamount != refund.amount:
                raise StripeException('The local invoice refund is unissued or has a different amount')
            InvoiceManager().complete_refund(refund.invoicerefundid_id, refund.amount, 0,
                                             pm.config('accounting_income'), pm.config('accounting_fee'), [], method)
        refund.completedat = timezone.now()
        refund.save(update_fields=['completedat'])


def reconcile_stripe_charge_refunds(method, pm, charge_id):
    first_error = None
    for refund in StripeApi(pm).get_charge_refunds(charge_id):
        try:
            reconcile_stripe_refund(method, pm, refund)
        except Exception as exc:
            # Each refund has its own transaction. Try the remaining refunds and let Stripe retry this event.
            if first_error is None:
                first_error = exc
            StripeLog.objects.create(message='Stripe refund {} could not be reconciled ({})'.format(refund['id'], type(exc).__name__),
                                     paymentmethod=method, error=True)
    if first_error is not None:
        raise StripeException('One or more Stripe refunds could not be reconciled') from first_error


def process_stripe_checkout(co):
    with transaction.atomic():
        co = StripeCheckout.objects.select_for_update().filter(pk=co.pk, completedat__isnull=True).first()
        if co is None:
            return

        method = co.paymentmethod
        pm = method.get_implementation()
        api = StripeApi(pm)

        # Update the status from the API
        if api.update_checkout_status(co):
            # Went from unpaid to paid, so Do The Magic (TM)
            manager = InvoiceManager()
            invoice = Invoice.objects.get(pk=co.invoiceid)

            def invoice_logger(msg):
                raise StripeException("Stripe invoice processing failed: {0}".format(msg))

            manager.process_incoming_payment_for_invoice(invoice,
                                                         co.amount,
                                                         'Stripe checkout id {0}'.format(co.id),
                                                         co.fee,
                                                         pm.config('accounting_income'),
                                                         pm.config('accounting_fee'),
                                                         [],
                                                         invoice_logger,
                                                         method)

            StripeLog(message="Completed payment for Stripe id {0} ({1}, invoice {2})".format(co.id, format_currency(co.amount), invoice.id), paymentmethod=method).save()

            send_simple_mail(settings.INVOICE_SENDER_EMAIL,
                             pm.config('notification_receiver'),
                             "Stripe payment completed",
                             "A Stripe payment for {0} of {1} for invoice {2} was completed.\n\nInvoice: {3}\nRecipient name: {4}\nRecipient email: {5}\n".format(
                                 method.internaldescription,
                                 format_currency(co.amount),
                                 invoice.id,
                                 invoice.title,
                                 invoice.recipient_name,
                                 invoice.recipient_email,
                             )
            )
