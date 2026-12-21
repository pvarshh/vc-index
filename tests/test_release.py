"""What leaves this machine: the release copy and the export carry nothing
record-level from sources whose terms forbid passing it on."""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCHEMA = """
CREATE TABLE source (id TEXT PRIMARY KEY, name TEXT, url TEXT, license TEXT, as_of TEXT, firms INT, companies INT, investments INT, outcomes INT, funds INT);
CREATE TABLE firm (id TEXT PRIMARY KEY, name TEXT NOT NULL, type TEXT, country TEXT, city TEXT, website TEXT, founded INT, aum_usd REAL, sources TEXT);
CREATE TABLE firm_ref (firm_id TEXT, source TEXT, key TEXT, name TEXT, scheme TEXT, value TEXT);
CREATE TABLE company (id TEXT PRIMARY KEY, name TEXT NOT NULL, domain TEXT, country TEXT, city TEXT, category TEXT, founded INT, funding_total_usd REAL, sources TEXT);
CREATE TABLE company_ref (company_id TEXT, source TEXT, key TEXT, scheme TEXT, value TEXT);
CREATE TABLE investment (firm_id TEXT, company_id TEXT, source TEXT, date TEXT, round_type TEXT, round_code TEXT, round_amount_usd REAL, round_key TEXT, lead INT);
CREATE TABLE outcome (company_id TEXT, source TEXT, status TEXT, basis TEXT, as_of TEXT, date TEXT, detail TEXT, url TEXT);
CREATE TABLE company_status (company_id TEXT PRIMARY KEY, status TEXT, basis TEXT, as_of TEXT, date TEXT, source TEXT, reported_status TEXT);
CREATE TABLE fund (id TEXT PRIMARY KEY, firm_id TEXT, name TEXT, vintage INT, size_usd REAL, fund_type TEXT, source TEXT, sources TEXT);
CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);
"""


class OpenViewTests(unittest.TestCase):
    def test_release_applies_the_redistributable_view(self):
        from vcgraph import locks, pipeline
        with tempfile.TemporaryDirectory() as t:
            src, dest = Path(t) / "g.sqlite", Path(t) / "r.sqlite"
            db = sqlite3.connect(src)
            db.executescript(SCHEMA + """
            CREATE TABLE firm_open AS SELECT * FROM firm WHERE 0;
            CREATE TABLE company_open AS SELECT * FROM company WHERE 0;
            CREATE TABLE status_open AS SELECT * FROM company_status WHERE 0;
            CREATE TABLE release_drop (kind TEXT, id TEXT);
            CREATE TABLE id_redirect (old_id TEXT PRIMARY KEY, new_id TEXT);
            INSERT INTO source (id) VALUES ('crunchbase2013'), ('sec_form_d');
            INSERT INTO firm VALUES ('f1','Q Ventures','vc','USA','Boston','q.vc',2001,NULL,'crunchbase2013,sec_form_d'),
                                    ('f2','Only CB13','vc',NULL,NULL,NULL,NULL,NULL,'crunchbase2013');
            INSERT INTO firm_open VALUES ('f1','Q Ventures','vc','USA',NULL,NULL,NULL,NULL,'sec_form_d');
            INSERT INTO firm_ref VALUES ('f1','sec_form_d','k','Q Ventures','sec_cik','1'), ('f2','crunchbase2013','c2','Only CB13',NULL,NULL);
            INSERT INTO company VALUES ('c1','Q Factor','qf.com','USA','Waltham','mobile',2008,8143000,'crunchbase2013,sec_form_d'),
                                       ('c2','CB13 Co',NULL,NULL,'Paris',NULL,NULL,NULL,'crunchbase2013');
            INSERT INTO company_open VALUES ('c1','Q Factor',NULL,'USA','Burlington','Telecommunications',NULL,4344860,'sec_form_d');
            INSERT INTO company_ref VALUES ('c1','sec_form_d','k','sec_cik','2'), ('c2','crunchbase2013','k2',NULL,NULL);
            INSERT INTO investment (firm_id, company_id, source) VALUES ('f1','c1','sec_form_d'), ('f2','c2','crunchbase2013'), ('f1','c2','sec_form_d');
            INSERT INTO outcome VALUES ('c1','crunchbase2013','closed','reported','2013-12-01',NULL,NULL,NULL),
                                       ('c1','sec_form_d','operating','reported','2020-01-01',NULL,NULL,NULL);
            INSERT INTO company_status VALUES ('c1','closed','reported','2013-12-01',NULL,'crunchbase2013','closed');
            INSERT INTO status_open VALUES ('c1','operating','reported','2020-01-01',NULL,'sec_form_d','operating');
            INSERT INTO release_drop VALUES ('f','f2'), ('c','c2');
            INSERT INTO fund VALUES ('u1', NULL, 'Some Fund LP', 2020, NULL, 'venture', 'sec_form_d', 'sec_form_d');
            INSERT INTO id_redirect VALUES ('f_old', 'f1');
            """)
            db.commit(); db.close()
            with mock.patch.object(locks, "LOCKS", Path(t) / "locks"):
                pipeline.release_copy(dest, src)
            r = sqlite3.connect(dest)
            self.assertEqual([x for x, in r.execute("SELECT id FROM firm")], ["f1"])
            self.assertEqual([x for x, in r.execute("SELECT id FROM company")], ["c1"])
            self.assertEqual(r.execute("SELECT city, category, funding_total_usd, sources FROM company").fetchone(),
                             ("Burlington", "Telecommunications", 4344860.0, "sec_form_d"))
            self.assertEqual(r.execute("SELECT city, website, founded FROM firm").fetchone(), (None, None, None))
            self.assertEqual(r.execute("SELECT status, reported_status, source FROM company_status").fetchone(),
                             ("operating", "operating", "sec_form_d"))
            self.assertEqual(r.execute("SELECT COUNT(*) FROM investment WHERE company_id = 'c2'").fetchone()[0], 0)
            tables = {n for n, in r.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            self.assertFalse(tables & {"firm_open", "company_open", "status_open", "release_drop"})
            self.assertIn("id_redirect", tables)


if __name__ == "__main__":
    unittest.main()


class WebsiteRulesTests(unittest.TestCase):
    def judge(self, d, r, name):
        from vcgraph.connectors.websites import judge
        return judge(d, {"checked": "2026-12-01", **r}, name)

    def test_redirects_to_resellers_squatters_and_profiles_are_dead(self):
        for d, to, why in [("hyperloop-one.com", "xoilac86xh.co", "squatted"),
                           ("crowdpc.com", "dropcatch.com", "parked"),
                           ("dstreet.finance", "www.linkedin.com", "placeholder"),
                           ("nimbooks.com", "amazonaws.com", "placeholder")]:
            r = self.judge(d, {"v": "moved", "to": to, "ev": f"redirects to {to}",
                               "final": f"https://{to}/x"}, None)
            self.assertEqual((r["v"], r["why"]), ("dead", why), d)

    def test_a_redirect_counts_as_moved_only_to_the_companys_own_name(self):
        r = self.judge("getmetronome.com", {"v": "moved", "to": "metronome.com", "final": "https://metronome.com/"},
                       "Getmetronome")
        self.assertEqual(r["v"], "moved")
        r = self.judge("lobby.app", {"v": "moved", "to": "roblox.com", "final": "https://www.roblox.com/"}, "Lobby")
        self.assertEqual(r["v"], "unrelated")
        # a check that tested the new page for the company's name says so
        r = self.judge("xojet.com", {"v": "moved", "to": "flyxo.com", "named": True}, "XOJET")
        self.assertEqual(r["v"], "moved")
        r = self.judge("corp.roblox.com", {"v": "moved", "to": "roblox.com", "final": "https://roblox.com/"}, "Roblox")
        self.assertEqual(r["v"], "alive")

    def test_notices_need_the_company_as_subject(self):
        cases = [
            ("vectoral.com", "Vectoral", "dead", "…refuse calls before the tokens are ever spent. Attack patterns "
             "we shut down Every way attackers monetize your LLM endpoints.", "alive"),
            ("phoenixsemicorp.com", "Phoenix Semiconductor", "dead", "…creating risk when demand falls and lines "
             "are discontinued. Phoenix can guarantee that we will recreate the part", "alive"),
            ("caper.ai", "Caper", "dead", "⚠️ IMPORTANT UPDATE: Instacart is Winding Down the Caper Cart Business "
             "Through 2027 Read the Press Release", "acquired"),
            ("emergetools.com", "Emerge Tools", "dead", "Emerge Tools is shutting down on December 31, 2026 Read the "
             "FAQ. Emerge Tools is joining Sentry", "acquired"),
            ("zeal.app", "Zeal", "dead", "Zeal Zeal has been acquired by ether.fi The Zeal app is winding down.",
             "acquired"),
            ("klausai.com", "Klaus AI", "dead", "Klaus has shut down Klaus has shut down Thank you", "dead"),
            ("wattage.io", "Wattage", "dead", "…after a year of development, we’ve run out of cash and are shutting "
             "down Wattage. I hate to say it", "dead"),
            ("speck.sh", "Speck", "acquired", "Speck | AI Assistant We've been acquired! Thanks for the years",
             "acquired"),
            ("medcurrent.com", "Medcurrent", "acquired", "iRefer CDS 1/3 We are thrilled to announce that we have "
             "been acquired and are now joining the VitalHub team!", "acquired"),
            # a merger of equals is no acquisition of the company
            ("dialpad.com", "DialPad", "acquired", "Agentic CX | Dialpad Dialpad and Ada are joining forces to build",
             "alive"),
        ]
        for d, name, v, ev, want in cases:
            r = self.judge(d, {"v": v, "why": "shutdown" if v == "dead" else "notice", "ev": ev,
                               "final": f"https://{d}/"}, name)
            self.assertEqual(r["v"], want, d)

    def test_someone_elses_acquisition_on_the_page_is_not_the_companys(self):
        r = self.judge("trendlines.com", {"v": "acquired", "why": "notice", "final": "https://trendlines.com/",
                                          "ev": "Robotic external fixation system OrthoSpin was acquired by Synthes"},
                       "Trendlines Group")
        self.assertEqual(r["v"], "alive")

    def test_robots_answers(self):
        from vcgraph.connectors import websites
        for status, ok in [(503, False), (429, False), (500, False), (404, True), (0, True)]:
            with mock.patch.object(websites, "_get", return_value=(status, "", "")):
                self.assertIs(websites._robots_ok("example.com"), ok, status)
        body = "User-agent: *\nDisallow: /\n"
        with mock.patch.object(websites, "_get", return_value=(200, "", body)):
            self.assertFalse(websites._robots_ok("example.com"))

    def test_quotes_lose_emails_and_phone_numbers(self):
        from vcgraph.connectors.websites import scrub
        self.assertEqual(scrub("write to help@acme.com or call +1 (415) 555-0100. Closed in 2024"),
                         "write to [email] or call [phone]. Closed in 2024")


class PortfolioCardTests(unittest.TestCase):
    def test_card_names_must_fit_their_links(self):
        from vcgraph.connectors.portfolios import good_name, names_domain
        self.assertFalse(names_domain("Apple Tree", "jnj.com"))
        self.assertFalse(names_domain("Western Union", "loftyinc.vc"))
        for name, d in [("Appellis", "apellis.com"), ("Stripe", "stripe.com"), ("General Assembly", "ga.co"),
                        ("Edgewise Therapeutics", "edgewisetx.com"), ("메쉬코리아", "meshkorea.net")]:
            self.assertTrue(names_domain(name, d), name)
        # an exit or ticker label is no name: the link names the company
        self.assertEqual(good_name("(NYSE: BKSY)", "blacksky.com"), "Blacksky")
        self.assertEqual(good_name("Acquired", "foo.com"), "Foo")

    def test_label_text_is_not_a_name(self):
        from vcgraph.connectors.portfolios import label_cards
        buttons = {"a.com": "Go to Project", "b.io": "Go to Project", "c.in": "Go to Project", "d.com": "Dee"}
        self.assertEqual(label_cards(buttons), {"a.com", "b.io", "c.in"})
        sectors = {"addi.com": "BNPL", "azion.com": "Developer Tools", "bhub.com": "FinOps", "99app.com": "Mobility"}
        self.assertEqual(label_cards(sectors), set(sectors))
        names = {"stripe.com": "Stripe", "plaid.com": "Plaid", "brex.com": "Brex", "jnj.com": "Apple Tree"}
        self.assertEqual(label_cards(names), set())

    def test_the_first_copy_dates_nothing(self):
        from vcgraph.connectors.portfolios import entry_year
        sizes = {"20180101000000": 40, "20190101000000": 44}
        self.assertIsNone(entry_year("20180101000000", sizes, 45, 2026))     # on the earliest copy
        self.assertEqual(entry_year("20190101000000", sizes, 45, 2026), 2019)  # new since a full copy
        self.assertIsNone(entry_year("20190101000000", {"20190101000000": 44}, 45, 2026))

    def test_restricted_sites_and_robots_refusals_are_not_archived(self):
        from vcgraph.connectors.portfolios import RESTRICTED_SITES, archivable
        self.assertTrue({"sequoiacap.com", "accel.com", "500.co", "joinef.com",
                         "plugandplaytechcenter.com"} <= RESTRICTED_SITES)
        self.assertFalse(archivable("accel.com", {"portfolio_urls": ["x"]}))
        self.assertFalse(archivable("acme.vc", {"portfolio_urls": ["x"], "error": "robots"}))
        self.assertTrue(archivable("acme.vc", {"portfolio_urls": ["x"]}))


class PublishTests(unittest.TestCase):
    def doc(self, firms=10):
        return {"meta": {"totals": {"firms": firms, "companies": 20, "investments": 30},
                         "web": {"verdicts": {"dead": 1, "alive": 3}}}, "firms": [{}] * 2}

    def test_failed_tests_leave_no_candidate(self):
        from vcgraph import pipeline
        with tempfile.TemporaryDirectory() as t:
            cand = Path(t) / "export_candidate.json"
            cand.write_text("{}")
            run = mock.Mock(steps=[{"step": "tests", "ok": False}], held=None)
            with mock.patch.object(pipeline, "CANDIDATE", cand):
                note = pipeline._export(run)
            self.assertFalse(cand.exists())
            self.assertEqual(run.held, "the tests failed")
            self.assertIn("held back", note)

    def test_publish_refuses_data_that_is_not_the_recorded_export(self):
        import contextlib
        import json
        from vcgraph import pipeline
        self.assertIsNone(pipeline.published_matches({"published": {"at": "x", **pipeline.summary(self.doc())}},
                                                     self.doc()))
        self.assertIn("firms", pipeline.published_matches({"published": pipeline.summary(self.doc(9))}, self.doc()))
        self.assertIsNotNone(pipeline.published_matches({}, self.doc()))
        with tempfile.TemporaryDirectory() as t:
            site = Path(t) / "vcindex.json"
            site.write_text(json.dumps(self.doc()))
            state = {"published": pipeline.summary(self.doc(9))}
            with mock.patch.object(pipeline, "SITE_DATA", site), \
                    mock.patch.object(pipeline, "_load", side_effect=lambda p: {"pages": True} if p == pipeline.PUBLISH else state), \
                    mock.patch.object(pipeline, "held", lambda *a, **k: contextlib.nullcontext()), \
                    mock.patch.object(pipeline, "_git") as git:
                with self.assertRaises(RuntimeError):
                    pipeline.publish()
                git.assert_not_called()

    def test_an_api_failure_still_pushes_the_site_and_fails_the_step(self):
        import contextlib
        import json
        from vcgraph import pipeline, staticapi
        with tempfile.TemporaryDirectory() as t:
            site = Path(t) / "vcindex.json"
            site.write_text(json.dumps(self.doc()))
            state = {"published": pipeline.summary(self.doc()), "db_release": "2099-01-01"}
            with mock.patch.object(pipeline, "SITE_DATA", site), \
                    mock.patch.object(pipeline, "_load", side_effect=lambda p: {"pages": True} if p == pipeline.PUBLISH else state), \
                    mock.patch.object(pipeline, "held", lambda *a, **k: contextlib.nullcontext()), \
                    mock.patch.object(pipeline, "ROOT", Path(t)), \
                    mock.patch.object(staticapi, "build", side_effect=OSError("disk full")), \
                    mock.patch.object(pipeline, "_git", return_value="") as git:
                (Path(t) / "site").mkdir()
                with self.assertRaises(pipeline.Incomplete) as e:
                    pipeline.publish()
            self.assertIn("API not rebuilt", str(e.exception))
            self.assertTrue(any(c.args[-3:] == ("--force", "", "gh-pages") or "push" in c.args for c in git.call_args_list))


class StaticApiTests(unittest.TestCase):
    def test_keys_funds_and_redirects(self):
        import json
        from vcgraph import staticapi
        with tempfile.TemporaryDirectory() as t:
            src = Path(t) / "g.sqlite"
            db = sqlite3.connect(src)
            db.executescript(SCHEMA + """
            CREATE TABLE id_redirect (old_id TEXT PRIMARY KEY, new_id TEXT);
            INSERT INTO firm (id, name) VALUES ('f_ab01', 'Ölz Ventures');
            INSERT INTO company (id, name, domain) VALUES ('c_abc1', 'Acme', 'Acme.com'), ('c_abc2', 'École', 'école.fr');
            INSERT INTO investment (firm_id, company_id, source) VALUES ('f_ab01','c_abc1','x'), ('f_ab01','c_abc2','x');
            INSERT INTO firm_ref VALUES ('f_ab01','x','k','n','lei','ÖLZ123'), ('f_ab01','x','k','n','name','Ölz Ventures');
            INSERT INTO id_redirect VALUES ('c_old1','c_mid1'), ('c_mid1','c_abc1'), ('c_gone','c_nowhere');
            """)
            db.executemany("INSERT INTO fund (id, firm_id, name, vintage) VALUES (?, 'f_ab01', ?, ?)",
                           [(f"u{i}", f"Fund {i}", 1800 + i) for i in range(250)])
            db.commit()
            db.close()
            out = Path(t) / "api"
            with mock.patch.object(staticapi, "_index", return_value=0):
                staticapi.build(out=out, src=src)
            v1 = out / "v1"
            for key, want in [("lei:ölz123", "f_ab01"), ("domain:école.fr", "c_abc2"), ("domain:acme.com", "c_abc1")]:
                shard = json.loads((v1 / "lookup" / f"{staticapi.lookup_shard(key)}.json").read_text())
                self.assertEqual(shard[key][0][1], want, key)
            every = {k for p in (v1 / "lookup").glob("*.json") for k in json.loads(p.read_text())}
            self.assertFalse(any(" " in k for k in every))
            firm = json.loads((v1 / "firms" / "ab.json").read_text())["firms"]["f_ab01"]
            self.assertEqual((len(firm["funds"]), firm["funds_total"]), (200, 250))
            self.assertEqual(firm["funds"][0][2], 2049)  # newest first
            self.assertEqual(json.loads((v1 / "redirects.json").read_text())["redirects"],
                             {"c_old1": "c_abc1", "c_mid1": "c_abc1"})
            meta = json.loads((v1 / "meta.json").read_text())
            self.assertIn("redirects", meta["shards"])
            self.assertIn("status", meta["fields"])


class ExportStatsTests(unittest.TestCase):
    def test_negative_binomial_widens_the_poisson(self):
        from vcindex import stats
        from vcindex.export import nb_cdf
        # a multiplier known almost exactly gives the Poisson answer
        self.assertAlmostEqual(nb_cdf(3, 1e6, 1e6, 10.0), stats.poisson_cdf(3, 10.0), places=3)
        # an uncertain one makes a low count less surprising
        self.assertGreater(nb_cdf(3, 4, 4, 10.0), stats.poisson_cdf(3, 10.0))
        self.assertEqual(nb_cdf(-1, 4, 4, 10.0), 0.0)

    def test_indistinct_views(self):
        from vcindex.export import indistinct
        flat = {f"f{i}": {"n": 30, "reported": {"mean": 1.0 + i / 1000}, "broad": {"mean": 0.5 + i / 20}}
                for i in range(30)}
        got = indistinct({"firms": flat, "recent": flat})
        self.assertTrue(got["rec"]["reported"])
        self.assertFalse(got["rec"]["broad"])
        given = {"reported": True, "broad": False, "exits": False}
        self.assertEqual(indistinct({"indistinct": given, "recent_indistinct": given})["all"], given)
