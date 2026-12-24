from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from reportlab.platypus import Table

from postgresqleu.invoices.models import InvoiceRow, VatRate
from postgresqleu.util.misc.baseinvoice import BaseInvoice


@override_settings(EU_VAT=False, CURRENCY_ABBREV='EUR', CURRENCY_FORMAT='{ABBREV} {AMOUNT}')
class InvoicePdfTests(SimpleTestCase):
    def render_tables(self, rows, *, reverse_vat=False, receipt=False, totalvat=None):
        date = datetime(2026, 1, 1, tzinfo=timezone.utc)
        if totalvat is None:
            totalvat = sum(row.totalvat for row in rows)
        invoice = BaseInvoice('Test invoice', 'Example recipient', date, date, 'TEST',
                              totalvat=totalvat, reverse_vat=reverse_vat, receipt=receipt)
        for row in rows:
            invoice.addrow('Test item', row.rowamount, row.rowcount, row.vatrate)
        with patch('postgresqleu.util.misc.baseinvoice.Table', wraps=Table) as table:
            self.assertTrue(invoice.save().getvalue().startswith(b'%PDF-'))
        return [call.args[0] for call in table.call_args_list]

    def test_taxed_line_with_site_wide_vat_off(self):
        rate = VatRate(vatpercent=Decimal('25'), shortname='Standard')
        table, = self.render_tables([InvoiceRow(rowamount=Decimal('10000.00'), vatrate=rate)])
        self.assertEqual(table[0][2:], ['Ex VAT', 'VAT', 'Incl VAT'])
        self.assertEqual([(row[0], row[-1]) for row in table[-3:]], [
            ('Total excl VAT', 'EUR 10000.00'),
            ('Total VAT', 'EUR 2500.00'),
            ('Total incl VAT', 'EUR 12500.00'),
        ])

    @override_settings(EU_VAT=True)
    def test_gross_uses_rounded_line_vat(self):
        rate = VatRate(vatpercent=Decimal('10'), shortname='Reduced')
        row = InvoiceRow(rowamount=Decimal('0.15'), vatrate=rate)
        table, = self.render_tables([row])
        self.assertEqual(row.totalvat, Decimal('0.02'))
        self.assertEqual(table[1][-1], 'EUR 0.17')
        self.assertEqual(table[-2][-1], 'EUR 0.02')
        self.assertEqual(table[-1][-1], 'EUR 0.17')

    def test_tax_on_a_later_page_selects_one_layout(self):
        rate = VatRate(vatpercent=Decimal('25'), shortname='Standard')
        rows = [InvoiceRow(rowamount=Decimal('1.00')) for _ in range(BaseInvoice.ROWS_PER_PAGE)]
        rows.append(InvoiceRow(rowamount=Decimal('5.00'), rowcount=2, vatrate=rate))
        first, last = self.render_tables(rows)
        for table in (first, last):
            self.assertEqual(table[0][2:], ['Ex VAT', 'VAT', 'Incl VAT'])
        self.assertEqual(last[1][-1], 'EUR 12.50')
        self.assertEqual(last[-2][-1], 'EUR 2.50')
        self.assertEqual(last[-1][-1], 'EUR 26.50')

    def test_zero_rate_keeps_the_simple_total(self):
        rate = VatRate(vatpercent=Decimal('0'), shortname='Zero')
        table, = self.render_tables([InvoiceRow(rowamount=Decimal('2.00'), vatrate=rate)])
        self.assertEqual(table[0][2:], ['Price', 'Total'])
        self.assertEqual((table[-1][0], table[-1][-1]), ('Total', 'EUR 2.00'))

    def test_receipt_keeps_zero_vat_when_the_rate_is_raised(self):
        rate = VatRate(vatpercent=Decimal('0'), shortname='Standard')
        row = InvoiceRow(rowamount=Decimal('100.00'), vatrate=rate)
        saved_vat = row.totalvat
        rate.vatpercent = Decimal('25')
        table, = self.render_tables([row], receipt=True, totalvat=saved_vat)
        self.assertEqual(table[0][2:], ['Price', 'Total'])
        self.assertEqual((table[-1][0], table[-1][-1]), ('Total', 'EUR 100.00'))

    def test_receipt_keeps_saved_vat_when_the_rate_is_lowered(self):
        rate = VatRate(vatpercent=Decimal('25'), shortname='Standard')
        row = InvoiceRow(rowamount=Decimal('100.00'), vatrate=rate)
        saved_vat = row.totalvat
        rate.vatpercent = Decimal('10')
        table, = self.render_tables([row], receipt=True, totalvat=saved_vat)
        self.assertEqual(table[0][2:], ['Ex VAT', 'Total excl VAT'])
        self.assertEqual([(row[0], row[-1]) for row in table[-3:]], [
            ('Total excl VAT', 'EUR 100.00'),
            ('Total VAT', 'EUR 25.00'),
            ('Total incl VAT', 'EUR 125.00'),
        ])

    @override_settings(EU_VAT=True)
    def test_reverse_charge_keeps_zero_vat(self):
        table, = self.render_tables([InvoiceRow(rowamount=Decimal('2.00'))], reverse_vat=True)
        self.assertEqual((table[-2][0], table[-2][-1]), ('Total VAT *', 'EUR 0.00 *'))
        self.assertEqual(table[-1][-1], 'EUR 2.00')
