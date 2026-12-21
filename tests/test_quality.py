"""Data-quality rules: display names, investor types, same-named firms, which
crawled portfolio pages count, and how recent deals are dated."""

import unittest
from collections import Counter

from vcgraph.classify import classify
from vcgraph.connectors.portfolios import (clean_names, duplicate_sites, entry_year, good_name,
                                           plausible_exits, portfolio_path)
from vcgraph.connectors.sec_form_d import _Fund, _families, invests, submission_rows
from vcgraph.firstseen import Register
from vcgraph.normalize import display_name, firm_strict_key, fix_mojibake
from vcgraph.resolve import UnionFind, _homonyms, _link_advisers
from vcgraph.staticapi import lookup_key, lookup_shard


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
        r.update("a16z", base + [new, undated, old,
                                 {"firm_key": "newfirm", "company_key": "x.com"}])
        self.assertEqual(r.mark("a16z", {"firm_key": "newfirm", "company_key": "x.com"})["firm_key"], "newfirm")
        self.assertNotIn("round_key", r.mark("a16z", {"firm_key": "newfirm", "company_key": "x.com"}))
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
        r.today = "2026-12-28"
        r.update("f", base + surge)
        self.assertEqual(r.mark("f", surge[0]), surge[0])

    def test_one_firms_page_growing_at_once_is_a_redesign(self):
        import pathlib, tempfile
        path = pathlib.Path(tempfile.mkdtemp()) / "first_seen.json"
        now = {"round_key": "listed:now"}
        base = [{"firm_key": k, "company_key": f"c{i}", **now}
                for k in ("big", "small") for i in range(400 if k == "big" else 20)]
        r = Register(path, "2026-12-21")
        r.update("portfolios", base)
        r.today = "2026-12-28"
        grew = [{"firm_key": "small", "company_key": f"n{i}", **now} for i in range(15)]
        one = {"firm_key": "big", "company_key": "new.com", **now}
        r.update("portfolios", base + grew + [one])
        self.assertEqual(r.data["portfolios"]["pairs"]["small|n0"], "base")
        self.assertEqual(r.data["portfolios"]["pairs"]["big|new.com"], "2026-12-28")


if __name__ == "__main__":
    unittest.main()


class FirmIdentityTests(unittest.TestCase):
    """One manager's funds, advisers and names end up as one investor."""

    @staticmethod
    def fund(*people):
        f = _Fund()
        f.people = {"p:" + p for p in people}
        return f

    def test_fund_families_with_the_same_partners_are_one_firm(self):
        funds = {"1": self.fund("peterfenton", "ericvishria"), "2": self.fund("peterfenton", "ericvishria"),
                 "3": self.fund("peterfenton", "ericvishria"), "4": self.fund("someoneelse")}
        links = {"1": ("stem:benchmarkcapitalpartners", "family"), "2": ("stem:benchmarkfounders", "family"),
                 "3": ("stem:benchmarkpartners", "family"), "4": ("stem:benchmarkelectric", "family")}
        firms = {"stem:benchmarkcapitalpartners": {"name": "Benchmark Capital Partners"},
                 "stem:benchmarkfounders": {"name": "Benchmark Founders'"},
                 "stem:benchmarkpartners": {"name": "Benchmark Partners"},
                 "stem:benchmarkelectric": {"name": "Benchmark Electric"}}
        canon = _families(funds, links, firms, set())
        self.assertEqual({canon[k] for k in ("stem:benchmarkcapitalpartners", "stem:benchmarkfounders",
                                             "stem:benchmarkpartners")}, {"stem:benchmarkpartners"})
        self.assertNotIn("stem:benchmarkelectric", canon)  # no partner in common

    def test_two_registered_advisers_stay_apart(self):
        funds = {"1": self.fund("ann", "bob"), "2": self.fund("ann", "bob")}
        links = {"1": ("crd:1", "adv"), "2": ("crd:2", "adv")}
        firms = {"crd:1": {"name": "Accel"}, "crd:2": {"name": "Accel London"}}
        self.assertEqual(_families(funds, links, firms, set()), {})

    def test_adviser_roles_that_invest(self):
        self.assertTrue(invests("MANAGING MEMBER"))
        self.assertTrue(invests("VICE PRESIDENT AND DIRECTOR"))
        self.assertTrue(invests("MANAGING MEMBER, CHIEF COMPLIANCE OFFICER"))
        self.assertFalse(invests("CHIEF FINANCIAL OFFICER"))
        self.assertFalse(invests("TREASURER, SECRETARY AND DIRECTOR"))
        self.assertFalse(invests("SENIOR VICE PRESIDENT, CHIEF COMPLIANCE OFFICER"))

    def test_adviser_legal_names_reduce_to_the_brand(self):
        self.assertEqual(firm_strict_key("Accel Management Co. L.L.C"), "accel")
        self.assertEqual(firm_strict_key("Sequoia Capital Operations, LLC"), "sequoia capital")
        self.assertEqual(firm_strict_key("Greylock Management Corporation"), "greylock")

    def test_adviser_joins_the_firm_named_for_its_brand(self):
        firms = {"a": {"name": "Accel", "country": "USA"},
                 "b": {"name": "Accel Management Co. L.L.C", "country": "USA", "ids": {"sec_crd": "331435"}},
                 "c": {"name": "Signal Capital", "country": "GBR"},
                 "d": {"name": "Signal Capital Management, LLC", "country": "USA", "ids": {"sec_crd": "9"}}}
        uf = UnionFind()
        self.assertEqual(_link_advisers(uf, firms), 1)
        self.assertEqual(uf.find("a"), uf.find("b"))
        self.assertNotEqual(uf.find("c"), uf.find("d"))  # same brand, another country


class StaticApiTests(unittest.TestCase):
    def test_lookup_shard_is_stable_and_case_blind(self):
        k = lookup_key("domain", "Webvan.com")
        self.assertEqual(k, "domain:webvan.com")
        self.assertEqual(lookup_shard(k), lookup_shard("domain:webvan.com"))
        self.assertRegex(lookup_shard(k), r"^[0-9a-f]{3}$")
