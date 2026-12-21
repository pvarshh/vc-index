"""Board seats read from SEC Form D and Form ADV: which matches count, and when."""

import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

from vcgraph.connectors import sec_form_d as m
from vcgraph.connectors.sec_form_d import _Fund, _Issuers, _families, _family_name, _own_name, invests


class Collect:
    def __init__(self):
        self.recs = []

    def write(self, rec):
        self.recs.append(rec)


def fund(first_filing, staff=(), people=()):
    f = _Fund()
    f.ftype = "venture_capital"
    f.first_filing = first_filing
    f.staff = set(staff)
    f.people = {"p:" + p for p in people} | {"p:" + k for k, _z, _d in staff}
    return f


def run(funds, links, directors, names, issuer, adv_rows=()):
    """_emit_board_seats on synthetic filings; adv_rows are adviser_people.tsv lines."""
    tmp = Path(tempfile.mkdtemp()) / "adviser_people.tsv"
    tmp.write_text("crd\tperson_key\tname\ttitle\tsince\tlast_filing\n"
                   + "".join("\t".join(r) + "\n" for r in adv_rows))
    w, stats = Collect(), Counter()
    venture = {r[0]: ("", "", "", "", "", "vc") for r in adv_rows}
    with mock.patch.object(m, "_ADV_PEOPLE", tmp), \
            mock.patch.object(m, "_load_adv_links",
                              lambda: {i: (crd, "", "", "", "vc", "") for i, crd in enumerate(venture)}):
        m._emit_board_seats(w, funds, links, set(), directors, names, set(), set(), stats, issuer)
    return {(r["firm_key"], r["company_key"]): (r["date"], r["round_key"]) for r in w.recs}, stats


class RoleTests(unittest.TestCase):
    def test_office_roles_outweigh_partner_titles_but_not_a_firms_lead(self):
        self.assertTrue(invests("MANAGING MEMBER"))
        self.assertTrue(invests("GENERAL PARTNER"))
        self.assertFalse(invests("PARTNER & GROUP COO"))
        self.assertFalse(invests("CFO & MANAGING DIRECTOR"))
        self.assertFalse(invests("OPERATING PARTNER"))
        # a small firm's founder is its compliance officer too
        self.assertTrue(invests("MANAGING MEMBER AND CHIEF COMPLIANCE OFFICER"))
        self.assertTrue(invests("MANAGING MEMBER OF FINANCIAL TECHNOLOGY MANAGEMENT II, LLC"))
        self.assertFalse(invests("LIMITED PARTNER"))
        self.assertFalse(invests("LIMITED PARTNER OF KODIAK VENTURES MANAGEMENT, L.P."))
        self.assertTrue(invests("GENERAL PARTNER AND LIMITED PARTNER"))


class IssuerTests(unittest.TestCase):
    def test_a_company_named_like_the_firm_is_its_own_entity(self):
        self.assertTrue(_own_name("M13 Holdings Company, LLC", {"M13"}))
        self.assertTrue(_own_name("Cambridge Associates LLC", {"Cambridge Associates"}))
        self.assertTrue(_own_name("Vitalize Investments, LLC", {"Vitalizevc"}))
        self.assertFalse(_own_name("Index Exchange Inc", {"Index Ventures"}))
        self.assertFalse(_own_name("Nextdoor, Inc.", {"Benchmark"}))

    def test_established_companies(self):
        i = _Issuers()
        i.founded["1"] = 2004
        self.assertFalse(i.established("1", 2014))   # DocuSign-like: a real round eleven years in
        self.assertTrue(i.established("1", 2020))
        i.note("2", "2010-03-01", "Corporation", "overFiveYears")  # incorporated before 2005
        self.assertTrue(i.established("2", 2020))
        self.assertFalse(i.established("2", 2016))

    def test_corporations(self):
        i = _Issuers()
        i.note("1", "2020-01-01", "Limited Liability Company", "withinFiveYears")
        self.assertFalse(i.corporation("1", "Acme"))
        self.assertTrue(i.corporation("2", "Acme, Inc."))
        self.assertFalse(i.corporation("3", "Fulsome Creek Investments, LLC"))
        self.assertFalse(i.corporation("4", "Acme Partners L.P."))


class FamilyNameTests(unittest.TestCase):
    def test_a_family_is_named_for_its_member_with_the_most_funds(self):
        people = ("geoffyang", "tomasztunguz")
        funds = {str(i): fund("2010-01-01", people=people) for i in range(6)}
        links = {"0": ("stem:redpointomega", "family"), "1": ("stem:redpointomega", "family"),
                 **{str(i): ("stem:redpointventures", "family") for i in range(2, 6)}}
        firms = {"stem:redpointomega": {"name": "Redpoint Omega"},
                 "stem:redpointventures": {"name": "Redpoint Ventures"}}
        canon = _families(funds, links, firms, set())
        self.assertEqual(set(canon.values()), {"stem:redpointomega"})  # the key rule is unchanged
        self.assertEqual(firms["stem:redpointomega"]["name"], "Redpoint Ventures")

    def test_a_renamed_family_keeps_its_old_name_for_the_own_name_rule(self):
        people = ("geoffyang", "tomasztunguz")
        funds = {str(i): fund("2010-01-01", people=people) for i in range(6)}
        links = {"0": ("stem:redpointomega", "family"), "1": ("stem:redpointomega", "family"),
                 **{str(i): ("stem:redpointventures", "family") for i in range(2, 6)}}
        firms = {"stem:redpointomega": {"name": "Redpoint Omega"},
                 "stem:redpointventures": {"name": "Redpoint Ventures"}}
        before = {k: r["name"] for k, r in firms.items()}
        canon = _families(funds, links, firms, set())
        names = m.every_name(firms, canon, before)["stem:redpointomega"]
        self.assertEqual(names, {"Redpoint Omega", "Redpoint Ventures"})
        self.assertTrue(_own_name("Redpoint Omega Holdings, Inc.", names))

    def test_a_fund_program_does_not_name_the_firm(self):
        funds = {str(i): fund("2010-01-01", people=("billgurley", "petefenton")) for i in range(5)}
        links = {**{str(i): ("stem:benchmarkfounders", "family") for i in range(3)},
                 **{str(i): ("stem:benchmarkcapital", "family") for i in range(3, 5)}}
        firms = {"stem:benchmarkfounders": {"name": "Benchmark Founders'"},
                 "stem:benchmarkcapital": {"name": "Benchmark Capital"}}
        canon = _families(funds, links, firms, set())
        best = set(canon.values()).pop()
        self.assertEqual(firms[best]["name"], "Benchmark Capital")

    def test_a_family_of_programs_goes_by_a_firm_name_they_share(self):
        self.assertEqual(_family_name([("SoGal Ventures Nova", 2), ("SoGal Ventures Rise", 1)]), "SoGal Ventures")
        self.assertEqual(_family_name([("Interplay", 3), ("Interplay Ventures", 2)]), "Interplay Ventures")
        self.assertEqual(_family_name([("Monarch", 4), ("Monarch Capital Partners", 2)]), "Monarch Capital Partners")
        self.assertEqual(_family_name([("Notable Capital Holdings", 4), ("Notable Capital", 2)]), "Notable Capital")
        # no bare shared word ('TPG'), which resolve would merge with any other TPG
        self.assertEqual(_family_name([("TPG Asia", 3), ("TPG Real Estate Partners", 5)]), "TPG Asia")
        self.assertEqual(_family_name([("AB-Abbott Private Equity Solutions", 2), ("AB-LSV Partners", 1)]),
                         "AB-LSV Partners")  # nothing shared: the shortest name, as before


class SeatTests(unittest.TestCase):
    def setUp(self):
        # Benchmark-like firm: one venture fund filed in 2010 naming two partners
        self.funds = {"F1": fund("2010-05-01", staff={("brucedunlevie", "94025", "2010-05-01"),
                                                        ("billgurley", "94025", "2010-05-01")})}
        self.links = {"F1": ("stem:benchmark", "family")}
        self.issuer = _Issuers()
        self.issuer.firm_names = {"stem:benchmark": {"Benchmark"}}

    def test_a_seat_is_dated_at_the_round_before_the_filing_that_names_the_director(self):
        i = self.issuer
        for d in ("2010-01-01", "2011-07-01", "2013-02-01"):
            i.note("0002000001", d, "Corporation", "withinFiveYears")
        i.founded["0002000001"] = 2010
        seats, _ = run(self.funds, self.links, {"0002000001": {("billgurley", "94111"): "2013-02-01"}},
                       {"0002000001": "Nextdoor, Inc."}, i)
        self.assertEqual(seats, {("stem:benchmark", "0002000001"): ("2011-07-01", "formd:board_name")})

    def test_name_matches_skip_officers_llcs_old_ciks_and_other_industries(self):
        i = self.issuer
        for c in ("0002000002", "0002000003", "0000050863", "0002000005"):
            i.note(c, "2012-01-01", "Corporation", "withinFiveYears")
        i.note("0002000004", "2012-01-01", "Limited Liability Company", "withinFiveYears")
        i.officer_at.add(hash(("billgurley", "0002000002")))
        i.industry["0002000005"] = "Restaurants"
        directors = {c: {("billgurley", "10001"): "2012-01-01"} for c in ("0002000002", "0002000004", "0000050863", "0002000005")}
        names = {"0002000002": "Founder Co", "0002000004": "Some Co", "0000050863": "Intel Corp", "0002000005": "Diner Inc"}
        seats, stats = run(self.funds, self.links, directors, names, i)
        self.assertEqual(seats, {})
        self.assertEqual(stats["board_seats_dropped_officer"], 1)
        self.assertEqual(stats["board_seats_dropped_llc_or_lp"], 1)
        self.assertEqual(stats["board_seats_dropped_old_cik"], 1)
        self.assertEqual(stats["board_seats_dropped_industry"], 1)

    def test_own_entities_vehicles_and_old_companies(self):
        i = self.issuer
        for c in ("0002000006", "0002000007", "0002000011"):
            i.note(c, "2012-01-01", "Corporation", "withinFiveYears")
        i.founded["0002000011"] = 1990
        directors = {c: {("billgurley", "94025"): "2012-01-01"} for c in ("0002000006", "0002000007", "0002000011")}
        names = {"0002000006": "Gurley Investments Inc", "0002000007": "Benchmark Holdings Inc",
                 "0002000011": "Old Co"}
        seats, stats = run(self.funds, self.links, directors, names, i)
        self.assertEqual(seats, {})
        self.assertEqual(stats["board_seats_dropped_vehicle"], 1)
        self.assertEqual(stats["board_seats_dropped_own_name"], 1)
        self.assertEqual(stats["board_seats_dropped_established"], 1)

    def test_a_new_firms_partner_brought_earlier_seats_from_elsewhere(self):
        i = _Issuers()
        for c, d in (("0002000014", "2017-05-01"), ("0002000015", "2019-05-01")):
            i.note(c, d, "Corporation", "withinFiveYears")
        funds = {"F4": fund("2019-03-01", staff={("johnroos", "94301", "2019-03-01")})}
        directors = {"0002000014": {("johnroos", "94105"): "2017-05-01"},
                     "0002000015": {("johnroos", "94105"): "2019-05-01"}}
        seats, _ = run(funds, {"F4": ("stem:geodesic", "family")}, directors,
                       {"0002000014": "Before Co", "0002000015": "After Co"}, i)
        self.assertEqual(set(seats), {("stem:geodesic", "0002000015")})
        # an older firm's first fund in the data need not be its first: 2 years' slack
        funds["F4"].first_filing = "2012-03-01"
        funds["F4"].staff = {("johnroos", "94301", "2012-03-01")}
        directors = {"0002000014": {("johnroos", "94105"): "2010-05-01"}}
        seats, _ = run(funds, {"F4": ("stem:geodesic", "family")}, directors, {"0002000014": "Before Co"}, i)
        self.assertEqual(set(seats), {("stem:geodesic", "0002000014")})

    def test_fund_windows_end_when_the_person_leaves_the_advisers_form_adv(self):
        funds = {"F3": fund("2010-05-01", staff={("ninakjellson", "94105", "2010-05-01")})}
        links = {"F3": ("crd:9", "adv")}
        i = _Issuers()
        for c, d in (("0002000012", "2012-05-01"), ("0002000013", "2014-05-01")):
            i.note(c, d, "Corporation", "withinFiveYears")
        adv = [("9", "ninakjellson", "Nina Kjellson", "CHIEF FINANCIAL OFFICER", "2009", "2012-03-01")]
        directors = {"0002000012": {("ninakjellson", "94105"): "2012-05-01"},
                     "0002000013": {("ninakjellson", "94105"): "2014-05-01"}}
        seats, _ = run(funds, links, directors, {"0002000012": "Stays Co", "0002000013": "Gone Co"}, i, adv)
        self.assertEqual(set(seats), {("crd:9", "0002000012")})

    def test_adv_windows_run_from_since_to_the_last_filing_a_year_either_side(self):
        funds = {"F2": fund("2008-01-01")}
        links = {"F2": ("crd:9", "adv")}
        i = _Issuers()
        for c in ("0002000008", "0002000009", "0002000010"):
            i.note(c, {"0002000008": "2012-05-01", "0002000009": "2014-05-01", "0002000010": "2021-05-01"}[c],
                   "Corporation", "withinFiveYears")
        # on Schedule A from 2014 to 2019: seats from 2013 to 2020 count
        adv = [("9", "ninakjellson", "Nina Kjellson", "GENERAL PARTNER", "2014", "2019-03-01")]
        directors = {c: {("ninakjellson", "94105"): d} for c, d in
                     (("0002000008", "2012-05-01"), ("0002000009", "2014-05-01"), ("0002000010", "2021-05-01"))}
        seats, _ = run(funds, links, directors, {"0002000008": "Ocera Inc", "0002000009": "Real Co", "0002000010": "Late Co"}, i, adv)
        self.assertEqual(set(seats), {("crd:9", "0002000009")})
        self.assertEqual(seats[("crd:9", "0002000009")][1], "formd:board_adv")


if __name__ == "__main__":
    unittest.main()
