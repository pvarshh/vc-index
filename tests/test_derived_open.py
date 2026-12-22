"""The derived connectors (website and DNS checks, SEC acquisitions, the portfolio
crawl) stage nothing that only a restricted source gives: their records are
treated as open by resolve, so a copied domain, name or firm seed would launder
a restricted record into the release."""

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from vcgraph.connectors import dns_liveness, portfolios, sec_acquisitions, websites  # noqa: E402

STAGED = {
    "crunchbase2013": {"company": [{"key": "a", "name": "MoBank", "domain": "mobank.com"},
                                   {"key": "b", "name": "Shared Co", "domain": "shared.com"}],
                       "firm": [{"key": "f1", "name": "Hidden Capital", "website": "https://hidden.vc",
                                 "country": "NLD", "ids": {"crunchbase": "/organization/hidden"}},
                                {"key": "f2", "name": "Both Ventures (2013 name)", "website": "https://both.vc"}],
                       "investment": []},
    "crunchbase2015": {"company": [{"key": "b", "name": "Shared Co", "domain": "shared.com"},
                                   {"key": "c", "name": "Open Co", "domain": "open.com"}],
                       "firm": [{"key": "f2", "name": "Both Ventures", "website": "https://both.vc",
                                 "country": "USA"}],
                       "investment": []},
    "websites": {"company": [{"key": "mobank.com", "name": "mobank.com", "domain": "mobank.com"}],
                 "firm": [], "investment": []},
}


def staged():
    return list(STAGED)


def read(src, kind):
    return iter(STAGED.get(src, {}).get(kind, []))


class Writer:
    def __init__(self, *_a, **_k):
        self.recs, self.counts = [], {}

    def __enter__(self):
        Writer.last = self
        return self

    def __exit__(self, *a):
        return False

    def write(self, rec):
        self.recs.append(rec)


def patched(module):
    return [mock.patch.object(module, "staged_sources", staged), mock.patch.object(module, "read_staging", read)]


class Patched(unittest.TestCase):
    module = None

    def setUp(self):
        for p in patched(self.module):
            p.start()
            self.addCleanup(p.stop)


class WebsiteCheckTests(Patched):
    module = websites

    def test_domains_come_only_from_open_sources(self):
        self.assertEqual(set(websites._domains()), {"shared.com", "open.com"})

    def test_an_old_result_for_a_restricted_domain_stages_nothing(self):
        tmp = Path(tempfile.mkdtemp()) / "results.json"
        tmp.write_text(json.dumps({"mobank.com": {"v": "dead", "why": "dns", "checked": "2026-12-01", "ev": ""},
                                   "open.com": {"v": "dead", "why": "dns", "checked": "2026-12-01", "ev": ""}}))
        with mock.patch.object(websites, "_RESULTS", tmp), mock.patch.object(websites, "StagingWriter", Writer), \
                mock.patch.object(websites, "judge", lambda d, r, n: r):
            websites.parse()
        self.assertEqual({r.get("key") or r.get("company_key") for r in Writer.last.recs}, {"open.com"})

    def test_a_dead_site_whose_domain_takes_mail_is_no_death(self):
        tmp = Path(tempfile.mkdtemp()) / "results.json"
        tmp.write_text(json.dumps({
            "open.com": {"v": "dead", "why": "unreachable", "checked": "2026-12-01", "ev": "", "mail": "yes"},
            "shared.com": {"v": "dead", "why": "parked", "checked": "2026-12-01", "ev": "", "mail": "no"}}))
        with mock.patch.object(websites, "_RESULTS", tmp), mock.patch.object(websites, "StagingWriter", Writer), \
                mock.patch.object(websites, "judge", lambda d, r, n: r):
            websites.parse()
        self.assertEqual({r.get("company_key") for r in Writer.last.recs if r["kind"] == "outcome"}, {"shared.com"})

    def test_quotes_lose_contact_details(self):
        self.assertNotIn("426", websites.scrub("Main Line: +1 [973] 426.9229 | write to jo@acme.com"))
        self.assertNotIn("jo@", websites.scrub("write to jo@acme.com"))


class DnsCheckTests(Patched):
    module = dns_liveness

    def test_domains_come_only_from_open_sources(self):
        self.assertEqual(dns_liveness._domains(), {"shared.com", "open.com"})

    def test_an_old_result_for_a_restricted_domain_stages_nothing(self):
        tmp = Path(tempfile.mkdtemp()) / "results.json"
        tmp.write_text(json.dumps({"mobank.com": {"status": "gone", "checked": "2026-12-01"},
                                   "open.com": {"status": "gone", "checked": "2026-12-01"}}))
        with mock.patch.object(dns_liveness, "_RESULTS", tmp), \
                mock.patch.object(dns_liveness, "StagingWriter", Writer):
            dns_liveness.parse()
        self.assertEqual({r.get("key") or r.get("company_key") for r in Writer.last.recs}, {"open.com"})

    def test_domains_are_read_as_the_matcher_reads_them(self):
        extra = {"yc": {"company": [{"key": "e", "name": "Entangl", "domain": "entangl.com,"},
                                    {"key": "l", "name": "Links", "domain": "linktr.ee"}]}}
        with mock.patch.dict(STAGED, extra):
            self.assertEqual(dns_liveness._domains(), {"shared.com", "open.com", "entangl.com"})
            with mock.patch.object(websites, "staged_sources", staged), \
                    mock.patch.object(websites, "read_staging", read):
                self.assertEqual(websites._domains()["entangl.com"], "Entangl")

    def test_a_name_with_no_address_but_working_mail_is_no_death(self):
        tmp = Path(tempfile.mkdtemp()) / "results.json"
        tmp.write_text(json.dumps({"open.com": {"status": "gone", "checked": "2026-12-01", "mail": "yes"},
                                   "shared.com": {"status": "gone", "checked": "2026-12-01", "mail": "no"}}))
        with mock.patch.object(dns_liveness, "_RESULTS", tmp), \
                mock.patch.object(dns_liveness, "StagingWriter", Writer):
            dns_liveness.parse()
        self.assertEqual({r.get("company_key") for r in Writer.last.recs if r["kind"] == "outcome"}, {"shared.com"})

    def test_mail_exchanges_are_read_from_the_answer(self):
        import struct
        from vcgraph import dnscheck
        q = b"\x04acme\x03com\x00" + struct.pack(">HH", 15, 1)
        rr = lambda rdata: b"\xc0\x0c" + struct.pack(">HHIH", 15, 1, 300, len(rdata)) + rdata
        google = struct.pack(">H", 1) + b"\x05aspmx\x01l\x06google\xc0\x11"  # ...com via a pointer
        null = struct.pack(">H", 0) + b"\x00"
        msg = struct.pack(">HHHHHH", 7, 0x8180, 1, 2, 0, 0) + q + rr(google) + rr(null)
        self.assertEqual(dnscheck._exchanges(msg), (0, ["aspmx.l.google.com", ""]))


class PortfolioSeedTests(Patched):
    module = portfolios

    def test_seeds_copy_only_open_records(self):
        with mock.patch.object(portfolios, "SEEDS_PATH", Path(tempfile.mkdtemp()) / "none.json"):
            seeds = portfolios.seeds()
            self.assertEqual(set(seeds), {"both.vc"})
            self.assertEqual(seeds["both.vc"]["firm"], "Both Ventures")
            self.assertEqual(seeds["both.vc"]["country"], "USA")
            self.assertEqual(portfolios.restricted_seeds(seeds), {"hidden.vc"})

    def test_known_domains_come_only_from_open_sources(self):
        STAGED["crunchbase2013"]["company"][0]["founded"] = 2011
        try:
            venture, incumbent, founded = portfolios.known_domains()
        finally:
            del STAGED["crunchbase2013"]["company"][0]["founded"]
        self.assertNotIn("mobank.com", founded)


class SecAcquisitionTests(Patched):
    module = sec_acquisitions

    def graph(self):
        path = Path(tempfile.mkdtemp()) / "g.sqlite"
        db = sqlite3.connect(path)
        db.executescript("""
            CREATE TABLE company (id TEXT, name TEXT, domain TEXT, founded INT);
            CREATE TABLE company_status (company_id TEXT, status TEXT);
            CREATE TABLE investment (firm_id TEXT, company_id TEXT, source TEXT, date TEXT, round_key TEXT);
            CREATE TABLE company_open (id TEXT, name TEXT, domain TEXT, founded INT);
            CREATE TABLE status_open (company_id TEXT, status TEXT);
            CREATE TABLE release_drop (kind TEXT, id TEXT);
            -- a 2013-only name and founding year over an open domain
            INSERT INTO company VALUES ('c1', 'Zebulon Robotics', 'zebulon.io', 2009);
            INSERT INTO company_open VALUES ('c1', 'Zebulon Labs', 'zebulon.io', NULL);
            INSERT INTO company_status VALUES ('c1', 'presumed_closed');
            INSERT INTO investment VALUES ('f1', 'c1', 'crunchbase2013', '2009-01-01', 'r:1');
            INSERT INTO investment VALUES ('f2', 'c1', 'crunchbase2015', '2014-01-01', 'cb:a');
            -- known only to a restricted source
            INSERT INTO company VALUES ('c2', 'Quixotic Gadgets', 'quixotic.com', NULL);
            INSERT INTO company_status VALUES ('c2', 'presumed_closed');
            INSERT INTO investment VALUES ('f1', 'c2', 'crunchbase2013', '2010-01-01', 'r:2');
            INSERT INTO release_drop VALUES ('company', 'c2');
            -- presumed closed only by restricted records; the open ones say nothing of it
            INSERT INTO company VALUES ('c3', 'Xylophone Health', 'xylo.com', NULL);
            INSERT INTO company_status VALUES ('c3', 'presumed_closed');
            INSERT INTO status_open VALUES ('c3', 'operating');
            INSERT INTO investment VALUES ('f2', 'c3', 'crunchbase2015', '2012-01-01', 'cb:b');
        """)
        db.commit()
        db.close()
        return path

    def test_candidates_are_read_from_the_open_view(self):
        (c,) = sec_acquisitions.candidates(self.graph())
        self.assertEqual((c["id"], c["name"], c["domain"], c["first"]), ("c1", "Zebulon Labs", "zebulon.io", 2014))

    def test_a_search_under_a_restricted_name_or_domain_stages_nothing(self):
        tmp = Path(tempfile.mkdtemp()) / "results.json"
        hit = {"checked": "2026-12-01", "rows": [["1"]]}
        tmp.write_text(json.dumps({
            "mobank.com": {**hit, "name": "MoBank", "domain": "mobank.com"},      # restricted domain
            "name:mobank": {**hit, "name": "MoBank", "domain": None},             # restricted name
            "shared.com": {**hit, "name": "Shared Co Old Name", "domain": "shared.com"},
            "open.com": {**hit, "name": "Open Co", "domain": "open.com"}}))
        found = {"acquirer": "Big Co", "cik": "1", "form": "8-K", "date": "2016-01-01", "adsh": ""}
        with mock.patch.object(sec_acquisitions, "_RESULTS", tmp), \
                mock.patch.object(sec_acquisitions, "StagingWriter", Writer), \
                mock.patch.object(sec_acquisitions, "_founded", dict), \
                mock.patch.object(sec_acquisitions, "_first_round", dict), \
                mock.patch.object(sec_acquisitions, "judge", lambda *a: found):
            sec_acquisitions.parse()
        companies = {r["key"]: r["name"] for r in Writer.last.recs if r["kind"] == "company"}
        # an open domain under a name no open source gives is staged under the open name
        self.assertEqual(companies, {"shared.com": "Shared", "open.com": "Open Co"})  # names cleaned as searched


if __name__ == "__main__":
    unittest.main()
