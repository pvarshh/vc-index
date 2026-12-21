"""Data-quality rules: display names, investor types, same-named firms, which
crawled portfolio pages count, and how recent deals are dated."""

import unittest
from collections import Counter

from vcgraph.classify import classify
from vcgraph.connectors.portfolios import (clean_names, duplicate_sites, entry_year, good_name,
                                           plausible_exits, portfolio_path)
from vcgraph.connectors.sec_form_d import submission_rows
from vcgraph.firstseen import Register
from vcgraph.normalize import display_name, fix_mojibake
from vcgraph.resolve import _homonyms


class DisplayNameTests(unittest.TestCase):
    def test_legal_suffix_and_filing_role_are_dropped(self):
        self.assertEqual(display_name(["Acrew Capital Management, L.P."], firm=True), "Acrew Capital")
        self.assertEqual(display_name(["J2 Ventures Advisors, LLC"], firm=True), "J2 Ventures")
        self.assertEqual(display_name(["Knopp Biosciences LLC"]), "Knopp Biosciences")

    def test_brand_words_stay_without_a_legal_suffix(self):
        self.assertEqual(display_name(["Excel Venture Management"], firm=True), "Excel Venture Management")
        self.assertEqual(display_name(["Bird & Co"]), "Bird & Co")

    def test_prefers_a_clean_name_from_another_source(self):
        self.assertEqual(display_name(["CAPSULE", "Capsule"]), "Capsule")
        self.assertEqual(display_name(["Salty Film Ltd", "Salty Film"]), "Salty Film")

    def test_mojibake_is_repaired(self):
        self.assertEqual(fix_mojibake("CorporaciÃ³n"), "Corporación")
        self.assertEqual(fix_mojibake("Corporación"), "Corporación")


class ClassifyTests(unittest.TestCase):
    def test_weak_labels_do_not_override_evidence(self):
        # Crunchbase 2013 filed BoxGroup as a company; its own page says venture
        self.assertEqual(classify("BoxGroup", [("portfolios", "vc"), ("crunchbase2013", "corporate_vc")],
                                  Counter()), "vc")
        # a Form D private-equity box against a record of venture rounds
        self.assertEqual(classify("Venrock", [("sec_form_d", "private_equity")],
                                  Counter({"venture": 80, "seed": 5})), "vc")

    def test_buyout_houses_stay_private_equity(self):
        self.assertEqual(classify("KKR", [("fliar", "private_equity")], Counter({"venture": 80})),
                         "private_equity")
        self.assertEqual(classify("Leonard Green & Partners", [("sec_form_d", "private_equity")], Counter()),
                         "private_equity")

    def test_page_listings_do_not_dilute_the_round_mix(self):
        self.assertEqual(classify("Roark Capital Group", [],
                                  Counter({"private_equity": 6, "unknown": 70, "venture": 1})),
                         "private_equity")


class HomonymTests(unittest.TestCase):
    def test_same_name_different_country_and_site_are_two_firms(self):
        firms = {"a": {"country": "USA", "website": "http://www.qvsw.com"},
                 "b": {"country": "SGP", "ids": {"domain": "questventures.com"}},
                 "c": {"country": "USA"}}
        self.assertEqual(sorted(map(sorted, _homonyms(["a", "b", "c"], firms))), [["a", "c"], ["b"]])

    def test_shared_companies_keep_a_relocated_firm_whole(self):
        firms = {"a": {"country": "CHN", "website": "http://www.gobivc.com"},
                 "b": {"country": "MYS", "website": "https://gobi.vc"}}
        portfolio = {"a": {"c1", "c2", "c3"}, "b": {"c2", "c3"}}
        self.assertEqual(len(_homonyms(["a", "b"], firms, portfolio)), 1)


class PortfolioPageTests(unittest.TestCase):
    def test_members_and_news_pages_are_not_portfolios(self):
        self.assertFalse(portfolio_path("https://www.bayareacouncil.org/member-companies/"))
        self.assertFalse(portfolio_path("https://roosh.vc/partnerships/"))
        self.assertTrue(portfolio_path("https://missionog.com/partner-companies/"))
        self.assertTrue(portfolio_path("https://homebrew.co/"))
        self.assertTrue(portfolio_path("wayback:20230719220614:https://www.sinoglobalcapital.com/"))

    def test_a_label_on_every_card_is_not_an_exit(self):
        self.assertFalse(plausible_exits({str(i): "ipo" for i in range(181)}, 212))
        self.assertTrue(plausible_exits({str(i): "acquired" for i in range(29)}, 415))
        self.assertTrue(plausible_exits({"a": "ipo", "b": "ipo"}, 2))

    def test_shared_page_belongs_to_its_owner(self):
        hosts = {"questvc.com": {"questventures.com"}, "questventures.com": {"questventures.com"},
                 "rhoventures.com": {"rho.com"}, "rhocanada.com": {"rho.com"}, "solo.vc": {"solo.vc"}}
        self.assertEqual(duplicate_sites(hosts, set()), {"questvc.com", "rhoventures.com", "rhocanada.com"})
        self.assertEqual(duplicate_sites({"x.com": {"y.com"}, "z.com": {"y.com"}}, {"x.com"}), {"z.com"})

    def test_button_text_is_not_a_company_name(self):
        self.assertEqual(good_name("바로가기", "toss.im"), "Toss")
        self.assertEqual(good_name("Acquired by", "zume.com"), "Zume")
        names = {"a.com": "Visit", "b.com": "Visit", "c.com": "Visit", "d.com": "Delta", "e.com": "Acme VC"}
        self.assertEqual(clean_names(names, "Acme VC"),
                         {"a.com": "A", "b.com": "B", "c.com": "C", "d.com": "Delta", "e.com": "E"})


class RecentDealTests(unittest.TestCase):
    sizes = {"20230301000000": 90, "20250301000000": 100}

    def test_added_after_a_full_copy_is_dated_on_arrival(self):
        self.assertEqual(entry_year(None, self.sizes, 120, 2026), 2026)       # only on today's page
        self.assertEqual(entry_year("20250301000000", self.sizes, 120, 2026), 2025)

    def test_no_date_without_an_earlier_full_copy(self):
        self.assertIsNone(entry_year("20230301000000", self.sizes, 120, 2026))  # on the first copy we have
        self.assertIsNone(entry_year(None, {"20250301000000": 30}, 120, 2026))  # earlier copy shows a fraction
        self.assertIsNone(entry_year(None, {"20190301000000": 100}, 120, 2026))  # too long ago to date

    def test_edgar_filing_becomes_data_set_rows(self):
        txt = """<SEC-HEADER>
FILED AS OF DATE:\t\t20261218
FILE NUMBER:\t\t021-608825
</SEC-HEADER><XML><?xml version="1.0"?>
<edgarSubmission><testOrLive>LIVE</testOrLive>
<primaryIssuer><cik>0002170818</cik><entityName>Acme Robotics, Inc.</entityName>
<issuerAddress><city>Austin</city><stateOrCountry>TX</stateOrCountry>
<stateOrCountryDescription>TEXAS</stateOrCountryDescription></issuerAddress>
<yearOfInc><value>2024</value></yearOfInc></primaryIssuer>
<relatedPersonsList><relatedPersonInfo><relatedPersonName><firstName>Jane</firstName>
<lastName>Roe</lastName></relatedPersonName><relatedPersonAddress><city>Menlo Park</city>
<stateOrCountry>CA</stateOrCountry><zipCode>94025</zipCode></relatedPersonAddress>
<relatedPersonRelationshipList><relationship>Director</relationship></relatedPersonRelationshipList>
</relatedPersonInfo></relatedPersonsList>
<offeringData><industryGroup><industryGroupType>Other Technology</industryGroupType></industryGroup>
<typeOfFiling><dateOfFirstSale><value>2026-12-01</value></dateOfFirstSale></typeOfFiling>
<offeringSalesAmounts><totalOfferingAmount>12000000</totalOfferingAmount>
<totalAmountSold>12000000</totalAmountSold></offeringSalesAmounts></offeringData>
</edgarSubmission></XML>"""
        rows = submission_rows("0001493152-26-057306", txt)
        self.assertEqual(rows["FORMDSUBMISSION"], [["0001493152-26-057306", "021-608825", "2026-12-18", "LIVE"]])
        self.assertEqual(rows["ISSUERS"][0][1:5], ["YES", "0002170818", "Acme Robotics, Inc.", "Austin"])
        self.assertEqual(rows["RELATEDPERSONS"][0][1:4], ["Jane", "", "Roe"])
        self.assertEqual(rows["RELATEDPERSONS"][0][7:9], ["94025", "Director"])
        self.assertEqual(rows["OFFERING"][0][4], "2026-12-01")
        self.assertIsNone(submission_rows("0001493152-26-000001", ""))

    def test_listing_first_seen_after_the_baseline_counts(self):
        import pathlib, tempfile
        path = pathlib.Path(tempfile.mkdtemp()) / "first_seen.json"
        base = [{"firm_key": "a16z", "company_key": f"c{i}.com"} for i in range(100)]
        r = Register(path, "2026-12-21")
        r.update("a16z", base)
        r.save()
        new = {"firm_key": "a16z", "company_key": "new.com", "date": "2026-12-20"}
        undated = {"firm_key": "a16z", "company_key": "undated.com"}
        old = {"firm_key": "a16z", "company_key": "old.com", "date": "2019-05-01"}
        r = Register(path, "2026-12-28")
        r.update("a16z", base + [new, undated, old])
        self.assertEqual(r.mark("a16z", new), {**new, "round_key": "listed:new"})
        self.assertEqual(r.mark("a16z", undated)["date"], "2026-12-28")
        self.assertEqual(r.mark("a16z", old), old)            # an old deal newly shown
        self.assertEqual(r.mark("a16z", base[0]), base[0])    # baseline: not new

    def test_many_listings_at_once_are_a_redesign(self):
        import pathlib, tempfile
        path = pathlib.Path(tempfile.mkdtemp()) / "first_seen.json"
        base = [{"firm_key": "f", "company_key": f"c{i}"} for i in range(100)]
        r = Register(path, "2026-12-21")
        r.update("f", base)
        surge = [{"firm_key": "f", "company_key": f"x{i}"} for i in range(80)]
        r.update("f", base + surge)
        self.assertEqual(r.mark("f", surge[0]), surge[0])


if __name__ == "__main__":
    unittest.main()
