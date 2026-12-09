# syntax=docker/dockerfile:1
#
# Hubzoid runner image, built from this source tree with the reviewed
# dependency set in requirements.lock, so the image version is the checked-out
# version. Use it when `pip install hubzoid` is not an option on the host.
#
# Build:
#   docker build -t hubzoid .
#
# Run (single hub). The published port is reachable from other machines, so
# sign-in is on: put HUBZOID_AUTH=true and the first administrator
# (HUBZOID_ADMIN_EMAIL, HUBZOID_ADMIN_PASSWORD) in the hub's .env, then:
#   docker run -d --restart unless-stopped \
#     -p 3080:3080 \
#     -v "$PWD/my-hub:/hub" \
#     hubzoid
#
# Try it without sign-in, reachable from this machine only:
#   docker run --rm -p 127.0.0.1:3080:3080 -v "$PWD/my-hub:/hub" \
#     -e HUBZOID_ALLOW_UNAUTHENTICATED_NETWORK=true hubzoid
# Without sign-in and without that setting, `hubzoid run` refuses to start
# (inside a container it always binds 0.0.0.0) and says how to turn sign-in on.
#
# Run with the Slack chat surface too (Socket Mode, no extra port needed):
#   docker run -d --restart unless-stopped \
#     -p 3080:3080 \
#     -v "$PWD/my-hub:/hub" \
#     hubzoid run /hub --slack
#
# Only port 3080 (the edge: the web app, artifact downloads, MCP) is meant to
# be published. The bridge listens on 127.0.0.1 inside the container and is
# never reachable from outside it.
#
# Local CLI backends require operator-provisioned CLI binaries and logins.
# The base image does not install Codex; use a hosted provider by default.
# Use a portable API key (OpenRouter, OpenAI, Anthropic).
#
# See docs/DEPLOYING.md for the full production walkthrough.

# Debian 13 (trixie): its SQLite 3.46 supports what the workflow engine needs
# on Python 3.12. Debian 12's SQLite 3.40 does not, and scheduled work would
# not start.
FROM python:3.12-slim-trixie

# Every Python dependency ships wheels for amd64 and arm64. Two system
# packages: the PostgreSQL client, for `hubzoid backup` of a deployment on
# PostgreSQL (pg_dump must be the server's major version or newer, Debian 13
# ships 17), and Git, which the publisher uses to write approved learnings,
# hub changes and scheduled-task files to the hub's repository.
# The upgrade takes the base image's Debian security fixes published since the
# base was built (OpenSSL, glibc and others), so a rebuild closes them.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends postgresql-client git \
    && rm -rf /var/lib/apt/lists/*

ENV PATH=/home/hubzoid/.local/bin:$PATH \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=3080 \
    BRIDGE_PORT=8000 \
    HUBZOID_HOST=0.0.0.0

# Reviewed dependencies first (cached layer), then the package itself.
# Installed for every user, so the image also runs as root where a provider's
# volume needs it (Railway: RAILWAY_RUN_UID=0).
# pip itself is upgraded first: the base image's pip has published advisories.
COPY requirements.lock /tmp/hubzoid-src/
RUN pip install --no-cache-dir --upgrade "pip>=26.2" \
    && pip install --no-cache-dir -r /tmp/hubzoid-src/requirements.lock
COPY pyproject.toml README.md LICENSE NOTICE /tmp/hubzoid-src/
COPY hubzoid /tmp/hubzoid-src/hubzoid
RUN pip install --no-cache-dir --no-deps /tmp/hubzoid-src && rm -rf /tmp/hubzoid-src

# Non-root user. /data, the durable folder a hosted hub writes to
# (HUBZOID_DATA_DIR), is theirs: a volume mounted there starts with that owner.
# /hub, where a hosted hub's own files are, stays root's: they are only read.
RUN useradd -r -m -d /home/hubzoid -s /bin/bash hubzoid \
    && mkdir -p /data && chown hubzoid:hubzoid /data
WORKDIR /hub
USER hubzoid
EXPOSE 3080
# The public health check, on the port the provider gives (PORT).
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
    CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT','3080'),timeout=4)"

ENTRYPOINT ["hubzoid"]
CMD ["run", "/hub"]
