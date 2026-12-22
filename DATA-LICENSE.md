# Data licenses

The code is MIT-licensed (see `LICENSE`). The data is not one thing: the graph merges
about fifty sources, and every row in the database keeps the source it came from
(the `source` column), so each fact can be traced to its terms below.

**The database as a whole may be used for non-commercial purposes only**, because it
includes data under CC BY-NC 4.0 (Crunchbase's 2015 export, Fliar BI). Credit the
sources you use. Our own measurements and compilations (the website and DNS checks,
the portfolio-page readings, the SEC acquisition matches and the curated failures)
are released under CC BY 4.0: cite "VC Index".

**Left out of everything we publish, record by record.** These sources' terms forbid passing
their data on (no redistribution, personal use only, or permission first): `crunchbase2013`,
`500global`, `ef`, `plugandplay`, `sequoia`, `accel`.

- The released database and the static API (`/api/v1/` on the site) omit their rows. A company
  or investor only they record is left out; one other sources also record keeps only the other
  sources' values (name, city, founding year, status).
- The VC Index on the website uses them in its calculations. What it shows from them: each
  investor's name with its statistics (companies counted, failures, expected failures, exits,
  ratios and intervals, money raised by failed companies, the years of its deals), and totals.
  It names no company because of them: a company appears by name in a firm's failures or exits
  only when another source records both the investment and the outcome. The rest are counted
  ("N more come from sources whose terms don't let us name them").
- The general crawl of firms' websites (`portfolios`) skips the sites of Sequoia, Accel, 500
  Global, Entrepreneurs First and Plug and Play.

Facts about companies and investors were read from public pages and filings. If you
run one of these sources and want something corrected or removed, open an issue.

## Our own measurements

| Source | Id | Terms |
|---|---|---|
| [Acquisitions found in SEC filings (EDGAR full-text search)](https://efts.sec.gov/LATEST/search-index) | `sec_acquisitions` | Public domain (U.S. government work); derived |
| VC Index curated failures | `curated` | Compiled from cited public reporting |
| Company website check (own measurement) | `websites` | Own measurement |
| DNS liveness check of company domains | `dns_liveness` | Derived (own measurement) |
| [Venture firm portfolio pages](https://web.archive.org/) | `portfolios` | Facts read from firms' public websites and Internet Archive copies |

## Public records and open datasets

| Source | Id | Terms |
|---|---|---|
| [CB Insights Global Unicorn Club (Mar 2022 and mid-2025 snapshots)](https://www.cbinsights.com/research-unicorn-companies) | `cbinsights_unicorns` | CB Insights public list (CB Insights terms; research use, cite CB Insights); 2022 copy labelled Public Domain by Maven Analytics |
| [CrunchBase 2013 Snapshot](https://github.com/akestner/crunchbase-db) | `crunchbase2013` | CrunchBase 2013 Snapshot terms (CrunchBase ToS, research use; no redistribution of the files) |
| [Crunchbase Data Export (Dec 2015)](https://github.com/notpeter/crunchbase-data) | `crunchbase2015` | CC BY-NC 4.0 — data from Crunchbase |
| [Fliar BI open data samples (funding, investors, funds, M&A, IPOs)](https://github.com/Busineessfree/open-company-datasets) | `fliar` | CC BY-NC 4.0 — Fliar BI (data produced with the Radar API) |
| [Indian Startup Funding 2015-2020 (trak.in, Kaggle: sudalairajkumar)](https://www.kaggle.com/datasets/sudalairajkumar/indian-startup-funding) | `india_trakin` | CC0 1.0 (Kaggle dataset); underlying data from trak.in |
| [Jay R. Ritter, founding dates of U.S. IPOs 1975-2025 (IPO-age.xlsx)](https://site.warrington.ufl.edu/ritter/ipo-data/) | `ritter_ipo` | Free for research with citation: The IPO Initiative, University of Florida Warrington College of Business |
| [Plug and Play Tech Center featured startups](https://www.plugandplaytechcenter.com/venture-capital/startup-portfolio) | `plugandplay` | No explicit license; public pages. Plug and Play Legal Notice (https://www.plugandplaytechcenter.com/compliance/legal-notice) allows personal, private copies only; commercial use prohibited |
| [SBIR/STTR awards (sbir.gov award data, no abstracts)](https://www.sbir.gov/data-resources) | `sbir` | U.S. government work (SBA / sbir.gov), public domain |
| [SEC Form ADV (registered and exempt reporting advisers, Schedule D private funds)](https://www.sec.gov/data-research/sec-markets-data/information-about-registered-investment-advisers-exempt-reporting-advisers) | `sec_adv` | Public domain (U.S. government work, SEC / IARD) |
| [SEC company tickers and exchanges](https://www.sec.gov/files/company_tickers_exchange.json) | `sec_tickers` | Public domain (U.S. government work, SEC) |
| [SEC Form D data sets (exempt offering notices, 2008-present)](https://www.sec.gov/data-research/sec-markets-data/form-d-data-sets) | `sec_form_d` | Public domain (U.S. government work, SEC EDGAR) |
| [Tech.eu Funding Explorer (European rounds and exits)](https://funding.tech.eu) | `techeu` | CC BY 4.0 — cite "Tech.eu Funding Explorer" with the source URL |
| [Wikidata](https://www.wikidata.org/) | `wikidata` | CC0 1.0 |
| [Y Combinator company directory (yc-oss mirror)](https://www.ycombinator.com/companies) | `yc` | No explicit license; YC directory data republished by github.com/yc-oss/api (YC terms: ycombinator.com/legal) |

## Firms' own portfolio pages

| Source | Id | Terms |
|---|---|---|
| [500 Global portfolio](https://500.co/portfolio) | `500global` | No explicit license; public portfolio page. 500 Global Terms of Use (https://500.co/legal#terms-of-use) forbid commercial use or copying without written permission |
| [Accel portfolio](https://www.accel.com/companies) | `accel` | No explicit license; public portfolio (site terms at https://privacy.accel.com/policies allow personal reference only) |
| [Amplify.LA portfolio](https://amplify.la/portfolio/) | `amplify` | No explicit license; public portfolio page (amplify.la publishes no terms of use) |
| [Andreessen Horowitz (a16z) portfolio](https://a16z.com/portfolio/) | `a16z` | No explicit license; public portfolio page (terms of use at https://a16z.com/terms-of-use/ restrict reuse of site content) |
| [AngelPad alumni portfolio](https://angelpad.com/portfolio/) | `angelpad` | No explicit license; public portfolio pages (angelpad.com publishes no terms of use) |
| [Antler portfolio](https://www.antler.co/portfolio) | `antler` | No explicit license; public portfolio page (no terms of use published; see https://www.antler.co/legal/privacy-policy) |
| [Balderton Capital portfolio](https://www.balderton.com/companies/) | `balderton` | No explicit license; public portfolio page (see https://www.balderton.com/legal/legal-information/) |
| [Boost VC portfolio](https://www.boost.vc/portfolio) | `boostvc` | No explicit license; public portfolio data (boost.vc publishes no terms of use) |
| [Dreamit Ventures portfolio](https://dreamit.com/portfolio) | `dreamit` | No explicit license; public portfolio page (dreamit.com publishes no terms of use) |
| [Entrepreneurs First portfolio](https://www.joinef.com/portfolio/) | `ef` | No explicit license; public portfolio page. EF's Regulatory Disclaimer (https://www.joinef.com/disclaimer) requires prior consent to present its information on other websites |
| [ERA (Entrepreneurs Roundtable Accelerator) companies](https://www.eranyc.com/companies/) | `era` | No explicit license; public portfolio page (no terms of use published) |
| [Founders Fund portfolio](https://foundersfund.com/portfolio/) | `foundersfund` | No explicit license; public portfolio page (no terms of use published) |
| [Foundry portfolio](https://foundry.vc/portfolio/) | `foundry` | No explicit license; public portfolio page (foundry.vc has no terms of use) |
| [Greylock Partners portfolio](https://greylock.com/portfolio/) | `greylock` | No explicit license; public portfolio page (no terms of use). robots.txt Content-Signal: ai-train=no, use=reference |
| [GV portfolio](https://www.gv.com/portfolio) | `gv` | No explicit license; public portfolio page (gv.com has no terms of use) |
| [Index Ventures portfolio](https://www.indexventures.com/companies/) | `indexventures` | No explicit license; public portfolio page (see https://www.indexventures.com/disclaimer/) |
| [Khosla Ventures portfolio](https://www.khoslaventures.com/portfolio) | `khosla` | No explicit license; public portfolio page (no terms of use published) |
| [Kima Ventures portfolio](https://www.kimaventures.com/portfolio) | `kima` | No explicit license; public portfolio page (kimaventures.com publishes no terms of use) |
| [NEA (New Enterprise Associates) portfolio](https://www.nea.com/portfolio) | `nea` | No explicit license; public portfolio page (see https://www.nea.com/terms-conditions) |
| [Northzone portfolio](https://northzone.com/portfolio) | `northzone` | No explicit license; public portfolio page (legal notice at https://northzone.com/legal has no terms of use) |
| [Pear VC portfolio](https://pear.vc/companies/) | `pear` | No explicit license; public portfolio data (pear.vc publishes no terms of use) |
| [Point Nine portfolio](https://www.pointnine.com/companies) | `pointnine` | No explicit license; public portfolio page (imprint at https://www.pointnine.com/imprint has no terms of use) |
| [Redpoint Ventures portfolio](https://www.redpoint.com/companies/) | `redpoint` | No explicit license; public portfolio page (see https://www.redpoint.com/terms-of-use/) |
| [Rock Health Capital portfolio](https://rockhealthcapital.com/portfolio/) | `rockhealth` | No explicit license; public portfolio page (no terms of use published) |
| [Seedcamp portfolio](https://seedcamp.com/our-companies/) | `seedcamp` | No explicit license; public portfolio page (no terms of use published; see https://seedcamp.com/privacy-policy/) |
| [Sequoia Capital portfolio](https://sequoiacap.com/our-companies) | `sequoia` | No explicit license; public portfolio pages (legal terms at https://sequoiacap.com/legal grant personal use only) |
| [South Park Commons companies](https://www.southparkcommons.com/companies/) | `southparkcommons` | No explicit license; public portfolio page (see https://www.southparkcommons.com/terms-of-service) |
| [Spark Capital portfolio](https://www.sparkcapital.com/companies) | `sparkcapital` | No explicit license; public portfolio page (see https://www.sparkcapital.com/terms-policies: internal business use, no commercial resale) |
| [Startup Wise Guys portfolio](https://startupwiseguys.com/portfolio/) | `startupwiseguys` | No explicit license; public portfolio page (no terms of use published) |
| [Startupbootcamp portfolio companies](https://startupbootcamp.org/startups/portfolio-companies) | `startupbootcamp` | No explicit license; public portfolio page (startupbootcamp.org publishes no terms of use) |
| [Union Square Ventures portfolio](https://www.usv.com/portfolio) | `usv` | No explicit license; public portfolio page (usv.com has no terms of use) |
| [Village Global portfolio](https://www.villageglobal.com/portfolio) | `villageglobal` | No explicit license; public portfolio page (see https://www.villageglobal.com/legal/terms-of-service) |
