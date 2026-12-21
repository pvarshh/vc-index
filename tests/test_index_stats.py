"""The index's benchmark: which holdings count, how they are compared, how the
counts are calibrated."""

import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vcgraph.resolve import SCHEMA  # noqa: E402
from vcindex import index as ix  # noqa: E402
from vcindex.index import Holding, Rates, country_multipliers, fit_period, tracked_status  # noqa: E402


def _out(source, status, basis="reported", as_of="2020-01-01", date=None):
    return {"source": source, "status": status, "basis": basis, "as_of": as_of, "date": date}


class ClosureTests(unittest.TestCase):
    share = {"crunchbase": 0.09, "yc": 0.17, "wikidata": 0.23}

    def test_a_firm_page_closure_alone_is_no_death(self):
        s, rs = tracked_status([_out("pointnine", "closed")], self.share)
        self.assertEqual((s, rs), ("operating", None))

    def test_a_page_closure_with_a_dead_site_is_an_inferred_death(self):
        s, rs = tracked_status([_out("pointnine", "closed"),
                                _out("websites", "presumed_closed", "inferred", "2026-12-01")], self.share)
        self.assertEqual((s, rs), ("presumed_closed", None))

    def test_a_tracked_closure_counts(self):
        s, rs = tracked_status([_out("crunchbase2015", "closed"), _out("pointnine", "closed")], self.share)
        self.assertEqual((s, rs), ("closed", "closed"))

    def test_a_closure_read_on_the_companys_own_site_is_inferred(self):
        s, rs = tracked_status([_out("websites", "closed")], self.share)
        self.assertEqual((s, rs), ("presumed_closed", None))

    def test_curated_closure_with_a_tracked_exit_keeps_the_exit(self):
        s, rs = tracked_status([_out("curated", "closed", date="2019-01-01"),
                                _out("wikidata", "acquired", date="2021-01-01")], self.share)
        self.assertEqual((s, rs), ("acquired", "acquired"))


def _db() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.executescript(SCHEMA)
    db.executemany("INSERT INTO firm (id, name, type) VALUES (?, ?, 'vc')", [("f1", "F One"), ("f2", "F Two")])
    companies = [("c_klarna", "Klarna"), ("c_klarnag", "Klarna Group"), ("c_seat", "Seatco"),
                 ("c_both", "Bothco"), ("c_cur", "Collapsed"), ("c_cur2", "Collapsed Too"),
                 ("c_live", "Liveco"), ("c_moved", "Movedco"), ("c_aura", "Aura"), ("c_aurag", "Aura Group"),
                 ("c_old", "Oldco")]
    db.executemany("INSERT INTO company (id, name) VALUES (?, ?)", companies)
    inv = [
        ("f1", "c_klarna", "crunchbase2015", "2010-05-01", "venture", "a", None),
        ("f1", "c_klarnag", "sec_form_d", "2023-03-01", None, None, "formd:board_name"),
        ("f1", "c_seat", "sec_form_d", "2021-01-01", None, None, "formd:board"),
        ("f1", "c_both", "sec_form_d", "2021-01-01", None, None, "formd:board_adv"),
        ("f1", "c_both", "crunchbase2015", "2014-01-01", "venture", "seed", None),
        ("f2", "c_cur", "curated", None, None, None, None),
        ("f2", "c_cur2", "curated", None, None, None, None),
        ("f2", "c_cur2", "crunchbase2015", "2012-01-01", "venture", "a", None),
        ("f2", "c_live", "crunchbase2015", "2012-01-01", "venture", "a", None),
        ("f2", "c_moved", "crunchbase2015", "2012-01-01", "venture", "a", None),
        # on the firm's website today (not counted), and a counted board seat on its twin
        ("f1", "c_aura", "portfolios", None, None, None, "listed:now"),
        ("f1", "c_aurag", "sec_form_d", "2022-01-01", None, None, "formd:board"),
        # first dated by a source whose terms forbid passing it on
        ("f2", "c_old", "crunchbase2013", "2005-01-01", "venture", "a", None),
        ("f2", "c_old", "crunchbase2015", "2009-01-01", "seed", None, None),
    ]
    db.executemany("INSERT INTO investment (firm_id, company_id, source, date, round_type, round_code, round_key) "
                   "VALUES (?,?,?,?,?,?,?)", inv)
    db.executemany("INSERT INTO outcome (company_id, source, status, basis, as_of, detail) VALUES (?,?,?,?,?,?)", [
        ("c_live", "websites", "operating", "inferred", "2026-12-01", "website check: site is live"),
        ("c_moved", "websites", "operating", "inferred", "2026-12-01", "website check: redirects to squat.example"),
    ])
    return db


class HoldingTests(unittest.TestCase):
    def setUp(self):
        self.hs = ix.load_holdings(_db())
        self.by = {(f, h.company_id): h for f, hs in self.hs.items() for h in hs}

    def test_curated_investments_are_not_holdings(self):
        self.assertNotIn(("f2", "c_cur"), self.by)
        self.assertIn(("f2", "c_cur2"), self.by)  # still held through another record

    def test_board_seat_only_holding_has_its_own_stratum(self):
        seat = self.by[("f1", "c_seat")]
        self.assertTrue(seat.board)
        self.assertTrue(ix.stratum(seat, "broad").endswith("+board"))
        both = self.by[("f1", "c_both")]
        self.assertFalse(both.board)  # a dated round confirms it
        self.assertEqual(both.year, 2014)

    def test_board_seat_on_a_reregistered_twin_is_dropped(self):
        self.assertIn(("f1", "c_klarna"), self.by)
        self.assertNotIn(("f1", "c_klarnag"), self.by)

    def test_a_counted_twin_is_kept_over_one_only_on_todays_page(self):
        self.assertTrue(self.by[("f1", "c_aurag")].counted)
        self.assertFalse(self.by[("f1", "c_aura")].counted)

    def test_open_first_round(self):
        h = self.by[("f2", "c_old")]
        self.assertEqual((h.year, h.open_year, h.open_stage), (2005, 2009, "seed"))
        self.assertEqual(self.by[("f2", "c_live")].open_year, 2012)

    def test_a_redirect_is_not_a_live_site(self):
        self.assertTrue(self.by[("f2", "c_live")].site_live)
        self.assertFalse(self.by[("f2", "c_moved")].site_live)
        self.assertTrue(self.by[("f2", "c_moved")].checkable)

    def test_core_name(self):
        self.assertEqual(ix.core_name("Checkr Group, Inc."), ix.core_name("Checkr"))
        self.assertNotEqual(ix.core_name("Checkr"), ix.core_name("Checkout"))


def _h(cid, dead, country="USA", tracker="crunchbase", year=2018, stage="seed"):
    return Holding(cid, year, stage, "closed" if dead else "operating", "closed" if dead else None,
                   country, tracker)


class BenchmarkTests(unittest.TestCase):
    def test_each_firm_is_left_out_of_its_own_benchmark(self):
        a = [_h(f"a{i}", True) for i in range(10)]
        b = [_h(f"b{i}", False) for i in range(10)]
        died = lambda h: ix._died(h, "reported")
        r = Rates(a + b, died, "reported")
        self.assertAlmostEqual(r.rate(a[0]), 0.5, places=6)
        self.assertAlmostEqual(r.rate(a[0], r.counts(a)), 0.0, places=6)  # only B's holdings are left
        self.assertAlmostEqual(r.rate(b[0], r.counts(b)), 1.0, places=6)

    def test_unknown_country_gets_the_average_multiplier(self):
        died = lambda h: ix._died(h, "reported")
        hs = ([_h(f"u{i}", i % 2 == 0, "USA") for i in range(400)]
              + [_h(f"g{i}", i % 5 == 0, "GBR") for i in range(400)]
              + [_h(f"x{i}", True, None) for i in range(400)])
        rates = Rates(hs, died, "reported")
        m = country_multipliers(hs, died, rates.rate, "reported")
        known = [b for b in ("USA", "GBR")]
        e = {b: sum(rates.rate(h) for h in hs if h.country == b) for b in known}
        avg = sum(e[b] * m[b] for b in known) / sum(e.values())
        self.assertAlmostEqual(m["unknown"], avg, places=9)
        self.assertLess(m["unknown"], 1.0)  # the unknown-country deaths are not excused

    def test_counts_are_calibrated_and_like_firms_are_indistinct(self):
        firms = {f"f{k}": [_h(f"{k}-{i}", i % 3 == 0, year=2016 + i % 5) for i in range(30)] for k in range(40)}
        fit = fit_period(firms, {f: "vc" for f in firms})
        self.assertTrue(fit["indistinct"]["reported"])
        rates, mult, scale = fit["fitted"]["reported"]
        o = sum(m["reported"]["o"] for m in fit["firms"].values())
        e = sum(min(0.999, rates.rate(h) * mult[mult["_bucket"](h)]) * scale for hs in firms.values() for h in hs)
        self.assertAlmostEqual(o, e, places=6)

    def test_different_firms_are_told_apart(self):
        firms = {f"f{k}": [_h(f"{k}-{i}", i < (3 if k % 2 else 24), year=2016 + i % 5) for i in range(30)]
                 for k in range(40)}
        fit = fit_period(firms, {f: "vc" for f in firms})
        self.assertFalse(fit["indistinct"]["reported"])
        worse = fit["firms"]["f0"]["reported"]["mean"]
        better = fit["firms"]["f1"]["reported"]["mean"]
        self.assertGreater(worse, 1.0)
        self.assertLess(better, 1.0)

    def test_a_firm_that_is_most_of_its_group_has_no_peers(self):
        firms = {f"f{k}": [_h(f"{k}-{i}", i % 3 == 0, tracker="crunchbase") for i in range(30)] for k in range(20)}
        firms["yc"] = [_h(f"yc-{i}", i % 2 == 0, tracker="yc") for i in range(300)]
        firms["seed"] = [_h(f"yc-{i}", False, tracker="yc") for i in range(40)]
        fit = fit_period(firms, {f: "vc" for f in firms})
        self.assertTrue(fit["firms"]["yc"]["selfbench"])
        self.assertFalse(fit["firms"]["seed"]["selfbench"])
        self.assertFalse(fit["firms"]["f0"]["selfbench"])
        self.assertEqual(fit["fit_pool"], 21)  # the yc firm stays out of the prior's fit


if __name__ == "__main__":
    unittest.main()


class StatusRedoTests(unittest.TestCase):
    def test_a_redirect_does_not_outweigh_a_dead_domain_when_a_closure_is_set_aside(self):
        db = sqlite3.connect(":memory:")
        db.executescript(SCHEMA)
        db.execute("INSERT INTO company (id, name) VALUES ('c_x', 'Xco')")
        db.execute("INSERT INTO company_status (company_id, status, reported_status) VALUES ('c_x', 'closed', 'closed')")
        db.executemany("INSERT INTO outcome (company_id, source, status, basis, as_of, date, detail) "
                       "VALUES (?,?,?,?,?,?,?)", [
                           ("c_x", "curated", "closed", "reported", "2019", "2019", None),
                           ("c_x", "dns_liveness", "presumed_closed", "inferred", "2026-12-01", None, None),
                           ("c_x", "websites", "operating", "inferred", "2026-12-01", None,
                            "website check: redirects to buyer.example")])
        db.execute("INSERT INTO investment (firm_id, company_id, source, date, round_type) "
                   "VALUES ('f', 'c_x', 'crunchbase2015', '2012-01-01', 'seed')")
        self.assertEqual(ix._statuses(db, {"crunchbase": 0.1})["c_x"], ("presumed_closed", None))
