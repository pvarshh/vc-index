import unittest

from vcgraph.privacy import scrub


class ScrubTest(unittest.TestCase):
    def test_phones_go(self):
        for text in ["Main Line: +1 [973] 426.9229", "call 555-1234 now", "Tel: 0120-12-3456",
                     "+49 30/1234567", "file no. 415-555-1234", "0049-30-12345678", "01.23.45.67.89",
                     "phone (415) 555‑1234", "(415) 555-1234", "Contact us 866-896-6347", "CONTACT US 1-800-698-0299"]:
            self.assertIn("[phone]", scrub(text), text)

    def test_emails_go(self):
        for text in ["jane@acme.com", "jane at acme dot com", "jane[at]acme[dot]com", "jane (at) acme.com",
                     "jane＠acme.com", "jane%40acme.com", "jane&#64;acme.com", "jane @ acme . com", "webmaster@acre", "jane@localhost"]:
            self.assertEqual(scrub(text), "[email]", text)

    def test_numbers_that_are_not_contacts_stay(self):
        for text in ["File No. 021-123456", "€100.000.000 raised", "250 000 000 users", "in 2015 2016 2017",
                     "visit us at acme.com", "follow @acme on X", "Copyright 2014-2019 Acme", "CUSIP 682876105", "CIK 0001579091",
                     "updated 2026-12-10T08:00:00Z from 192.168.0.1", "$1,250,000,000", "Series B 2019 $25 000 000",
                     "ISBN 978-3-16-148410-0", "US$ 250 000 000", "Rs. 1 000 000"]:
            self.assertEqual(scrub(text), text, text)


if __name__ == "__main__":
    unittest.main()
