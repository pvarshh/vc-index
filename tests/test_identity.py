"""Identity rules: names, clusters, corporate parents, short names, stable ids,
privacy and the redistributable view, and status precedence. Synthetic inputs only."""
import sqlite3
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

from vcgraph import resolve as R
from vcgraph.normalize import firm_strict_key, name_key
from vcgraph.resolve import (Clusters, UnionFind, _homonyms, _link_advisers, _link_stems, _plain_filer,
                             _reused_domain, assign_ids, link_firms, resolve_status, scrub, sign_of_life,
                             strip_userinfo)


def firm(source, name, country=None, website=None, **kw):
    return {"source": source, "key": name, "name": name, "country": country, "website": website, **kw}


def nodes(firms):
    return {f"{r['source']}\x1f{r['key']}": r for r in firms}


def clusters_of(uf, firms):
    out = {}
    for n in firms:
        out.setdefault(uf.find(n), set()).add(firms[n]["name"] + "@" + firms[n]["source"])
    return sorted(sorted(c) for c in out.values())


def together(uf, firms, a, b):
    """Are the records named a and b (as 'name@source') in one cluster?"""
    find = {r["name"] + "@" + r["source"]: n for n, r in firms.items()}
    return uf.find(find[a]) == uf.find(find[b])


class NameKeyTests(unittest.TestCase):
    def test_legal_words_only_at_the_end(self):
        self.assertEqual(name_key("Kleiner Perkins Caufield & Byers, LLC"), "kleinerperkinscaufieldbyers")
        self.assertEqual(name_key("KK Fund"), "kkfund")
        self.assertEqual(name_key("Ag Fund"), "agfund")
        self.assertNotEqual(name_key("Ag Fund"), name_key("Fund"))
        self.assertEqual(name_key("Acme Co., Ltd."), "acme")
        self.assertEqual(name_key("Company"), "company")  # never the whole name

    def test_symbols_that_are_the_name(self):
        self.assertEqual(name_key("@Ventures"), "atventures")
        self.assertNotEqual(name_key("@Ventures"), name_key("Ventures"))
        self.assertNotEqual(name_key("Fund+"), name_key("Fund"))
        self.assertEqual(name_key("Cut+Dry"), name_key("Cut & Dry, Inc."))

    def test_spellings_of_one_name(self):
        self.assertEqual(name_key("Aviation Industry Corp. of China"),
                         name_key("Aviation Industry Corporation of China"))
        self.assertEqual(name_key("The Charles Schwab Corporation"), name_key("Charles Schwab"))
        self.assertEqual(name_key("The Engine"), "theengine")  # 'The' is the name
        self.assertEqual(name_key("Buongiorno S.p.A."), name_key("Buongiorno SpA"))
        self.assertEqual(name_key("ELITE PHARMACEUTICALS INC /NV/"), name_key("Elite Pharmaceuticals"))
        self.assertEqual(name_key("ClearView™ Audio"), name_key("ClearView Audio"))
        self.assertNotEqual(name_key("Company Ventures"), name_key("Co Ventures"))

    def test_strict_key_drops_nordic_and_latin_legal_words(self):
        self.assertEqual(firm_strict_key("Healthcap VII Advisor AB"), "healthcap")
        self.assertEqual(firm_strict_key("Northzone AS"), "northzone")
        self.assertEqual(firm_strict_key("Day Spa Capital"), "day spa capital")


class PrivacyTests(unittest.TestCase):
    def test_emails_and_phones_scrubbed(self):
        t = scrub("parked: contact sales@domainmarket.com or call +1 (888) 694-6735 today")
        self.assertEqual(t, "parked: contact [email] or call [phone] today")
        self.assertEqual(scrub("tel 415.555.0123"), "tel [phone]")

    def test_dates_addresses_and_ids_kept(self):
        for t in ("as of 2015-12-04 and 2016-01-01", "resolves to 198.185.159.144",
                  "order 2023-08-17T10:20:30Z", "U.S. IPO; ticker TXCC; CUSIP 682876105",
                  "CIK: 0001326801", "see https://x.com/?id=1234567890", "12345678"):
            self.assertEqual(scrub(t), t)
        self.assertIsNone(scrub(None))

    def test_userinfo_stripped_from_websites(self):
        self.assertEqual(strip_userinfo("https://oana@motiveforce.ai"), "https://motiveforce.ai")
        self.assertEqual(strip_userinfo("oana@motiveforce.ai"), "motiveforce.ai")
        self.assertEqual(strip_userinfo("http://www.a.com/x@y"), "http://www.a.com/x@y")


class ClusterLevelTests(unittest.TestCase):
    def test_a_record_carries_its_clusters_country(self):
        # The bare 'Tau Ventures' is tied by its Crunchbase id to the Israeli one, so
        # it must not join the American firm though it alone says nothing.
        firms = nodes([
            firm("cb", "Tau Ventures", "ISR", "https://tauventures.co.il", ids={"crunchbase": "/o/tau"}),
            firm("techeu", "Tau Ventures", ids={"crunchbase": "/o/tau"}),
            firm("sec_adv", "TAU Ventures, LLC", "USA", "https://tauventures.com"),
        ])
        uf = link_firms(firms, {})
        self.assertTrue(together(uf, firms, "Tau Ventures@cb", "Tau Ventures@techeu"))
        self.assertFalse(together(uf, firms, "Tau Ventures@techeu", "TAU Ventures, LLC@sec_adv"))

    def test_a_record_that_fits_two_firms_joins_neither(self):
        firms = nodes([
            firm("a", "Gabriel Investments", "USA", "https://gabriel-investments.com"),
            firm("b", "Gabriel Investments", "BRA", "https://gabriel.com.br"),
            firm("c", "Gabriel Investments"),
        ])
        uf = link_firms(firms, {})
        self.assertEqual(len({uf.find(n) for n in firms}), 3)

    def test_left_out_record_joins_once_portfolio_merges_the_firms(self):
        # The US and Indian records are one firm (they share portfolio companies);
        # the bare record then has one firm to join.
        firms = nodes([
            firm("a", "IVP", "USA", "https://ivp.com"),
            firm("b", "IVP", "IND", "https://ivpindia.com"),
            firm("c", "IVP"),
        ])
        pf = {"a\x1fIVP": {"c1", "c2", "c3"}, "b\x1fIVP": {"c2", "c3"}}
        uf = link_firms(firms, pf)
        self.assertEqual(len({uf.find(n) for n in firms}), 1)

    def test_a_bare_record_cannot_bridge_through_a_shared_portfolio(self):
        firms = nodes([
            firm("a", "Gabriel Investments", "USA", "https://gabriel-investments.com"),
            firm("b", "Gabriel Investments", "BRA", "https://gabriel.com.br"),
            firm("c", "Gabriel Investments"),
        ])
        pf = {"a\x1fGabriel Investments": {"c1", "c2"}, "b\x1fGabriel Investments": {"c3", "c4"},
              "c\x1fGabriel Investments": {"c1", "c2", "c3", "c4"}}
        uf = link_firms(firms, pf)
        self.assertFalse(together(uf, firms, "Gabriel Investments@a", "Gabriel Investments@b"))

    def test_stems_compare_cluster_domains(self):
        firms = nodes([
            firm("cb", "Base Ventures", "USA", "https://basevc.com"),
            firm("adv", "Base Partners", "USA", "https://base.ventures"),
        ])
        uf = link_firms(firms, {})
        self.assertFalse(together(uf, firms, "Base Ventures@cb", "Base Partners@adv"))

    def test_regional_sites_are_one_site(self):
        firms = nodes([
            firm("cb", "HealthCap", "SWE", "https://healthcap.se"),
            firm("sec_adv", "Healthcap Advisor AB", "SWE", "http://healthcap.ch", ids={"sec_crd": "1"}),
        ])
        uf = link_firms(firms, {})
        self.assertTrue(together(uf, firms, "HealthCap@cb", "Healthcap Advisor AB@sec_adv"))

    def test_advisers_compare_cluster_countries(self):
        # The target's own record has no country, but its cluster is British.
        firms = nodes([
            firm("x", "Signal Capital", ids={"crunchbase": "/o/s"}),
            firm("y", "Signal Capital Partners", "GBR", ids={"crunchbase": "/o/s"}),
            firm("sec_adv", "Signal Capital Management LLC", "USA", ids={"sec_crd": "9"}),
        ])
        uf = UnionFind()
        uf.union("x\x1fSignal Capital", "y\x1fSignal Capital Partners")
        self.assertEqual(_link_advisers(uf, firms, Clusters(uf, firms)), 0)

    def test_a_social_page_is_no_domain(self):
        firms = nodes([
            firm("sec_adv", "Venrock Adviser, LLC", "USA", "https://open.spotify.com/x",
                 ids={"sec_crd": "5", "domain": "open.spotify.com"}),
            firm("cb", "Venrock", "USA", "https://venrock.com"),
        ])
        uf = link_firms(firms, {})
        self.assertTrue(together(uf, firms, "Venrock Adviser, LLC@sec_adv", "Venrock@cb"))

    def test_homonyms_keeps_quest_apart_with_a_plain_unionfind(self):
        firms = {"a": firm("a", "Quest Ventures", "USA", "https://qvsw.com"),
                 "b": firm("b", "Quest Ventures", "SGP", "https://questventures.com"),
                 "c": firm("c", "Quest Ventures", "USA")}
        self.assertEqual(sorted(map(sorted, _homonyms(["a", "b", "c"], firms))), [["a", "c"], ["b"]])


class CorporateParentTests(unittest.TestCase):
    def test_gv_absorbs_neither_google_nor_google_capital(self):
        firms = nodes([
            firm("wikidata", "Google", "USA", "https://about.google", type_hint="corporate_vc"),
            firm("fliar", "Google"),
            firm("cb", "Google Ventures", "USA", "https://gv.com"),
            firm("gv", "GV", "USA", "https://gv.com", type_hint="corporate_vc"),  # the arm types itself so
            firm("cb2", "Google Capital", "USA"),
        ])
        shared = {"c1", "c2", "c3"}
        pf = {n: shared for n in firms}  # parent and arms co-invest
        uf = link_firms(firms, pf)
        self.assertTrue(together(uf, firms, "Google@wikidata", "Google@fliar"))
        self.assertFalse(together(uf, firms, "Google@wikidata", "Google Ventures@cb"))
        self.assertFalse(together(uf, firms, "Google@wikidata", "Google Capital@cb2"))

    def test_corporation_stays_apart_from_its_only_arm(self):
        for parent, arm in (("Intel", "Intel Capital"), ("Microsoft", "Microsoft Ventures"),
                            ("Samsung", "Samsung Ventures")):
            firms = nodes([
                firm("crunchbase2013", parent, "USA", ids={}, key="c:1", type_hint="corporate_vc"),
                firm("cb", arm, "USA"),
            ])
            firms = {f"{r['source']}\x1f{r['key']}": r for r in firms.values()}
            uf = link_firms(firms, {n: {"c1", "c2"} for n in firms})
            self.assertEqual(len({uf.find(n) for n in firms}), 2, parent)

    def test_crunchbase_company_entry_of_an_investment_firm_is_not_corporate(self):
        r = firm("crunchbase2013", "Steel Pier Capital", key="c:9", type_hint="corporate_vc")
        self.assertFalse(R._corporate(r))
        self.assertTrue(R._corporate(firm("crunchbase2013", "Google", key="c:59")))
        self.assertFalse(R._corporate(firm("fliar", "MUFG InnovationPartners", type_hint="corporate_vc")))
        self.assertFalse(R._corporate(firm("gv", "GV", type_hint="corporate_vc")))
        self.assertTrue(R._corporate(firm("wikidata", "Google", type_hint="corporate_vc")))

    def test_bare_corporate_records_still_merge_with_each_other(self):
        firms = nodes([
            firm("wikidata", "Charles Schwab", "USA", type_hint="corporate_vc"),
            firm("fliar", "The Charles Schwab Corporation"),
        ])
        uf = link_firms(firms, {})
        self.assertEqual(len({uf.find(n) for n in firms}), 1)


class ShortNameTests(unittest.TestCase):
    def test_short_names_merge_when_written_the_same(self):
        firms = nodes([
            firm("cb", "CRV", "USA", "https://crv.com"),
            firm("techeu", "CRV"),
            firm("fliar", "Crv"),
            firm("x", "8VC", "USA", "https://8vc.com"),
            firm("y", "8Vc"),
        ])
        uf = link_firms(firms, {})
        self.assertTrue(together(uf, firms, "CRV@cb", "CRV@techeu"))
        self.assertTrue(together(uf, firms, "CRV@cb", "Crv@fliar"))
        self.assertTrue(together(uf, firms, "8VC@x", "8Vc@y"))
        self.assertFalse(together(uf, firms, "CRV@cb", "8VC@x"))

    def test_short_names_still_face_the_homonym_check(self):
        firms = nodes([
            firm("a", "HAX", "USA", "https://hax.co"),
            firm("b", "HAX", "DEU", "https://hax.de"),
        ])
        uf = link_firms(firms, {})
        self.assertFalse(together(uf, firms, "HAX@a", "HAX@b"))

    def test_curated_alias_joins_a_short_name_to_the_long_one(self):
        firms = nodes([firm("cbi", "KKR"), firm("sec", "Kohlberg Kravis Roberts & Co. L.P.", "USA")])
        aliases = {name_key("KKR"): name_key("Kohlberg Kravis Roberts & Co. L.P.")}
        uf = link_firms(firms, {}, aliases)
        self.assertEqual(len({uf.find(n) for n in firms}), 1)


class FilingAliasTests(unittest.TestCase):
    def test_a_fund_family_name_groups_the_firm(self):
        firms = nodes([
            firm("sec_form_d", "Redpoint Omega", "USA", aliases=["Redpoint Ventures IV", "Redpoint Ventures"]),
            firm("cb", "Redpoint Ventures", "USA", "https://redpoint.com"),
        ])
        uf = link_firms(firms, {})
        self.assertEqual(len({uf.find(n) for n in firms}), 1)


class StableIdTests(unittest.TestCase):
    def test_a_cluster_keeps_its_id_when_a_record_joins(self):
        prev = {"a\x1f1": "f_old", "b\x1f1": "f_old"}
        ids, redirects = assign_ids("f_", {"r": ["a\x1f1", "b\x1f1", "c\x1f1"]}, prev)
        self.assertEqual(ids["r"], "f_old")
        self.assertEqual(redirects, [])

    def test_the_larger_part_of_a_split_keeps_the_id(self):
        prev = {"a\x1f1": "f_old", "b\x1f1": "f_old", "c\x1f1": "f_old"}
        ids, redirects = assign_ids("f_", {"big": ["a\x1f1", "b\x1f1"], "small": ["c\x1f1"]}, prev)
        self.assertEqual(ids["big"], "f_old")
        self.assertNotEqual(ids["small"], "f_old")
        self.assertEqual(redirects, [])

    def test_a_merged_away_id_redirects(self):
        prev = {"a\x1f1": "f_one", "b\x1f1": "f_one", "c\x1f1": "f_two"}
        ids, redirects = assign_ids("f_", {"r": ["a\x1f1", "b\x1f1", "c\x1f1"]}, prev, {"f_zero": "f_two"})
        self.assertEqual(ids["r"], "f_one")
        self.assertEqual(dict(redirects), {"f_two": "f_one", "f_zero": "f_one"})

    def test_new_ids_never_collide(self):
        ids, _ = assign_ids("f_", {"x": ["a\x1f1"], "y": ["a\x1f1"]}, {})
        self.assertEqual(len(set(ids.values())), 2)

    def test_previous_ids_read_only_from_the_last_build(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "g.sqlite"
            db = sqlite3.connect(p)
            db.executescript("CREATE TABLE firm_ref (firm_id, source, key, name, scheme, value);"
                             "CREATE TABLE company_ref (company_id, source, key, scheme, value);"
                             "INSERT INTO firm_ref VALUES ('f_1','cb','k','N',NULL,NULL),('f_1','cb','k','N','domain','x');"
                             "INSERT INTO company_ref VALUES ('c_1','cb','k',NULL,NULL);")
            db.commit()
            db.close()
            f, c, red = R._previous_ids(p)
            self.assertEqual(f, {"cb\x1fk": "f_1"})
            self.assertEqual(c, {"cb\x1fk": "c_1"})
            self.assertEqual(red, {})
            self.assertEqual(R._previous_ids(Path(d) / "none.sqlite"), ({}, {}, {}))


class CompanyIdentityTests(unittest.TestCase):
    def test_a_reused_domain_is_two_companies(self):
        cos = {
            "cb\x1f1": {"source": "cb", "name": "Current Media", "founded": 2005},
            "a16z\x1f1": {"source": "a16z", "name": "Current", "founded": 2015},
            "websites\x1f1": {"source": "websites", "name": "current.com"},
            "portfolios\x1f1": {"source": "portfolios", "name": "Current"},
        }
        parts = _reused_domain([(n.split("\x1f")[0], n) for n in cos], cos, "current.com")
        self.assertEqual(sorted(sorted(n for _, n in p) for p in parts),
                         [["a16z\x1f1", "portfolios\x1f1", "websites\x1f1"], ["cb\x1f1"]])

    def test_sources_disagreeing_on_founding_year_are_one_company(self):
        cos = {"cb\x1f1": {"name": "Acme", "founded": 2001}, "w\x1f1": {"name": "Acme", "founded": 2012}}
        self.assertEqual(len(_reused_domain([("cb", "cb\x1f1"), ("w", "w\x1f1")], cos, "acme.com")), 1)

    def test_records_named_for_the_domain_go_with_its_namesake(self):
        cos = {"wd\x1f1": {"name": "IBM", "founded": 1911}, "cb\x1f1": {"name": "BuildForge", "founded": 2001},
               "websites\x1f1": {"name": "ibm.com"}}
        parts = _reused_domain([(n.split("\x1f")[0], n) for n in cos], cos, "ibm.com")
        self.assertIn(sorted(["wd\x1f1", "websites\x1f1"]), [sorted(n for _, n in p) for p in parts])

    def test_a_reincorporated_filer_does_not_hide_the_company(self):
        cos = {"s\x1f1": {"name": "MedicaMetrix, Inc."}, "s\x1f2": {"name": "MedicaMetrix, Inc/DE"},
               "cb\x1f1": {"name": "MedicaMetrix"}}
        self.assertEqual(sorted(_plain_filer([("s", "s\x1f1"), ("s", "s\x1f2"), ("cb", "cb\x1f1")], cos)),
                         [("cb", "cb\x1f1"), ("s", "s\x1f1")])


def out(source, status, basis="reported", as_of="2026-12-10", date=None, detail=None):
    return {"source": source, "status": status, "basis": basis, "as_of": as_of, "date": date, "detail": detail}


LISTINGS = frozenset({"a16z", "nea", "yc", "portfolios"})


class StatusTests(unittest.TestCase):
    def test_one_argument_calls_still_work(self):
        outs = [{"status": "closed", "basis": "reported", "as_of": "2015-12-04", "date": None},
                {"status": "operating", "basis": "reported", "as_of": "2020-01-01", "date": None}]
        self.assertEqual(resolve_status(outs)["status"], "closed")

    def test_a_round_after_the_closure_outlives_it(self):
        # PLD Space: an undated Crunchbase 2015 closure means 'closed by 2015-12'
        outs = [out("crunchbase2015", "closed", as_of="2015-12-04")]
        alive = sign_of_life([("techeu", "2026-09-01", "r1")], outs)
        self.assertEqual(alive, "2026-09-01")
        self.assertNotEqual(resolve_status(outs + [out("websites", "operating", "inferred")], alive,
                                           LISTINGS)["status"], "closed")

    def test_a_listing_is_no_sign_of_life(self):
        self.assertIsNone(sign_of_life([("portfolios", "2024", "listed:then"), ("curated", "2025-01-01", None)], []))

    def test_a_form_d_counts_from_a_year_before_it(self):
        closed = out("crunchbase2013", "closed", as_of="2013-12-12", date="2022-03-01")
        near = sign_of_life([("sec_form_d", "2022-12-20", "formd:board")], [closed])
        self.assertEqual(resolve_status([closed], near, LISTINGS)["status"], "closed")
        far = sign_of_life([("sec_form_d", "2023-08-17", "formd:board")], [closed])
        site = out("websites", "operating", "inferred", detail="website check: site is live")
        self.assertEqual(resolve_status([closed, site], far, LISTINGS)["status"], "operating")
        alive = [closed, out("sec_form_d", "operating", as_of="2023-08-17")]
        self.assertEqual(resolve_status(alive, sign_of_life([], alive), LISTINGS)["status"], "operating")

    def test_a_unicorn_list_entry_does_not_outlive_a_closure(self):
        # Greensill collapsed in 2021 and was still on the list in mid-2025
        outs = [out("curated", "closed", as_of="2021", date="2021"),
                out("cbinsights_unicorns", "operating", as_of="2025-06-30")]
        self.assertEqual(resolve_status(outs, sign_of_life([], outs), LISTINGS)["status"], "closed")

    def test_a_year_only_closure_is_not_outlived_within_its_year(self):
        # Celsius: closed '2022', with a round dated March 2022
        outs = [out("curated", "closed", as_of="2022", date="2022")]
        life = sign_of_life([("fliar", "2022-03-31", "r1", "venture")], outs)
        self.assertEqual(resolve_status(outs, life, LISTINGS)["status"], "closed")

    def test_a_loan_after_a_closure_is_no_sign_of_life(self):
        # Convoy shut in 2023; a lender's row is dated 2025
        outs = [out("curated", "closed", as_of="2023", date="2023")]
        life = sign_of_life([("fliar", "2025-03-03", "r1", "debt")], outs)
        self.assertEqual(resolve_status(outs, life, LISTINGS)["status"], "closed")

    def test_an_outlived_closure_is_not_returned_as_a_fallback(self):
        outs = [out("crunchbase2015", "closed", as_of="2015-12-04")]
        life = sign_of_life([("fliar", "2022-01-10", "r1", "venture")], outs)
        self.assertIsNone(resolve_status(outs, life, LISTINGS))

    def test_rounds_after_an_announced_acquisition_refute_it(self):
        # OpenAI: a rejected bid recorded as an acquisition, then more rounds
        acq = out("fliar", "acquired", as_of="2026-10-17", date="2025-02-10")
        rounds = [("fliar", d, f"r{i}", "venture") for i, d in
                  enumerate(["2023-01-23", "2025-09-22", "2025-11-12"])]
        outs = [acq, out("a16z", "operating", as_of="2026-12-01")]
        self.assertEqual(resolve_status(outs, sign_of_life(rounds, outs), LISTINGS)["status"], "operating")

    def test_a_namesakes_later_rounds_do_not_refute_an_acquisition(self):
        # Slide, bought by Google in 2010; another 'Slide' raised from 2021
        acq = out("crunchbase2015", "acquired", as_of="2015-12-04", date="2010-08-06")
        rounds = [("crunchbase2015", "2008-01-01", "a", "venture"),
                  ("fliar", "2021-11-22", "b", "venture"), ("fliar", "2025-06-16", "c", "venture")]
        self.assertEqual(resolve_status([acq], sign_of_life(rounds, [acq]), LISTINGS)["status"], "acquired")

    def test_a_later_ipo_or_unicorn_listing_refutes_an_acquisition(self):
        # CoreWeave: a stake recorded as a purchase in 2023, an IPO in 2025
        acq = out("fliar", "acquired", as_of="2026-10-17", date="2023-09-27")
        ipo = out("ritter_ipo", "ipo", as_of="2026-01-01", date="2025-03-28")
        self.assertEqual(resolve_status([acq, ipo], None, LISTINGS)["status"], "ipo")
        # Fanatics: bought in 2011, spun out, a unicorn in 2025
        acq = out("crunchbase2013", "acquired", as_of="2013-12-12", date="2011-02-09")
        uni = out("cbinsights_unicorns", "operating", as_of="2025-06-30")
        self.assertEqual(resolve_status([acq, uni], None, LISTINGS)["status"], "operating")

    def test_an_exit_outranks_an_undated_closure_notice(self):
        # Caper: the site says it shut down; YC says it was acquired; neither is dated
        outs = [out("websites", "closed", detail="website check: shutdown"), out("yc", "acquired", as_of="2026-12-14")]
        self.assertEqual(resolve_status(outs, None, LISTINGS)["status"], "acquired")

    def test_a_dated_event_outranks_undated_ones(self):
        # an undated sale on a firm's page loses to a dated closure
        outs = [out("wikidata", "closed", date="2015-03-23"), out("gv", "acquired", as_of="2026-12-16")]
        self.assertEqual(resolve_status(outs, None, LISTINGS)["status"], "closed")

    def test_an_undated_listing_came_before_a_closure(self):
        # 23andMe: listed in 2021 (GV gives no date), bankrupt in 2025: the first exit counts
        outs = [out("wikidata", "closed", date="2025-03-23"), out("gv", "ipo", as_of="2026-12-16")]
        self.assertEqual(resolve_status(outs, None, LISTINGS)["status"], "ipo")

    def test_neotract_closure_outlived_then_acquired(self):
        outs = [out("crunchbase2015", "closed", as_of="2015-12-04"),
                out("sec_form_d", "operating", as_of="2017-01-06"), out("nea", "acquired", as_of="2026-12-17")]
        self.assertEqual(resolve_status(outs, sign_of_life([], outs), LISTINGS)["status"], "acquired")

    def test_a_dead_site_beats_a_firms_listing(self):
        # Codi: parked site; a16z still lists it as active
        outs = [out("websites", "presumed_closed", "inferred", as_of="2026-12-10"),
                out("a16z", "operating", as_of="2026-12-16"), out("crunchbase2015", "operating", as_of="2015-12-04")]
        self.assertEqual(resolve_status(outs, None, LISTINGS)["status"], "presumed_closed")

    def test_later_public_evidence_still_beats_a_dead_site(self):
        outs = [out("websites", "presumed_closed", "inferred", as_of="2026-12-10"),
                out("sec_form_d", "operating", as_of="2026-12-15")]
        self.assertEqual(resolve_status(outs, None, LISTINGS)["status"], "operating")

    def test_any_live_site_beats_a_presumed_closure(self):
        # Nixon: live on 12-10, one domain unreachable on 12-11; ClearDATA: DNS dead later
        outs = [out("websites", "operating", "inferred", as_of="2026-12-10", detail="website check: site is live"),
                out("websites", "presumed_closed", "inferred", as_of="2026-12-11"),
                out("dns_liveness", "presumed_closed", "inferred", as_of="2026-12-21")]
        self.assertEqual(resolve_status(outs, None, LISTINGS)["status"], "operating")

    def test_a_redirect_is_not_a_live_site(self):
        outs = [out("websites", "operating", "inferred", detail="website check: redirects to ampsortation.com"),
                out("dns_liveness", "presumed_closed", "inferred", as_of="2026-12-21")]
        self.assertEqual(resolve_status(outs, None, LISTINGS)["status"], "presumed_closed")


class _Seen:
    stats: dict = {}

    def __init__(self, *a, **k):
        pass

    def update(self, *a):
        pass

    def mark(self, s, r):
        return r

    def save(self):
        pass


class BuildTests(unittest.TestCase):
    """build() end to end on synthetic staging, in a temporary directory."""

    STAGING = {
        "crunchbase2013": {
            "company": [{"key": "c1", "name": "Acme Robotics Inc", "domain": "acme.io", "country": "USA",
                         "founded": 2012, "ids": {"domain": "acme.io"}},
                        {"key": "c2", "name": "Hidden Co", "domain": "hidden.io", "country": "USA"}],
            "firm": [{"key": "f1", "name": "Alpha Ventures Management", "country": "USA",
                      "website": "https://jo@alphavc.com", "ids": {"domain": "alphavc.com"}},
                     {"key": "f2", "name": "Secret Capital", "country": "USA"}],
            "investment": [{"firm_key": "f1", "company_key": "c1", "date": "2013-01-01", "round_key": "r1"}],
            "outcome": [{"company_key": "c1", "status": "acquired", "basis": "reported", "as_of": "2013-12-12",
                         "date": "2013-06-01"}],
        },
        "websites": {
            "company": [{"key": "acme.io", "name": "acme.io", "domain": "acme.io", "ids": {"domain": "acme.io"}}],
            "outcome": [{"company_key": "acme.io", "status": "operating", "basis": "inferred",
                         "as_of": "2026-12-10", "detail": "website check: site is live, call +1 415 555 0123"}],
        },
        "yc": {
            "company": [{"key": "acme", "name": "Acme", "domain": "acme.io", "ids": {"domain": "acme.io"}}],
            "firm": [{"key": "yc", "name": "Alpha Ventures", "country": "USA", "website": "https://alphavc.com",
                      "ids": {"domain": "alphavc.com"}}],
            "investment": [{"firm_key": "yc", "company_key": "acme", "round_key": "listed:then", "date": "2012"}],
        },
    }

    def build(self, d: Path, staging: dict) -> sqlite3.Connection:
        def read(s, kind):
            return iter([{**r, "source": s} for r in staging.get(s, {}).get(kind, [])])
        with mock.patch.object(R, "staged_sources", lambda: sorted(staging)), \
                mock.patch.object(R, "read_staging", read), \
                mock.patch.object(R.firstseen, "Register", _Seen), \
                mock.patch.object(R.firstseen, "tracked_sources", lambda: set()), \
                mock.patch.object(R, "ALIASES_PATH", d / "none.json"), \
                mock.patch.object(R, "TYPES_PATH", d / "none.json"):
            R.build(d / "g.sqlite")
        return sqlite3.connect(d / "g.sqlite")

    def test_open_views_privacy_and_stable_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            db = self.build(d, self.STAGING)
            acme = db.execute("SELECT company_id FROM company_ref WHERE source='yc'").fetchone()[0]
            alpha = db.execute("SELECT firm_id FROM firm_ref WHERE source='yc'").fetchone()[0]
            hidden = db.execute("SELECT company_id FROM company_ref WHERE key='c2'").fetchone()[0]
            secret = db.execute("SELECT firm_id FROM firm_ref WHERE key='f2'").fetchone()[0]
            # full view uses every source; open view only the redistributable ones
            self.assertEqual(db.execute("SELECT sources FROM company WHERE id=?", (acme,)).fetchone()[0],
                             "crunchbase2013,websites,yc")
            self.assertEqual(db.execute("SELECT name, sources FROM company_open WHERE id=?", (acme,)).fetchone(),
                             ("Acme", "websites,yc"))
            self.assertEqual(db.execute("SELECT name, type, sources FROM firm_open WHERE id=?", (alpha,)).fetchone()[0::2],
                             ("Alpha Ventures", "yc"))
            self.assertEqual(db.execute("SELECT type FROM firm_open WHERE id=?", (alpha,)).fetchone(),
                             db.execute("SELECT type FROM firm WHERE id=?", (alpha,)).fetchone())
            self.assertEqual(set(db.execute("SELECT kind, id FROM release_drop")), {("c", hidden), ("f", secret)})
            # status: acquired per Crunchbase 2013; without it, the live site says operating
            self.assertEqual(db.execute("SELECT status FROM company_status WHERE company_id=?", (acme,)).fetchone()[0],
                             "acquired")
            self.assertEqual(db.execute("SELECT status, source FROM status_open WHERE company_id=?", (acme,)).fetchone(),
                             ("operating", "websites"))
            # privacy
            self.assertEqual(db.execute("SELECT website FROM firm WHERE id=?", (alpha,)).fetchone()[0],
                             "https://alphavc.com")
            self.assertNotIn("555", "".join(r[0] for r in db.execute("SELECT detail FROM outcome WHERE detail IS NOT NULL")))
            db.close()

            # rebuild with a new source record joining Acme, and Secret Capital renamed
            staging = {**self.STAGING, "a16z": {
                "company": [{"key": "acme", "name": "Acme", "domain": "acme.io", "ids": {"domain": "acme.io"}}]}}
            db = self.build(d, staging)
            self.assertEqual(db.execute("SELECT company_id FROM company_ref WHERE source='a16z'").fetchone()[0], acme)
            self.assertEqual(db.execute("SELECT firm_id FROM firm_ref WHERE source='yc'").fetchone()[0], alpha)
            self.assertEqual(db.execute("SELECT count(*) FROM id_redirect").fetchone()[0], 0)
            db.close()

    def test_restricted_status_rows_blank_when_nothing_open_remains(self):
        with tempfile.TemporaryDirectory() as tmp:
            staging = {"crunchbase2013": {
                "company": [{"key": "c1", "name": "Solo", "domain": "solo.io"}],
                "outcome": [{"company_key": "c1", "status": "closed", "basis": "reported", "as_of": "2013-12-12"}]}}
            db = self.build(Path(tmp), staging)
            row = db.execute("SELECT * FROM status_open").fetchone()
            self.assertIsNotNone(row[0])
            self.assertEqual(row[1:], (None,) * 6)
            db.close()


if __name__ == "__main__":
    unittest.main()
