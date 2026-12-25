from django.contrib import admin
from django.forms import ModelForm
from django.forms import ValidationError

from postgresqleu.util.forms import ConcurrentProtectedModelForm

from .models import Invoice, InvoiceLog, InvoiceProcessor, InvoicePaymentMethod
from .models import InvoiceRefund, VatRate
from .util import RefundValidationError, validate_refund_balance


class InvoiceAdminForm(ConcurrentProtectedModelForm):
    class Meta:
        model = Invoice
        exclude = []

    def __init__(self, *args, **kwargs):
        super(InvoiceAdminForm, self).__init__(*args, **kwargs)
        self.fields['allowedmethods'].label_from_instance = lambda o: o.internaldescription
        self.fields['paidusing'].label_from_instance = lambda o: o.internaldescription

    def clean_recipient_email(self):
        if 'finalized' in self.cleaned_data:
            raise ValidationError("Can't edit email field on a finalized invoice!")
        return self.cleaned_data['recipient_email'].lower()

    def clean_recipient_name(self):
        if 'finalized' in self.cleaned_data:
            raise ValidationError("Can't edit name field on a finalized invoice!")
        return self.cleaned_data['recipient_name']

    def clean_recipient_address(self):
        if 'finalized' in self.cleaned_data:
            raise ValidationError("Can't edit address field on a finalized invoice!")
        return self.cleaned_data['recipient_address']

    def clean_title(self):
        if 'finalized' in self.cleaned_data:
            raise ValidationError("Can't edit title field on a finalized invoice!")
        return self.cleaned_data['title']

    def clean_total_amount(self):
        if 'finalized' in self.cleaned_data:
            raise ValidationError("Can't edit total amount field on a finalized invoice!")
        return self.cleaned_data['total_amount']

    def clean_total_vat(self):
        if 'finalized' in self.cleaned_data:
            raise ValidationError("Can't edit total vat field on a finalized invoice!")
        return self.cleaned_data['total_vat']

    def clean_processor(self):
        if "processor" in self.changed_data:
            raise ValidationError("Sorry, we never allow editing of the processor!")
        return self.cleaned_data['processor']


class InvoiceAdmin(admin.ModelAdmin):
    list_display = ('id', 'title', 'recipient_name', 'total_amount', 'ispaid')
    form = InvoiceAdminForm
    exclude = ['pdf_invoice', 'pdf_receipt', ]
    filter_horizontal = ['allowedmethods', ]
    search_fields = ['title', 'id', ]


class InvoiceLogAdmin(admin.ModelAdmin):
    list_display = ('timestamp', 'message_trunc', 'sent',)


class InvoiceRefundAdminForm(ModelForm):
    balance_fields = {'invoice', 'amount', 'vatamount'}

    class Meta:
        model = InvoiceRefund
        fields = '__all__'

    def clean(self):
        data = super().clean()
        if not self.balance_fields.issubset(data) or (self.instance.pk and self.balance_fields.isdisjoint(self.changed_data)):
            return data

        # Django wraps the admin POST, including form validation and save, in one transaction.
        invoice = Invoice.objects.select_for_update(no_key=True).get(pk=data['invoice'].pk)
        try:
            validate_refund_balance(invoice, data['amount'], data['vatamount'], exclude_refund=self.instance.pk)
        except RefundValidationError as exc:
            raise ValidationError(str(exc)) from exc
        return data


class InvoiceRefundAdmin(admin.ModelAdmin):
    list_display = ('registered', 'issued', 'completed', 'amount', 'vatamount', 'reason')
    exclude = ['refund_pdf', ]
    form = InvoiceRefundAdminForm

    def save_model(self, request, obj, form, change):
        if change:
            # A metadata edit must not write back stale balances or invoice assignments.
            changed_fields = set(form.changed_data)
            if changed_fields & form.balance_fields:
                # Save the invoice and both amounts together, as validated by the form.
                changed_fields.update(form.balance_fields)
            obj.save(update_fields=changed_fields)
        else:
            super().save_model(request, obj, form, change)


class InvoicePaymentMethodAdmin(admin.ModelAdmin):
    list_display = ('name', 'internaldescription', 'classname', )


admin.site.register(Invoice, InvoiceAdmin)
admin.site.register(InvoiceProcessor)
admin.site.register(InvoicePaymentMethod, InvoicePaymentMethodAdmin)
admin.site.register(InvoiceLog, InvoiceLogAdmin)
admin.site.register(InvoiceRefund, InvoiceRefundAdmin)
admin.site.register(VatRate)
