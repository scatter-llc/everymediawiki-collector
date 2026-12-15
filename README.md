# EveryMediaWiki collector

A standalone collector that keeps a registry of MediaWiki wikis in PostgreSQL
and records what each wiki's own API reports about it: siteinfo, extensions,
skins, libraries and statistics. Only *changes* are stored: each observed value
has a validity interval, and unchanged values are merely re-confirmed.

It reads from the wikis it monitors and from public wiki directories, and
writes to nothing but its own database. Exporters (Librarybase, Triplespace, a
WikiApiary-style frontend) are separate programs that read from the database.

> **Status:** phase 4 of 6. Sources, merging and the checker (`emw check`)
> are done. `emw report`, scheduling units and packaging are not written yet.

## Setup

Requires Python 3.11+ and PostgreSQL 12+ (developed against 16).

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[test]"
```

Create a database and a role, then initialize the schema:

```bash
export EMW_DATABASE_URL=postgresql://emw:secret@localhost/emw
.venv/bin/emw --init-db
```

`--init-db` applies any pending migrations and creates monthly partitions for
the next three months; it is safe to run on every deploy.

Optional settings live in a TOML file; see `config.example.toml`. Set your
address so wiki admins can reach you, in `contact_email` there or in the
environment:

```bash
export EMW_CONTACT_EMAIL=you@example.org
```

For local work, keep these exports in a git-ignored `.env` and run
`set -a; source .env; set +a` before `emw`: nothing loads it automatically.

## Sources

`emw sources sync` loads each source into `source_listing`, one row per entry,
refreshed on every sync (`first_seen` is kept, `last_seen` moves).

| Name | What | How |
|---|---|---|
| `wikiapiary` | WikiApiary's `Category:Website` pages | MediaWiki API, `{{Website}}` template parsed from wikitext |
| `wikimedia` | All Wikimedia wikis, closed and private ones included (flagged) | `action=sitematrix` on Meta-Wiki |
| `miraheze` | All Miraheze wikis, any state (flagged) | `list=wikidiscover` on Miraheze Meta |
| `wikibase-world` | Wikibase sites registered on Wikibase World | SPARQL |
| `wikibase-cloud` | wikibase.cloud hosted Wikibases | its public `/api/wiki` |
| `wikigg` | All wikis on wiki.gg | its public directory pages at `www.wiki.gg/wikis` (HTML; the farm's API has no wiki list) |
| `wikidata` | Wikidata items whose software is MediaWiki, with their official websites; dissolved ones flagged | SPARQL |
| `weirdgloop` | Weird Gloop's wikis, each language edition separately | Meta Weird Gloop's interwiki map, plus the links on weirdgloop.org |

```bash
emw sources list                        # the readers and their endpoints
emw sources sync                        # all sources
emw sources sync wikimedia miraheze     # some
emw sources sync --max-pages 2 wikiapiary   # a trial run (recorded as partial)
emw sources sync --no-merge             # load only
emw sources merge                       # merge loaded listings into wikis
```

Requests to a source host are at least `source_request_interval` seconds apart
(1 s by default). WikiApiary refuses most requests at that pace, so it gets
10 s unless a `[source_request_intervals]` table in the config file sets
another; the table can slow any source (see `config.example.toml`). Requests
send `EveryMediaWikiBot/<version> (+<contact_url>; <contact_email>)` as
User-Agent (without `; <contact_email>` when none is set). 429 and 5xx
answers, timeouts and MediaWiki `ratelimited`/`maxlag` errors are retried with
exponential backoff, honouring `Retry-After`.

Each sync is recorded in `source_sync`. Progress is committed page by page, so a
sync that fails or is interrupted resumes where it stopped (`--restart` to start
over). WikiApiary takes over an hour at 1 request per second. Only one sync per
source runs at a time.

**Captures.** `emw sources capture --out DIR` saves raw source pages as JSON
without touching the database, and `emw sources sync --from-dir DIR` loads such
a directory through the same parsers. Use it to record test fixtures, or to
fetch on one machine and load on another.

## Merging listings into wikis

After loading, `sources sync` merges listings into `wiki` and `wiki_domain`
(`--no-merge` skips this; `emw sources merge` runs it alone). The rules, in
full in `src/everymediawiki/merge.py`:

- **Each location belongs to at most one wiki.** A location is a (domain key,
  path prefix) pair.
- **A listing's primary location** comes from its API URL, or its site URL when
  it has none. Listings with the same primary location join the wiki that holds
  it, or a new `candidate` wiki is created, due for checking at once.
- **Secondary URLs** (a site URL next to an API URL; extra Wikibase World URLs)
  add locations to the listing's wiki, but **never merge two wikis**: if another
  wiki already holds the location, a row goes into `merge_conflict` (see
  [Conflicts](#conflicts)). Secondary URLs whose path differs from the listing's own are
  skipped, since `x.org/Main_Page` is far more likely a short URL than a wiki at
  `/main_page`.
- **A listing whose location changes** moves to the wiki at its new location;
  the old wiki keeps its domains as history.
- **Exclusions:** wikis from `exclude_sources` or on `exclude_domains` (none
  by default) get status `excluded` and are never checked. Removing an exclusion from the config makes those wikis
  candidates again. Exclusions set by hand (any other `status_reason`) are left
  alone.
- **Names:** a new wiki takes its name from the highest-ranked source:
  Wikimedia, Miraheze, wikibase.cloud, Wikibase World, WikiApiary. The checker
  later replaces it with the wiki's own `sitename`, except for Wikimedia wikis:
  language editions keep "[Language] [Project]" ("Sicilian Wiktionary"), since
  every Wikipedia's `sitename` is just "Wikipedia".

The merge is idempotent and runs one at a time.

## Checking wikis

```bash
emw check                 # every wiki whose next check is due
emw check --limit 100     # at most 100
emw check --wiki 12 345   # these wikis now, whatever their schedule (even excluded ones)
emw check --all           # every wiki that isn't excluded, ignoring the schedule
```

Each check is one `action=query&meta=siteinfo` request
(`general|statistics|extensions|skins|libraries|namespaces|interwikimap`), plus
`action=smwinfo` for wikis running Semantic MediaWiki.

**Finding the API.** A wiki is checked at its known API URL, then at API URLs
its sources gave. A wiki never reached before, or whose host answers but not at
its known API URL any more, is looked for: the `EditURI` link in its home page
head, then `<base>/w/api.php` and `<base>/api.php`. At most 8 requests per wiki.

**Politeness.** One request at a time per host and per IP address (so farms
never get bursts, custom domains included), at least `host_interval` seconds
apart; `check_concurrency` requests in flight overall. Hosts are resolved first
(`dns_precheck`) and unresolvable ones fail without a request. 429 and 503 are
retried after `Retry-After`, cooling the host down; nothing else is retried
within a run. Responses over `max_response_bytes` are dropped. Reads only.

**Outcomes and schedule.**

| Outcome | Status | Next check |
|---|---|---|
| answers `siteinfo` | `online` | after `check_interval_days` (7), or `stable_interval_days` (30) for wikis listed by `stable_sources` (Wikimedia) |
| `readapidenied` | `private`, reason = the error code | after `private_recheck_days` (30); not a failure |
| a farm subdomain answers from its farm's home wiki (a parent domain another wiki holds, as ShoutWiki redirects closed wikis), or from one of `farm_hubs` (`community.fandom.com`, where Fandom sends closed wikis) | `defunct` at once, API URL forgotten (`redirected` in `check_log`) | after `defunct_recheck_days` (90) |
| answers at the API of another wiki that holds the location it reports (a renamed Fandom wiki, a Miraheze wiki moved to its own domain) | merged into that wiki: its locations and listings move over, its own history is deleted (`merged` in the run summary) | with that wiki |
| fails | `unreachable`, reason = the error | after `retry_delays_days` (weekly) |
| fails with 404 or 410 on a `gone_on_404` domain (Fandom: `fandom.com`, `wikia.com`, `wikia.org`), which answers 404 for a closed wiki | `defunct` at once | after `defunct_recheck_days` (90) |
| fails `defunct_after_failures` (3) times in a row | `defunct` | after `defunct_recheck_days` (90), so revivals are noticed |
| a local proxy refused | unchanged (`skipped` in `check_log`) | unchanged |

All delays get ±10% jitter. A success resets the failure count.

**What is stored, change-only.** `wiki_fact` gets MediaWiki, PHP and database
versions, language, server, paths, site name, logo, skins, namespaces, the
interwiki map (prefix → URL) and SMW statistics; `wiki_component` gets
extensions, skins and libraries with their versions; `statistics` gets a row
when the counts differ from the last one. Values that change on every request
are not stored: request time, `max-page-id`, git hashes (Wikimedia's
`vcs-version` changes every deployment; `mw_version` shows the deployment), and
database patch versions (replicas differ; `10.11.16-MariaDB` is stored as
`10.11 (MariaDB)`). The wiki's own `server` becomes one of its locations unless
another wiki holds it: then the two are merged if that wiki answers at the same
API, and otherwise a conflict is recorded.

**Several workers.** Wikis are claimed with a lease (`lease_minutes`), so `emw
check` can run on several machines at once; a worker whose lease ran out does
not record its late result. A run keeps up to `check_pending` wikis claimed, so
a farm being checked at one request per second doesn't hold up the rest, but no
more of one farm than it can get through in half the lease (`farm_pending`; by
default 900, at an estimated 4 requests of `host_interval` per wiki). Claimed
past that, a farm's wikis would outlast the lease, be claimed again and be
checked twice.

## Conflicts

A conflict is a location that more than one wiki claims. Two kinds are settled
by rule, as the checker does when it finds them:

- **the same wiki twice**: every wiki in it answers at one API URL, so one is a
  second address of the other. They are merged into the wiki holding the
  location.
- **a farm hub**: the location is one of `farm_hubs`; the wikis redirecting to
  it are defunct.

The rest are different wikis that a source tied together (often a Fandom
language wiki listed with the English wiki's address). Look at them and close
them; a closed conflict is never raised again for the same wikis.

```bash
emw conflicts list                  # open conflicts, with each wiki's status, domains and API
emw conflicts apply                 # settle what the rules settle
emw conflicts keep-separate 12 15   # close these as different wikis
```

## Librarybase export

`emw librarybase` writes the registry to [Librarybase](https://librarybase.org)
as one item per wiki. It logs in with a bot password from the environment
(quote the user name: bot names may contain spaces):

```bash
export EMW_LIBRARYBASE_USER="User@BotName" EMW_LIBRARYBASE_PASSWORD=...
emw librarybase import-components map.json   # once: extension and skin items
emw librarybase export --dry-run             # read only: what would be written
emw librarybase export --wiki 244 581        # these wikis only
emw librarybase export --limit 100           # stop after 100 items created or edited
emw librarybase match --dry-run              # which existing items would be linked
```

`export` first links existing wiki items (P19 = Q414 plus a host, family,
database code or domain) to wikis by domain (P72), site address (P41),
exact match (P1) or database code (P34, within its host); then it brings each
linked item up to date and creates an item for every online wiki without one.
A wiki an existing item can't be told apart from is not created. A wiki left
with two items (two wikis merged after both were exported) is reported and
skipped until the items are merged on Librarybase.

Each item gets: English label (the site name) and description
(`MediaWiki wiki at <location>`); P19 item type; P72 every location the wiki
reported or its farm lists; P73 API; P41 site; P35 title in the wiki's
language; P37 host; P34 database name (Wikimedia, Miraheze); P74 availability
with start and end times; P75 MediaWiki version; P76/P78 extensions and skins
with P77 version and an end time when removed; P1 links to Wikidata, Wikibase
World and Miraheze Communities; P24 Internet Archive dump. Each statement cites
the record it came from: "stated in" the source's wiki or website (WikiApiary,
Miraheze Meta, Meta-Wiki, Wikibase World, Wikidata, Wikibase.Cloud, wiki.gg,
Weird Gloop Meta) with the record's reference URL (P64), or, for what a check
learned, the wiki's own `api.php?action=query&meta=siteinfo` URL; and when it
was retrieved (P65). References written before 2026-12-14 cited a dataset item
(P22); the export replaces those on its own statements once, keeping their
retrieved dates.

The export is additive: it never removes a statement, and it changes only
statements it wrote, whose claim ids it records in `lb_claim` (on items
exported before ids were recorded, they are inferred once from the old P22
references), so values others entered are left as they are. Each export looks
the "stated in" property up by its English label (as the World News exporter
does), and nothing is written until it exists; `emw librarybase stated-in
--create` creates it if no property has that label; `--dry-run --diff-file
FILE` writes each edit it would make as JSON lines for review. `unreachable` is not written: it is usually a passing failure. A
wiki whose statements haven't changed since the last export is skipped without
reading its item; one whose item already says it all gets no edit. Edits are at
least `librarybase_edit_interval` seconds apart (default 1) and use `maxlag`.

## World News

`emw news` runs [World News](https://librarybase.org/wiki/Project:Analytics/World_News), a register of news websites, on the same database. It uses its own `news_*` tables. A website is identified by its domain key alone; subdomains are separate websites. Only sources whose data may be reused are read.

| Source | What it gives |
|---|---|
| `news-wikidata` | Items in news classes (`news_wikidata_classes`; by default news agency, news website, online newspaper, daily newspaper and news media) with an official website. Every value read is kept as given. |
| `news-gdelt` | GDELT's May 2018 list of the news domains it monitors, by country (FIPS 10-4). |

```bash
emw news sync                             # stage listings; new domains become candidate sites
emw news check --source news-wikidata     # GET each home page; --limit, --all, --site
emw news promote                          # mark online sites that qualify for an item
emw news match                            # Wikidata matches for promoted sites; place codes
emw news report                           # per-source report (--json)
```

The check records the final host, `<html lang>`, `og:site_name`, the title, generator meta tags, RSS/Atom feed links, and what the page's schema.org data says about its publisher (type, `sameAs` links other than Wikibase ones, logo, policy pages). From `robots.txt` it records the sitemaps named there and which AI crawlers it keeps out of the whole site. A 401, 403, 406, 429 or 451, or a bot wall or challenge page, counts as answering.

A site is promoted once it answers and one of these holds:
- a seed source (Wikidata) lists it;
- two independent sources list it;
- GDELT lists it and the site itself says it publishes news, with a news sitemap or a schema.org `NewsMediaOrganization`. GDELT alone isn't enough: its list dates from May 2018, and about half of its sites that still answer aren't news outlets.

Listings on social and hosting platforms (`facebook.com/...`) never become sites.

`emw news export` writes the promoted sites to Librarybase. Run it with `--dry-run` first, and `--samples FILE` to see example edits.
- **Website items.** Each promoted site gets one (P19 container, P72 domain name).
- **Wikidata stubs.** Each Wikidata entity the sites point at gets a stub item linked by P1: publications (container), publishers and owners (person or organization), classes, places, and the GDELT source.
- **Existing items first.** Items already on Librarybase with the same domain or Wikidata link are found through the query service and used instead of new ones. That includes EveryMediaWiki's wiki items and the older news items.
- **References.** Every statement says where it came from: *stated in* the source, the *reference URL* of the record, and the date *retrieved*. What the checker saw is referenced by the URL it fetched.
- **Additive.** The exporter records the claims it writes (`news_lb_claim`), and changes only those. It never removes anything.
- **Properties.** It creates its own properties unless properties with those labels exist. These are stated in (P79), classified as, label in source, published by, place served, redirects to, feed URL and news sitemap URL (P80–P86). There are also nine for what the sites say about themselves (P87–P95): sitemap URL, home page title, generator, bot wall, disallows crawler, schema.org type, same as URL, logo URL and publishing policy URL.

## Reports

```bash
emw report                # the last 7 days
emw report --since 24h    # or 2w, or an ISO date
emw report --json         # the same figures as JSON, for dashboards
```

The report shows wikis by status; per source, its listings, the wikis it lists
(only it, online, private, defunct) and listings without a usable location; how many
wikis each number of sources lists, and which sources overlap; the last sync of
each source and its last complete one; recent checks by outcome with median
time, and failures by error; the backlog of due and late checks; wikis that
went defunct or came online; open merge conflicts; and MediaWiki versions in
use. Read-only.

## Maintenance

```bash
emw maintain --dry-run    # say what would be dropped
emw maintain
```

Creates monthly partitions three months ahead (the checker does too) and drops
`check_log` months older than `check_log_retention_months` (13). `statistics`
is data and is never pruned. Rows that fell outside the monthly partitions are
reported.

## Running on a schedule

`deploy/` has systemd units and a crontab for a host with the package installed
in `/opt/everymediawiki/.venv` and a system user `emw`:

| Unit | When | Runs |
|---|---|---|
| `emw-sync.timer` | Mondays 03:17 UTC | `emw sources sync` (then merge) |
| `emw-check.timer` | hourly | `emw check` (only due wikis; most runs are short) |
| `emw-maintain.timer` | Sundays 04:41 UTC | `emw maintain` |

```bash
sudo install -d -m 0750 -o root -g emw /etc/everymediawiki
sudo install -m 0640 -o root -g emw deploy/everymediawiki.env.example /etc/everymediawiki/env
sudoedit /etc/everymediawiki/env   # set the real database password
sudo cp deploy/systemd/emw-* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now emw-sync.timer emw-check.timer emw-maintain.timer
```

Run `emw --init-db` after each upgrade; the services refuse to run against an
outdated schema. A check run still going when the next is due is not started
twice (systemd skips a running oneshot; the crontab uses `flock`), and several
check workers on different machines are safe anyway because wikis are leased.
Logs go to the journal: `journalctl -u emw-check`.

## Data model

| Table | Holds |
|---|---|
| `wiki` | One row per wiki: canonical API URL, status (`candidate`, `online`, `private`, `unreachable`, `defunct`, `excluded`), schedule and failure count |
| `wiki_domain` | Every location a wiki answers on: literal domain, *domain key* and *path prefix* |
| `source_listing` | One row per entry in each source (WikiApiary, Wikimedia, Miraheze, …), with the source's own flags and raw record |
| `source_sync` | One row per sync run of a source: status, progress, resume cursor |
| `merge_conflict` | Locations tied to more than one wiki; `resolution` says how each was settled (merged, farm hub, kept separate) |
| `component`, `wiki_component` | Extensions, skins, libraries and SMW, deduplicated, with validity intervals per wiki |
| `wiki_fact` | Other siteinfo values (MediaWiki, PHP and database versions, language, server, namespaces, …) with validity intervals |
| `statistics` | Page, edit and user counts; a row only when counts change; partitioned by month |
| `check_log` | One row per check attempt; partitioned by month |

**Identity:** a wiki is matched across sources by its *location*, the pair
(domain key, path prefix). See `src/everymediawiki/domains.py`.

- *Domain key:* the host, lowercased, IDNA-encoded (punycode), with one leading
  `www.` removed. Literal domains, which keep `www.`, are stored too.
- *Path prefix:* separates wikis that share a host, such as Fandom language
  wikis (`x.fandom.com/es/`) or farms with a directory per wiki
  (`example.org/wiki1/w/`). It is `""` for a wiki at the host root. It is derived
  from a URL by cutting at the first `*.php` segment or `/wiki/<Title>`, then
  dropping a trailing install directory (`w`, `mw`, `wiki`, `mediawiki`), so
  `…/w/api.php`, `…/wiki/Main_Page` and the bare host all give `""`.
  A main-page URL using root short URLs (`x.org/Main_Page`) is misread as a
  prefix, so readers prefer API URLs where a source has them, and the checker
  settles the prefix from the wiki's own `scriptpath`.

**Intervals:** a row with `valid_to IS NULL` is current. When a check sees the
same value, only `last_confirmed` moves. When a value disappears, `valid_to` is
set; a new or different value opens a new row.

**Partitions:** `statistics` and `check_log` are partitioned by month.
`emw --init-db` (and later the checker) creates partitions up to three months
ahead. Rows outside that range go to a `*_default` partition. If the collector
stops running for more than three months, move those rows out before the next
partition can be created.

## Exporter interface

```sql
SELECT wiki_id, changed_at FROM wikis_changed_since('2026-12-01T00:00:00Z');
```

returns every wiki whose status, domains, components or facts changed after the
given time, with the time of its latest change. Re-confirming unchanged data
does not count as a change. An exporter stores the time of its last run and
passes it here next time.

## Tests

```bash
.venv/bin/pytest
```

Tests that need PostgreSQL run only when `EMW_TEST_DATABASE_URL` is set. The role
needs `CREATEDB`: every test creates and drops its own database, so the
database named in the URL is never modified. It also needs `pg_signal_backend`
(`GRANT pg_signal_backend TO emw`): dropping a test database stops any
autovacuum worker still on it, and without that role the drop fails at random.

```bash
EMW_TEST_DATABASE_URL=postgresql://emw:emw@localhost/emw .venv/bin/pytest
```

`tests/test_e2e.py` runs the `emw` command line from an empty database through
several simulated weeks: every source loaded from `tests/fixtures`, every wiki
checked against a simulated web (private, dead and non-wiki hosts included),
then unchanged re-runs that the exporter must not see, an upgrade it must see,
failures to `defunct` and a revival, a report and maintenance. No real wiki is
contacted by any test.

## License

MIT. Derived from the WikiApiary MediaWiki extension's scraper scripts; see
`NOTICE` and `COPYING`.
