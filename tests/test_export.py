"""The site export on a small synthetic graph: each firm's failure lists hold
exactly the deaths its counts count, and a named death shows only what the
redistributable sources say about the deal."""

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vcgraph.resolve import SCHEMA  # noqa: E402
from vcindex import export  # noqa: E402

FIRMS = 30
PER_FIRM = 20


def _graph(path: Path) -> None:
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    inv, outs, status = [], [], []
    for k in range(FIRMS):
        fid = f"f{k:02d}"
        db.execute("INSERT INTO firm (id, name, type, sources) VALUES (?, ?, 'vc', 'crunchbase2015')",
                   (fid, f"Firm {k}"))
        for i in range(PER_FIRM):
            cid = f"c{k:02d}_{i:02d}"
            db.execute("INSERT INTO company (id, name, funding_total_usd) VALUES (?, ?, ?)",
                       (cid, f"Co {k} {i}", 1e6 * (i + 1)))
            inv.append((fid, cid, "crunchbase2015", f"{2010 + i % 8}-06-01", "seed", None, None))
            kind = (i + k) % 7
            if kind in (0, 1):    # reported closed
                outs.append((cid, "crunchbase2015", "closed", "reported", "2015-12-04", None))
                status.append((cid, "closed", "reported", "crunchbase2015", "closed"))
            elif kind == 2:       # reported closed, but its site is live today
                outs.append((cid, "crunchbase2015", "closed", "reported", "2015-12-04", None))
                outs.append((cid, "websites", "operating", "inferred", "2026-12-01", "website check: site is live"))
                status.append((cid, "closed", "reported", "crunchbase2015", "closed"))
            elif kind == 3:       # the domain is gone
                outs.append((cid, "crunchbase2015", "operating", "reported", "2015-12-04", None))
                outs.append((cid, "dns_liveness", "presumed_closed", "inferred", "2026-12-01", None))
                status.append((cid, "presumed_closed", "inferred", "dns_liveness", "operating"))
            else:
                outs.append((cid, "crunchbase2015", "operating", "reported", "2015-12-04", None))
                status.append((cid, "operating", "reported", "crunchbase2015", "operating"))
    # firm 0 also holds a dead company only a left-out source records, and an earlier
    # left-out round in one of its named dead companies
    db.execute("INSERT INTO company (id, name, funding_total_usd) VALUES ('c_hidden', 'Hidden Co', 5e6)")
    inv.append(("f00", "c_hidden", "crunchbase2013", "2011-01-01", "venture", "a", None))
    outs.append(("c_hidden", "crunchbase2013", "closed", "reported", "2013-12-12", None))
    status.append(("c_hidden", "closed", "reported", "crunchbase2013", "closed"))
    db.execute("INSERT INTO release_drop (kind, id) VALUES ('c', 'c_hidden')")
    inv.append(("f00", "c00_00", "crunchbase2013", "2005-03-01", "venture", "a", None))
    db.executemany("INSERT INTO investment (firm_id, company_id, source, date, round_type, round_code, round_key) "
                   "VALUES (?,?,?,?,?,?,?)", inv)
    db.executemany("INSERT INTO outcome (company_id, source, status, basis, as_of, detail) VALUES (?,?,?,?,?,?)",
                   outs)
    db.executemany("INSERT INTO company_status (company_id, status, basis, source, reported_status) "
                   "VALUES (?,?,?,?,?)", status)
    db.commit()
    db.close()


class ExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmp.name)
        _graph(tmp / "g.sqlite")
        root = export.ROOT
        export.ROOT = tmp  # no stored website-check results to judge
        try:
            export.build(db_path=tmp / "g.sqlite", out=tmp / "out" / "vcindex.json")
        finally:
            export.ROOT = root
        cls.doc = json.loads((tmp / "out" / "vcindex.json").read_text())
        cls.firm = {f["id"]: f for f in cls.doc["firms"]}
        assert not (tmp / "out" / "vcindex.json.part").exists()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_each_list_is_as_long_as_its_count(self):
        checked = 0
        for f in self.doc["firms"]:
            for p in (f, f.get("rec")):
                if not p:
                    continue
                self.assertEqual(sum(e[3] == 1 for e in p["dead"]), p["r"][0], f["name"])
                self.assertEqual(sum(e[4] == 1 for e in p["dead"]), p["b"][0], f["name"])
                checked += 1
        self.assertGreater(checked, FIRMS)

    def test_a_reported_death_with_a_live_site_is_listed_only_as_reported(self):
        f = self.firm["f00"]
        live = {i for i, c in enumerate(self.doc["companies"]) if c[0] in {f"Co 0 {i}" for i in range(2, 20, 7)}}
        flags = [(e[3], e[4]) for e in f["dead"] if e[0] in live]
        self.assertTrue(flags)
        self.assertTrue(all(fl == (1, 0) for fl in flags))

    def test_a_death_only_a_left_out_source_records_is_unnamed(self):
        f = self.firm["f00"]
        unnamed = [e for e in f["dead"] if e[0] < 0]
        self.assertEqual(len(unnamed), 1)
        self.assertEqual(unnamed[0][1], 2011)   # its year still counts in the death-years chart
        self.assertIsNone(unnamed[0][2])
        self.assertNotIn("Hidden Co", [c[0] for c in self.doc["companies"]])

    def test_a_named_death_is_dated_by_redistributable_sources_only(self):
        f = self.firm["f00"]
        row = next(i for i, c in enumerate(self.doc["companies"]) if c[0] == "Co 0 0")
        entry = next(e for e in f["dead"] if e[0] == row)
        self.assertEqual(entry[1], 2010)   # the crunchbase2015 round, not crunchbase2013's 2005 one
        self.assertEqual(entry[2], "seed")

    def test_the_funnel_reaches_every_expected_count(self):
        top = self.doc["funnel"][-1][0]
        for f in self.doc["firms"]:
            for p in (f, f.get("rec") or {}):
                for k in ("r", "b"):
                    if p.get(k) and p[k][1] is not None:
                        self.assertLessEqual(p[k][1], top)

    def test_both_periods_have_country_multipliers(self):
        meta = self.doc["meta"]
        self.assertIn("reported", meta["country_multipliers"])
        self.assertIn("reported", meta["recent_country_multipliers"])


if __name__ == "__main__":
    unittest.main()
