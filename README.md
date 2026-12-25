# releve

[![CI](https://github.com/ngsanogo/releve/actions/workflows/ci.yml/badge.svg)](https://github.com/ngsanogo/releve/actions/workflows/ci.yml)
[![CodeQL](https://github.com/ngsanogo/releve/actions/workflows/codeql.yml/badge.svg)](https://github.com/ngsanogo/releve/actions/workflows/codeql.yml)
[![Release](https://img.shields.io/github/v/release/ngsanogo/releve?include_prereleases)](https://github.com/ngsanogo/releve/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.14](https://img.shields.io/badge/python-3.14-blue.svg)](.python-version)

*releve* (from *relevé*, a meter reading) keeps a complete local history of a
French electricity meter and feeds it to Home Assistant, MQTT and
InfluxDB/VictoriaMetrics.

Readings come from the [MyElectricalData](https://www.v2.myelectricaldata.fr)
gateway, which publishes yesterday's data once a day and allows 50 calls a day
that reach Enedis. So releve is built around one small data-engineering problem:
fetch each day exactly once, never waste the budget, store everything locally,
and let every consumer read from that local copy. It tries to stay simple,
reproducible and pleasant to maintain — one process, one SQLite file, one
configuration file.

## How it works

```mermaid
flowchart LR
    G[MyElectricalData gateway] -->|every call reserved by the quota governor| S[sync pass]
    S --> DB[(SQLite cache)]
    DB --> HA[Home Assistant statistics]
    DB --> MQ[MQTT + discovery]
    DB --> IN[InfluxDB / VictoriaMetrics]
    DB --> W[web page, JSON API, /metrics]
    W --> HACS[HACS integration]
```

- **The quota is never overspent.** Each gateway call is reserved in the
  database before it is sent, in the same transaction that checks the daily
  budget — even when a manual `sync` and the daemon run at the same time. An
  upstream throttle becomes a persisted block; nothing retries in a loop. When
  a block lifts before the next scheduled pass, the daemon runs one pass a
  minute after it — one, whatever that pass meets — so a throttle of a few
  minutes no longer holds the days back for hours.
- **The history stays complete.** Each pass fetches every missing day of the
  history window, newest first. The window starts no earlier than the
  contract's last activation: what came before belongs to the previous holder.
  Enedis refuses a whole window that starts before its own history — a load
  curve is collected from the day its owner asked for it — so a refused window
  is searched by halves for the first day Enedis holds, and none is given up
  with the refusal: a load curve turned on this week is read from its first
  day, at the pass that follows its publication. A day still empty a week
  later is recorded as a gap and left alone. A load-curve day published only partially is asked for
  again, without the gateway's cache, inside the calls made for missing days,
  so it never costs a call of its own. This lasts until the day is complete or
  a week old.
- **The cache never forgets.** Answers are upserted: one holding less never
  erases what the cache has. A load-curve day only ever gets better, and a
  point it drops is dropped by the exporters too.
- **Exports resume where they stopped.** Each exporter keeps a cursor on the
  cache, so a destination that was down catches up on its next run.
- **Home Assistant series can be continued.** An existing statistic series is
  extended after its last point, without touching what came before
  ([details](#home-assistant)).
- **Everything stays local.** releve only talks to the gateway and to the
  exporters you enable.

Want real-time readings instead? A TIC reader (Zigbee or ESPHome teleinfo
module) plugged into the meter is the better tool; releve is about complete
history without extra hardware.

## Quickstart

With Docker (amd64 and arm64 images):

```bash
docker run --rm ghcr.io/ngsanogo/releve:v0.7.0 init --stdout > config.yaml
chmod 600 config.yaml            # then set gateway.token and your PDL
sudo chown 1000:1000 config.yaml # only if `id -u` does not already say 1000
docker compose up -d             # see docker-compose.yaml
```

That third line is not ceremony. The container runs as uid 1000 and the config
is bind-mounted, and Docker does not translate ownership across a bind mount: a
mode-600 file owned by any other uid is unreadable inside, and releve
restart-loops on `Permission denied`. Widening the mode is the wrong fix — the
file holds a gateway token. Give the file to the uid that has to read it, or
keep the token out of it entirely and pass `RELEVE_GATEWAY__TOKEN` in the
environment, which every key supports (see [Configuration](#configuration)).

Or with Python 3.14 (uv fetches it if it is missing):

```bash
uv tool install git+https://github.com/ngsanogo/releve@v0.7.0
releve init                      # writes ~/.config/releve/config.yaml
$EDITOR ~/.config/releve/config.yaml   # set gateway.token and your PDL
releve check                     # explains the configuration
releve sync                      # one pass now
releve serve                     # the daemon, with http://127.0.0.1:8080
```

## Configuration

One YAML file — `releve init` writes a commented one — where every key can be
overridden from the environment: `RELEVE_` prefix, `__` between levels, e.g.
`RELEVE_GATEWAY__TOKEN`. The file is `--config`, else `$RELEVE_CONFIG`, else
`~/.config/releve/config.yaml`. The database is `storage.path`, by default
`~/.local/state/releve/releve.db`. Unknown keys are errors, so typos never go
unnoticed.

```yaml
gateway:
  token: "…"                    # your gateway account's client secret
usage_points:
  - id: "01234567890123"        # your PDL, quoted
    consumption: true           # daily energy
    consumption_detail: true    # 30-minute load curve
    max_power: true
sync:
  history_days: 365
exporters:
  home_assistant:
    enabled: true
    url: "ws://homeassistant.local:8123/api/websocket"
    token: "…"
```

### The gateway

releve reads MyElectricalData's gateway, `https://www.v2.myelectricaldata.fr/api`.
Create an account there, give Enedis' consent for your meter from it, and set
`gateway.token` to the account's **client secret** (*Settings → API*); the
client id is not needed. The gateway's quotas are per account and per UTC day:
50 calls that reach Enedis — Ecowatt always does — and 1000 it serves from its
cache, which `prefer_cache` lets it use. releve counts the former in an
`account` bucket that every usage point shares, within `daily_call_budget`
(`releve status`, `/metrics`).

**Coming from the historical gateway** (`www.myelectricaldata.fr`, *V1*): it
served no Enedis data after 2026-11-25, when Enedis retired the APIs it relayed,
and has closed since. Its tokens are refused by this one, which needs its own
account and consent. Replace the token with the new account's client secret,
remove `gateway.version: 1` and any `base_url` set to the old address — releve
refuses to start on either, and says so — and restart: releve asks again for
every day it is missing, within the history the gateway keeps (three years of
daily data, two of load curve). The cache is kept: nothing already read is lost.

The gateway's Enedis contract often has an empty `comptage`, so no off-peak
hours come from the meter. Set them on the gateway's dashboard for the PDL, or
in config as `usage_points[].offpeak_hours` (Enedis notation `HC (22H00-6H00)`,
or the gateway's JSON with seasonal winter / summer ranges). Without them,
yesterday's peak / off-peak split stays unknown.

## Exporters

| Exporter | Delivers |
|---|---|
| `home_assistant` | Long-term statistics `releve:<pdl>_consumption` / `_production` (kWh), for the Energy dashboard |
| `mqtt` | Retained JSON state (yesterday, last 7 and 30 days, peak power, Tempo, Ecowatt) with Home Assistant discovery |
| `influxdb` | Influx line protocol on `/api/v2/write`, for InfluxDB v2 and VictoriaMetrics; points the cache drops are deleted through `/api/v2/delete`, which VictoriaMetrics lacks (the export summary says so) |

### Home Assistant

Statistics are written hour by hour, from the daily totals. A day whose load
curve is complete gets its measured hourly energy. Any other day stays flat
until 23:00, where the day's total lands, because a daily total is only known
once the day is over. So with this exporter, `consumption_detail` needs
`consumption`, and `production_detail` needs `production`.

To **continue a series** another integration started, set `statistic_id` to its
id. On the first export releve reads the last point Home Assistant holds for it
and pins it locally as the series' *boundary*: it appends after it and continues
its sum. Each series belongs to one usage point. `releve ha-boundary` shows the
pinned boundaries and can set one explicitly, for instance after restoring a
database — the next export then rewrites everything after it. As with any tool
writing to your statistics, a Home Assistant backup beforehand is a good habit.

A token Home Assistant rejects is not offered again until releve restarts: Home
Assistant bans an address after a few failed logins (*Settings → System →
Network*), and a revoked token offered at every pass would get releve's address
banned. Give it a new long-lived token and restart it. An HTTP 403 means the
address is already banned: remove it from `ip_bans.yaml` in Home Assistant's
configuration, then restart Home Assistant.

## Home Assistant integration (HACS)

The repository is also a [HACS](https://hacs.xyz) integration. It reads
releve's JSON API and shows what the cache knows as native sensors — no MQTT
broker needed:

- per usage point: energy of yesterday and of the last 7 and 30 days, peak and
  off-peak energy of yesterday, production, yesterday's max power; as
  diagnostics, the latest published day, the last successful sync, and the
  contract's subscribed power, tariff and off-peak hours;
- a *Grid signals* device: today's Tempo color and Ecowatt level, and the
  Tempo days left in the season.

A sensor exists when releve publishes its value — a dataset turned off in
releve has no sensor — and a value releve cannot state truthfully (yesterday
not published yet, a week with a missing day) is *unknown*, never zero.

Install: HACS → ⋮ → *Custom repositories* → `https://github.com/ngsanogo/releve`,
category *Integration*; download *releve*, restart Home Assistant, then
*Settings → Devices & services → Add integration → releve*, with releve's
address (for instance `http://127.0.0.1:8080` on the same host) and its
`web.auth_token` if it has one. A refused token opens a re-authentication
prompt.

The integration only reads releve's `/api/v1`: that API is the contract between
the two, not their version. HACS offers each new release; take it when it comes,
whatever version the server runs. Long-term statistics for the Energy dashboard
stay with the [`home_assistant` exporter](#home-assistant) — the integration's
rolling totals are deliberately not statistics.

## Web interface and API

`releve serve` runs the sync passes and a small read-only web page: freshness,
days still to fetch, confirmed gaps, per-usage-point quota and the shared
account budget, exports and the journal. It also serves:

- `GET /api/v1/usage-points` — the configured usage points, their datasets, last
  successful sync, and per-dataset newest day / missing count / confirmed gaps
- `GET /api/v1/usage-points/{pdl}/state`, `GET /api/v1/rte/state` — the state MQTT publishes
  (the latter 404 when `sync.rte_signals` is off)
- `GET /api/v1/usage-points/{pdl}/daily?start=YYYY-MM-DD&end=YYYY-MM-DD[&direction=production]`
- `GET /api/v1/usage-points/{pdl}/curve?start=…&end=…[&direction=]`
- `GET /api/v1/usage-points/{pdl}/max-power?start=…&end=…`
- `GET /api/v1/usage-points/{pdl}/consent|contract|identity|contact|address` — customer data only
  while enabled for the usage point
- `GET /api/v1/rte/tempo?start=…&end=…`, `/ecowatt`, `/ecowatt/hours`, `/tempo/season`, `/tempo/prices`
- `GET /metrics` (Prometheus) — `releve_last_success_timestamp_seconds` is the one to alert on;
  `releve_confirmed_gaps` counts settled days Enedis has nothing for;
  `releve_consent_granted` turns 0 when the gateway stops letting releve read a usage point
  (the gateway keeps no end date for a consent, so there is none to warn about)
- `GET /healthz` — 503 when the database is unusable, the scheduler stalled or the last pass crashed

It listens on `127.0.0.1` by default (`0.0.0.0` inside the container, where the
published port decides). Set `web.auth_token` to require a token on every route
but `/healthz` — as a Bearer token, or as the password of HTTP Basic
authentication so browsers work too.

An importable Grafana dashboard for the Influx exporter lives in
[`contrib/grafana/releve-influx.json`](contrib/grafana/releve-influx.json).

## Backup, restore, upgrade

Everything releve knows is in one SQLite file. Most of it can be fetched again,
under the quota and as far back as Enedis keeps it; the Home Assistant series
boundaries cannot. `releve backup` copies the file safely while the daemon
runs — a plain `cp` of a live SQLite database proves nothing — and checks the
copy before keeping it:

```bash
releve backup /backups/releve-$(date +%F).db               # never overwrites
docker exec releve releve backup - > releve-$(date +%F).db  # from a container
```

To **restore**: stop releve, put the copy at `storage.path` (in the container:
`/home/app/data/releve.db`), remove any `releve.db-wal` and `releve.db-shm` left
beside it, start releve.

To **upgrade**: take a backup, then move to the new version — change the pinned
image tag and `docker compose up -d`, or `uv tool install` the new tag. A schema
migration runs by itself at the first start, in one transaction, and only goes
forward: the backup is the way back. The [changelog](CHANGELOG.md) says when a
release has one.

## Command line

```
releve init          write a commented configuration file
releve check         validate the configuration and explain it
releve sync          run one sync pass now
releve status        freshness, days still to fetch, quota, exports
releve serve         the daemon and the web interface
releve ha-boundary   show or set Home Assistant series boundaries
releve backup        write a consistent copy of the database
releve purge-cache   delete all MyElectricalData caches for a PDL
releve version
```

Exit status: 0 success, 1 the pass completed with failures, 2 invalid
configuration or database, 3 another pass is already running.

## Development

```bash
mise install && make setup && make check
```

[CONTRIBUTING.md](CONTRIBUTING.md) has the targets, the conventions a change
follows and how to cut a release. The design is written down in [docs/architecture.md](docs/architecture.md).
Contributions are welcome, in English or French.

## License and notices

[MIT](LICENSE). Copyright and third-party attributions are in
[`NOTICE`](NOTICE).

releve is an **independent** project. It is not affiliated with, endorsed by, or
sponsored by Enedis, RTE, MyElectricalData, Home Assistant, HACS, InfluxData,
VictoriaMetrics, Grafana Labs, or any other named third party. Product names
appear only to describe interoperability.

You need a valid MyElectricalData consent/token (and must follow that service's
terms, and Enedis/RTE rules where they apply). Upstream access can change or be
revoked without this software changing. Optional customer datasets
(`identity`, `contact`, `address`) are off by default; when enabled, data stays
in your local SQLite file and is never sent anywhere except the exporters you
turn on — you remain the data controller.

Runtime dependencies are OSI-permissive and free for commercial use (see
`NOTICE`). The Home Assistant test harness under `tests_ha/` is not shipped with
releve and may pull copyleft packages for CI only.
