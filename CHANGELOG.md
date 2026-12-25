# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
adheres to [Semantic Versioning](https://semver.org/).

Versions up to 0.5.1 were published under the Apache License 2.0, from a
history that is not in this repository: their tags are not here, and their
container images keep the licence their label names.

## [Unreleased]

## [0.7.0] - 2026-12-25

### Removed
- **Breaking:** the client of the historical gateway (`www.myelectricaldata.fr`,
  *V1*). It served no Enedis data after 2026-11-25 and has closed: its address
  now serves the current gateway's web pages, which no pass could read. A
  configuration with `gateway.version: 1`, or with `gateway.base_url` set to
  the old address, is refused at start with what to change: remove the key, and
  set `gateway.token` to the client secret of an account on
  `www.v2.myelectricaldata.fr`. `gateway.version: 2` is still accepted, and no
  longer needed. The cache is untouched: nothing already read is lost.
- **Breaking:** `releve purge-cache --resource <one resource>`, `--start` and
  `--end`. The gateway deletes a usage point's whole remote cache and nothing
  narrower: `releve purge-cache <PDL>` does that, and `--resource all` is still
  accepted.
- **Breaking:** what the historical gateway alone told about a consent — its
  end date, its own count of calls and quota, a ban. The gateway tells whether
  its account may read the usage point and nothing more, so these were empty
  or constant, `quota_reached: false` included while the quota was spent:
  - `GET /api/v1/usage-points/{pdl}/consent` answers `usage_point`, `valid`
    and `information`;
  - the published state (API and MQTT) keeps `consent_valid` and loses
    `consent_banned`, `consent_expires_at`, `quota_reached`, `quota_limit` and
    `call_number` — the calls and blocks of the day are in `/metrics` and
    `releve status`;
  - the metric `releve_consent_expires_timestamp_seconds`, which nothing
    filled: alert on `releve_consent_granted == 0`;
  - the integration's *Consent expiry* and *Gateway calls today* sensors,
    forever unknown: they are removed from Home Assistant's entity registry.

### Changed
- `releve check` prints the gateway's address without a version; `releve
  status`, the web page and `/metrics` always show the account's shared budget.
- `releve status` and a usage point's page say why a consent is invalid, in
  place of an expiry that was always empty.

### Fixed
- A load curve turned on at Enedis within the last week, and the daily data of
  a meter activated within the year when `contract: false` hides the
  activation, are read from their first day. Enedis refuses the newest window
  whole, as it starts before that day, and no later day was there to search
  it from: every pass failed (`Enedis refused the window`) and brought
  nothing — for up to a week for the load curve, and for the daily data
  until the meter was older than the history window. The window's newest day
  is now asked alone; once it has come, the search by halves finds the first
  day, and the days before it are confirmed gaps at once. A dataset Enedis
  holds nothing of is still reported at every pass, at the cost of that one
  more call.

## [0.6.1] - 2026-12-25

### Fixed
- V2: a load-curve day Enedis has not published yet is awaited, no longer a
  failure. The gateway relays Enedis' 404 as `ENEDIS_ERROR`, so each pass
  before the morning's publication was journaled as failed (`the gateway
  answered ENEDIS_ERROR`), warned about in the log and listed by `releve
  status`, night after night; the last successful sync — the integration's
  sensor, the metric to alert on — stayed at the evening's until the morning.
  Such a pass is now a success that says `not published yet`; a day still
  missing two days later is reported as owed, as on V1.
- V2: a period Enedis refuses for good — before the load curve was collected
  (`ADAM-ERR0191`), beyond the history it keeps (`ADAM-DC-0016`) — and a range
  it holds nothing for are asked once, then recorded as confirmed gaps. Relayed
  as `ENEDIS_ERROR` too, they were asked again at every pass, each one a
  failure spending the daily budget, for as long as they stayed in the history
  window.
- A window Enedis refuses because it starts before its own history — before
  the load curve was collected, a day nothing tells — no longer gives up the
  days Enedis holds in it. Next to a day the cache holds, a refused window is
  asked again by halves, down to the first day of that history: a handful of
  calls, once, even for a year of daily data. The days before it become
  confirmed gaps, as before; the older windows still cost one call each.
- A refusal by releve's own quota (a spent budget, a block still running) named
  its usage point twice in the log, the journal and `releve sync`:
  `<pdl>: <pdl>: throttled upstream on …`. It is named once.

## [0.6.0] - 2026-12-24

### Changed
- `releve serve` no longer waits for its next scheduled pass after a throttle.
  When the earliest refusal a pass met (a throttle, a spent quota) lifts before
  that pass, one pass runs a minute after it lifts, then the schedule resumes:
  V2 throttles the load curve for minutes at a time, and its days waited
  `interval_hours` (4 h by default). Never more than one pass between two
  scheduled ones, whatever it meets.

## [0.5.3] - 2026-12-24

### Fixed
- V2: an offer flagged inactive as `0`, `"0"` or `"false"` — spellings the
  gateway's other flags take — is never taken for the Tempo offer in force.
- An off-peak schedule with a long run of blanks after an hour took a time
  growing with the square of its length to read: tens of thousands of blanks,
  in the gateway's contract or in `offpeak_hours`, held a pass for seconds. It
  is read in linear time, and reads as before.

### Security
- The image is rebuilt with Debian's fixed `passwd` and `login.defs`
  (CVE-2026-150246, a local privilege escalation in the account tools of
  shadow-utils, rated high). The 0.5.2 image carries the flawed packages:
  Debian fixed them after it was built. releve runs as an unprivileged user
  and never runs those tools, so nothing in releve leads to the flaw; pulling
  0.5.3 removes the packages that have it.

## [0.5.2] - 2026-12-11

### Changed
- releve is published under the MIT License, and this is the first version
  under it. Nothing changes in what it does: 0.5.2 is 0.5.1 with its
  dependencies updated.

### Fixed
- The container image names its licence correctly: its
  `org.opencontainers.image.licenses` label said Apache-2.0 where the project
  and the `LICENSE` file inside the image say MIT.
- The install commands of the README and the example `docker-compose.yaml`
  name a version that exists at this address. They pinned `v0.5.1`, which has
  no tag here.

## [0.5.1] - 2026-12-11

### Added
- `usage_points[].offpeak_hours` sets the peak / off-peak schedule when the
  gateway has none. Enedis notation (`HC (22H00-6H00)`) and V2's JSON shape
  (including seasonal winter / summer ranges) are accepted.

### Fixed
- V2: Tempo prices are found again. EDF's regulated Tempo offer is named "Tempo"
  on the gateway ("Tarif Bleu" names its Base and HC/HP options), and ended or
  coming grids are listed beside it: the offer taken is the one in force today.
- V2: the contract, identity and contact are read again. The gateway fills a
  situation's `usage_point_id` with a 10-digit number that is no usage point id;
  only a situation naming another usage point is refused now.
- V2: off-peak hours are kept when Enedis leaves `comptage` empty. The schedule
  on the account's PDL list (set on the V2 dashboard) fills the contract; a
  poorer contract answer no longer erases hours already cached; and the parser
  accepts V2's `22h30-06h30` / seasonal JSON, so yesterday's peak / off-peak
  split works again.

## [0.5.0] - 2026-12-11

### Added
- Confirmed gaps are visible: the dashboard and the usage-point page name them,
  `releve status` prints a count when there is one, `/api/v1/usage-points`
  carries a per-dataset `status` (newest day, missing, confirmed gaps), and
  `/metrics` exposes `releve_confirmed_gaps`. They were already kept out of the
  fetch backlog; operators could not see them without opening the database.
- The dashboard shows V2's shared `account` call budget (calls past the
  gateway's cache), the same figure `releve status` and `/metrics` already
  report.
- The V2 gateway, `www.v2.myelectricaldata.fr`. The historical gateway has served
  no Enedis data since 2026-11-25: Enedis retired the APIs it relayed. V2 needs
  its own account and Enedis consent; `gateway.token` takes the account's client
  secret. Its answers are read in Enedis' 2026 shapes, its envelope errors are
  typed like V1's statuses (quota, throttle with its retry time, refused
  consent, refused window, nothing held), and a partial answer is never taken
  whole, so its missing days never turn into gaps. Load-curve points, which V2
  stamps at their interval start in wall-clock time, are moved back to their end,
  so the October repeated hour reads as before. The consent check is the
  account's list of usage points: V2 keeps no consent dates. The Tempo season is
  counted from its colored days; Tempo prices are EDF's regulated offer. Its 50
  daily calls past the cache are per account: releve counts them in an `account`
  bucket shared by every usage point and Ecowatt, shown by `releve status` and
  `/metrics`. The gateway's messages never reach errors, the journal or logs —
  they may echo personal data; only its codes and Enedis' do.

### Changed
- **`gateway.version` defaults to 2.** A V1 token is refused by V2 with a message
  that says so; `gateway.version: 1` keeps the old gateway, for its Tempo and
  Ecowatt, until it closes. `gateway.base_url` now defaults to the version's
  address. On V2, `releve purge-cache` deletes a usage point's whole remote cache
  only.

### Fixed
- A gateway outage turned its days into confirmed gaps. From 2026-11-25 the
  historical gateway answered 404 to every window, old and new; once the outage
  outlived the seven settling days, each load-curve day it had not delivered was
  recorded as a day Enedis has nothing for, and never asked again. A day the
  gateway holds nothing for is now final only once it is settled **and** the
  gateway has served this meter's data for that day or a later one. Gaps
  recorded later than the meter's newest data are dropped at the next pass, so
  the days lost to that outage are asked again.
- Days the gateway should hold by now were journaled as « not published yet », a
  successful pass: two weeks of 404 went by as success. Enedis publishes a day by
  the next morning; a day older than two days and later than the meter's newest
  data that the gateway does not deliver — answered 404, or left out of an empty
  success as the V2 gateway answers — is now the dataset's problem, `the gateway
  holds nothing for <first> → <last> (<n> days it should hold by now)`, and the
  pass fails. Yesterday and the day before are still awaited quietly.
- A token Home Assistant rejected was offered again at every pass. Home Assistant
  bans an address after a few failed logins: on 2026-11-23 a revoked token got
  releve's address banned, and it stayed banned once the token was replaced. The
  `home_assistant` exporter no longer offers a rejected token before releve
  restarts, and says so; an HTTP 403 at the connection is named as a likely ban,
  with the file to clear (`ip_bans.yaml`).

## [0.4.0] - 2026-12-11

### Added
- `/metrics` reports each usage point's consent: `releve_consent_granted` (1 or
  0, as of the last check) and `releve_consent_expires_timestamp_seconds`, so
  an alert can ask for a renewal weeks before syncing stops.

### Changed
- The example `docker-compose.yaml` runs releve with a read-only root
  filesystem, no Linux capabilities and no privilege escalation; CI's image
  smoke test runs the image the same way. The image's user is now the numeric
  `1000:1000` (the same account as before), so a runtime can verify it is not
  root.
- The image is built with uv 0.13.14.
- The wheel carries `NOTICE` beside `LICENSE`. `NOTICE` now says that the
  image's Debian packages keep their own licenses.
- `SECURITY.md` states a response time, what is in scope and how a report is
  handled.
- The Home Assistant integration is tested against Home Assistant 2026.11.3,
  through `pytest-homeassistant`, the test package Home Assistant now publishes
  from its core. `pytest-homeassistant-custom-component` was declared broken by
  its author on 2026-11-03 and stayed on 2026.10.4.
- Development: commit messages are checked (hook and CI), the workflows and the
  Dockerfile are linted (actionlint, zizmor, hadolint, pinned in `mise.toml`),
  production licenses are held to an allow-list, the image is scanned by Trivy
  before a release and nightly, tests run in a random order, and a release
  takes its notes from this file. `gh workflow run release.yml` rehearses a
  release without publishing anything.

### Fixed
- MQTT: a missing or unreadable `mqtt.tls_ca_certs` file failed the whole sync
  pass, so the other exporters stopped too and `/healthz` answered 503. It is
  now that exporter's failure only, journaled like any other.
- MQTT: turning `sync.rte_signals` off left the last Tempo color and Ecowatt
  level retained on the broker, shown as today's by Home Assistant for good.
  Their discovery and state messages are now cleared.
- With `contract: false`, the contract cached before was still served by
  `/api/v1/usage-points/{pdl}/contract`, published in the state (MQTT and the
  JSON API) and used to split peak and off-peak energy. It no longer is, as
  the README states.
- A `web.auth_token` with characters beyond ASCII was refused as a Bearer
  token — the way the Home Assistant integration sends it — while HTTP Basic
  accepted it.
- Gateway: an HTTP 409 (the gateway's daily quota is spent) on a `/cache` path
  was retried on the live path, one call after the gateway said there were
  none left, and the block it had just set was dropped. It now holds until UTC
  midnight. Only a 429 kept in `/cache` is retried live, as before.
- Gateway: an HTTP 200 whose body is not UTF-8 (a maintenance page, say) or a
  `nextAccessTime` naming an impossible date crashed the whole pass; the first
  is now a gateway error for that usage point, the second falls back to
  `Retry-After` or the fixed delay.
- `releve ha-boundary --set` while the daemon was exporting to Home Assistant
  could be undone: the export wrote its old cursor back over the reset, and
  the promised rewrite after the new boundary never came. A cursor moved
  during a delivery is now kept, and the export summary says so.
- A meter whose contract was activated within the history window (a move,
  for instance) could fetch nothing at all: the window reaching before the
  activation was refused as a whole, every pass, the days after it included.
  The history window now starts at the contract's last activation date, from
  the cached contract (on by default; with `contract: false` it cannot be
  known). Days before it are no longer counted as missing.
- One window the gateway kept failing (an HTTP 500, an unreadable answer)
  stopped its dataset: the older windows were never asked, pass after pass.
  They are now, and only that window is asked again. The journal also keeps
  what a dataset cached before a failure or a spent budget ended it; it showed
  only the failure.
- Home Assistant integration: a sensor whose key releve started publishing
  after the integration was set up — the contract fetched by a later pass,
  grid signals or a dataset turned on, a usage point added — only appeared
  after a restart of Home Assistant. It now appears at the next poll.
- InfluxDB: an HTTP 422 on a write (InfluxDB wrote the batch's acceptable
  points and rejected the others, beyond the bucket's retention for instance)
  failed the export every pass, so no later point was ever delivered. It is
  now reported in the export summary and the next batches go on. A delete
  answered 408 or 429 is tried again at the next pass instead of being taken
  for a final refusal.

### Security
- The image takes Debian's security fixes when it is built, rather than days
  later when the `python` base image is rebuilt with them, and it no longer
  ships pip: releve never uses it, and it bundles its own urllib3, msgpack and
  setuptools. Trivy now finds no fixable high or critical vulnerability in it.
- Development dependencies: filelock 4.3.0 closes 30 advisories (pulled in by
  pre-commit and pip-audit; never part of the wheel or the image).

## [0.3.4] - 2026-10-17

### Changed
- **Python 3.14 only.** releve is built, tested and shipped on one Python,
  3.14.8 (`.python-version`); 3.12 and 3.13 are no longer supported. Nothing
  changes for the Docker image, which already ran 3.14. An installation made
  with `uv tool install` moves to Python 3.14 at its next upgrade — uv fetches
  it by itself. The Home Assistant integration is unaffected: it runs on Home
  Assistant's own Python.
- The image is built from `python:3.14.8-slim-trixie` with uv 0.13.1, both
  pinned by digest, and every dependency is pinned to an exact version
  (`==` in `pyproject.toml`).
- The Home Assistant integration is tested against Home Assistant 2026.10.2.
  Config flows use probatio, the validator those flow types expect.
- Development: `mise.toml` names the toolchain (uv 0.13.1, gitleaks 8.30.1,
  and mise 2026.10.2 or later through `min_version`), and a test holds the
  versions repeated in the Dockerfile, CI and pre-commit to their source.

## [0.3.3] - 2026-09-27

### Fixed
- A load-curve window for an unsettled missing day (within `SETTLE_DAYS`) no
  longer goes through the gateway's `/cache`. Observed live: the cache
  kept serving HTTP 429 for the same window for eight days, so the curve never
  advanced while daily totals still reached Home Assistant.
- When `/cache` itself answers 429, the live path is tried once in the same
  call (the short upstream block from the cached refusal is cleared first).

## [0.3.2] - 2026-09-27

### Changed
- Home Assistant devices and MQTT discovery no longer claim Enedis/Linky
  branding: manufacturer is `releve`, model is `Electricity meter cache`, and
  the default name is `Meter {pdl}`.
- Quickstart: a mode-600 `config.yaml` must be owned by uid 1000 when the
  account is not already that uid — otherwise the bind-mounted file is
  unreadable in the container and releve restart-loops on `Permission denied`.
  Passing `RELEVE_GATEWAY__TOKEN` instead of putting the token in the file is
  the other way.
- `NOTICE` lists copyright and third-party attributions; the Makefile is the
  local entry point and mirrors CI.

### Fixed
- CI's hassfest pin: Dependabot had moved it to the unrelated tag `1.0.0`
  (2020), which broke the Home Assistant job.

## [0.3.1] - 2026-09-19

The first release published since 0.2.0. 0.3.0 was tagged but never published:
a test of the Home Assistant integration failed about one run in eight and
stopped its release, and a tag does not move. 0.3.1 is 0.3.0 with that test
fixed — what changed for users, schema migration included, is listed under 0.3.0.

### Fixed
- The integration's reauthentication test waits for the reload a successful
  reauthentication schedules, and checks the entry comes up with the new token.
  It ended while Home Assistant was still reloading, which left a timer behind.

## [0.3.0] - 2026-09-19

Tagged, not published — see 0.3.1.

This release has a schema migration (version 3): take a `releve backup` first —
with 0.2.0, which has no such command, stop releve and copy the database file.

### Added
- `releve backup DEST`: a consistent copy of the database through SQLite's
  backup API, safe while the daemon runs, checked with `PRAGMA integrity_check`,
  private (0600), never overwriting, and changing nothing in the database. `-`
  streams it to standard output (`docker exec releve releve backup - > copy.db`).
  The README says how to back up, restore and upgrade.
- Load-curve points dropped from the cache are journaled (schema version 3).
  Home Assistant rewrites their day, and the InfluxDB exporter deletes them
  through `/api/v2/delete`. A destination without that endpoint, such as
  VictoriaMetrics, is reported in the export summary.

### Changed
- Recent days the gateway holds nothing for yet (HTTP 404) are no longer a
  failure: the outcome succeeds and says `(not published yet)`, and the next
  pass asks again. Observed live, this was the first pass of every night. A
  refused window (HTTP 400) on recent days stays a failure; settled days become
  confirmed gaps either way.
- Retry times in messages are in Paris time and say so (`throttled upstream
  until 2026-09-19 11:00 (Paris)`), like every other instant releve shows; they
  were in UTC next to Paris event times. The image sets `TZ=Europe/Paris`, so
  the log agrees with them.
- The daemon no longer warns at every start when it listens beyond loopback
  without `web.auth_token` — the image always does, and there the published
  port decides. One line states it instead, as `releve check` does:
  `releve 0.3.0 — http://0.0.0.0:8080 (no authentication: open to whoever reaches it)`.
- The Home Assistant integration and the server no longer have to run the same
  version: `/api/v1` is their contract, and either side can be upgraded alone.
- `docker-compose.yaml` and the README pin the current release instead of
  `:latest`; a test keeps them equal to the project version.
- Partially published load-curve days ride along in windows planned for missing
  days: they cost no call of their own, skip the gateway's cache, and no longer
  count among the days still to fetch in `releve status`, the dashboard and
  `/metrics`.
- A day's cached load curve only ever gets better: an answer that is not a
  complete grid never touches a complete day, a coarser grid never replaces a
  finer one, and fetching an unchanged day again changes and exports nothing.
- With the Home Assistant exporter enabled, a configuration with
  `consumption_detail` but not `consumption`, or `production_detail` but not
  `production`, is refused. A day whose load curve is incomplete is exported
  from its daily total; without one, it was exported as 0 kWh.

## [0.2.0] - 2026-09-18

### Added
- A Home Assistant integration, installable with HACS (`custom_components/releve`,
  `hacs.json`): set up from the UI with releve's URL (and `web.auth_token` if
  set), it shows each usage point's state and the grid signals as native
  sensors — no MQTT broker needed. Tested against Home Assistant 2026.9 with
  `hassfest`, the HACS validation and `pytest-homeassistant-custom-component`.
- `GET /api/v1/usage-points`, `GET /api/v1/usage-points/{pdl}/state` and
  `GET /api/v1/rte/state`: the configured usage points and the state MQTT
  publishes, as JSON. The state is computed in one place (`releve.state`) for
  both.
- Full MyElectricalData coverage beyond metering: `valid_access` (consent),
  contracts, identity, contact, addresses, Tempo season and prices, hourly
  Ecowatt detail, and `DELETE` remote-cache endpoints (`releve purge-cache`).
- Local cache tables for consent, contract, customer data, Tempo season/prices
  and hourly Ecowatt; weekly customer refresh; consent checked on every pass that fetches;
  Tempo season and prices refreshed once a day.
- Peak/off-peak energy on MQTT when the contract and load curve allow it;
  JSON API routes for consent/contract/customer/curve/max-power/Tempo extras.
- Importable Grafana dashboard for InfluxDB in `contrib/grafana/`.
- `GET /api/v1/rte/ecowatt/hours`: the hourly Ecowatt signal of a range of Paris days.
- A contract or customer resource the gateway cannot give is asked again a day
  later rather than on every pass, and shown on the usage point page.
- Shared load-curve arithmetic (`curve.py`) and tariff helpers (`tariffs.py`).

### Changed
- Consent: an answer without a readable `valid` or `ban` flag is refused; an
  unreadable informational field (call count, quota, dates) is logged and left
  unknown instead of stopping metering.

### Fixed
- A load-curve day published only partially was never asked for again, so Home
  Assistant kept that day as a single total at 23:00. It is now fetched again
  until its curve is complete or the day is settled (7 days). After upgrading,
  recent incomplete days re-enter the backlog and may use a few of the daily
  gateway calls. A complete-grid answer replaces that day's points so an
  irregular earlier answer cannot poison the day.
- Daily Ecowatt signals were dated one day early: the gateway keys each day by
  the day before. Days are now dated by their hourly detail, the range asked is
  shifted accordingly, and upgrading moves every cached Ecowatt day — including
  those imported from the legacy layout — one day later.

## [0.1.0] - 2026-09-13

First release.

- Quota-aware client for the MyElectricalData gateway: every call reserved in
  the database before it is sent, persisted upstream blocks, one pass at a time.
- Local SQLite cache kept complete over the history window — daily energy,
  30-minute load curve, daily peak power, Tempo and Ecowatt — with confirmed gaps.
- Exporters that resume from a cursor: Home Assistant long-term statistics
  (hourly, continuing existing series after a pinned boundary), MQTT with
  discovery, InfluxDB/VictoriaMetrics line protocol.
- Read-only web interface, JSON API, Prometheus metrics, health check, optional
  token authentication.
- CLI: `init`, `check`, `sync`, `status`, `serve`, `ha-boundary`, `version`.
- One-way import of databases in the earlier SQLAlchemy layout, with a backup.
- Container image for amd64 and arm64.

[Unreleased]: https://github.com/ngsanogo/releve/compare/v0.7.0...HEAD
[0.7.0]: https://github.com/ngsanogo/releve/releases/tag/v0.7.0
[0.6.1]: https://github.com/ngsanogo/releve/releases/tag/v0.6.1
[0.6.0]: https://github.com/ngsanogo/releve/releases/tag/v0.6.0
[0.5.3]: https://github.com/ngsanogo/releve/releases/tag/v0.5.3
[0.5.2]: https://github.com/ngsanogo/releve/releases/tag/v0.5.2
