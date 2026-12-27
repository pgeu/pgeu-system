from datetime import date

from django.test import TestCase

from postgresqleu.confreg.models import Conference, ConferenceSeries

from .models import SponsorshipLevel
from .util import sponsorleveldata


class SponsorLevelExportTests(TestCase):
    def test_purchase_flags_for_public_contract_levels(self):
        conference = Conference.objects.create(
            series=ConferenceSeries.objects.create(name='Test series'), urlname='test',
            startdate=date(2030, 1, 1), enddate=date(2030, 1, 2),
        )
        for name, contract, cost, public in (
            ('free', 0, 0, True), ('paid', 0, 100, True),
            ('click-through', 1, 100, True), ('full-contract', 2, 100, True),
            ('internal', 0, 100, False),
        ):
            SponsorshipLevel.objects.create(
                conference=conference, levelname=name, urlname=name,
                contractlevel=contract, levelcost=cost, public=public, paymentdueby=conference.enddate,
            )

        levels = sponsorleveldata(conference)['sponsorlevels']
        self.assertEqual({level['urlname']: level['instantbuy'] for level in levels}, {
            'free': False, 'paid': True, 'click-through': True, 'full-contract': False,
        })
