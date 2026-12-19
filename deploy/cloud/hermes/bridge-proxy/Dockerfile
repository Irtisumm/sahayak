# syntax=docker/dockerfile:1
# ---------------------------------------------------------------------------
# hermes-bridge-proxy — the worker's single, restricted egress path.
#
# Derived from the SAME already-pulled, digest-pinned base as the worker
# (python:3.14-slim). No third-party packages: the proxy is pure stdlib.
# Runs as non-root, no docker.sock, no host mounts.
# ---------------------------------------------------------------------------
FROM python:3.14-slim@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PROXY_LISTEN_PORT=8791 \
    UPSTREAM_HOST=172.30.0.1 \
    UPSTREAM_PORT=8791
# NOTE: PROXY_LISTEN_HOST is intentionally NOT defaulted here. It must be set at
# run time to the proxy's EXPLICIT hermes-internal interface IP (e.g.
# 172.19.0.2) so the listener is not wildcard. The proxy refuses wildcard/empty.

# Non-root. python:3.14-slim already ships a `proxy` group/uid 10001, so pick a
# distinct high UID that cannot collide with a host or base-image account.
RUN /usr/sbin/groupadd --gid 10042 hermesproxy \
 && /usr/sbin/useradd --uid 10042 --gid 10042 --no-create-home \
        --shell /usr/sbin/nologin hermesproxy

WORKDIR /app
COPY bridge_proxy.py /app/bridge_proxy.py
RUN chown -R 10042:10042 /app

USER 10042:10042

# Both credentials must be supplied at run time (env/secret); no defaults.
#   WORKER_TOKEN   — inbound credential the worker presents to this proxy.
#   UPSTREAM_TOKEN — outbound credential this proxy stamps toward the bridge.
ENTRYPOINT ["python3", "/app/bridge_proxy.py"]
