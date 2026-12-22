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

    def test_a_casino_games_company_on_its_own_site_is_alive(self):
        from vcgraph.connectors.websites import judge
        r = {"v": "alive", "title": "Best Casino App | Casual Casino | Play Free Casino App"}
        self.assertEqual(judge("playstudios.com", r, "PLAYSTUDIOS")["v"], "alive")
        r = {"v": "alive", "title": "Social Sports Picks - Fliff Social Sportsbook"}
        self.assertEqual(judge("getfliff.com", r, "Getfliff")["v"], "alive")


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


if __name__ == "__main__":
    unittest.main()
