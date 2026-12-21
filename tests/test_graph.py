import unittest

from vcgraph.normalize import domain, name_key, stage_of
from vcgraph.records import RecordError, validate
from vcgraph.resolve import UnionFind, _link_stems, _link_unambiguous, resolve_status


class NormalizeTests(unittest.TestCase):
    def test_name_key_strips_legal_suffixes_and_punctuation(self):
        self.assertEqual(name_key("Kleiner Perkins Caufield & Byers, LLC"),
                         name_key("kleiner perkins caufield and byers"))
        self.assertEqual(name_key("Point Nine Capital GmbH"), "pointninecapital")

    def test_domain(self):
        self.assertEqual(domain("https://www.Stripe.com/about"), "stripe.com")
        self.assertIsNone(domain("http://facebook.com/somecompany"))
        self.assertIsNone(domain(""))

    def test_stage(self):
        self.assertEqual(stage_of("venture", "A"), "series_a")
        self.assertEqual(stage_of("venture", "E"), "series_c_plus")
        self.assertEqual(stage_of("angel", None), "seed")
        self.assertEqual(stage_of("private_equity", None), "late")


class RecordTests(unittest.TestCase):
    def test_validate_accepts_minimal_records(self):
        validate({"kind": "firm", "source": "x", "key": "1", "name": "Acme Ventures"})
        validate({"kind": "outcome", "source": "x", "company_key": "c", "status": "closed",
                  "as_of": "2015-12-04", "basis": "reported"})

    def test_validate_rejects_bad_values(self):
        with self.assertRaises(RecordError):
            validate({"kind": "firm", "source": "x", "key": "1", "name": "A", "country": "US"})
        with self.assertRaises(RecordError):
            validate({"kind": "outcome", "source": "x", "company_key": "c", "status": "dead",
                      "as_of": "2015", "basis": "reported"})
        with self.assertRaises(RecordError):
            validate({"kind": "company", "source": "x", "key": "1", "name": "A", "surprise": 1})


class ResolveTests(unittest.TestCase):
    def test_identifier_links_only_when_unambiguous_within_each_source(self):
        uf = UnionFind()
        groups = {
            "acme.com": [("cb", "cb:1"), ("wd", "wd:9")],             # one per source: link
            "shared.com": [("cb", "cb:2"), ("cb", "cb:3"), ("wd", "wd:8")],  # cb ambiguous
        }
        _link_unambiguous(uf, groups)
        self.assertEqual(uf.find("cb:1"), uf.find("wd:9"))
        self.assertNotEqual(uf.find("cb:2"), uf.find("cb:3"))
        self.assertNotEqual(uf.find("cb:2"), uf.find("wd:8"))

    def test_status_prefers_earliest_reported_terminal_event(self):
        outs = [
            {"status": "operating", "basis": "reported", "as_of": "2019-01-01", "date": None},
            {"status": "acquired", "basis": "reported", "as_of": "2015-12-04", "date": "2014-03-01"},
            {"status": "closed", "basis": "reported", "as_of": "2024-01-01", "date": "2018"},
        ]
        self.assertEqual(resolve_status(outs)["status"], "acquired")

    def test_inference_loses_to_later_evidence_of_life(self):
        outs = [
            {"status": "presumed_closed", "basis": "inferred", "as_of": "2026-12-09", "date": None},
            {"status": "operating", "basis": "reported", "as_of": "2015-12-04", "date": None},
        ]
        self.assertEqual(resolve_status(outs)["status"], "presumed_closed")
        outs[1]["as_of"] = "2026-12-10"
        self.assertEqual(resolve_status(outs)["status"], "operating")

    def _stem_clusters(self, rows, portfolios=None):
        firms = {f"s\x1f{i}": {"name": n, "country": c} for i, (n, c) in enumerate(rows)}
        uf = UnionFind()
        for n in firms:
            uf.find(n)
        _link_stems(uf, firms, {f"s\x1f{i}": set(p) for i, p in enumerate(portfolios or [])})
        out = {}
        for n, r in firms.items():
            out.setdefault(uf.find(n), set()).add(r["name"])
        return sorted(sorted(v) for v in out.values())

    def test_sec_filer_names_join_the_firm(self):
        got = self._stem_clusters([("Gaingels", None), ("Gaingels Ventures LLC", "USA"),
                                   ("Gaingels Management LLC", "USA")])
        self.assertEqual(len(got), 1)

    def test_different_brand_words_stay_apart(self):
        got = self._stem_clusters([("Signal Ventures", None), ("Signal Capital", None),
                                   ("Pioneer Capital Partners", None), ("Pioneer Venture Partners", None)])
        self.assertEqual(len(got), 4)

    def test_home_countries_must_agree_but_fund_domiciles_dont_count(self):
        got = self._stem_clusters([("Haystack Ventures", "USA"), ("Haystack Capital", "AUS")])
        self.assertEqual(len(got), 2)
        got = self._stem_clusters([("Eurazeo Capital", "LUX"), ("Eurazeo Capital Partners", "FRA")])
        self.assertEqual(len(got), 1)

    def test_shared_portfolio_joins_an_ordinary_word(self):
        rows = [("Blast", None), ("Blast.club", "FRA")]
        self.assertEqual(len(self._stem_clusters(rows, [{"a", "b", "c"}, {"a", "b", "x"}])), 1)
        self.assertEqual(len(self._stem_clusters(rows, [{"a", "c"}, {"a", "x"}])), 2)   # one shared: chance
        rows = [("Signal Ventures", None), ("Signal Capital", None)]  # brand words still decide
        self.assertEqual(len(self._stem_clusters(rows, [{"a", "b"}, {"a", "b"}])), 2)

    def test_a_bare_ordinary_word_does_not_join(self):
        got = self._stem_clusters([("Treasury", None), ("Treasury Capital", "USA")])
        self.assertEqual(len(got), 2)

    def test_a_live_site_outranks_a_dead_old_domain(self):
        outs = [
            {"source": "websites", "status": "presumed_closed", "basis": "inferred", "as_of": "2026-12-10", "date": None},
            {"source": "websites", "status": "operating", "basis": "inferred", "as_of": "2026-12-10", "date": None},
        ]
        self.assertEqual(resolve_status(outs)["status"], "operating")


if __name__ == "__main__":
    unittest.main()


class PipelineGateTests(unittest.TestCase):
    def test_gate_holds_back_big_drops_and_swings(self):
        from vcgraph.pipeline import gate
        old = {"firms": 1000, "companies": 5000, "investments": 9000, "ranked": 400, "dead_share": 0.20}
        self.assertIsNone(gate(None, old))
        self.assertIsNone(gate(old, {**old, "firms": 960, "dead_share": 0.22}))
        self.assertIn("investments", gate(old, {**old, "investments": 7000}))
        self.assertIn("dead share", gate(old, {**old, "dead_share": 0.30}))

    def test_locks_exclude_a_second_holder(self):
        from vcgraph.locks import Busy, held
        with held("unit-test"):
            import subprocess, sys
            r = subprocess.run([sys.executable, "-c", "from vcgraph.locks import held\nwith held('unit-test'): pass"],
                               capture_output=True, text=True)
            self.assertIn("Busy", r.stderr)
        with held("unit-test"):
            pass


class SecAcquisitionTests(unittest.TestCase):
    def setUp(self):
        from vcgraph.connectors import sec_acquisitions as A
        self.A = A

    def row(self, filer, form="8-K", date="2016-11-09", cik="1"):
        return [cik, filer, form, date, "0000000000-16-000001"]

    def test_one_dominant_buyer_is_the_acquirer(self):
        got = self.A.judge([self.row("AMDOCS LTD (DOX)", "6-K")] * 6, "cVidya", 2003)
        self.assertEqual(got["acquirer"], "AMDOCS LTD")

    def test_lenders_spacs_announcements_and_passing_mentions_are_not_acquisitions(self):
        A = self.A
        self.assertIsNone(A.judge([self.row("Hercules Capital, Inc.")] * 3, "JumpStart Games", 2008))
        self.assertIsNone(A.judge([self.row("Berto Acquisition Corp.", "425")] * 3, "Adelphi Technology", 2020))
        self.assertIsNone(A.judge([self.row("SAFEGUARD SCIENTIFICS INC", "10-K")], "Kryptiq Corp", 2003))
        self.assertIsNone(A.judge([self.row("Some Co", "8-K")] * 2, "Kryptiq", 2003))  # one word needs three

    def test_many_filers_or_a_filing_before_any_investment_mean_another_company(self):
        A = self.A
        rows = [self.row(f"Filer {i}", cik=str(i)) for i in range(7)]
        self.assertIsNone(A.judge(rows, "Acme Widgets", 2010))
        self.assertIsNone(A.judge([self.row("Big Co", date="2001-05-01")] * 3, "Acme Widgets", 2012))

    def test_names_are_cleaned_and_must_be_distinctive(self):
        A = self.A
        self.assertEqual(A.clean_name("Acopia Networks, Inc."), "Acopia Networks")
        words = {"delta", "apple"}
        self.assertFalse(A.distinctive("Delta", words))
        self.assertTrue(A.distinctive("Acopia Networks", words))
        self.assertTrue(A.distinctive("Kryptiq", words))


class PipelineRollbackTests(unittest.TestCase):
    def test_a_shrunken_or_failed_refresh_keeps_the_last_good_data(self):
        import tempfile
        from pathlib import Path
        from vcgraph import locks, pipeline
        tmp = Path(tempfile.mkdtemp())
        saved = (pipeline.RAW_DIR, pipeline.BACKUP, pipeline.STATE, locks.LOCKS)
        pipeline.RAW_DIR, pipeline.BACKUP, pipeline.STATE, locks.LOCKS = tmp / "raw", tmp / "bk", tmp / "st.json", tmp / "locks"
        try:
            raw = tmp / "raw" / "fake"
            raw.mkdir(parents=True)
            (raw / "rows.txt").write_text("a\nb\nc\nd\ne\n")

            class Fake:
                rows = "a\nb\n"
                fail = False

                @staticmethod
                def fetch(refresh=False):
                    if Fake.fail:
                        (raw / "rows.txt").unlink()
                        raise OSError("site down")
                    (raw / "rows.txt").write_text(Fake.rows)

                @staticmethod
                def parse():
                    return {"company": len((raw / "rows.txt").read_text().split())}

            run = pipeline.Run()
            run.state = {"fetched": {}, "counts": {"fake": 5}}
            with self.assertRaises(RuntimeError):
                pipeline.update_source(run, "fake", Fake, True)   # 2 records after 5: rolled back
            self.assertEqual((raw / "rows.txt").read_text(), "a\nb\nc\nd\ne\n")
            Fake.fail = True
            with self.assertRaises(RuntimeError):
                pipeline.update_source(run, "fake", Fake, True)   # the fetch broke: rolled back
            self.assertEqual((raw / "rows.txt").read_text(), "a\nb\nc\nd\ne\n")
            Fake.fail, Fake.rows = False, "a\nb\nc\nd\ne\nf\n"
            self.assertEqual(pipeline.update_source(run, "fake", Fake, True), "6 records")
            self.assertEqual(run.state["counts"]["fake"], 6)
            self.assertEqual(run.kept, ["fake", "fake"])
        finally:
            pipeline.RAW_DIR, pipeline.BACKUP, pipeline.STATE, locks.LOCKS = saved


class SecQueryTests(unittest.TestCase):
    def test_query_names_drop_what_edgar_refuses(self):
        from vcgraph.connectors.sec_acquisitions import query_name
        self.assertEqual(query_name("Related Content Database (RCDb)"), "Related Content Database")
        self.assertEqual(query_name("AT&T Wireless"), "AT&T Wireless")


class ReleaseCopyTests(unittest.TestCase):
    def test_release_leaves_out_sources_that_forbid_redistribution(self):
        import sqlite3, tempfile
        from pathlib import Path
        from unittest import mock
        from vcgraph import locks, pipeline
        with tempfile.TemporaryDirectory() as t:
            src, dest = Path(t) / "g.sqlite", Path(t) / "r.sqlite"
            db = sqlite3.connect(src)
            db.executescript("""
            CREATE TABLE source (id TEXT PRIMARY KEY, name TEXT, url TEXT, license TEXT, as_of TEXT, firms INT, companies INT, investments INT, outcomes INT, funds INT);
            CREATE TABLE firm (id TEXT PRIMARY KEY, name TEXT, type TEXT, country TEXT, city TEXT, website TEXT, founded INT, aum_usd REAL, sources TEXT);
            CREATE TABLE firm_ref (firm_id TEXT, source TEXT, key TEXT, name TEXT, scheme TEXT, value TEXT);
            CREATE TABLE company (id TEXT PRIMARY KEY, name TEXT, domain TEXT, country TEXT, city TEXT, category TEXT, founded INT, funding_total_usd REAL, sources TEXT);
            CREATE TABLE company_ref (company_id TEXT, source TEXT, key TEXT, scheme TEXT, value TEXT);
            CREATE TABLE investment (firm_id TEXT, company_id TEXT, source TEXT, date TEXT, round_type TEXT, round_code TEXT, round_amount_usd REAL, round_key TEXT, lead INT);
            CREATE TABLE outcome (company_id TEXT, source TEXT, status TEXT, basis TEXT, as_of TEXT, date TEXT, detail TEXT, url TEXT);
            CREATE TABLE company_status (company_id TEXT PRIMARY KEY, status TEXT, basis TEXT, as_of TEXT, date TEXT, source TEXT, reported_status TEXT);
            CREATE TABLE fund (id TEXT PRIMARY KEY, firm_id TEXT, name TEXT, vintage INT, size_usd REAL, fund_type TEXT, source TEXT, sources TEXT);
            CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);
            INSERT INTO source (id) VALUES ('crunchbase2013'), ('wikidata');
            INSERT INTO firm VALUES ('f1','Kept','vc',NULL,NULL,NULL,NULL,NULL,'crunchbase2013,wikidata'), ('f2','Only CB13','vc',NULL,NULL,NULL,NULL,NULL,'crunchbase2013');
            INSERT INTO firm_ref VALUES ('f1','wikidata','q1','Kept','wikidata','Q1'), ('f1','crunchbase2013','c1','Kept',NULL,NULL), ('f2','crunchbase2013','c2','Only CB13',NULL,NULL);
            INSERT INTO company VALUES ('c1','Kept Co',NULL,NULL,NULL,NULL,NULL,NULL,'wikidata'), ('c2','CB13 Co',NULL,NULL,NULL,NULL,NULL,NULL,'crunchbase2013');
            INSERT INTO company_ref VALUES ('c1','wikidata','k','domain','kept.com'), ('c2','crunchbase2013','k2',NULL,NULL);
            INSERT INTO investment (firm_id, company_id, source) VALUES ('f1','c1','wikidata'), ('f2','c2','crunchbase2013');
            INSERT INTO fund VALUES ('u1', NULL, 'Some Fund LP', 2020, NULL, 'venture', 'sec_form_d', 'sec_form_d');
            INSERT INTO outcome VALUES ('c1','crunchbase2013','closed','reported','2013-12-01',NULL,NULL,NULL);
            INSERT INTO company_status VALUES ('c1','closed','reported','2013-12-01',NULL,'crunchbase2013','closed');
            """)
            db.commit(); db.close()
            with mock.patch.object(locks, "LOCKS", Path(t) / "locks"):
                pipeline.release_copy(dest, src)
            r = sqlite3.connect(dest)
            self.assertEqual([x for x, in r.execute("SELECT id FROM firm")], ["f1"])
            self.assertEqual([x for x, in r.execute("SELECT id FROM company")], ["c1"])
            self.assertEqual(r.execute("SELECT sources FROM firm").fetchone()[0], "wikidata")
            self.assertEqual(r.execute("SELECT COUNT(*) FROM investment WHERE source='crunchbase2013'").fetchone()[0], 0)
            self.assertEqual([x for x, in r.execute("SELECT id FROM source")], ["wikidata"])
            # a status resting only on a left-out source goes with it
            self.assertEqual(r.execute("SELECT COUNT(*) FROM company_status").fetchone()[0], 0)
