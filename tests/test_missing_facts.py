"""Facts the first sources lacked: listings, redirects between a company's own
domains, and fliar's stakes recorded as purchases."""
import unittest

from vcgraph.resolve import UnionFind, _link_moved, before_start, resolve_status, sign_of_life, unconfirmed_stake


def out(source, status, basis="reported", as_of="2026-12-10", date=None, detail=None):
    return {"source": source, "status": status, "basis": basis, "as_of": as_of, "date": date, "detail": detail}


LISTINGS = frozenset({"portfolios"})


class StakeTests(unittest.TestCase):
    def test_a_unicorn_bought_only_in_fliar_needs_a_second_source(self):
        uni = out("cbinsights_unicorns", "operating", as_of="2025-06-30",
                  detail="private unicorn on CB Insights list, valued $45B, joined 2018")
        stake = out("fliar", "acquired", date="2025-11-24", detail="acquisition by Nventures (completed)")
        self.assertTrue(unconfirmed_stake(stake, [uni, stake]))
        self.assertEqual(resolve_status([uni, stake], None, LISTINGS)["status"], "operating")
        other = out("wikidata", "acquired", date="2025-12-01")
        self.assertFalse(unconfirmed_stake(stake, [uni, stake, other]))

    def test_a_full_price_purchase_stands(self):
        uni = out("cbinsights_unicorns", "operating", as_of="2025-06-30", detail="valued $2.1B, joined 2019")
        buy = out("fliar", "acquired", date="2025-03-10",
                  detail="acquisition by ServiceNow for 2,850,000,000 USD (completed)")
        small = out("fliar", "acquired", date="2025-09-23", detail="acquisition by Prosus for 236,160,000 USD (completed)")
        self.assertFalse(unconfirmed_stake(buy, [uni, buy]))
        self.assertTrue(unconfirmed_stake(small, [uni, small]))

    def test_a_small_company_is_not_held_to_it(self):
        buy = out("fliar", "acquired", date="2021-02-18", detail="acquisition by Acme (announced)")
        self.assertFalse(unconfirmed_stake(buy, [buy]))


class ListingTests(unittest.TestCase):
    def test_trading_today_outlives_a_dead_domain(self):
        dead = out("dns_liveness", "presumed_closed", "inferred", as_of="2026-12-21")
        listed = out("sec_tickers", "operating", as_of="2026-12-21", detail="listed on Nasdaq as CART")
        self.assertEqual(resolve_status([dead, listed], None, LISTINGS)["status"], "operating")

    def test_trading_long_after_an_acquisition_refutes_it(self):
        acq = out("crunchbase2013", "acquired", as_of="2013-12-12", date="2011-02-09")
        listed = out("sec_tickers", "operating", as_of="2026-12-21")
        life = sign_of_life([], [acq, listed])
        self.assertEqual(resolve_status([acq, listed], life, LISTINGS)["status"], "operating")


class NamesakeExitTests(unittest.TestCase):
    def test_an_ipo_decades_before_a_seed_round_is_a_namesakes(self):
        ipo = out("ritter_ipo", "ipo", as_of="2025-12-31", date="1983-12-08")
        life = sign_of_life([("yc", "2023-01", "yc:w23", "accelerator")], [ipo])
        self.assertTrue(before_start(ipo, life))
        self.assertEqual(resolve_status([ipo], life, LISTINGS), None)

    def test_a_namesakes_seed_round_in_fliar_does_not_refute_a_sale(self):
        acq = out("crunchbase2013", "acquired", date="2010-08-06")  # Slide, bought by Google
        life = sign_of_life([("fliar", "2022-11-06", None, "seed")], [acq])
        self.assertFalse(before_start(acq, life))

    def test_a_buyout_round_after_a_sale_does_not_refute_it(self):
        acq = out("wikidata", "acquired", date="2005-09")
        life = sign_of_life([("a16z", "2009-11-17", None, "private_equity"),
                             ("crunchbase2013", "2003-08-01", None, "seed")], [acq])
        self.assertFalse(before_start(acq, life))


class MovedTests(unittest.TestCase):
    def _companies(self, target_name):
        return {
            "a": {"source": "crunchbase2015", "name": "Notion", "domain": "notion.so"},
            "w": {"source": "websites", "name": "notion.so", "domain": "notion.so", "moved_to": "notion.com"},
            "b": {"source": "portfolios", "name": target_name, "domain": "notion.com"},
        }

    def _uf(self, companies):
        uf = UnionFind()
        for n in companies:
            uf.find(n)
        uf.union("a", "w")  # the shared domain
        return uf

    def test_a_forward_to_a_same_named_company_joins_them(self):
        c = self._companies("Notion")
        uf = self._uf(c)
        self.assertEqual(_link_moved(uf, c), 1)
        self.assertEqual(uf.find("a"), uf.find("b"))

    def test_a_forward_to_a_record_mixing_in_a_namesake_does_not(self):
        c = self._companies("Notion")
        c["old"] = {"source": "crunchbase2015", "name": "Notion Technologies", "domain": "notion.com"}
        c["a2"] = {"source": "crunchbase2013", "name": "Notion Video", "domain": "notion.so"}
        uf = self._uf(c)
        uf.union("b", "old")
        uf.union("a", "a2")
        self.assertEqual(_link_moved(uf, c), 0)

    def test_a_forward_to_another_name_does_not(self):
        c = self._companies("Uber")
        uf = self._uf(c)
        self.assertEqual(_link_moved(uf, c), 0)
        self.assertNotEqual(uf.find("a"), uf.find("b"))


class _Cls:
    def is_human(self, f):
        return False

    def firm_type(self, f, hints=frozenset()):
        return None


def _t(y):
    return {"t": f"+{y}-01-01T00:00:00Z", "pr": "9"}


class WikidataOwnerTests(unittest.TestCase):
    def _run(self, company, owner):
        from vcgraph.connectors.wikidata import _outcome
        facts = {"Q2": owner}
        return _outcome("Q1", company, facts, _Cls(), "2026-12-21", {"Q1": "Looker", "Q2": "Google"}, None)

    def test_an_undated_owner_of_a_founder_led_company_bought_it(self):
        out, why = self._run({"P571": [_t(2012)], "P749": [{"v": "Q2"}], "founder_human": [{"v": "Q9"}]},
                             {"P571": [_t(1998)]})
        self.assertEqual((out["status"], out["date"], why), ("acquired", None, "acquired"))
        self.assertIn("no start date", out["detail"])

    def test_an_undated_parent_of_a_unit_it_set_up_did_not(self):
        out, _ = self._run({"P571": [_t(2006)], "P749": [{"v": "Q2"}]}, {"P571": [_t(1994)]})
        self.assertIsNone(out)

    def test_an_undated_owner_younger_than_the_company_did_not(self):
        out, _ = self._run({"P571": [_t(2013)], "P749": [{"v": "Q2"}], "founder_human": [{"v": "Q9"}]},
                           {"P571": [_t(2015)]})
        self.assertIsNone(out)


class SquattedTests(unittest.TestCase):
    def test_a_gambling_page_on_a_startups_domain_is_squatted(self):
        from vcgraph.connectors.websites import judge
        r = {"checked": "2026-12-10", "v": "alive",
             "title": "Betting Sites – Top-Rated Legal Online Betting Platforms"}
        self.assertEqual(judge("clinkle.com", r, "Clinkle")["why"], "squatted")

    def test_a_betting_startup_naming_itself_is_alive(self):
        from vcgraph.connectors.websites import judge
        r = {"checked": "2026-12-10", "v": "alive",
             "title": "Betsperts - #1 Sports Betting Social Network"}
        self.assertEqual(judge("betsperts.com", r, "Betsperts")["v"], "alive")
        r = {"checked": "2026-12-10", "v": "alive", "title": "GiG Software - iGaming Platform & Sportsbook Provider"}
        self.assertEqual(judge("gig.com", r, "Gaming Innovation Group")["v"], "alive")
        r = {"checked": "2026-12-10", "v": "alive", "title": "ankeena.com – Memahami Peluang Winning Rate di Slot Online"}
        self.assertEqual(judge("ankeena.com", r, "Ankeena Networks")["why"], "squatted")


class SecTickersTests(unittest.TestCase):
    def test_a_listed_form_d_filer_gets_its_ipo_or_a_listing(self):
        import json, tempfile
        from pathlib import Path
        from unittest import mock
        from vcgraph import records
        from vcgraph.connectors import sec_tickers
        staged = {
            ("sec_form_d", "company"): [{"key": "a", "ids": {"sec_cik": "1579091"}},
                                         {"key": "b", "ids": {"sec_cik": "0000000042"}}],
            ("sec_adv", "company"): [],
            ("ritter_ipo", "company"): [{"key": "r1", "name": "Maplebear Inc", "ids": {"ticker": "CART"}}],
            ("ritter_ipo", "outcome"): [{"company_key": "r1", "date": "2023-09-19"}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "t.json"
            f.write_text(json.dumps({"fields": ["cik", "name", "ticker", "exchange"], "data": [
                [1579091, "Maplebear Inc.", "CART", "Nasdaq"], [42, "Acme Corp", "ACME", "NYSE"],
                [7, "Not In Graph", "NIG", "NYSE"]]}))
            with mock.patch.object(sec_tickers, "_FILE", f), \
                    mock.patch.object(records, "STAGING_DIR", Path(tmp) / "staging"), \
                    mock.patch.object(sec_tickers, "read_staging", lambda s, k: staged.get((s, k), [])):
                counts = sec_tickers.parse()
                text = (Path(tmp) / "staging" / "sec_tickers" / "outcome.jsonl").read_text()
                outs = [json.loads(l) for l in text.splitlines()]
        self.assertEqual(counts["company"], 2)  # the CIK no open source gave stays out
        by = {o["company_key"]: o for o in outs}
        self.assertEqual((by["0001579091"]["status"], by["0001579091"]["date"]), ("ipo", "2023-09-19"))
        self.assertEqual(by["0000000042"]["status"], "operating")
        self.assertIn("NYSE as ACME", by["0000000042"]["detail"])


class WikidataDomainTests(unittest.TestCase):
    def test_a_language_edition_gives_way_to_its_site(self):
        from vcgraph.connectors.wikidata import _site_domain
        f = {"P856": [{"v": "https://de.smartsheet.com/", "x": "http://wikiba.se/ontology#PreferredRank"},
                      {"v": "https://www.smartsheet.com/", "x": "http://wikiba.se/ontology#NormalRank"}]}
        self.assertEqual(_site_domain(f), "smartsheet.com")
        self.assertEqual(_site_domain({"P856": [{"v": "https://de.smartsheet.com/"}]}), "smartsheet.com")
        self.assertEqual(_site_domain({"P856": [{"v": "https://go.example.com/"}]}), "go.example.com")


class NameJoinTests(unittest.TestCase):
    def test_two_countries_inside_one_cluster_do_not_block_a_name_join(self):
        from vcgraph.resolve import _link_name_only
        c = {"cb": {"source": "crunchbase2015", "name": "WalkMe", "domain": "walkme.com", "country": "USA"},
             "wd": {"source": "wikidata", "name": "WalkMe", "domain": "walkme.com", "country": "ISR"},
             "rt": {"source": "ritter_ipo", "name": "WalkMe Ltd"}}
        uf = UnionFind()
        for n in c:
            uf.find(n)
        uf.union("cb", "wd")
        _link_name_only(uf, c)
        self.assertEqual(uf.find("rt"), uf.find("cb"))


    def test_a_wikidata_domain_does_not_make_a_name_ambiguous(self):
        from vcgraph.resolve import _link_name_only
        c = {"fl": {"source": "fliar", "name": "1-800 Contacts", "domain": "1800contacts.com", "country": "USA"},
             "wd": {"source": "wikidata", "name": "1-800 Contacts", "domain": "contacts.com", "country": "USA"},
             "rt": {"source": "ritter_ipo", "name": "1-800 CONTACTS INC"}}
        uf = UnionFind()
        for n in c:
            uf.find(n)
        _link_name_only(uf, c)
        self.assertEqual(uf.find("rt"), uf.find("fl"))


class WikidataBatchTests(unittest.TestCase):
    def test_a_split_batch_keeps_both_halves_and_a_changed_list_refetches(self):
        import re, tempfile
        from pathlib import Path
        from unittest import mock
        from vcgraph.connectors import wikidata as w

        def run(query, prefer, rounds):
            qids = re.findall(r"wd:(Q\d+)", query)
            if len(qids) > 60:
                raise w._QueryFailed("too big")
            return ("i\n" + "".join(f"http://www.wikidata.org/entity/{q}\n" for q in qids)).encode(), "test"

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(w, "_RAW", Path(tmp)), \
                mock.patch.object(w, "_MANIFEST", Path(tmp) / "manifest.json"), \
                mock.patch.object(w, "_run", run), mock.patch.object(w, "_log", lambda *a: None):
            manifest = {"files": {}}
            items = [f"Q{n}" for n in range(1, 201)]
            w._batched("t", items, lambda v: f"SELECT {v}", manifest=manifest, size=200)
            got = {r["i"] for r in w._rows("t/**/*.csv.gz")}
            self.assertEqual(got, set(items))
            w._batched("t", items[:30], lambda v: f"SELECT {v}", manifest=manifest, size=200)
            self.assertEqual({r["i"] for r in w._rows("t/**/*.csv.gz")}, set(items[:30]))


if __name__ == "__main__":
    unittest.main()
