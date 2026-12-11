# Security policy

## Reporting a vulnerability

Please report (suspected) security vulnerabilities privately through
[GitHub security advisories](https://github.com/ngsanogo/releve/security/advisories/new).
Do not open a public issue.

- You will receive an answer within 7 working days.
- If you believe an issue is already being exploited in the wild, say so in
  the first private message so triage can jump the queue.
- Include the version (`releve version`), what an attacker could do, and how
  to reproduce it — with tokens and meter IDs redacted.
- If the issue is confirmed, a fix ships in a release together with the
  advisory.

## Supported versions

Security fixes go into the latest release. Until 1.0, no earlier version
receives a separate fix.

## Scope

In scope: flaws that let an untrusted person break confidentiality,
integrity, or availability of a releve instance or of data it holds — for
example reading another operator's cache, bypassing `web.auth_token`,
injecting into exporters, or leaking the gateway token through logs or the
web UI.

Out of scope (report only if you believe the product makes them worse than
the platform already allows):

- Weaknesses that need physical access, a compromised workstation, or a
  malicious process already running as the releve user.
- Issues that need the operator to make `config.yaml` world-readable, publish
  the web UI without `auth_token` on an untrusted network, or disable TLS to an
  exporter.
- Denial of service that only exhausts CPU, memory, or disk on a machine
  the attacker can already reach with the same cost as any HTTP client.
- Findings that exist only against a throwaway MQTT broker or fake tokens
  in the test suite.

## Incident response

When a report or an alert looks real:

1. **Triage** — confirm severity and decide whether a fix, a workaround, or
   a documentation change is enough.
2. **Fix** — work stays private until a release is ready. Public issues and
   pull requests must not describe the exploit.
3. **Disclose** — publish the advisory with the fix, and mention the
   operator impact in the release notes when a version is cut.

## Running it safely

- **The gateway token** reads your meter's data: keep the configuration file
  private (`releve init` creates it `0600`) or pass it as `RELEVE_GATEWAY__TOKEN`.
- **The database** holds your consumption history. It is created `0600` in a
  `0700` directory.
- **The web interface** is read-only and listens on `127.0.0.1` by default.
  The container image binds `0.0.0.0` inside the network namespace; the
  example compose file publishes only `127.0.0.1:8080`. To reach it from
  elsewhere, set `web.auth_token` and put it behind a reverse proxy with TLS,
  or a VPN. Prefer not to publish customer datasets (`identity` / `contact` /
  `address`) without authentication.
- **Exporters** only talk to the destinations you enable; use `mqtt.tls`,
  `wss://` and `https://` across untrusted networks.

releve talks to the MyElectricalData gateway and to the exporters you enable,
nothing else — no telemetry. Keep gateway tokens and any enabled customer data
on systems you control.
