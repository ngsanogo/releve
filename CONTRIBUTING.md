# Contributing

Merci ! / Thanks! Issues and pull requests are welcome, in English or French.

Accepted contributions are published under the [MIT License](LICENSE). By
opening a pull request you agree that your contribution may be distributed
under that license. This project does not ask contributors to assign copyright.

Coding-agent instructions (tool-agnostic) live in [`AGENTS.md`](AGENTS.md).
Prefer that single file over any vendor-specific rules file.

## Getting started

```bash
mise install    # uv, gitleaks and the repository linters, at mise.toml's versions
make setup      # dependencies, HA venv, pre-commit + commit-msg hooks
make check      # CI's lint, test, home-assistant and audit jobs, in CI's order
```

uv installs the one Python `.python-version` names. Without
[mise](https://mise.jdx.dev), install by hand the uv version `mise.toml` names:
it is the one CI and the image use.

`make help` lists every target. Each one runs the commands of a CI job, so a
target green here is its job green there. `make check` covers `lint`, `test`,
`home-assistant` (minus hassfest and HACS) and `audit`; `package`, `image`,
`secrets` and `lint-repo` (actionlint, zizmor, hadolint) run only in CI unless
you call them by name. CI's `ci-ok` job passes when every other job did.

`make test` starts the MQTT broker itself and removes it afterwards:
`tests/test_exporter_mqtt.py` is the one test that proves the exporter really
speaks MQTT, and without a broker it *skips*, which reads as a pass. The order
of the tests is shuffled on every run (pytest-randomly); the seed is printed at
the top, and `uv run pytest --randomly-seed=N` replays it.

## Conventions

- **Every gateway call goes through `QuotaGovernor.reserve`** — the budget is
  the one thing that must never be wrong.
- **Errors are typed** (`errors.py`) and end up in the exit status, the journal
  or the web page.
- **Datetimes are timezone-aware** (ruff's `DTZ` rules check it).
- **Tests use made-up data**: fake tokens and PDLs such as `01234567890123`.
- A behavior change comes with a test that fails without it.
- Commits follow [Conventional Commits](https://www.conventionalcommits.org)
  (`feat:`, `fix:`, `docs:`, `refactor:`, `test:`, `chore:`). The
  `commit-msg` hook and the Commits workflow enforce the header. Do not add
  `Co-authored-by:` trailers.
- User-visible changes get a line in `CHANGELOG.md` under `[Unreleased]`.

### Dependencies and licenses

Only OSI-permissive licenses belong in the distributed product (wheel, sdist,
the image's Python environment). `make audit` and CI's `audit` job run
`scripts/check_licenses.py` over the locked production set; the allowed SPDX
identifiers live in that script. A dual-licensed package must offer a
permissive side (paho-mqtt: EPL-2.0 or BSD-3-Clause, taken as BSD). When you
add a runtime dependency:

1. Confirm its license is on the allow-list (or open a discussion first).
2. Pin it with `==` in `pyproject.toml`, then `uv lock`.
3. Name it in `NOTICE` with the license releve uses.
4. Never vendor Home Assistant or other `tests_ha` packages into the image.

## From issue to pull request

1. Pick the work from an issue or a known limit. Report vulnerabilities
   privately ([`SECURITY.md`](SECURITY.md)), never in an issue.
2. Reproduce first: write the failing test before the fix.
3. Branch from `main`: `fix/short-name` or `feat/short-name`.
4. Keep it small.
5. Run `make check`; `make lint-repo` too when workflows or the Dockerfile
   change, `make image` when the image does.
6. Open the PR with the template. Its title becomes the commit on `main`
   (squash merge), so it is a Conventional Commit too.

## Releases

1. Set `version` in `pyproject.toml` and `custom_components/releve/manifest.json`,
   the pinned tag in `README.md` and `docker-compose.yaml`, run `uv lock`, and
   turn `[Unreleased]` in `CHANGELOG.md` into `[X.Y.Z] - YYYY-MM-DD`. A test
   holds all of them equal to the project version.
2. Once that is merged and CI is green on `main`, you can rehearse:
   `gh workflow run release.yml` runs everything a tag would and publishes
   nothing.
3. Tag `vX.Y.Z` (or `vX.Y.Z-rc.N`) on `main` and push the tag. The release
   workflow requires the commit to be on `main`, reruns CI, scans the image
   with Trivy, publishes the multi-arch image to GHCR, and opens the GitHub
   release with the `## [X.Y.Z]` section of `CHANGELOG.md` as its notes
   (`[Unreleased]` for a pre-release).
4. `gh workflow run security.yml` scans the image just published. The same
   scan runs every day: when it turns red, Debian has fixed a package the
   published image still carries, and a patch release rebuilds it. A daily
   scan that fails opens an issue; the first scan that passes again, this one
   included, closes it.
