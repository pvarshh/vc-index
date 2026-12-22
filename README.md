# VC Index

Two things in one repo:

- **vcgraph** — the Plaid for VCs: one source-attributed graph of venture
  investors, the companies they backed, their funds, and how those companies
  turned out, behind one API that translates between everyone's identifiers. Each data source is a connector that emits typed records; a
  resolver merges them across sources into `data/vcgraph.sqlite`; a read-only
  JSON API serves it, and a static copy of that API is published beside the site.
- **vcindex** — the VC Index, built on that graph: how each investor's
  portfolio companies fared against its peers' (closures and exits), adjusted
  for stage, year and country, with the uncertainty shown. A static site
  (`site/`) presents it.

**Live:** https://pvarshh.github.io/vc-index/, rebuilt nightly.
**API:** https://pvarshh.github.io/vc-index/api/v1/meta.json, the same answers as
`vcgraph/api.py` written out as static JSON each night (no server, no key):
`firms.json` lists every investor; `firms/{id[2:4]}.json` and
`companies/{id[2:5]}.json` hold each firm and each company with an investor,
keyed by id; `lookup/{sha1("scheme:value")[:3]}.json` maps outside identifiers
(`domain:stripe.com`, `sec_cik:...`, `crunchbase:...`) to graph ids; `index.json`
is the index. Lists are rows under the file's `fields`.
**Database:** the whole graph as one SQLite file, from the
[data-latest release](https://github.com/pvarshh/vc-index/releases/tag/data-latest)
(gunzip it, then `sqlite3 vcgraph.sqlite` or `python3 -m vcgraph.api`), replaced
weekly. Non-commercial use; see [DATA-LICENSE.md](DATA-LICENSE.md) for each source's
terms and the few sources the download leaves out.

## What we measure ourselves

The graph pulls in public datasets, but the index's findings rest on data this
project collects itself:

- **Firms' own portfolio pages** (`portfolios`, plus per-firm connectors): every
  company each firm shows on its website today, and on archived copies of that
  page: up to four Wayback Machine captures (the earliest, the latest and two
  between) and Common Crawl's copies from 2016, 2019 and 2022, read through
  Common Crawl's own index files (`cluster.idx`, ~150 MB a crawl, under
  `data/raw/portfolios/ccindex/`) because its index server is often down. Pages
  that link to domain marketplaces (the firm's domain now sells domains) and
  spam links planted on hacked pages are dropped, as are the earliest copies
  when they share almost no company with later copies or today's page and list
  almost no company other sources know raised money: the domain had another
  owner then (unionlabs.com in 2000 was a domain parker's list). A company in an old copy
  and missing from today's page is one the firm removed (`round_key`
  `listed:then`), counted only when today's page lists at least half as many
  companies as the biggest archived copy. A company that appears after an
  earlier copy without it (`listed:new`) was added since: it is dated to the
  copy that first shows it, or to today's page, and counts, since it was seen on
  arrival. The earlier copy must list at least 70% as many companies as the
  later one and be at most two years older; against other sources' round
  dates, 89% of these fall within two years. A company already on the earliest
  copy we have was backed some time before it, so the page gives it no date,
  unless the company was founded at most two years before that copy (the deal
  can't predate the company); copies that parse to no companies are ignored. A card whose name doesn't fit
  the site it links to (an acquirer's, partner's or client's link: "Apple Tree"
  linking to jnj.com) is left out, as are established companies no source
  records a venture round in (founded before 1990, or listed and founded before
  2000). Card text shared by many cards, or a page where most texts fit no
  link (sectors, cities), is a label: the link names the company. Sites whose
  robots.txt refuses us are not read from archives either, and the pages of
  firms whose terms forbid passing their portfolio on (Sequoia, Accel, 500
  Global, Entrepreneurs First, Plug and Play) are left to those firms'
  connectors, whose data isn't redistributed.
- **Our website check** (`websites`): we visit every company's domain. Dead
  means the domain no longer resolves, is parked or for sale (a parking
  service's page is known by its text or its markup), shows only a
  hosting placeholder or a Cloudflare "origin gone" page, offers the domain
  for sale in its title ("Bottlenose.com is for sale"), now sells gambling or
  the like under a title that doesn't name the company (clinkle.com: "Betting
  Sites – Top-Rated Legal Online Betting Platforms"; a games maker's own
  free-play pages are its business, but not a lapsed domain's list of
  sweepstakes casinos), says it shut down, or
  no server answers at all (bare domain and www) on two different days, the
  second time also when asked alone. The same night's retry doesn't count: a
  crawl of 27,000 sites missed Astronics and BioGaia, which answer when asked
  on their own. That second check is dropped when this machine is offline or
  its resolver can't look the name up. A server that takes the connection and
  then sends nothing on every address (Swatch Group's, to this client) is
  someone's running server, not a dead site. A forward to another site whose
  server then fails is still a move (brazen.com to radancy.com). A placeholder, blank or error page on one address
  sends the check on to the others (https, http, with and without www): Emerald
  Logic's https shows a host's "Site not found" while http forwards to its new
  name. A legal name marked as in liquidation, in any of several languages
  ("PT Investree Radhika Jaya (Dalam Likuidasi)"), is a shutdown. A notice
  counts only when the company is its
  subject ("Acme is shutting down", "We've been acquired"), not "attack
  patterns we shut down" or another company's news on the page; an
  acquisition notice wins over a shutdown notice ("Acme is joining Bigco; the
  app winds down"). A redirect counts as moved (alive under a new address)
  only when the new site carries the company's name; one to a domain reseller
  or registrar, a spam site, a social profile or a form or file host is dead.
  One to another company's site, when that company is in the graph, counts as
  an acquisition by it (inferred; prelert.com forwards to elastic.co,
  cloudpassage.com to fidelissecurity.com) if the buyer is listed, older than
  the company, or the target of three or more such forwards (Redwire, High
  Street Insurance). A new name looks the same, so a forward is no sale when
  the target was founded the same year or after the company's last round, raised
  from the same firms after the company began, or shares the first or last five
  letters of the name (Kudi to nomba.com, Mint Labs to qmenta.com, Fuelpanda to
  fleetpanda.com). Search pages, app stores, code hosts, store listings, hosted
  pages, site builders' own pages (bubble.io, wpengine.com), domain marketplaces,
  portal section pages (finance.yahoo.com) and for-sale pages are never buyers. A forward to a domain no record names gives no
  verdict. In a sample of 50 such acquisitions, about 43 were right; the rest
  were renames the rules missed and domains a big company bought (gild.com to
  Gilead). Each result keeps
  the final URL, the redirect target and a quote of any notice, and the parse
  judges them under the current rules, so a rule change applies without
  visiting the sites again. Results stored before redirect pages were tested
  for the company's name are judged by the target domain alone. Quotes are
  stored without email addresses or phone numbers. No verdict: sites that challenge
  bots, whose robots.txt asks AI agents to stay out, that serve only an error or
  a blank page (bot walls do both), or that no longer mention the company
  (flagged as repurposed; renames look the same). A company with a live site on
  any of its domains is alive, whatever an older record says. An error page is
  no live site: a host's 402 or 423 (unpaid, locked) is a hosting placeholder,
  any other 4xx no verdict.
  A dead site on a domain whose mail still goes to a mailbox is no death
  either: the domain's MX records point somewhere other than a registrar's or
  parking service's default or a service long shut (Postini). In a
  hand-checked sample, 15 of 20 such companies had been sold, renamed or were
  still running (stemcentrx.com, AbbVie's since 2016; cobham.com, after Advent
  took Cobham private). It costs some real deaths: Forward's and uBiome's
  domains still take mail. The page counts these sites apart, as down but still
  taking mail; a shutdown notice on the site still counts.
  "No longer resolves" is decided by `vcgraph/dnscheck.py`, which asks DNS
  servers directly and needs an explicit NXDOMAIN (or no address at all) from
  the configured resolver and from a second one. The operating system's
  resolver can't be used for this: flooded with lookups, macOS and Tailscale
  answer "no such name" for live domains (mongodb.org among them, in one run).
  A timeout or server failure, or a name our resolver fails during the visit,
  is no verdict and is retried, never a death.
- **Board seats from SEC filings** (`sec_form_d`, investments with `round_key`
  `formd:board`): a company's Form D names its directors and their addresses; a
  venture fund's Form D names the people at its manager. A director who matches
  one person on exactly one manager's funds (name and postal code, the fund
  filing within five years before to two years after the company's) makes that
  firm an investor. Directors often give the company's address instead, so a
  match by name alone also counts (`formd:board_name`) when the name is on 40
  boards or fewer and is not an executive officer of four or more companies
  (several people share it). Firms whose fund filings name only a general
  partner entity are matched through Form ADV instead (`formd:board_adv`): the
  owners and officers each venture adviser lists on Schedule A and B, with the
  year each took the role, partners and managing members only (not finance,
  compliance or legal officers), for advisers whose private funds are mostly
  venture funds, and not people named only on buyout funds. A seat counts within
  the years the person was at the firm and after its first venture fund. Of the
  seats at companies that appear on any firm's portfolio page, the firm's own
  page lists 59% of address matches, 61% of name matches and 56% of Form ADV
  matches (2026-12-21). That check covers only about a fifth (21%) of the seats:
  the other four in five are at companies no firm's page lists, and nothing
  public confirms or refutes them. Platform officers on more than 60 boards and issuers
  that are themselves vehicles (SPVs, syndicates, funds, buyout holding
  companies, REITs) are left out. One manager's fund families
  ("Benchmark Capital Partners", "Benchmark Founders' Fund") are one firm when
  their filings name the same partners. Filings since the latest quarterly data set are read nightly from
  EDGAR's daily indexes (`data/raw/sec_form_d/live_d.zip`, same tables).
- **Acquisitions in SEC filings** (`sec_acquisitions`): for every company the
  graph presumes dead, EDGAR full-text search for "acquisition of <name>",
  "acquired <name>" and the like in 8-K, 10-K, 10-Q, 20-F, 6-K and S-4 filings
  since 2001. One filer dominating the hits, in at least two filings (three for
  one-word names), after the company's first funding, is taken as the buyer;
  lenders, BDCs and blank-check companies are not, and a merger announcement
  (Form 425) is not an acquisition until the buyer reports it. Each record links
  to the filing. Quiet acquisitions by private buyers stay invisible here.
- **Exit labels on firms' own pages**: a card that says "Acquired", "Acquired by
  ...", "IPO" or "NASDAQ: X", or a section headed Acquisitions / IPOs / Public
  companies, records that exit (outcome `reported`, linked to the page). An
  "Exited" section is ignored: it mixes sales with shutdowns.
- **YC's public register**: each company's batch and status, which gives the
  death rate of every batch.

Three findings come only from these:

- **Dead but still listed**: companies on a firm's page today whose websites we
  found dead.
- **Hidden deaths**: a firm's page lists YC companies; their batches say how
  many should be dead (scaled by how the firm's YC picks in public records
  fared, so good pickers aren't penalized); we report how many the page shows
  and the Poisson odds of a gap that large by chance.
- **Removed and dead**: of the companies a firm took off its page, how many our
  check finds dead.

The mortality index's default death definition is our website check plus
reported closures; "Sources' reports only" switches to the published records.

Firm records from different sources merge on exact names, shared ids and
domains, and on name stems: names that differ only in legal and role words
(LLC, Management, Advisors, GP, Fund) join unless their brand words (Ventures,
Capital, Equity) or home countries disagree; a stem that is one ordinary word
joins only names that carry a role word. Two records of one stem whose brand
words and countries agree also merge when their portfolios share two or more
companies ("Blast" and "Blast.club"). A registered adviser whose legal name is
the brand plus a role ("Accel Management Co. L.L.C", "Sequoia Capital
Operations, LLC") joins the one firm named for the brand alone, when the home
countries agree. Company records also merge on
distinctive names alone when exactly one of them has a domain.

What we can't see: a company that moved to a new domain without a redirect and
that no source lists under the new one stays dead in our check (guessing the
new domain from the name was tried and was wrong three times in four); firms
whose robots.txt asks agents like this one to stay out (First Round, Hustle
Fund) are not read, live or archived, and appear only through other sources.

SEC connectors need a declared contact: set `VCGRAPH_USER_AGENT` before
`fetch sec_adv`, `fetch sec_form_d`, `fetch sec_tickers` and `fetch sec_acquisitions` (SEC
fair-access rules). It is sent to sec.gov hosts only; every other request,
to firm and company sites and the archives, sends a generic client name.

```sh
python3 -m vcgraph fetch websites   # ~180k domains; resumable, checkpoints every 5,000
python3 -m vcgraph fetch portfolios # firm sites, then Wayback copies (VCGRAPH_WAYBACK=0 to skip)
```

## Run it

Python 3.11+, standard library only.

```sh
python3 -m vcgraph sources          # list connectors
python3 -m vcgraph all              # fetch + parse every source, then resolve
python3 -m vcindex.export           # compute the index -> site/data/vcindex.json
python3 -m http.server -d site 8765 # open http://127.0.0.1:8765
python3 -m vcgraph.api              # JSON API on http://127.0.0.1:8710/v1/sources
python3 -m vcgraph.staticapi        # the same API as static files -> site/api/v1/
python3 -m unittest discover -s tests
```

Steps can run per source: `python3 -m vcgraph fetch wikidata`,
`python3 -m vcgraph parse wikidata`, then `python3 -m vcgraph resolve`.
Raw downloads are cached in `data/raw/` and staged records in
`data/staging/`; both are rebuilt from the connectors and are not committed.
Derived connectors (`dns_liveness`) run last because they read the others'
staging.

SEC EDGAR asks automated clients to identify themselves: set
`VCGRAPH_USER_AGENT="Your Name you@example.com"`. Only sec.gov hosts receive it.

### Keeping it current

```sh
VCGRAPH_USER_AGENT="Your Name you@example.com" python3 -m vcgraph schedule
python3 -m vcgraph status           # what the last runs did
python3 -m vcgraph accept           # after a manual rebuild: test, gate and record the export, then publish
python3 -m vcgraph accept --reason "why"   # accept an export the gate held back
python3 -m vcgraph publish          # push the recorded export (add --database to release the database now)
python3 -m vcgraph unschedule       # remove both agents
```

`schedule` installs two macOS launchd agents (`~/Library/LaunchAgents/com.vcindex.*`):

- **refresh**, nightly at 02:17 (`python3 -m vcgraph refresh`, see
  `vcgraph/pipeline.py`). Each source is fetched on its own cadence: firm
  pages and YC weekly, SEC Form D nightly (new filings from EDGAR's daily
  indexes), Form ADV, Wikidata and Tech.eu monthly, pinned snapshots never. A source downloaded again is backed up first and rolled back
  if the fetch fails or yields under 70% of its last record count. Firm sites
  are re-crawled weekly (a site that fails keeps its last good crawl for 60
  days). The website check covers new domains nightly and rechecks verdicts
  older than 30 days, 15,000 a night, so every site is revisited monthly. SEC
  acquisitions are searched weekly. Then resolve, tests, and an export that is
  published to `site/data/vcindex.json` only if the tests pass and no headline
  number (firms, companies, investments, ranked firms) fell by more than 10% and
  the dead share of checked sites moved less than five points; otherwise it is
  held at `data/export_candidate.json`. `python3 -m vcgraph status` says why;
  once you have looked and the swing is explained (a fixed bug, a new source),
  `python3 -m vcgraph accept --reason "..."` publishes it. After a manual
  rebuild (`resolve`, then `python3 -m vcindex.export`), `python3 -m vcgraph
  accept` runs the tests and the gate on the site's data, records it, and
  publishes it.
- **publish**: with `data/publish.json` set to `{"pages": true, "release_days": 7}`,
  every published export is pushed to the `gh-pages` branch of `origin` (one
  commit, replaced each time) for GitHub Pages, and every `release_days` the
  database, less the sources in `NOT_REDISTRIBUTED`, goes to the `data-latest`
  release. Needs the GitHub CLI signed in. `python3 -m vcgraph publish` runs it
  by hand; `--database` releases the database now. One publish runs at a time.
  It pushes only `index.html`, `data/vcindex.json` and `api/v1`, and only when
  the site's data is the export `refresh` or `accept` recorded (its checksum and
  the graph it was built from), no refresh since then failed or was held back,
  and the static API built from that graph passes its check (every file parses,
  the counts in `meta.json` are the files', every redirect and lookup leads to
  an entry). Otherwise nothing is pushed. The database is also released again
  whenever the code that decides its contents changes (`release_code` in
  `vcgraph/pipeline.py`). A run whose tests fail builds no candidate and deletes
  any old one.
- **archives**, always running (`python3 -m vcgraph archives`): Wayback and
  Common Crawl lookups at the pace those services allow, archive discovery for
  firm sites whose live page shows no portfolio, and new Wayback captures of
  each portfolio page every 180 days.

Logs: `data/logs/`; last run: `data/status.json`; per-source fetch dates and
record counts: `data/pipeline_state.json`. Locks in `data/locks/` keep two
fetches, or two parses, of one source from overlapping; a parse never waits for
a fetch, since raw files are written whole. The refresh refuses to start with
under 3 GB of free disk, and the archive worker pauses under 1 GB. The Mac must
be awake; launchd runs a missed nightly job at the next wake. Keep the checkout
outside ~/Desktop, ~/Documents and ~/Downloads: macOS privacy protection blocks
launchd jobs from reading those folders (the job hangs on a permission prompt
nobody sees).

## Architecture

```
vcgraph/connectors/<source>.py   fetch() -> data/raw/<source>/   parse() -> data/staging/<source>/*.jsonl
vcgraph/records.py               the record contract: firm, company, investment, outcome, fund
vcgraph/resolve.py               cross-source matching + outcome reconciliation -> data/vcgraph.sqlite
vcgraph/classify.py              investor type (VC, corporate VC, accelerator, lender, ...)
vcgraph/api.py                   read-only JSON API
vcgraph/staticapi.py             that API as static JSON for GitHub Pages (built at publish)
vcgraph/firstseen.py             the day each firm-page listing first appeared
vcindex/index.py, stats.py       mortality ratios, empirical-Bayes shrinkage, funnel limits
vcindex/export.py                site/data/vcindex.json
data/curated/                    hand-maintained: sourced collapses, firm aliases, type overrides
```

**Adding a source** is one file in `vcgraph/connectors/` defining `SOURCE`,
`META` (name, url, license, as_of), `fetch(refresh)` and `parse()`; it is
discovered automatically. `records.StagingWriter` validates every record
against the contract. Give companies a `domain` and shared identifiers
(`ids`: wikidata, crunchbase, sec_cik, ...) wherever the source has them:
they drive matching.

**Matching.** Records from different sources merge when they share an
identifier that is unambiguous within each source (a domain used by two
companies in one source links neither). Companies without a shared identifier
fall back to normalized name + country under the same rule, except a cluster
each of whose founding years and cities is over ten years and a city away from
those of the one with a site (Visio of Seattle, 1989, is not Austin's Visio
lender of 2011; a Form D's year is a filer's incorporation and doesn't count;
"New York City" is New York). Firms also merge
on normalized name, plus `data/curated/firm_aliases.json`; firms listed in
`data/curated/firm_distinct.json` (Trinity Ventures and Trinity Capital, Matrix
Partners and Matrix Partners India) never merge, whatever rule would join them.
A global brand's bare name on a company in China, India or Southeast Asia
means its regional fund there (the same file's `regional` list): Crunchbase
writes "Sequoia Capital" for deals Sequoia China and Sequoia India made. Only
deals dated after the regional fund began (`regional_since`), or undated, move,
and never a row of the curated failure list. A fund that took the brand's deals
only for a while takes dated ones from then (`regional_until`): Benchmark
Capital Europe's became Balderton's in 2007, and Greylock's Israel and London
team became 83North in 2015. A company most of whose records place it in the
US keeps the brand's own deal (uShip, of Austin, stays Benchmark's though a
2015 record says the Netherlands); one US record against a foreign one doesn't
(iYogi, of Gurgaon, which a 2013 record puts in New York). A record whose city
nearly every other record places in another country places the company nowhere
(a failure list's Bolt, "India", in Tallinn), and the same file's
`regional_not` keeps named companies with the brand (Troux, of Austin).
Our own checks (website, DNS, SEC acquisitions, portfolio pages) start only from
domains, names and sites that a source we may share supplied. A site that
forwards to another domain joins the company there when both have the same
name (notion.so to notion.com, lyft.me to lyft.com); a forward to a different
name, usually a sale or a rename, joins nothing. Neither a forward nor a match
on a name alone joins companies of two eras: one that had exited or closed
more than a year before the other was founded or first raised money
(branch.com, Branch Media's until Facebook bought it in 2014, now forwards to
Branch Insurance, founded 2017). A record on a subdomain joins the same name on
the main domain (bj.ganji.com, Ganji). A venture-backed US listing from Ritter's
IPO list (a name and a ticker) joins the one company of that name, or the one
with a site when the others place nowhere else; a name under six letters needs
the company's start, before the listing, and no company lists twice years
apart. A name under six letters must be the whole name less its legal form
(Merus BV is Merus; HBO & Company is not HBO). One ordinary word joins only a
company with a site of its own, a coined spelling (PathoGenesis) or the same
founding year (Interleaf, 1981). Trade words alone ("Automotive Industries")
need founding years at most a year apart: Ritter's 1961 maker isn't Israel's
of 1966. No listing joins a company whose every site is on a domain the public
could register only later (.co, .io, .app: alteonenergy.co is not Alteon's,
listed in 1991) unless Wikidata names it, or on another country's domain when
no record dates the company within two years of the listed one's founding
(insigniafinancial.com.au, known from one firm page, is not the Insignia
Financial listed in 1993). A record with the listing's ticker joins whatever
its site, and a foreign issuer's listing (Ritter's ADRs: MetroGAS of Buenos
Aires) may have its site abroad unless a record names another country. A
company known only from firm pages takes no listing from before 2005, since
those pages are recent and their Inference is inference.ai, not the Inference
listed in 1995. An SBIR grantee joins only by a name that says more than its
trade, and only when one of its grants falls between two years before the
listed company's founding and twelve after its listing. Any grant counts, not
only the first, because old awards carry stray years. A forward to another
name founded the same year, in the same country, is
the company renamed and joins it (snowplowanalytics.com to snowplow.io); when
the new site doesn't name the company, the two names must also share their
first five letters (UrbanClap, Urban Company), since a buyer founded the same
year is as likely. A firm page's record whose link now lands on the buyer its
page names (Accel's Krux on salesforce.com) gives that domain up and keeps its
name.

**Outcomes.** A company's status is its earliest reported terminal event (IPO,
acquisition, closure) across sources; otherwise an inferred "presumed closed"
unless a later source shows it alive; otherwise "operating" if a record read in
the last five years, or a round dated in them, shows it running. With nothing
that recent the status is unknown: in a hand-checked sample, 12 of 15 companies
only Crunchbase's 2013 and 2015 exports called operating had since been sold or
had shut.
Where the dates can't say which came first:
- A year-only date is no earlier than a full one in that year, and there an
  exit outranks a closure ("2013" against Apple's 2013-11-24 purchase of
  PrimeSense).
- A closure Crunchbase's 2015 export gives no date of its own loses to any
  sale or listing a source records (Divshot, bought by Google).
- A merger with a blank-check company (SPAC) is the company's listing. One
  announced in the 18 months before the record and not yet seen completed is
  pending, and counts for nothing yet.
- A firm page's undated "Exited" may mean the firm sold its stake: it gives way
  when the unicorn list carried the company within two years of the page, or it
  trades under its own SEC number.
- A listing no source dates came before a closure (23andMe listed in 2021 and
  went bankrupt in 2025), before a merger, and before a sale only fliar records.
- A product's discontinuation followed a sale no source dates (Musical.ly).
- A deal fliar saw only announced, with a reported closure after it and no
  other source recording the sale, never completed (Builder.ai).

Later records can set a reported event aside:
- A closure the company outlived: an equity round or grant dated after the end
  of the period the closure's date names, or a Form D filed more than a year
  after it. A loan, a secondary sale or a place on a unicorn list doesn't count:
  CB Insights listed Greensill four years after its collapse.
- An acquisition followed by an IPO, by a place on a unicorn list (which drops
  companies when they're bought), or by rounds in two months more than six
  months on, from a source that also recorded the company before the deal. This
  catches announced deals that fell through (Elon Musk's bid for OpenAI),
  stakes recorded as purchases and spin-outs (Fanatics), while a namesake whose
  rounds only start years later (another "Slide") leaves the real acquisition
  standing.
- A unicorn's acquisition that only fliar records, at no price or under half
  the company's listed valuation: fliar files minority stakes and namesakes'
  deals as purchases (an audit found 17 of 27 such unicorn "acquisitions"
  wrong: NVIDIA's stake in Revolut, Prosus's in Rapido).
- An IPO or sale dated over a year before the company's first seed, angel or
  accelerator round, which is a namesake's (a 1983 IPO on a 2023 Y Combinator
  company). A firm's page labelling its own stake "seed" doesn't date that
  round: a16z files its 2022 stake in CCP Games, sold in 2018, under seed.
- An owner Wikidata gives no start date for, when a unicorn list or a U.S.
  exchange carries the company as its own (The Boring Company, "owned by"
  SpaceX). Such an owner counts at all only if it existed before the company,
  people founded the company, it is the company's only undated owner, it shares
  no founder with it, and its name doesn't start like the company's (Bajaj
  Holdings and Bajaj Auto).

A company that trades on a U.S. exchange today, by SEC's list of listed
companies, is alive whatever its old domain shows (an OTC quote says nothing:
shells and bankrupt companies are quoted there). When Ritter's IPO list holds
the same ticker under a name that agrees, that IPO and its date are its exit,
unless the IPO is older than the company's SEC number: tickers are reused, and
COGT, Cogent Inc's in 2004, is Cogent Biosciences' (once Unum Therapeutics)
today. A firm whose first dated round in a company came after the company
went public or was sold holds no startup there, and the holding is left out; a
date that only says when a firm's page or a Form D first showed the stake
doesn't count for this. When a firm holds two records of one name, one dead
and one alive or exited (skyd.io and skydio.com), the dead one is the same
company's old domain and is left out.

## The index

A holding is one firm in one company, dated by the earliest date any source
gives for the firm's stake there.
Its expected chance of dying is the share of all holdings, across every
investor, that died after entering at the same stage in the same year, scaled
by a per-country factor for how completely deaths get recorded there. A firm's
expected deaths E are the sum over its portfolio; O is what actually died.

Two kinds of reporting bias are handled explicitly:

- **Who would have seen the death.** Each company is labelled by the most
  complete source that records shutdowns for it (YC's directory, Crunchbase,
  Wikidata; found from the data as sources where at least 3% of outcomes are
  closures). Holdings are only compared with holdings in the same stratum, so
  a fund of YC companies, whose deaths YC always reports, isn't judged against
  firms whose companies die unseen.
- **Survivorship in portfolio pages.** Firms take dead companies off their
  websites. A holding known only from a firm's current portfolio page stays in
  the graph but does not count toward mortality. It counts once an earlier
  archived copy of the page lists it, once it appears after an earlier full
  copy that lacked it, or once another source records the round.
- **Recent deals by default.** The site ranks deals first recorded from 2016
  on (`RECENT_FROM`): a round dated 2016 or later, a board seat from that year,
  or a copy of the firm's page from that year that first lists the company. A
  deal first recorded then may have been made earlier. The period has its own
  empirical-Bayes prior; "All years" adds the older deals, most of them from
  Crunchbase's 2013 and 2015 exports.

- **Mortality ratio** O/E, shrunk toward 1 under a Gamma prior fitted by
  empirical Bayes across firms with ten or more companies (posterior mean,
  with a 90% interval and the probability the true ratio exceeds 1).
- **Funnel plot** of raw O/E against E with smoothed Poisson control limits
  (95% and 99.8%), the standard way to compare death rates across units of
  very different sizes.
- **Two definitions of death**: reported closures only, or also companies
  whose website domain no longer resolves (`dns_liveness`), which catches
  post-2015 deaths at the cost of some rebrands and acquisitions.

What it does not measure: returns. Venture portfolios are supposed to lose
most bets and win on a few. Acquisitions count as exits even when they were
fire sales, because the data rarely says which.

## Data and licenses

Each source's exact terms, and which sources the database download leaves out,
are in [DATA-LICENSE.md](DATA-LICENSE.md). The code is MIT-licensed.

| Source | What | License |
| --- | --- | --- |
| Crunchbase Data Export, Dec 2015 ([mirror](https://github.com/notpeter/crunchbase-data)) | 168k investments, 66k companies with status | CC BY-NC 4.0, non-commercial use with attribution |
| Wikidata | investors, firm universe, dissolutions, listings | CC0 |
| `data/curated/blowups.json` | collapses since 2016, each investor with a source URL | compiled from cited reporting |
| DNS liveness | whether company domains still resolve | own measurement |
| Firm portfolio pages (`portfolios`) | every company a firm lists on its website now, or in any yearly Internet Archive copy; ~11k firm sites seeded from `data/curated/portfolios.json` and every firm website other sources hold | facts read from public pages; sites whose robots.txt refuses AI agents are skipped |
| YC directory, accelerator and firm sites | portfolios with each company's status | public pages |
| SEC Form D and ADV | funds, sizes, managers (needs `VCGRAPH_USER_AGENT` with a contact, as SEC requires) | public domain |
| SEC company tickers | which of those SEC filers trade on an exchange today, matched to Ritter's IPO dates by ticker and name | public domain |

More connectors (accelerator portfolios, SEC Form D and ADV, other open
datasets) are documented in `docs/SOURCES.md`, along with the paid sources a
full build would connect to. Because the Crunchbase data is non-commercial,
so is anything built from it: a commercial product needs a licensed data
source.
