# Multi-stage build for Coach Web — FastAPI application
# Non-root execution (UID 10001), hardened for local and container deployment.

FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src/ ./src/

# certifi floor guard (#530, CVE-2026-144304 / GHSA-6q48-6c7w-9gw2; #533): the
# Dockerfile installs the built wheel without consuming uv.lock, so fail the
# build closed if pip ever resolves a certifi below 2026.10.19 (httpx's default
# trust store is certifi.where(); 2026.7.22 bundled the revoked emSign root).
# The explicit non-assert guard survives PYTHONOPTIMIZE=1 and inspects the
# installed distribution in the target directory.
RUN pip install --no-cache-dir build && \
    python -m build --wheel && \
    pip install --no-cache-dir --target=/install/wheels dist/*.whl && \
    PYTHONPATH=/install/wheels python -m coach_web.trust_guard version --site-packages /install/wheels

# --- Runtime stage ---
FROM python:3.12-slim AS runtime

# Build-time version derivation (#198): CI passes the git-derived version
# (release tag with the leading v stripped, or "<lane>-<short-sha>" for
# dev/qa lane builds) and resolve_version() reads this override FIRST, so
# every published image reports the ref it was built from. The empty default
# keeps manual builds on the honest metadata/fallback path — never a stale
# hardcoded version.
ARG COACH_WEB_VERSION=""

LABEL org.opencontainers.image.title="coach-web" \
      org.opencontainers.image.description="FastAPI web frontend for the Coach MCP ecosystem" \
      org.opencontainers.image.authors="Frederic Pitteloud" \
      org.opencontainers.image.vendor="fpittelo" \
      org.opencontainers.image.licenses="GPL-3.0-or-later" \
      org.opencontainers.image.source="https://github.com/fpittelo/coach-web" \
      org.opencontainers.image.documentation="https://github.com/fpittelo/coach-web/blob/main/README.md"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/site-packages \
    APP_HOST=0.0.0.0 \
    APP_PORT=8000 \
    LOG_LEVEL=INFO \
    FORWARDED_ALLOW_IPS=127.0.0.1,::1 \
    COACH_WEB_VERSION=${COACH_WEB_VERSION}

# Security (#351): the image-scan gate stays strict on OS findings that already
# have a published fix — only *unfixed* CVEs belong in the .trivyignore
# accepted-risk register. The mutable python:3.12-slim tag ships zlib1g
# 1.3.dfsg+really1.3.1-1+b1, whose HIGH fixes (CVE-2026-76844, CVE-2026-85091)
# are in trixie-security as 1.3.dfsg+really1.3.1-1+deb13u1, and libzstd1, whose
# fix for CVE-2026-124851 is published in the same suite, so upgrade both
# packages in place instead of accepting fixable findings. The same tag ships
# glibc 2.41-12+deb13u5 with CVE-2026-136270 (HIGH, AT_SECURE privilege
# escalation via OUTPUT_CHARSET), fixed in trixie-security as
# 2.41-12+deb13u6, so libc6 and libc-bin are upgraded in place too (#480).
# This is a no-op once the base tag carries the fixes; the apt lists are
# removed in the same layer.
RUN apt-get update && \
    apt-get install -y --no-install-recommends --only-upgrade zlib1g libzstd1 libc6 libc-bin && \
    rm -rf /var/lib/apt/lists/*

# Create non-root user and group (UID/GID 10001) and pre-create the
# persistence mountpoint (MADR-008, #166): the lane volume mounts at /data,
# and Docker copies image content into an empty named volume on first use —
# pre-creating /data with the runtime ownership lets the volume inherit it,
# so the non-root process can create coach.db and the WAL side files there.
RUN groupadd -g 10001 coach-web && \
    useradd -u 10001 -g coach-web -s /bin/false -m -d /home/coach-web coach-web && \
    install -d -o coach-web -g coach-web /data

WORKDIR /app

# Copy installed site-packages from builder
COPY --from=builder --chown=coach-web:coach-web /install/wheels /app/site-packages
COPY --from=builder --chown=coach-web:coach-web /app/src /app/src

ENV PATH="/app/site-packages/bin:${PATH}" \
    PYTHONPATH="/app/src:/app/site-packages:${PYTHONPATH}"

# Runtime certifi floor guard and built-image trust-store probe (#533): this
# runs after the builder site-packages copy and inspects the shipped certifi
# distribution plus the runtime system store used by httpx2/truststore.
RUN python -m coach_web.trust_guard version --site-packages /app/site-packages && \
    python -m coach_web.trust_guard probe --site-packages /app/site-packages

USER coach-web:coach-web

# Local compose topology default is 8000 (compose.yaml, issue #63).
# EXPOSE and HEALTHCHECK document the local default only.
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --retries=3 --start-period=10s \
    CMD python -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://localhost:8000/health', timeout=5).status == 200 else 1)"

# Local topology (ADR-007, #112): no trusted reverse proxy sits in front of the
# container — compose publishes coach-web on 127.0.0.1 only. uvicorn therefore
# trusts X-Forwarded-* headers from loopback peers only (127.0.0.1, ::1), so a
# remote client cannot spoof the scheme/host used to derive the OIDC
# redirect_uri. Direct http://localhost access still derives correct http URLs.
# Any future ingress change (proxy, non-loopback publish) must re-validate this
# flag in the same change (see docs/security.md, Boundary 3).
#
# Cloud Run production (#316, MADR-0027 D4): the platform front end (GFE/IAP)
# terminates TLS and sets X-Forwarded-*, so the trusted-peer list is
# parameterized as the FORWARDED_ALLOW_IPS env var. The baked default stays
# loopback-only — local lane behavior is unchanged (#316 AC2) — and the
# Cloud Run service sets FORWARDED_ALLOW_IPS=* (GFE/IAP-only ingress).
#
# exec keeps uvicorn as PID 1 so SIGTERM is delivered directly to the ASGI server.
#
# Migrations run at container start (MADR-008, #166): `alembic upgrade head`
# against COACH_DB_PATH (default /data/coach.db in the lane volume) BEFORE
# uvicorn boots — dev lane runs it automatically, prod lane treats it as the
# explicit migration step with the lane stopped/idle. The `&&` chain aborts
# startup on a failed migration rather than half-applying the schema. The
# alembic.ini is packaged inside coach_web, so migrations always match the
# installed code version.
#
# Durable snapshot restore (MADR-0032 C2/C6, #417): `python -m
# coach_web.snapshot boot-restore` runs FIRST. With COACH_SNAPSHOT_BUCKET set
# it either confirms the live object is absent (first boot) or restores +
# integrity-checks the encrypted snapshot before any migration touches the
# file; ANY other outcome exits non-zero, so startup fails closed instead of
# booting an empty database over the durable copy. With the bucket unset
# (local dev/qa/prod Docker lanes) it is a logged no-op (AC4).
ENTRYPOINT ["sh", "-c", "python -m coach_web.snapshot boot-restore && alembic -c /app/src/coach_web/alembic.ini upgrade head && exec uvicorn coach_web.app:create_app --factory --host \"${APP_HOST:-0.0.0.0}\" --port \"${APP_PORT:-8000}\" --proxy-headers --forwarded-allow-ips=\"${FORWARDED_ALLOW_IPS:-127.0.0.1,::1}\""]
