from django.http import HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.db import transaction
from django.views.decorators.csrf import csrf_exempt
from django.utils import timezone
from django.conf import settings

import json
import hmac
import hashlib
from decimal import Decimal

from postgresqleu.invoices.models import Invoice, InvoicePaymentMethod
from postgresqleu.invoices.util import InvoiceManager
from postgresqleu.invoices.util import is_managed_bank_account
from postgresqleu.invoices.util import register_pending_bank_matcher
from postgresqleu.util.decorators import global_login_exempt
from postgresqleu.util.currency import format_currency
from postgresqleu.accounting.util import create_accounting_entry
from postgresqleu.mailqueue.util import send_simple_mail

from .models import StripeCheckout, StripePayout, StripeLog
from .models import ReturnAuthorizationStatus
from .api import StripeApi
from .util import process_stripe_checkout, reconcile_stripe_charge_refunds, reconcile_stripe_refund


@transaction.atomic
def invoicepayment_secret(request, paymentmethod, invoiceid, secret):
    method = get_object_or_404(InvoicePaymentMethod, pk=paymentmethod, active=True)
    invoice = get_object_or_404(Invoice, pk=invoiceid, deleted=False, finalized=True, recipient_secret=secret)

    pm = method.get_implementation()

    api = StripeApi(pm)

    try:
        co = StripeCheckout.objects.select_for_update().get(invoiceid=invoice.id)
        if co.completedat:
            # Session exists and is completed! Redirect to the invoice page that shows
            # the results.
            # This is a case that normally shouldn't happen, but can for example if a
            # user has multiple tabs open.
            return HttpResponseRedirect("/invoices/{0}/{1}/".format(invoice.id, invoice.recipient_secret))

        # Else session exists but is not completed, so fetch the session and send the user
        # back to Stripe.
        StripeLog(message="Re-fetching session {0} (id {1}) for another try.".format(co.id, co.sessionid),
                  paymentmethod=co.paymentmethod).save()
        session_api = api if co.paymentmethod_id == method.pk else StripeApi(co.paymentmethod.get_implementation())
        r = session_api.secret('checkout/sessions/{}'.format(co.sessionid))
        session = r.json()
        sessionurl = session['url']
        if sessionurl is not None and co.paymentmethod_id != method.pk:
            return HttpResponse('This invoice already has a Stripe session. Use its original payment method or wait for the session to expire.', status=409)
        if sessionurl is None:
            if session.get('status') != 'expired' or session.get('payment_status') == 'paid':
                # Keep the provider reference until Stripe confirms the session can no longer be paid.
                return HttpResponseRedirect("/invoices/{0}/{1}/".format(invoice.id, invoice.recipient_secret))
            StripeLog.objects.create(message="Session {} (id {}) has expired. Creating a replacement.".format(co.id, co.sessionid),
                                     paymentmethod=co.paymentmethod)
            co.delete()
            co = None
    except StripeCheckout.DoesNotExist:
        co = None

    if co is None:
        # Create a new checkout session
        co = StripeCheckout(createdat=timezone.now(),
                            paymentmethod=method,
                            invoiceid=invoice.id,
                            amount=invoice.total_amount)

        # Generate the session
        r = api.secret('checkout/sessions', {
            'cancel_url': '{0}/invoices/stripepay/{1}/{2}/{3}/cancel/'.format(settings.SITEBASE, paymentmethod, invoiceid, secret),
            'success_url': '{0}/invoices/stripepay/{1}/{2}/{3}/results/'.format(settings.SITEBASE, paymentmethod, invoiceid, secret),
            'payment_method_types': ['card', ],
            'client_reference_id': invoice.id,
            'line_items': [
                {
                    'amount': int(invoice.total_amount * 100),
                    'currency': settings.CURRENCY_ISO,
                    'name': '{0} invoice #{1}'.format(settings.ORG_NAME, invoice.id),
                    'quantity': 1,
                },
            ],
            'customer_email': invoice.recipient_email,
            'payment_intent_data': {
                'capture_method': 'automatic',
                'statement_descriptor': '{0} invoice {1}'.format(settings.ORG_SHORTNAME, invoice.id),
            },
        })
        if r.status_code != 200:
            return HttpResponse("Unable to create Stripe payment session: {}".format(r.status_code))
        j = r.json()
        co.sessionid = j['id']
        sessionurl = j['url']
        co.paymentintent = j['payment_intent']
        co.save()

    # Verify that we actually have an URL. We assume the URL is valid if it is present, but have to check
    # for if it is missing.
    if sessionurl is None:
        StripeLog(message="Received null URL for session {} (id {})".format(co.id, co.sessionid),
                  paymentmethod=method, error=True).save()
        return HttpResponse("Missing URL in response from Stripe")

    # Redirect to the stripe payment URL
    return HttpResponseRedirect(sessionurl)


def invoicepayment_results(request, paymentmethod, invoiceid, secret):
    # Get the invoice so we can be sure that we have the secret
    get_object_or_404(Invoice, id=invoiceid, recipient_secret=secret)
    co = get_object_or_404(StripeCheckout, invoiceid=invoiceid)

    if co.completedat:
        # Payment is completed!
        return HttpResponseRedirect("/invoices/{0}/{1}/".format(invoiceid, secret))

    # Else we need to loop on this page. To handle this we create
    # a temporary object so we can increase the waiting time
    status, created = ReturnAuthorizationStatus.objects.get_or_create(checkoutid=co.id)
    status.seencount += 1
    status.save()
    return render(request, 'stripepayment/pending.html', {
        'refresh': 3 * status.seencount,
        'url': '/invoices/stripepay/{0}/{1}/{2}/'.format(paymentmethod, invoiceid, secret),
        'createdat': co.createdat,
    })


def invoicepayment_cancel(request, paymentmethod, invoiceid, secret):
    # Get the invoice so we can be sure that we have the secret
    get_object_or_404(Invoice, id=invoiceid, recipient_secret=secret)
    get_object_or_404(StripeCheckout, invoiceid=invoiceid, paymentmethod_id=paymentmethod)

    # Returning from Stripe does not end the provider session. Keep it available for reconciliation.
    return HttpResponseRedirect("/invoices/{0}/{1}/".format(invoiceid, secret))


@csrf_exempt
@global_login_exempt
def webhook(request, methodid):
    sig = request.META['HTTP_STRIPE_SIGNATURE']
    try:
        payload = json.loads(request.body.decode('utf8', errors='ignore'))
    except ValueError:
        return HttpResponse("Invalid JSON", status=400)

    method = InvoicePaymentMethod.objects.get(pk=methodid, classname="postgresqleu.util.payment.stripe.Stripe")
    pm = method.get_implementation()

    sigdata = dict([v.strip().split('=') for v in sig.split(',')])

    sigstr = sigdata['t'] + '.' + request.body.decode('utf8', errors='ignore')
    mac = hmac.new(pm.config('webhook_secret').encode('utf8'),
                   msg=sigstr.encode('utf8'),
                   digestmod=hashlib.sha256)
    if mac.hexdigest() != sigdata['v1']:
        return HttpResponse("Invalid signature", status=400)

    # Signature is OK, figure out what to do
    if payload['type'] == 'checkout.session.completed':
        sessionid = payload['data']['object']['id']
        try:
            co = StripeCheckout.objects.get(sessionid=sessionid)
        except StripeCheckout.DoesNotExist:
            StripeLog(message="Received completed session event for non-existing sessions {}".format(sessionid),
                      error=True,
                      paymentmethod=method).save()
            return HttpResponse("OK")

        # We don't get enough data in the session, unfortunately, so we have to
        # make some incoming API calls.
        StripeLog(message="Received Stripe webhook for checkout {}. Processing.".format(co.id), paymentmethod=method).save()
        process_stripe_checkout(co)
        StripeLog(message="Completed processing webhook for checkout {}.".format(co.id), paymentmethod=method).save()
        return HttpResponse("OK")
    elif payload['type'] == 'charge.refunded':
        chargeid = payload['data']['object']['id']
        reconcile_stripe_charge_refunds(method, pm, chargeid)
        return HttpResponse("OK")
    elif payload['type'] in ('refund.created', 'refund.updated', 'charge.refund.updated'):
        reconcile_stripe_refund(method, pm, payload['data']['object'])
        return HttpResponse("OK")
    elif payload['type'] == 'payout.paid':
        # Payout has left Stripe. Should include both automatic and manual ones
        payoutid = payload['data']['object']['id']

        obj = payload['data']['object']
        if obj['currency'].lower() != settings.CURRENCY_ISO.lower():
            StripeLog(message="Received payout in incorrect currency {}, ignoring".format(obj['currency']),
                      error=True,
                      paymentmethod=method).save()
            return HttpResponse("OK")

        with transaction.atomic():
            if StripePayout.objects.filter(payoutid=payoutid).exists():
                StripeLog(message="Received duplicate notification for payout {}, ignoring".format(payoutid),
                          error=True,
                          paymentmethod=method).save()
                return HttpResponse("OK")

            payout = StripePayout(paymentmethod=method,
                                  payoutid=payoutid,
                                  amount=Decimal(obj['amount']) / 100,
                                  sentat=timezone.now(),
                                  description=obj['description'])
            payout.save()

            if payout.amount == 0:
                # Stripe can emit payout.paid events with a zero amount (for example when the
                # available balance nets out to zero over the payout period). There is nothing
                # to move in the accounting in that case, so just record it and acknowledge.
                StripeLog(message="Received zero-amount payout {}, recorded but no accounting entry created.".format(payout.payoutid),
                          paymentmethod=method).save()
                return HttpResponse("OK")

            acctrows = [
                (pm.config('accounting_income'), 'Stripe payout {}'.format(payout.payoutid), -payout.amount, None),
                (pm.config('accounting_payout'), 'Stripe payout {}'.format(payout.payoutid), payout.amount, None),
            ]

            if is_managed_bank_account(pm.config('accounting_payout')):
                entry = create_accounting_entry(acctrows, True)

                # Stripe payouts include a "magic number", but unfortunately this magic number
                # is not available through the APIs so there is no way to match on it.
                register_pending_bank_matcher(pm.config('accounting_payout'),
                                              r'.*STRIPE(\s+[^\s+].*|$)',
                                              payout.amount,
                                              entry)
                msg = "A Stripe payout of {} with description {} completed for {}.\n\nAccounting entry {} was created and will automatically be closed once the payout has arrived.".format(
                    format_currency(payout.amount),
                    payout.description,
                    method.internaldescription,
                    entry,
                )
            else:
                msg = "A Stripe payout of {} with description {} completed for {}.\n".format(
                    format_currency(payout.amount),
                    payout.description,
                    method.internaldescription,
                )

            StripeLog(message=msg, paymentmethod=method).save()
            send_simple_mail(settings.INVOICE_SENDER_EMAIL,
                             pm.config('notification_receiver'),
                             'Stripe payout completed',
                             msg,
            )
            return HttpResponse("OK")
    else:
        StripeLog(message="Received unknown Stripe event type '{}'".format(payload['type']),
                  error=True,
                  paymentmethod=method).save()
        # We still flag it as OK to stripe
        return HttpResponse("OK")
