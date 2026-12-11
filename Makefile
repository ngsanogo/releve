# releve — the one driver for every command (mise.toml only pins the tools).
#
# Each target runs the commands of one CI job (.github/workflows/ci.yml), so a
# target green here is its job green there. `make check` covers lint, test,
# home-assistant (less hassfest and HACS) and audit; package, image, secrets and
# lint-repo run only in CI unless called by name.

SHELL := /bin/bash
.DEFAULT_GOAL := help

# The integration is tested against a REAL Home Assistant core, which pins its
# own versions of libraries this project also locks. Hence a second environment,
# built from tests_ha/requirements.txt and never from uv.lock, on the one Python
# this repository names: .python-version, which uv reads by itself.
HA_VENV    := .venv-ha

# The MQTT exporter's integration test needs a broker, and skips itself without
# one — a skip that looks like a pass. CI starts mosquitto for it; so does
# `make test`, on the loopback and on MQTT's default port, 1883. Where another
# broker already holds it, `make test MQTT_PORT=1884` (any free port) moves it.
MQTT_PORT      := 1883
MQTT_CONTAINER := releve-test-mqtt
MQTT_IMAGE     := eclipse-mosquitto:2.1.2-alpine@sha256:38c0da4f2ef84284d47b3b3eeea1cb3bdeabe81ee10caf0cd5c5ff61ee3ea408

# Paths ruff is pointed at. tests_ha and custom_components are first-party too
# (pyproject's `tool.ruff.src`), so leaving them out would lint less than CI.
SOURCES := src tests scripts custom_components tests_ha

.PHONY: help setup check lint typecheck test test-ha audit licenses package image \
        secrets lint-repo fmt clean

help: ## Show this help
	@grep -hE '^[a-z-]+:.*##' $(MAKEFILE_LIST) \
	  | awk 'BEGIN {FS = ":.*## "}; {printf "  make %-16s %s\n", $$1, $$2}'

setup: ## Once after a clone: dependencies, the Home Assistant environment, the hooks
	uv sync --frozen
	uv venv --allow-existing $(HA_VENV)
	uv pip install --quiet --python $(HA_VENV) -r tests_ha/requirements.txt
	uv run pre-commit install -t pre-commit -t commit-msg
	@echo "✔ ready — 'make check' runs CI's lint, test, home-assistant and audit jobs."

check: lint typecheck test test-ha audit ## CI's lint, test, home-assistant and audit jobs

# --- What CI's `lint` job runs ---------------------------------------------
lint: ## ruff: rules and formatting, checked not applied
	uv run ruff check $(SOURCES)
	uv run ruff format --check $(SOURCES)

typecheck: ## mypy, strict, over the sources and the tests
	uv run mypy

# --- What CI's `test` job runs ----------------------------------------------
# The broker is started and removed here rather than left to the reader: the one
# test that needs it is the one that proves the exporter actually speaks MQTT,
# and it is silent about being skipped. pytest-randomly shuffles the tests on
# every run and prints the seed; `uv run pytest --randomly-seed=N` replays one.
test: ## pytest with coverage (90% floor), against a throwaway MQTT broker
	@docker rm --force $(MQTT_CONTAINER) >/dev/null 2>&1 || true
	@docker run --detach --rm --name $(MQTT_CONTAINER) \
	  --publish 127.0.0.1:$(MQTT_PORT):1883 \
	  $(MQTT_IMAGE) mosquitto -c /mosquitto-no-auth.conf >/dev/null
	@trap 'docker rm --force $(MQTT_CONTAINER) >/dev/null 2>&1 || true' EXIT; \
	  MQTT_TEST_BROKER=127.0.0.1:$(MQTT_PORT) \
	  uv run pytest --cov --cov-report=term-missing --cov-fail-under=90

# --- What CI's `home-assistant` job runs ------------------------------------
# hassfest and the HACS validation are GitHub actions with no local equivalent;
# they are NOT run here, and that is the whole difference between this target
# and that job.
test-ha: ## The integration against the pinned Home Assistant core: types, then tests
	@uv venv --quiet --allow-existing $(HA_VENV)
	@uv pip install --quiet --python $(HA_VENV) -r tests_ha/requirements.txt
	$(CURDIR)/$(HA_VENV)/bin/python -m mypy --config-file tests_ha/mypy.ini custom_components/releve
	cd tests_ha && $(CURDIR)/$(HA_VENV)/bin/python -m pytest -q

# --- What CI's `audit` job runs ---------------------------------------------
audit: licenses ## Known vulnerabilities + license allow-list on production deps
	@tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
	  uv export --frozen --no-dev --no-emit-project --output-file "$$tmp/requirements.txt" >/dev/null; \
	  uv run pip-audit --requirement "$$tmp/requirements.txt" --disable-pip --progress-spinner off

licenses: ## OSI-permissive allow-list over the locked production set
	@uv export --frozen --no-dev --no-emit-project --no-hashes \
	  | uv run --frozen --no-build python scripts/check_licenses.py

# --- The two jobs that build an artefact ------------------------------------
# Built into its own directory: an older wheel left in dist/ is never the one tested.
package: ## Build the wheel and use it from an environment that has nothing else
	@tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; set -e; \
	  uv build --out-dir "$$tmp/dist"; \
	  uv venv --quiet "$$tmp/venv"; \
	  uv pip install --quiet --python "$$tmp/venv" "$$tmp"/dist/releve-*.whl; \
	  XDG_CONFIG_HOME="$$tmp/config" XDG_STATE_HOME="$$tmp/state" \
	  RELEVE_GATEWAY__TOKEN=not-a-real-token PATH="$$tmp/venv/bin:$$PATH" \
	    bash -ec 'releve version && python -m releve version && releve init && releve check && releve status'; \
	  test -f "$$tmp/state/releve/releve.db"; \
	  unzip -l "$$tmp"/dist/releve-*.whl | grep -qE 'licenses/NOTICE$$'; \
	  echo "✔ the wheel alone runs, writes its database and carries LICENSE and NOTICE"

image: ## Build the container for this machine's architecture and ask it for /healthz
	docker build --tag releve:local .
	SMOKE_IMAGE=releve:local ./scripts/smoke-image.sh

secrets: ## Scan the working tree and the whole history (same gitleaks as CI)
	gitleaks git --verbose --redact .

# --- What CI's `repository` job runs ----------------------------------------
# zizmor's online audits (impostor commits, known-vulnerable actions) need a
# GitHub token: `GH_TOKEN=$$(gh auth token) make lint-repo` runs them too.
lint-repo: ## actionlint, zizmor and hadolint: the workflows and the Dockerfile
	actionlint
	zizmor --no-progress $(if $(GH_TOKEN),,--offline) .github/workflows
	hadolint Dockerfile

# --- Everyday ---------------------------------------------------------------
fmt: ## Apply ruff's fixes and formatting
	uv run ruff check --fix $(SOURCES)
	uv run ruff format $(SOURCES)

clean: ## Remove the build output and the caches
	rm -rf dist build .mypy_cache .ruff_cache .pytest_cache .hypothesis \
	  .coverage .coverage.* coverage.xml htmlcov
