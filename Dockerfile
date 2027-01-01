# syntax=docker/dockerfile:1.27.1@sha256:4edf897a3ffa55b89f906fc8cc78afdb3f1834cc9c7083565e611a8a7d5fe99e
# releve: a small, non-root image.
#
# Configuration at /home/app/config.yaml, data in the /home/app/data volume, uid 1000.
# Every image on a FROM line of its own, by tag and digest: Dependabot refreshes
# them there (not in an ARG), and a new python digest brings Debian's fixes.
FROM python:3.14.11-slim-trixie@sha256:6d1ef73b35eb9aa9e2e268517bc82e2e8ec7a74dbac397b46c70b020331084d0 AS base

FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

FROM base AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /src
# Dependencies first: this layer is reused until uv.lock changes. --no-build: wheels
# only, so no package's setup code runs here.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-build --no-dev --no-install-project
COPY README.md LICENSE NOTICE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-build --no-dev --no-editable

FROM base AS runtime
LABEL org.opencontainers.image.title="releve" \
      org.opencontainers.image.description="Quota-aware local cache of French electricity meter readings, with MQTT and time-series exports" \
      org.opencontainers.image.source="https://github.com/ngsanogo/releve" \
      org.opencontainers.image.licenses="MIT"

# Debian publishes security fixes days before the python image is rebuilt with
# them: take them here (a release builds this stage without cache). And releve
# runs from its own environment: pip is never used there, and it would be more
# to patch (it vendors urllib3, msgpack and setuptools' pkg_resources).
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get upgrade --yes \
 && rm -r /var/lib/apt/lists/* \
 && python -m pip uninstall --yes --no-cache-dir pip \
 && rm -r "$(python -c 'import ensurepip, pathlib; print(pathlib.Path(ensurepip.__file__).parent / "_bundled")')" \
 && useradd --create-home --uid 1000 app \
 && install --directory --owner app --group app --mode 0700 /home/app/data

# The venv's scripts embed /app/.venv: same path as in the build stage.
COPY --from=build /app/.venv /app/.venv
COPY LICENSE NOTICE /licenses/
# TZ: releve states every instant in Paris civil time; so does its log.
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Europe/Paris \
    RELEVE_CONFIG=/home/app/config.yaml \
    RELEVE_DEFAULT_DATABASE=/home/app/data/releve.db \
    RELEVE_WEB__HOST=0.0.0.0

# Numeric, so a runtime can check it is not root without reading /etc/passwd.
USER 1000:1000
WORKDIR /home/app
VOLUME ["/home/app/data"]
EXPOSE 8080

# /healthz answers 503 when the database is unusable, the scheduler stalled or the last pass crashed.
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4)"]

ENTRYPOINT ["releve"]
CMD ["serve"]
