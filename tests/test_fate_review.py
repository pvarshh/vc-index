"""Fates an outside review found wrong: which exit came first when dates are
partial or missing, exits a firm's stage label dropped, joins across eras,
reused tickers, and websites misread."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vcgraph.resolve import UnionFind, _apart, _link_moved, resolve_status, sign_of_life


def out(source, status, basis="reported", as_of="2026-12-10", date=None, detail=None):
    return {"source": source, "status": status, "basis": basis, "as_of": as_of, "date": date, "detail": detail}


class _Cls:
    def is_human(self, f):
        return False

    def firm_type(self, f, hints=frozenset()):
        return None


def _t(y):
    return {"t": f"+{y}-01-01T00:00:00Z", "pr": "9"}


class FirstExitTests(unittest.TestCase):
    def test_a_year_only_closure_does_not_beat_that_years_sale(self):
        # PrimeSense: Wikidata says closed "2013", Crunchbase bought by Apple 2013-11-24
        outs = [out("wikidata", "closed", date="2013"),
                out("crunchbase2015", "acquired", as_of="2015-12-04", date="2013-11-24")]
        self.assertEqual(resolve_status(outs)["status"], "acquired")

    def test_operating_needs_evidence_from_the_last_five_years(self):
        from vcgraph.resolve import resolve_status, _SEEN_SINCE
        old = [out("crunchbase2015", "operating", as_of="2015-12-04")]
        self.assertIsNone(resolve_status(old, listings=frozenset()))
        recent = old + [out("sec_form_d", "operating", as_of=f"{_SEEN_SINCE}-03-01")]
        self.assertEqual(resolve_status(recent, listings=frozenset())["source"], "sec_form_d")
        self.assertEqual(resolve_status(old + [out("crunchbase2015", "closed", as_of="2015-12-04")],
                                        listings=frozenset())["status"], "closed")  # a death still stands

    def test_a_spac_merger_announced_lately_is_no_exit_yet(self):
        from vcgraph.resolve import resolve_status
        outs = [out("fliar", "acquired", date="2026-06-02", as_of="2026-10-17",
                    detail="merger by SPACSphere Acquisition (announced)"),
                out("crunchbase2015", "operating", as_of="2015-01-01")]
        self.assertEqual(resolve_status(outs, listings=frozenset())["status"], "operating")
        outs.append(out("fliar", "acquired", date="2026-09-01", as_of="2026-10-17",
                        detail="merger by SPACSphere Acquisition (completed)"))
        self.assertEqual(resolve_status(outs, listings=frozenset())["status"], "ipo")
        # an old announcement fliar never updated mostly closed (Nuvation Bio)
        outs = [out("fliar", "acquired", date="2020-10-21", as_of="2026-10-17",
                    detail="merger by Panacea Acquisition (announced)")]
        self.assertEqual(resolve_status(outs, listings=frozenset())["status"], "ipo")

    def test_a_spac_announced_over_nine_months_back_or_trading_is_done(self):
        from vcgraph.resolve import resolve_status, _SPAC
        # Terra Innovatum: announced in April 2025, closed in October, never updated
        outs = [out("fliar", "acquired", date="2025-04-25", as_of="2026-10-17",
                    detail="merger by GSR III Acquisition Corp (announced)")]
        self.assertEqual(resolve_status(outs, listings=frozenset())["status"], "ipo")
        outs = [out("fliar", "acquired", date="2026-06-02", as_of="2026-10-17",
                    detail="merger by SPACSphere Acquisition (announced)"),
                out("sec_tickers", "ipo", detail="trades on Nasdaq")]
        self.assertEqual(resolve_status(outs, listings=frozenset())["status"], "ipo")
        # a merger corporation that isn't a blank check
        self.assertIsNone(_SPAC.search("merger by Allied Merger Corporation (completed)"))
        self.assertIsNotNone(_SPAC.search("merger by Merida Merger Corp I (completed)"))

    def test_a_numbered_blank_check_is_a_spac(self):
        from vcgraph.resolve import resolve_status
        outs = [out("fliar", "acquired", date="2022-03-17",
                    detail="merger by Bridgetown 2 Holdings Ltd (completed)")]
        self.assertEqual(resolve_status(outs, listings=frozenset())["status"], "ipo")

    def test_a_firm_s_exited_flag_gives_way_to_a_unicorn_list(self):
        from vcgraph.resolve import resolve_status
        outs = [out("balderton", "acquired", date=None, detail="Exited", as_of="2026-01-01"),
                out("cbinsights_unicorns", "operating", as_of="2025-06-01")]
        self.assertEqual(resolve_status(outs, listings=frozenset())["status"], "operating")
        # Graphcore: off the list since 2022, bought by SoftBank in 2024
        outs[1] = out("cbinsights_unicorns", "operating", as_of="2022-03-31")
        self.assertEqual(resolve_status(outs, listings=frozenset())["status"], "acquired")

    def test_a_snapshot_closure_gives_way_to_a_recorded_sale(self):
        # Divshot: Crunchbase 2015 "closed", 500 Global "Exited" (Google bought it)
        outs = [out("crunchbase2015", "closed", as_of="2015-12-04"),
                out("500global", "acquired", detail="Exited", as_of="2026-01-01")]
        self.assertEqual(resolve_status(outs)["status"], "acquired")
        # Kinduct: bought by Movella in 2020
        outs = [out("crunchbase2015", "closed", as_of="2015-12-04"),
                out("fliar", "acquired", date="2020-11-02", detail="acquisition by Movella (completed)")]
        self.assertEqual(resolve_status(outs)["status"], "acquired")

    def test_an_undated_listing_beats_a_fliar_sale_beside_an_undated_label(self):
        # Afterpay: listed on the ASX (Wikidata, undated); fliar dates the 2021 sale;
        # a firm's page says "acquired" with no date
        outs = [out("wikidata", "ipo", detail="listed on Australian Securities Exchange (P414)"),
                out("fliar", "acquired", date="2021-08-09", detail="acquisition by Latitude Group (completed)"),
                out("portfolios", "acquired", detail="a firm's portfolio page marks it acquired")]
        self.assertEqual(resolve_status(outs)["status"], "ipo")

    def test_a_spac_merger_is_a_listing(self):
        outs = [out("fliar", "acquired", date="2020-11-25",
                    detail="merger by INSU Acquisition Corp II (completed)")]
        self.assertEqual(resolve_status(outs)["status"], "ipo")

    def test_an_undated_listing_beats_a_sale_only_fliar_saw(self):
        # SpiceJet: fliar files a settlement as an acquisition; Wikidata lists it
        outs = [out("fliar", "acquired", date="2023-06-01", detail="acquisition by Carlyle (announced)"),
                out("wikidata", "ipo", detail="listed on Bombay Stock Exchange (P414)")]
        self.assertEqual(resolve_status(outs)["status"], "ipo")

    def test_an_announced_deal_then_a_collapse_is_a_death(self):
        # Builder.ai: "acquisition by Microsoft (announced)" in 2023, insolvent in 2025
        outs = [out("fliar", "acquired", date="2023-05-10", detail="acquisition by Microsoft (announced)"),
                out("wikidata", "closed", date="2025-05-21", detail="bankruptcy (P793)")]
        self.assertEqual(resolve_status(outs)["status"], "closed")

    def test_a_discontinued_app_was_sold_first(self):
        # Musical.ly: Greylock says acquired (no date), Wikidata says discontinued 2018
        outs = [out("wikidata", "closed", date="2018-08-02", detail="discontinued (P2669)"),
                out("greylock", "acquired", detail="Acquired")]
        self.assertEqual(resolve_status(outs)["status"], "acquired")

    def test_an_undated_owner_gives_way_to_a_unicorn_listing(self):
        # The Boring Company "owned by" SpaceX in Wikidata, on CB Insights' list in 2025
        outs = [out("wikidata", "acquired", detail="owned by SpaceX (Q193701, P127) (no start date)"),
                out("cbinsights_unicorns", "operating", as_of="2025-06-30")]
        self.assertEqual(resolve_status(outs)["status"], "operating")


class EarlyRoundTests(unittest.TestCase):
    def test_a_firms_own_seed_label_does_not_drop_a_sale(self):
        # CCP Games: bought by Pearl Abyss in 2018; a16z labels its 2022 stake "seed"
        sale = out("wikidata", "acquired", date="2018-09", detail="owned by Pearl Abyss (P127) since 2018-09")
        life = sign_of_life([("a16z", "2022-07-29", None, "seed")], [sale])
        self.assertEqual(resolve_status([sale], life)["status"], "acquired")

    def test_an_accelerator_batch_still_does(self):
        ipo = out("ritter_ipo", "ipo", date="1983-12-08")
        life = sign_of_life([("yc", "2023-01", None, "accelerator")], [ipo])
        self.assertIsNone(resolve_status([ipo], life))


class EraTests(unittest.TestCase):
    def test_a_dead_companys_domain_bought_by_a_namesake_joins_nothing(self):
        # branch.com (Branch Media, bought by Facebook in 2014) now forwards to
        # ourbranch.com (Branch Insurance, founded 2017)
        c = {"a": {"source": "crunchbase2013", "name": "Branch", "domain": "branch.com"},
             "w": {"source": "websites", "name": "Branch", "domain": "branch.com", "moved_to": "ourbranch.com"},
             "b": {"source": "portfolios", "name": "Branch", "domain": "ourbranch.com"}}
        uf = UnionFind()
        for n in c:
            uf.find(n)
        uf.union("a", "w")
        eras = {"a": ("2011", "2014-01-08"), "b": ("2018-03-01", None)}
        self.assertEqual(_link_moved(uf, c, eras), 0)
        self.assertEqual(_link_moved(uf, c, {}), 1)

    def test_eras_that_overlap_are_not_apart(self):
        self.assertFalse(_apart(("2013", "2020-06-01"), ("2015-01-01", None)))
        self.assertTrue(_apart(("1990", "2005"), ("2019", None)))


class TickerReuseTests(unittest.TestCase):
    def _parse(self, rows, staged):
        from vcgraph import records
        from vcgraph.connectors import sec_tickers
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "t.json"
            f.write_text(json.dumps({"fields": ["cik", "name", "ticker", "exchange"], "data": rows}))
            with mock.patch.object(sec_tickers, "_FILE", f), \
                    mock.patch.object(records, "STAGING_DIR", Path(tmp) / "staging"), \
                    mock.patch.object(sec_tickers, "read_staging", lambda s, k: staged.get((s, k), [])):
                sec_tickers.parse()
                p = Path(tmp) / "staging" / "sec_tickers" / "outcome.jsonl"
                return {o["company_key"]: o for o in map(json.loads, p.read_text().splitlines())} if p.exists() else {}

    def test_an_ipo_older_than_the_cik_is_the_tickers_earlier_holder(self):
        # COGT: Cogent Inc's 2004 IPO; CIK 1622229 (Unum Therapeutics, 2014) trades as COGT today
        filers = [{"key": f"{1620000 + i:010d}", "ids": {"sec_cik": f"{1620000 + i}"}} for i in range(30)]
        filings = [{"company_key": f"{1620000 + i:010d}", "as_of": "2014-08-01"} for i in range(30)]
        staged = {("sec_form_d", "company"): [*filers, {"key": "u", "ids": {"sec_cik": "1622229"}, "name": "Unum Therapeutics Inc."}],
                  ("sec_form_d", "outcome"): filings,
                  ("ritter_ipo", "company"): [{"key": "r", "name": "Cogent Inc", "ids": {"ticker": "COGT"}}],
                  ("ritter_ipo", "outcome"): [{"company_key": "r", "date": "2004-09-23"}]}
        by = self._parse([[1622229, "Cogent Biosciences, Inc.", "COGT", "Nasdaq"]], staged)
        self.assertEqual(by["0001622229"]["status"], "operating")

    def test_an_otc_quote_is_no_sign_of_life(self):
        staged = {("sec_form_d", "company"): [{"key": "p", "ids": {"sec_cik": "1017655"}, "name": "PAID INC"}]}
        self.assertEqual(self._parse([[1017655, "PAID INC", "PAYD", "OTC"]], staged), {})


class WebsiteTests(unittest.TestCase):
    def test_a_forward_to_the_companys_own_new_domain_is_no_spam(self):
        from vcgraph.connectors.websites import judge
        r = {"v": "dead", "why": "squatted", "ev": "redirects to betterup.com, an unrelated spam site",
             "final": "https://www.betterup.com/"}
        self.assertNotEqual(judge("betterup.co", r, "BetterUp")["v"], "dead")

    def test_a_page_offering_the_domain_for_sale_is_parked(self):
        from vcgraph.connectors.websites import judge
        r = {"v": "alive", "title": "Bottlenose.com is for sale"}
        self.assertEqual(judge("bottlenose.com", r, "Bottlenose")["why"], "parked")
        r = {"v": "alive", "title": "Used Cars For Sale, Used Car Classifieds | Chug.net"}
        self.assertEqual(judge("chug.net", r, "Chug")["v"], "alive")

    def test_a_social_casino_s_own_page_is_alive(self):
        from vcgraph.connectors.websites import judge
        r = {"v": "alive", "title": "Best Casino App | Casual Casino | Las Vegas Casinos App | Play Free Casino App"}
        self.assertEqual(judge("playstudios.com", r, "PLAYSTUDIOS")["v"], "alive")
        r = {"v": "alive", "title": "Best Online Pokies Australia 2026 – Play for Real Money"}
        self.assertEqual(judge("playmoss.com", r, "Playmoss")["why"], "squatted")
        # a research firm's lapsed domain listing casinos
        r = {"v": "alive", "title": "Sweepstakes Casinos for 2026 | Social Casino Sites to Play Free"}
        self.assertEqual(judge("blueshiftideas.com", r, "Blueshift Research")["why"], "squatted")

    def test_a_founder_s_lender_is_no_spam_host(self):
        # Bizdom, Dan Gilbert's accelerator, forwards to Quicken Loans
        from vcgraph.connectors.websites import judge
        r = {"v": "moved", "to": "quickenloans.com", "final": "https://www.quickenloans.com/"}
        self.assertNotEqual(judge("bizdom.com", r, "Bizdom").get("why"), "squatted")

    def test_a_betting_site_naming_the_company_is_its_own(self):
        from vcgraph.connectors.websites import judge
        r = {"v": "alive", "title": "Social Sports Picks - Fliff Social Sportsbook"}
        self.assertEqual(judge("getfliff.com", r, "Getfliff")["v"], "alive")

    def test_a_games_company_s_lapsed_domain_selling_casinos_is_squatted(self):
        # a gaming name is no exemption: such domains are what gambling sites buy
        from vcgraph.connectors.websites import judge
        r = {"v": "alive", "title": "Slot Gacor Hari Ini | Situs Judi Online Terpercaya"}
        self.assertEqual(judge("luckyfishgames.com", r, "LuckyFish Games")["why"], "squatted")

    def test_numbered_betting_and_loan_hosts_are_spam(self):
        from vcgraph.connectors.websites import judge
        for to in ("betadonis1164.com", "onlineloansdirect.com", "essayshark.com"):
            r = {"v": "moved", "to": to, "final": f"https://{to}/"}
            self.assertEqual(judge("acme.com", r, "Acme")["why"], "squatted", to)

    def test_a_site_builder_s_old_domain_is_no_placeholder(self):
        from vcgraph.connectors.websites import judge
        r = {"v": "moved", "to": "framer.com", "final": "https://www.framer.com/"}
        self.assertNotEqual(judge("framerjs.com", r, "Framer").get("why"), "placeholder")


class DomainTests(unittest.TestCase):
    def test_links_as_pages_write_them(self):
        from vcgraph.normalize import domain
        self.assertEqual(domain("%20stardust.gg"), "stardust.gg")
        self.assertEqual(domain("airsage.com%20"), "airsage.com")
        self.assertEqual(domain("dreamlines.de ; http"), "dreamlines.de")
        self.assertEqual(domain("ascendhit,com"), "ascendhit.com")


class WikidataListingTests(unittest.TestCase):
    def test_a_listed_company_that_went_bankrupt_listed_first(self):
        from vcgraph.connectors.wikidata import _outcome
        f = {"P571": [_t(2006)], "P414": [{"v": "Q13677"}],
             "P793": [{"v": "Q182856", "t": "+2025-03-23T00:00:00Z", "pr": "11"}]}
        with mock.patch("vcgraph.connectors.wikidata._CLOSED_EVENTS", {"Q182856": "bankruptcy"}):
            o, why = _outcome("Q1", f, {}, _Cls(), "2026-12-21", {"Q1": "23andMe", "Q13677": "Nasdaq"}, None)
        self.assertEqual((o["status"], why), ("ipo", "listed"))
        self.assertIn("later closed", o["detail"])


class ForwardTests(unittest.TestCase):
    """A company's site forwarding to another company's: bought, or renamed."""

    def run_(self, co, rounds=None, outs=None, fwd=None, firm_doms=None, doms=None):
        from vcgraph.resolve import forwards
        fwd = fwd or [("c_s", "prelert.com", "elastic.co", "2026-12-10")]
        doms = doms or {"elastic.co": {"c_t"}, "prelert.com": {"c_s"}}
        return forwards(fwd, doms, co, rounds or {}, firm_doms or {}, outs or {})

    def test_an_older_company_s_site_is_its_buyer(self):
        got = self.run_({"c_s": ("Prelert", 2009), "c_t": ("Elastic", 2005)})
        self.assertEqual(got["c_s"]["status"], "acquired")
        self.assertEqual(got["c_s"]["basis"], "inferred")
        self.assertIn("forwards to elastic.co", got["c_s"]["detail"])

    def test_a_listed_buyer_need_not_be_older(self):
        outs = {"c_t": [out("ritter_ipo", "ipo", date="2018-10-05")]}
        self.assertIn("c_s", self.run_({"c_s": ("Prelert", 2009), "c_t": ("Elastic", 2012)}, outs=outs))

    def test_a_younger_unlisted_target_is_a_new_name(self):
        # Kudi became Nomba; Sunshine became Dazzle
        self.assertEqual(self.run_({"c_s": ("Kudi", 2016), "c_t": ("Nomba", 2018)}), {})

    def test_the_same_founding_year_is_the_same_company(self):
        self.assertEqual(self.run_({"c_s": ("Mint Labs", 2013), "c_t": ("Qmenta", 2013)}), {})

    def test_three_companies_forwarding_to_one_make_it_a_buyer(self):
        fwd = [(f"c_{i}", f"s{i}.com", "rdw.com", "2026-12-10") for i in range(3)]
        co = {f"c_{i}": (f"Space{i} Systems", 2012) for i in range(3)} | {"c_t": ("Redwire", 2020)}
        got = self.run_(co, fwd=fwd, doms={"rdw.com": {"c_t"}})
        self.assertEqual(set(got), {"c_0", "c_1", "c_2"})

    def test_shared_backers_after_it_began_mean_a_rename(self):
        rounds = {"c_s": [("f_usv", "2014-01-01")], "c_t": [("f_usv", "2019-01-01")]}
        self.assertEqual(self.run_({"c_s": ("Nova Labs", 2013), "c_t": ("Helium", 2010)}, rounds=rounds), {})

    def test_an_old_buyer_s_early_backers_are_no_rename(self):
        # Sequoia backed Google in 1999 and a 2010 startup Google bought
        rounds = {"c_s": [("f_seq", "2011-01-01")], "c_t": [("f_seq", "1999-06-07")]}
        self.assertIn("c_s", self.run_({"c_s": ("DocVerse", 2007), "c_t": ("Google", 1998)}, rounds=rounds))

    def test_its_investor_s_site_is_no_buyer(self):
        rounds = {"c_s": [("f_lab", None)]}
        self.assertEqual(self.run_({"c_s": ("Prelert", 2009), "c_t": ("Idealab", 1996)}, rounds=rounds,
                                   firm_doms={"f_lab": {"elastic.co"}}), {})

    def test_a_live_site_of_its_own_says_it_still_runs(self):
        outs = {"c_s": [out("websites", "operating", basis="inferred", detail="website check: site is live")]}
        self.assertEqual(self.run_({"c_s": ("Prelert", 2009), "c_t": ("Elastic", 2005)}, outs=outs), {})

    def test_a_longer_form_of_its_name_is_a_new_home(self):
        fwd = [("c_s", "fuelpanda.com", "fleetpanda.com", "2026-12-10")]
        self.assertEqual(self.run_({"c_s": ("Fuelpanda", 2019), "c_t": ("FleetPanda", 2010)}, fwd=fwd,
                                   doms={"fleetpanda.com": {"c_t"}}), {})

    def test_a_domain_no_record_names_says_nothing(self):
        self.assertEqual(self.run_({"c_s": ("Prelert", 2009)}, doms={}), {})

    def test_google_and_apple_are_buyers_though_no_record_has_their_domain(self):
        fwd = [("c_s", "looker.com", "google.com", "2026-12-10")]
        self.assertIn("c_s", self.run_({"c_s": ("Looker", 2012)}, fwd=fwd, doms={}))

    def test_a_parked_partner_page_or_no_page_is_no_buyer(self):
        from vcgraph.connectors.websites import buyer_site
        self.assertIsNone(buyer_site({"to": "google.com", "final": "http://partnerpage.google.com/i2rcorp.com"}))
        self.assertIsNone(buyer_site({"to": "google.com", "final": ""}))
        self.assertEqual(buyer_site({"to": "google.com", "final": "https://cloud.google.com/looker"}), "google.com")

    def test_a_forward_outranks_another_domain_gone_dead(self):
        outs = [out("dns_liveness", "presumed_closed", basis="inferred", as_of="2026-12-21"),
                out("websites", "acquired", basis="inferred", as_of="2026-12-10",
                    detail="website check: a.com forwards to b.com")]
        self.assertEqual(resolve_status(outs)["status"], "acquired")

    def test_search_pages_app_stores_and_code_hosts_are_no_buyers(self):
        from vcgraph.connectors.websites import buyer_site
        self.assertIsNone(buyer_site({"to": "google.com", "final": "https://www.google.com/"}))
        self.assertIsNone(buyer_site({"to": "github.com", "final": "https://github.com/acme"}))
        self.assertIsNone(buyer_site({"to": "amazon.com", "final": "https://www.amazon.com/b?tag=x"}))
        self.assertEqual(buyer_site({"to": "google.com", "final": "https://cloud.google.com/looker"}), "google.com")


class WikidataOwnerRenameTests(unittest.TestCase):
    def test_a_company_renamed_after_its_buyer_was_bought(self):
        from vcgraph.connectors.wikidata import _outcome
        f = {"P571": [_t(2010)], "founder_human": [{"v": "Q5a"}],
             "P127": [{"v": "Q95", "t": "+2014-01-01T00:00:00Z", "pr": "9"}]}
        facts = {"Q95": {"P571": [_t(1998)], "founder_human": [{"v": "Q5b"}]}}
        o, why = _outcome("Q1", f, facts, _Cls(), "2026-12-21", {"Q1": "Google DeepMind", "Q95": "Google"}, None)
        self.assertEqual((o["status"], o["date"]), ("acquired", "2014"))

    def test_a_group_s_own_unit_is_not(self):
        from vcgraph.connectors.wikidata import _outcome
        f = {"P571": [_t(2008)], "P127": [{"v": "Q9", "t": "+2008-06-01T00:00:00Z", "pr": "11"}]}
        facts = {"Q9": {"P571": [_t(1926)]}}
        o, why = _outcome("Q1", f, facts, _Cls(), "2026-12-21", {"Q1": "Bajaj Finserv", "Q9": "Bajaj"}, None)
        self.assertIsNone(o)


if __name__ == "__main__":
    unittest.main()


class SameOwnerTests(unittest.TestCase):
    def test_a_domain_parker_s_old_page_is_dropped(self):
        from vcgraph.connectors.portfolios import same_owner
        park = {f"site{i}.com": "" for i in range(40)}
        firm = {f"startup{i}.com": "" for i in range(12)}
        caps = {"20000916000000": park, "20210101000000": firm}
        venture = set(firm)
        self.assertEqual(list(same_owner(caps, firm, venture)), ["20210101000000"])

    def test_an_old_portfolio_of_startups_stays(self):
        # RRE's 2008 page shares one company with today's, but they raised money
        from vcgraph.connectors.portfolios import same_owner
        old = {f"old{i}.com": "" for i in range(30)}
        now = {f"new{i}.com": "" for i in range(30)}
        caps = {"20081017000000": old, "20250101000000": now}
        self.assertEqual(len(same_owner(caps, now, set(old) | set(now))), 2)


class SubdomainTests(unittest.TestCase):
    def test_a_subdomain_record_joins_the_same_name_on_the_main_domain(self):
        from vcgraph.resolve import UnionFind, _link_moved
        companies = {"a": {"name": "Ganji", "domain": "bj.ganji.com", "source": "crunchbase2015"},
                     "b": {"name": "Ganji", "domain": "ganji.com", "source": "fliar"},
                     "c": {"name": "Blog", "domain": "blog.acme.com", "source": "portfolios"},
                     "d": {"name": "Acme", "domain": "acme.com", "source": "fliar"}}
        uf = UnionFind()
        for n in companies:
            uf.find(n)
        _link_moved(uf, companies)
        self.assertEqual(uf.find("a"), uf.find("b"))
        self.assertNotEqual(uf.find("c"), uf.find("d"))


class RegionalYearsTests(unittest.TestCase):
    def test_a_fund_that_stopped_takes_only_dated_deals_before_then(self):
        from vcgraph.resolve import _in_years
        balderton = (0, 2007)  # Benchmark Capital Europe until it became Balderton
        self.assertTrue(_in_years("2005", balderton))
        self.assertFalse(_in_years("2019", balderton))
        self.assertFalse(_in_years("", balderton))  # DeepL: Benchmark's own, undated
        sequoia_china = (2005, None)
        self.assertTrue(_in_years("", sequoia_china))
        self.assertFalse(_in_years("2003", sequoia_china))


class ListedJoinTests(unittest.TestCase):
    def _run(self, companies, backed, eras=None):
        from vcgraph.resolve import UnionFind, _link_listed
        uf = UnionFind()
        for n in companies:
            uf.find(n)
        _link_listed(uf, companies, backed, eras or {})
        return uf

    def test_a_venture_backed_listing_joins_its_company(self):
        companies = {"ritter_ipo\x1f2018-06-27:uxin": {"name": "Uxin", "source": "ritter_ipo"},
                     "cb\x1fuxin": {"name": "Uxin", "domain": "xin.com", "country": "CHN", "source": "cb"}}
        eras = {"cb\x1fuxin": ("2011", None), "ritter_ipo\x1f2018-06-27:uxin": (None, "2018-06-27")}
        uf = self._run(companies, set(list(companies)[:1]), eras)
        self.assertEqual(uf.find("cb\x1fuxin"), uf.find("ritter_ipo\x1f2018-06-27:uxin"))

    def test_a_listing_of_another_era_or_a_short_name_with_no_start_stays_apart(self):
        companies = {"ritter_ipo\x1f2025-09-17:stubhubholdings": {"name": "StubHub Holdings", "source": "ritter_ipo"},
                     "cb\x1fstubhub": {"name": "StubHub", "domain": "stubhub.com", "source": "cb"},
                     "ritter_ipo\x1f1995-04-13:cbtgroup": {"name": "CBT Group", "source": "ritter_ipo"},
                     "sbir\x1fcbt": {"name": "CBT", "country": "USA", "source": "sbir"}}
        eras = {"cb\x1fstubhub": ("2000", "2007-01-10"),
                "ritter_ipo\x1f2025-09-17:stubhubholdings": (None, "2025-09-17")}
        uf = self._run(companies, {"ritter_ipo\x1f2025-09-17:stubhubholdings", "ritter_ipo\x1f1995-04-13:cbtgroup"}, eras)
        self.assertNotEqual(uf.find("cb\x1fstubhub"), uf.find("ritter_ipo\x1f2025-09-17:stubhubholdings"))
        self.assertNotEqual(uf.find("sbir\x1fcbt"), uf.find("ritter_ipo\x1f1995-04-13:cbtgroup"))


class ListedJoinLimitTests(unittest.TestCase):
    def _run(self, companies, backed, eras, active):
        from vcgraph.resolve import UnionFind, _link_listed
        uf = UnionFind()
        for n in companies:
            uf.find(n)
        _link_listed(uf, companies, backed, eras, active)
        return uf

    def test_a_grantee_joins_by_a_name_of_its_own_near_the_listing(self):
        tularik = "ritter_ipo\x1f1999-12-09:tularik"
        soft = "ritter_ipo\x1f2000-04-27:softwaretechnologies"
        photon = "ritter_ipo\x1f1993-01-01:photonx"
        companies = {tularik: {"name": "Tularik Inc", "founded": 1991, "source": "ritter_ipo"},
                     "sbir\x1ftularik": {"name": "TULARIK INC", "city": "South San Francisco", "source": "sbir"},
                     soft: {"name": "Software Technologies", "founded": 1989, "source": "ritter_ipo"},
                     "sbir\x1fsoft": {"name": "SOFTWARE TECHNOLOGIES INC", "city": "Franklin", "source": "sbir"},
                     photon: {"name": "Photonx", "founded": 1960, "source": "ritter_ipo"},
                     "sbir\x1fphoton": {"name": "PHOTONX", "city": "Richland", "source": "sbir"}}
        active = {"sbir\x1ftularik": {"2003"}, "sbir\x1fsoft": {"1999"}, "sbir\x1fphoton": {"2010"}}
        uf = self._run(companies, {tularik, soft, photon}, {}, active)
        self.assertEqual(uf.find("sbir\x1ftularik"), uf.find(tularik))
        self.assertNotEqual(uf.find("sbir\x1fsoft"), uf.find(soft))      # a name of its trade
        self.assertNotEqual(uf.find("sbir\x1fphoton"), uf.find(photon))  # grants 17 years on

    def test_a_short_key_stands_only_for_the_name_less_its_legal_form(self):
        hbo = "ritter_ipo\x1f1981-06-01:hbocompany"
        rev = "ritter_ipo\x1f2017-01-27:revgroup"
        jd = "ritter_ipo\x1f2014-05-22:jdcom"
        tudou = "ritter_ipo\x1f2011-08-16:tudouholdings"
        apogee = "ritter_ipo\x1f1994-06-07:apogee"
        companies = {hbo: {"name": "HBO & Company", "source": "ritter_ipo"},
                     "wd\x1fhbo": {"name": "HBO", "domain": "hbo.com", "source": "cb"},
                     rev: {"name": "REV Group", "source": "ritter_ipo"},
                     "cb\x1frev": {"name": "Rev", "domain": "rev.com", "source": "cb"},
                     jd: {"name": "JD.com Inc", "source": "ritter_ipo"},
                     "cb\x1fjd": {"name": "JD.com", "domain": "jd.com", "source": "cb"},
                     tudou: {"name": "Tudou Holdings", "source": "ritter_ipo"},
                     "cb\x1ftudou": {"name": "Tudou", "domain": "tudou.com", "source": "cb"},
                     apogee: {"name": "Apogee", "source": "ritter_ipo"},
                     "cb\x1fapogee": {"name": "Apogee", "country": "USA", "source": "cb"}}
        eras = {"wd\x1fhbo": ("1972", None), "cb\x1frev": ("2010", None), "cb\x1fjd": ("1998", None),
                "cb\x1ftudou": ("2005", None), "cb\x1fapogee": ("1985", None)}
        uf = self._run(companies, {hbo, rev, jd, tudou, apogee}, eras, {})
        self.assertNotEqual(uf.find("wd\x1fhbo"), uf.find(hbo))
        self.assertNotEqual(uf.find("cb\x1frev"), uf.find(rev))
        self.assertEqual(uf.find("cb\x1fjd"), uf.find(jd))
        self.assertEqual(uf.find("cb\x1ftudou"), uf.find(tudou))
        self.assertNotEqual(uf.find("cb\x1fapogee"), uf.find(apogee))  # one ordinary word, no site

    def test_coined_names_same_founding_years_and_stray_grant_years(self):
        gen = "ritter_ipo\x1f2000-08-01:genaissancepharmaceuticals"
        patho = "ritter_ipo\x1f1995-11-21:pathogenesis"
        leaf = "ritter_ipo\x1f1986-06-26:interleaf"
        merus = "ritter_ipo\x1f2016-05-19:merus"
        coll = "ritter_ipo\x1f1981-10-23:collagen"
        companies = {gen: {"name": "Genaissance Pharmaceuticals", "founded": 1992, "source": "ritter_ipo"},
                     "sbir\x1fgen": {"name": "Genaissance Pharmaceuticals", "city": "New Haven", "source": "sbir"},
                     patho: {"name": "PathoGenesis", "founded": 1991, "source": "ritter_ipo"},
                     "sbir\x1fpatho": {"name": "PATHOGENESIS CORPORATION", "city": "Seattle", "source": "sbir"},
                     leaf: {"name": "Interleaf", "founded": 1981, "source": "ritter_ipo"},
                     "wd\x1fleaf": {"name": "Interleaf", "founded": 1981, "source": "wikidata"},
                     merus: {"name": "Merus BV", "founded": 2003, "source": "ritter_ipo"},
                     "cb\x1fmerus": {"name": "Merus", "domain": "merus.nl", "founded": 2003, "source": "cb"},
                     coll: {"name": "COLLAGEN", "founded": 1975, "source": "ritter_ipo"},
                     "sbir\x1fcoll": {"name": "Collagen Corp", "city": "Palo Alto", "source": "sbir"}}
        eras = {"wd\x1fleaf": ("1981", None), "cb\x1fmerus": ("2003", None)}
        # a grant dated before Genaissance was founded doesn't place the grantee: its others do
        active = {"sbir\x1fgen": {"1985", "1994", "1996"}, "sbir\x1fpatho": {"1994"}, "sbir\x1fcoll": {"1985"}}
        with mock.patch("vcgraph.resolve._dictionary", return_value={"pathogenesis", "interleaf", "collagen"}):
            uf = self._run(companies, {gen, patho, leaf, merus, coll}, eras, active)
        self.assertEqual(uf.find("sbir\x1fgen"), uf.find(gen))
        self.assertEqual(uf.find("sbir\x1fpatho"), uf.find(patho))  # a coined spelling
        self.assertEqual(uf.find("wd\x1fleaf"), uf.find(leaf))      # founded the same year
        self.assertEqual(uf.find("cb\x1fmerus"), uf.find(merus))    # BV is a legal form
        self.assertNotEqual(uf.find("sbir\x1fcoll"), uf.find(coll))  # one ordinary word, nothing more

    def test_firm_pages_alone_and_trade_words_alone(self):
        inf = "ritter_ipo\x1f1995-06-29:inference"
        inno = "ritter_ipo\x1f2021-03-04:innovageholding"
        auto = "ritter_ipo\x1f1988-07-28:automotiveindustries"
        companies = {inf: {"name": "Inference", "founded": 1982, "source": "ritter_ipo"},
                     "portfolios\x1finference.ai": {"name": "Inference", "domain": "inference.ai", "source": "portfolios"},
                     inno: {"name": "InnovAge Holding Corp", "founded": 2016, "source": "ritter_ipo"},
                     "portfolios\x1finnovage.com": {"name": "Innovage", "domain": "innovage.com", "source": "portfolios"},
                     auto: {"name": "Automotive Industries", "founded": 1961, "source": "ritter_ipo"},
                     "wd\x1fauto": {"name": "Automotive Industries", "founded": 1966, "source": "wikidata"}}
        eras = {"wd\x1fauto": ("1966", "2019")}
        uf = self._run(companies, {inf, inno, auto}, eras, {})
        self.assertNotEqual(uf.find("portfolios\x1finference.ai"), uf.find(inf))  # a page of today, a 1995 listing
        self.assertEqual(uf.find("portfolios\x1finnovage.com"), uf.find(inno))
        self.assertNotEqual(uf.find("wd\x1fauto"), uf.find(auto))  # trade words, founded five years apart

    def test_sites_the_listed_company_could_not_have_had(self):
        alteon = "ritter_ipo\x1f1991-11-01:alteon"
        insig = "ritter_ipo\x1f1993-10-13:insigniafinancial"
        bank = "ritter_ipo\x1f1993-04-01:bancfirst"
        merus = "ritter_ipo\x1f2016-05-19:merus"
        companies = {alteon: {"name": "Alteon", "founded": 1986, "source": "ritter_ipo"},
                     "portfolios\x1falteon": {"name": "Alteon", "domain": "alteonenergy.co", "source": "portfolios"},
                     insig: {"name": "Insignia Financial", "founded": 1991, "source": "ritter_ipo"},
                     "portfolios\x1finsig": {"name": "Insignia Financial", "domain": "insigniafinancial.com.au",
                                              "source": "portfolios"},
                     bank: {"name": "BancFirst", "founded": 1984, "source": "ritter_ipo"},
                     "wd\x1fbank": {"name": "BancFirst", "domain": "bancfirst.bank", "founded": 1966, "source": "wikidata"},
                     merus: {"name": "Merus", "founded": 2003, "source": "ritter_ipo"},
                     "cb\x1fmerus": {"name": "Merus", "domain": "merus.nl", "founded": 2003, "source": "crunchbase2013"}}
        from vcgraph.resolve import UnionFind, _link_name_only
        uf = UnionFind()
        for n in companies:
            uf.find(n)
        _link_name_only(uf, companies, {})
        for listing, other in ((alteon, "portfolios\x1falteon"), (insig, "portfolios\x1finsig")):
            self.assertNotEqual(uf.find(other), uf.find(listing))
            uf = self._run(companies, {listing}, {}, {})
            self.assertNotEqual(uf.find(other), uf.find(listing))
        uf = self._run(companies, {bank, merus}, {"cb\x1fmerus": ("2003", None)}, {})
        self.assertEqual(uf.find("wd\x1fbank"), uf.find(bank))    # Wikidata names its later site
        self.assertEqual(uf.find("cb\x1fmerus"), uf.find(merus))  # a dated record places it abroad

    def test_foreign_issuers_tickers_and_founding_years_near_the_listing(self):
        from vcgraph.resolve import _not_its_site
        gas = "ritter_ipo\x1f1994-11-17:metrogas"
        gran = "ritter_ipo\x1f2025-07-01:grandegrouphk"
        one = "ritter_ipo\x1f2024-07-24:onestream"
        first = "ritter_ipo\x1f1989-12-13:firstbrands"
        c = {gas: {"name": "Metrogas", "adr": True, "source": "ritter_ipo"},
             "fliar\x1fgas": {"name": "MetroGAS", "domain": "metrogas.com.ar", "country": "ARG", "source": "fliar"},
             gran: {"name": "Grande Group", "founded": 2017, "ids": {"ticker": "GRAN"}, "source": "ritter_ipo"},
             "fliar\x1fgran": {"name": "Grande Group", "domain": "grande.vi.it", "country": "HKG",
                               "ids": {"ticker": "GRAN"}, "source": "fliar"},
             one: {"name": "Onestream", "founded": 2012, "source": "ritter_ipo"},
             "fliar\x1fone": {"name": "Onestream", "domain": "onestream.co.uk", "founded": 2017, "country": "GBR",
                              "source": "fliar"},
             first: {"name": "First Brands", "founded": 1977, "source": "ritter_ipo"},
             "cb\x1ffirst": {"name": "Firstbrands", "domain": "firstbrands.de", "country": "DEU",
                             "source": "crunchbase2015"}}
        self.assertFalse(_not_its_site(gas, [gas, "fliar\x1fgas"], c))      # an ADR: a site abroad is expected
        self.assertFalse(_not_its_site(gran, [gran, "fliar\x1fgran"], c))   # the same ticker
        self.assertTrue(_not_its_site(one, [one, "fliar\x1fone"], c))       # founded five years apart
        self.assertTrue(_not_its_site(first, [first, "cb\x1ffirst"], c))    # nothing dates the Berlin startup
        c[gas] = {**c[gas], "adr": True}
        c["fliar\x1fgas"] = {**c["fliar\x1fgas"], "country": "AUS"}       # a record says another country
        self.assertTrue(_not_its_site(gas, [gas, "fliar\x1fgas"], c))

    def test_city_names_compare_without_accents_regions_or_city(self):
        from vcgraph.resolve import _city
        self.assertEqual(_city("Montréal, Québec"), _city("Montreal"))
        self.assertEqual(_city("New York City"), _city("new york"))
        self.assertEqual(_city("Saint Louis"), _city("St. Louis"))
        self.assertEqual(_city("Washington, D.C."), _city("Washington"))


class HiddenLabelTests(unittest.TestCase):
    def test_a_hidden_exit_tag_is_not_read_and_a_misspelt_one_is(self):
        from vcgraph.connectors.portfolios import companies
        html = ('<a href="https://foo.com/"><span>Foo</span>'
                '<div class="exit-indicator w-condition-invisible">Acquired</div></a>'
                '<a href="https://bar.com/"><span>Bar</span><div class="exit-indicator">Aquired</div></a>')
        got = companies(html, "https://fund.vc/portfolio", "fund.vc")
        self.assertEqual(got["foo.com"], "Foo")
        self.assertIn('"exit": "acquired"', got["bar.com"])


class RenameAndBorrowedDomainTests(unittest.TestCase):
    def test_a_forward_to_another_name_founded_the_same_year_is_a_rename(self):
        from vcgraph.resolve import UnionFind, _link_moved
        companies = {"cb\x1fappboy": {"name": "Appboy", "domain": "appboy.com", "moved_to": "braze.com",
                                       "founded": 2011, "country": "USA", "source": "cb"},
                     "wd\x1fbraze": {"name": "Braze", "domain": "braze.com", "founded": 2011, "country": "USA",
                                     "source": "wd"},
                     "cb\x1fkudi": {"name": "Prelert", "domain": "prelert.com", "moved_to": "elastic.co",
                                    "founded": 2009, "source": "cb"},
                     "wd\x1felastic": {"name": "Elastic", "domain": "elastic.co", "founded": 2012, "source": "wd"}}
        uf = UnionFind()
        for n in companies:
            uf.find(n)
        _link_moved(uf, companies)
        self.assertEqual(uf.find("cb\x1fappboy"), uf.find("wd\x1fbraze"))
        self.assertNotEqual(uf.find("cb\x1fkudi"), uf.find("wd\x1felastic"))  # a sale, not a rename

    def test_a_forward_to_a_site_not_naming_it_needs_a_shared_name_start(self):
        from vcgraph.resolve import UnionFind, _link_moved
        companies = {"cb\x1furbanclap": {"name": "UrbanClap", "domain": "urbanclap.com", "forwards_to": "urbancompany.com",
                                          "founded": 2014, "country": "IND", "source": "cb"},
                     "fl\x1furbanco": {"name": "UrbanCompany", "domain": "urbancompany.com", "founded": 2014,
                                        "country": "IND", "source": "fl"},
                     "cb\x1ftruebil": {"name": "Truebil", "domain": "truebil.com", "forwards_to": "spinny.com",
                                        "founded": 2015, "country": "IND", "source": "cb"},
                     "fl\x1fspinny": {"name": "Spinny", "domain": "spinny.com", "founded": 2015, "country": "IND",
                                       "source": "fl"}}
        uf = UnionFind()
        for n in companies:
            uf.find(n)
        _link_moved(uf, companies)
        self.assertEqual(uf.find("cb\x1furbanclap"), uf.find("fl\x1furbanco"))
        self.assertNotEqual(uf.find("cb\x1ftruebil"), uf.find("fl\x1fspinny"))  # Spinny bought Truebil

    def test_a_firm_page_record_on_its_buyer_s_domain_gives_the_domain_up(self):
        from vcgraph.resolve import borrowed_domains, _BUYER
        for detail, buyer in (("Exits; Acquired By: Transcarent", "Transcarent"), ("M&A: Blackberry", "Blackberry"),
                              ("Right Media was acquired by Yahoo in 2007.", "Yahoo"),
                              ("NASDAQ: ARMO; Acquired by Eli Lilly, 2018", "Eli Lilly")):
            m = _BUYER.search(detail)
            self.assertEqual((m.group(1) or m.group(2)).strip(), buyer)
        companies = {"accel\x1fkrux": {"name": "Krux", "domain": "salesforce.com", "ids": {"domain": "salesforce.com"},
                                        "source": "accel"},
                     "cb\x1fsalesforce": {"name": "Salesforce", "domain": "salesforce.com", "source": "cb"},
                     "accel\x1fdealer": {"name": "Dealer Dot Com", "domain": "dealer.com", "source": "accel"}}
        buyers = {"accel\x1fkrux": "Salesforce", "accel\x1fdealer": "Dealertrack"}
        self.assertEqual(borrowed_domains(companies, buyers), 1)
        self.assertIsNone(companies["accel\x1fkrux"]["domain"])
        self.assertEqual(companies["accel\x1fdealer"]["domain"], "dealer.com")


class AfterExitTests(unittest.TestCase):
    def test_only_a_dated_round_after_the_exit_makes_a_holding_post_exit(self):
        from vcindex.index import _after_exit
        self.assertTrue(_after_exit(2010, "2017-03-01"))   # Vivo into Amyris, after its listing
        self.assertFalse(_after_exit(2010, "2008-05-01"))
        self.assertFalse(_after_exit(2010, ""))            # a board seat or a page listing can't say


class HiddenNameTests(unittest.TestCase):
    def test_hidden_containers_keep_names_and_drop_only_exit_tags(self):
        from vcgraph.connectors.portfolios import companies
        html = ('<div class="modal" aria-hidden="true"><a href="https://alpha.com/">Alpha Robotics</a></div>'
                '<div hidden id="S:1"><a href="https://beta.com/">Beta Labs</a></div>'
                '<div class="hidden xl:flex"><a href="https://gamma.com/">Gamma Health</a></div>'
                '<ul><li hidden><a href="https://delta.com/">Delta Bio<span>Acquired</span></a>'
                '<li><a href="https://eps.com/">Epsilon Data<span>Acquired</span></a></ul>'
                '<a href="https://zeta.com/"><span class="sr-only">Zeta Pay</span></a>')
        got = companies(html, "https://fund.vc/portfolio", "fund.vc")
        self.assertEqual(got["alpha.com"], "Alpha Robotics")
        self.assertEqual(got["beta.com"], "Beta Labs")
        self.assertEqual(got["gamma.com"], "Gamma Health")
        self.assertTrue(got["delta.com"].startswith("Delta Bio") and "acquired" not in got["delta.com"])
        self.assertIn('"exit": "acquired"', got["eps.com"])  # the unclosed hidden <li> ended at the next
        self.assertEqual(got["zeta.com"], "Zeta Pay")


class NameEraTests(unittest.TestCase):
    def test_a_namesake_founded_decades_apart_in_another_city_stays_apart(self):
        from vcgraph.resolve import UnionFind, _same_era
        companies = {"cb\x1fvisio": {"name": "Visio Corporation", "founded": 1989, "city": "Seattle"},
                     "fliar\x1fvisiolending.com": {"name": "Visio", "domain": "visiolending.com", "founded": 2011,
                                                   "city": "Austin"},
                     "sec_form_d\x1f1": {"name": "VISIO LTD", "founded": 2006, "city": "Austin"},
                     "cbi\x1ffan": {"name": "Fanatics", "founded": 2002, "city": "Jacksonville"},
                     "cb\x1ffan": {"name": "Fanatics", "domain": "fanaticsinc.com", "founded": 1995,
                                   "city": "Jacksonville"}}
        uf = UnionFind()
        for n in companies:
            uf.find(n)
        has_domain = {"fliar\x1fvisiolending.com", "cb\x1ffan"}
        kept = _same_era(uf, [("cb", "cb\x1fvisio"), ("fliar", "fliar\x1fvisiolending.com"),
                              ("sec_form_d", "sec_form_d\x1f1")], companies, has_domain)
        self.assertNotIn(("cb", "cb\x1fvisio"), kept)
        self.assertIn(("sec_form_d", "sec_form_d\x1f1"), kept)  # a filer's year decides nothing
        # the same city: a different founding year is only a source's disagreement
        self.assertEqual(len(_same_era(uf, [("cbi", "cbi\x1ffan"), ("cb", "cb\x1ffan")], companies, has_domain)), 2)
