import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from vcgraph.connectors.sec_acquisitions import candidates  # noqa: E402


class AcquisitionFloorTests(unittest.TestCase):
    def test_floor_ignores_page_sightings_and_board_seats(self):
        path = Path(tempfile.mkdtemp()) / "g.sqlite"
        db = sqlite3.connect(path)
        db.executescript("""
            CREATE TABLE company (id TEXT, name TEXT, domain TEXT, founded INT);
            CREATE TABLE company_status (company_id TEXT, status TEXT);
            CREATE TABLE investment (firm_id TEXT, company_id TEXT, date TEXT, round_key TEXT);
            INSERT INTO company VALUES ('c1', 'Apprente Robotics', 'apprente.com', NULL);
            INSERT INTO company_status VALUES ('c1', 'presumed_closed');
            INSERT INTO investment VALUES ('f1', 'c1', '2025-01-01', 'listed:archived');
            INSERT INTO investment VALUES ('f2', 'c1', '2024-03-01', 'formd:board_name');
            INSERT INTO investment VALUES ('f3', 'c1', '2017-06-01', 'cb:series_a');
        """)
        db.commit()
        db.close()
        (c,) = candidates(path)
        self.assertEqual(c["first"], 2017)


if __name__ == "__main__":
    unittest.main()
