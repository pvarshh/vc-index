"""Website verdicts, checked offline: DNS and HTTP are replaced with fixtures."""
import json
import unittest
from unittest import mock

from vcgraph.connectors import portfolios, websites


def run(pages: dict[str, tuple[int, str, str]], dns: str = "ok", name: str | None = None) -> dict:
    """pages: URL -> (status, final URL, body). Unknown URLs get no answer."""
    with mock.patch.object(websites, "_dns", return_value=dns), \
         mock.patch.object(websites, "_robots_ok", return_value=True), \
         mock.patch.object(websites, "_get", side_effect=lambda u, timeout=None: pages.get(u, (0, u, ""))):
        return websites.check("example-startup.com", name)


HOME = "https://example-startup.com/"


class VerdictTests(unittest.TestCase):
    def test_an_error_page_is_no_live_site(self):
        body = "<html><head><title>{}</title></head><body>" + "Example Startup builds things. " * 20 + "</body></html>"
        r = run({HOME: (402, HOME, body.format("Payment required"))}, name="Example Startup")
        self.assertEqual((r["v"], r["why"]), ("dead", "placeholder"))  # an unpaid host's page
        r = run({HOME: (400, HOME, body.format("Example Startup"))}, name="Example Startup")
        self.assertEqual((r["v"], r["why"]), ("unknown", "error"))
        r = run({HOME: (200, HOME, body.format("Deployment Paused"))}, name="Example Startup")
        self.assertEqual((r["v"], r["why"]), ("dead", "placeholder"))

    def test_domain_that_no_longer_resolves_is_dead(self):
        self.assertEqual(run({}, dns="gone")["why"], "dns")

    def test_dns_that_gives_no_answer_is_no_verdict(self):
        r = run({}, dns="error")
        self.assertEqual((r["v"], r["why"]), ("unknown", "dnserror"))

    def test_name_our_resolver_cannot_look_up_is_not_unreachable(self):
        # DNS servers know the name but the local resolver fails it: not "nothing answered"
        r = run({u: (-1, u, "") for u in (HOME, "http://example-startup.com/", "https://www.example-startup.com/")})
        self.assertEqual((r["v"], r["why"]), ("unknown", "dnserror"))

    def test_server_that_never_answers_is_unreachable(self):
        self.assertEqual(run({})["v"], "unreachable")

    def test_parking_lander_redirect_is_parked(self):
        body = '<script>window.onload=function(){window.location.href="/lander"}</script>'
        self.assertEqual(run({HOME: (200, HOME, body)})["why"], "parked")

    def test_frame_around_a_registrar_is_parked(self):
        body = '<frameset><frame name="TopFrame" src="http://www.whois.com"></frameset>'
        self.assertEqual(run({HOME: (200, HOME, body)})["why"], "parked")

    def test_cloudflare_origin_gone_is_dead(self):
        body = "<title>DNS resolution error | example-startup.com | Cloudflare</title>"
        r = run({HOME: (530, HOME, body)})
        self.assertEqual((r["v"], r["why"]), ("dead", "placeholder"))

    def test_bot_challenge_gets_no_verdict(self):
        body = "<title>Attention Required! | Cloudflare</title>"
        self.assertEqual(run({HOME: (403, HOME, body)})["v"], "unknown")

    def test_live_site_naming_the_company_is_alive(self):
        body = "<title>Example Startup | Payments for plumbers</title>" + "<p>We help plumbers get paid.</p>" * 20
        self.assertEqual(run({HOME: (200, HOME, body)}, name="Example Startup")["v"], "alive")

    def test_site_that_no_longer_mentions_the_company_is_repurposed(self):
        body = "<title>Best online casinos 2026</title>" + "<p>Bonus offers and free spins every day.</p>" * 20
        self.assertEqual(run({HOME: (200, HOME, body)}, name="Example Startup")["v"], "repurposed")

    def test_non_latin_site_is_not_judged_by_spelling(self):
        body = "<title>115科技官网</title>" + "<p>欢迎来到我们的网站，这里有很多产品和服务。</p>" * 20
        self.assertEqual(run({HOME: (200, HOME, body)}, name="Totally Different Name")["v"], "alive")

    def test_sales_phrases_on_a_real_site_are_not_parking(self):
        body = ("<title>Example Startup | Coding bootcamp</title><p>Inquire now about enterprise plans.</p>"
                + "<p>Example Startup trains engineers for real jobs.</p>" * 40)
        self.assertEqual(run({HOME: (200, HOME, body)}, name="Example Startup")["v"], "alive")

    def test_for_sale_page_is_parked(self):
        body = "<title>example-startup.com</title><p>This domain is for sale. Make an offer.</p>"
        self.assertEqual(run({HOME: (200, HOME, body)})["why"], "parked")

    def test_blank_page_is_not_alive(self):
        self.assertEqual(run({HOME: (200, HOME, "<html><body></body></html>")})["v"], "unreachable")

    def test_server_that_takes_the_connection_and_stalls_is_not_unreachable(self):
        # Swatch Group's server takes the connection, then never answers this client
        urls = (HOME, "http://example-startup.com/", "https://www.example-startup.com/", "http://www.example-startup.com/")
        r = run({u: (-2, u, "") for u in urls})
        self.assertEqual((r["v"], r["why"]), ("unknown", "silent"))
        # one address with no server and one that drops the connection: no site here
        r = run({"http://example-startup.com/": (-2, "http://example-startup.com/", "")})
        self.assertEqual((r["v"], r["why"]), ("unreachable", "no answer"))

    def test_a_forward_to_another_site_that_fails_is_a_move(self):
        class Opener:
            def __init__(self, *handlers):
                self.hops = handlers[-1]

            def open(self, req, timeout=None):
                self.hops.hops.append("https://www.radancy.com/")
                raise websites.urllib.error.URLError(TimeoutError("timed out"))
        with mock.patch.object(websites.urllib.request, "build_opener", Opener):
            self.assertEqual(websites._get("https://brazen.com/"), (301, "https://www.radancy.com/", ""))


class TwoDayTests(unittest.TestCase):
    """No server counts as dead only on two days, and after a quiet look agrees: the
    same night's second try isn't independent (a big crawl drops live sites)."""

    def night(self, before: dict, answers: dict, listening: set) -> dict:
        import tempfile
        from pathlib import Path
        tmp = Path(tempfile.mkdtemp())
        (tmp / "results.json").write_text(json.dumps(before))
        none = {"v": "unreachable", "why": "no answer", "ev": "nothing answered on http or https"}

        def check(d, name=None):
            return {"checked": websites.time.strftime("%Y-%m-%d"), **answers.get(d, none)}
        with mock.patch.object(websites, "_RAW", tmp), mock.patch.object(websites, "_RESULTS", tmp / "results.json"), \
             mock.patch.object(websites, "_dns", return_value="gone"), \
             mock.patch.object(websites, "_domains", return_value={d: None for d in (
                 "new.com", "old.com", "shy.com", "back.com", "unsure.com")}), \
             mock.patch.object(websites, "_safe_check", side_effect=check), \
             mock.patch.object(websites, "_listening", side_effect=lambda d: None if d == "unsure.com" else d in listening), \
             mock.patch.object(websites, "_online", return_value=True), \
             mock.patch("builtins.print"):
            websites.fetch()
        return json.loads((tmp / "results.json").read_text())

    def test_first_night_without_a_server_is_not_dead(self):
        r = self.night({}, {}, set())
        self.assertEqual(r["new.com"]["v"], "unreachable")

    def test_second_day_without_a_server_is_dead(self):
        before = {d: {"checked": "2026-01-01", "v": "unreachable", "why": "no answer"}
                  for d in ("old.com", "shy.com", "back.com", "unsure.com")}
        r = self.night(before, {"back.com": {"v": "alive"}, "shy.com": {"v": "unknown", "why": "silent"}}, {"shy.com"})
        self.assertEqual((r["old.com"]["v"], r["old.com"]["why"]), ("dead", "unreachable"))
        self.assertIn("2026-01-01", r["old.com"]["ev"])
        # a server that takes connections but sends no page isn't called dead
        self.assertEqual((r["shy.com"]["v"], r["shy.com"]["why"]), ("unknown", "silent"))
        self.assertEqual(r["back.com"]["v"], "alive")
        self.assertEqual(r["new.com"]["v"], "unreachable")
        # our resolver failing the name is no death: the site waits for another night
        self.assertEqual((r["unsure.com"]["v"], r["unsure.com"]["since"]), ("unreachable", "2026-01-01"))

    def test_quiet_look_stops_when_the_machine_goes_offline(self):
        before = {"old.com": {"checked": "2026-01-01", "v": "unreachable", "why": "no answer"}}
        import tempfile
        from pathlib import Path
        tmp = Path(tempfile.mkdtemp())
        (tmp / "results.json").write_text(json.dumps(before))
        none = {"v": "unreachable", "why": "no answer", "ev": "nothing answered on http or https"}
        with mock.patch.object(websites, "_RAW", tmp), mock.patch.object(websites, "_RESULTS", tmp / "results.json"), \
             mock.patch.object(websites, "_dns", return_value="gone"), \
             mock.patch.object(websites, "_domains", return_value={"old.com": None}), \
             mock.patch.object(websites, "_safe_check", side_effect=lambda d, n=None: {
                 "checked": websites.time.strftime("%Y-%m-%d"), **none}), \
             mock.patch.object(websites, "_listening", return_value=False), \
             mock.patch.object(websites, "_online", return_value=False), mock.patch("builtins.print"):
            websites.fetch()
        r = json.loads((tmp / "results.json").read_text())
        self.assertEqual(r["old.com"]["v"], "unreachable")


class TwiceFailedTests(unittest.TestCase):
    def test_no_server_twice_is_dead(self):
        r = websites._twice({"v": "unreachable", "why": "no answer", "ev": "nothing answered on http or https"}, "twice")
        self.assertEqual((r["v"], r["why"]), ("dead", "unreachable"))

    def test_error_or_blank_page_twice_is_unknown(self):
        for why in ("http 404", "http 521", "empty"):
            r = websites._twice({"v": "unreachable", "why": why, "ev": "x"}, "twice")
            self.assertEqual(r["v"], "unknown")


class PortfolioNameTests(unittest.TestCase):
    def test_exit_labels_in_cards_and_section_headings(self):
        html = ('<h2>Portfolio</h2><a href="https://acme.com"><img alt="Acme"><span>Acquired by Google</span></a>'
                '<a href="https://beta.io"><h3>Beta</h3></a>'
                '<h2>IPOs</h2><a href="https://delta.com">Delta</a>'
                '<h2>Exited</h2><a href="https://omega.com">Omega</a>')
        got = portfolios.companies(html, "https://firm.vc/portfolio", "firm.vc")
        self.assertEqual(json.loads(got["acme.com"])["exit"], "acquired")
        self.assertEqual(json.loads(got["delta.com"])["exit"], "ipo")
        self.assertEqual(got["beta.io"], "Beta")    # a heading inside a card is a name, not a section
        self.assertEqual(got["omega.com"], "Omega")  # "Exited" can hide failures: no label

    def test_spam_links_on_hacked_pages_are_dropped(self):
        self.assertTrue(portfolios.spam_link("prada backpack large", "ajsimmonscellars.com"))
        self.assertTrue(portfolios.spam_link("buy instagram followers", "sofbi.org"))
        self.assertFalse(portfolios.spam_link("Houston Medical Robotics", "hmrobotics.com"))
        self.assertFalse(portfolios.spam_link("scale ai", "scale.com"))
        self.assertFalse(portfolios.spam_link("LAFASO", "lefeng.com"))

    def test_card_labels_fall_back_to_the_domain(self):
        self.assertEqual(portfolios.good_name("Pre-Seed", "acme-robotics.com"), "Acme Robotics")
        self.assertEqual(portfolios.good_name("IPO", "acme.io"), "Acme")
        self.assertEqual(portfolios.good_name("Acme Robotics", "acme-robotics.com"), "Acme Robotics")


if __name__ == "__main__":
    unittest.main()


class UserAgentTests(unittest.TestCase):
    def test_declared_contact_goes_to_sec_only(self):
        import os
        from vcgraph.http import DEFAULT_UA, user_agent
        old = os.environ.get("VCGRAPH_USER_AGENT")
        os.environ["VCGRAPH_USER_AGENT"] = "research someone@example.org"
        try:
            self.assertEqual(user_agent("https://efts.sec.gov/LATEST/search-index?q=x"), "research someone@example.org")
            self.assertEqual(user_agent("https://www.sec.gov/Archives/x"), "research someone@example.org")
            for url in ("https://a16z.com/portfolio", "https://web.archive.org/cdx/x", "https://notsec.gov.example.com/",
                        "https://data.commoncrawl.org/x", None):
                self.assertEqual(user_agent(url), DEFAULT_UA, url)
        finally:
            if old is None:
                os.environ.pop("VCGRAPH_USER_AGENT", None)
            else:
                os.environ["VCGRAPH_USER_AGENT"] = old


class DnsPacketTests(unittest.TestCase):
    def test_reads_nxdomain_and_answers(self):
        from vcgraph import dnscheck
        import struct

        def reply(rcode, ancount):
            def fake(tid, pkt, server, timeout, tries):
                return rcode, ancount
            return fake
        with mock.patch.object(dnscheck, "_ask", reply(3, 0)), \
             mock.patch.object(dnscheck, "nameservers", return_value=("10.0.0.1", "1.1.1.1")):
            self.assertEqual(dnscheck.status("gone-startup.com"), "gone")
        with mock.patch.object(dnscheck, "_ask", reply(0, 2)), \
             mock.patch.object(dnscheck, "nameservers", return_value=("10.0.0.1", "1.1.1.1")):
            self.assertEqual(dnscheck.status("live-startup.com"), "ok")
        with mock.patch.object(dnscheck, "_ask", return_value=None), \
             mock.patch.object(dnscheck, "nameservers", return_value=("10.0.0.1", "1.1.1.1")):
            self.assertEqual(dnscheck.status("flaky-startup.com"), "error")
        tid, pkt = dnscheck._packet("example.com", 1)
        self.assertEqual(struct.unpack(">H", pkt[:2])[0], tid)
        self.assertIn(b"\x07example\x03com\x00", pkt)

    def test_first_resolver_nxdomain_overruled_by_second(self):
        from vcgraph import dnscheck
        answers = {"10.0.0.1": (3, 0), "1.1.1.1": (0, 1)}
        with mock.patch.object(dnscheck, "_ask", side_effect=lambda tid, pkt, server, t, n: answers[server]), \
             mock.patch.object(dnscheck, "nameservers", return_value=("10.0.0.1", "1.1.1.1")):
            self.assertEqual(dnscheck.status("half-live.com"), "ok")


class DnsParseTests(unittest.TestCase):
    def _reply(self, answers):
        import struct
        q = b"\x03www\x07example\x03com\x00" + struct.pack(">HH", 1, 1)
        body = b""
        for rtype, rdata in answers:
            body += b"\xc0\x0c" + struct.pack(">HHIH", rtype, 1, 60, len(rdata)) + rdata
        return struct.pack(">HHHHHH", 7, 0x8180, 1, len(answers), 0, 0) + q + body

    def test_alias_without_address_is_no_address(self):
        from vcgraph import dnscheck
        cname = b"\x04gone\x07example\x03net\x00"
        self.assertEqual(dnscheck.parse(self._reply([(5, cname)])), (0, 0))

    def test_alias_with_address_counts(self):
        from vcgraph import dnscheck
        cname = b"\x04live\x07example\x03net\x00"
        self.assertEqual(dnscheck.parse(self._reply([(5, cname), (1, bytes([93, 184, 216, 34]))])), (0, 1))


class OtherAddressTests(unittest.TestCase):
    def test_a_dead_https_page_gives_way_to_http_forwarding_to_a_new_name(self):
        body = "<title>Site not found &middot; GitHub Pages</title>"
        moved = "<title>Liquid Biosciences</title>" + "<p>Formerly Emerald Logic.</p>" * 30
        r = run({HOME: (404, HOME, body),
                 "http://example-startup.com/": (200, "https://liquidbiosciences.com/", moved)},
                name="Example Startup")
        self.assertEqual((r["v"], r.get("to")), ("moved", "liquidbiosciences.com"))

    def test_a_dead_answer_everywhere_stays_dead(self):
        body = "<title>Site not found &middot; GitHub Pages</title>"
        r = run({HOME: (404, HOME, body), "http://example-startup.com/": (404, HOME, body)})
        self.assertIn(r["v"], ("dead", "unreachable"))


class ParkingMarkupTests(unittest.TestCase):
    def test_a_parkingcrew_page_titled_with_the_domain_is_parked(self):
        body = ('<html><head><title>example-startup.com</title><meta name="description" content="See the '
                'most relevant links on all topics related to example-startup.com"></head>'
                '<body><script src="//parkingcrew.net/assets/js/tracker.js"></script></body></html>')
        self.assertEqual(run({HOME: (200, HOME, body)})["why"], "parked")


class LiquidationTests(unittest.TestCase):
    def test_a_legal_name_in_liquidation_is_a_shutdown(self):
        body = ("<title>Investree</title><p>Pengumuman: PT Investree Radhika Jaya (Dalam Likuidasi) "
                "menyampaikan informasi kepada seluruh pemberi dana.</p>" + "<p>Informasi lainnya.</p>" * 30)
        r = run({HOME: (200, HOME, body)}, name="Investree")
        self.assertEqual((r["v"], r["why"]), ("dead", "shutdown"))

    def test_a_liquidation_service_is_alive(self):
        body = ("<title>Example Startup | Asset recovery</title><p>We help creditors recover assets held "
                "in liquidation proceedings.</p>" + "<p>Example Startup serves lenders.</p>" * 30)
        self.assertEqual(run({HOME: (200, HOME, body)}, name="Example Startup")["v"], "alive")


class BuyerSiteTests(unittest.TestCase):
    def test_hosts_portals_and_for_sale_pages_are_no_buyer(self):
        from vcgraph.connectors.websites import buyer_site
        self.assertIsNone(buyer_site({"final": "https://bubble.io/domain_not_supported", "to": "bubble.io"}))
        self.assertIsNone(buyer_site({"final": "https://wpengine.com/", "to": "wpengine.com"}))
        self.assertIsNone(buyer_site({"final": "https://finance.yahoo.com/news/x.html", "to": "yahoo.com"}))
        self.assertIsNone(buyer_site({"final": "https://www.example-market.com/d/wayviz.com", "to": "example-market.com"}))
        self.assertEqual(buyer_site({"final": "https://www.salesforce.com/", "to": "salesforce.com"}), "salesforce.com")
