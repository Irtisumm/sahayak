# syntax=docker/dockerfile:1
# ---------------------------------------------------------------------------
# hermes-worker:zk4417-acceptance — extended worker for the 7 acceptance tasks.
#
# Built FROM the existing hermes-worker:zk4417 (which is NOT modified). Adds only
# Python packages into the existing /opt/hermes/.venv and the system interpreter:
#   * fpdf2 + the pinned native PDF skill dependencies (ReportLab/pypdf/pdfplumber)
#   * openpyxl  (Excel .xlsx generation, task 4)
#   * pytest    (multi-step coding task, task 5: agent writes + runs tests)
# plus a writable /workspace artifact sandbox owned by uid 10001.
#
# Why /workspace is outside /opt/data: the runner mounts HERMES_HOME (/opt/data)
# as a tmpfs, and `docker cp` cannot read files from a tmpfs mount. /workspace
# lives on the container layer so artifacts written there can be copied out.
# ---------------------------------------------------------------------------
FROM hermes-worker:zk4417

# The base image ends as USER 10001:10001; switch to root only for the build steps.
USER root

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

# Exact-pinned Python dependencies (build context root = hermes-dev/acceptance/).
COPY requirements.txt /tmp/acceptance-requirements.txt
RUN /opt/hermes/.venv/bin/python -m pip install --no-cache-dir \
      --disable-pip-version-check \
      --requirement /tmp/acceptance-requirements.txt \
 && /usr/local/bin/python -m pip install --no-cache-dir \
      --disable-pip-version-check \
      --requirement /tmp/acceptance-requirements.txt \
 && rm -f /tmp/acceptance-requirements.txt

# Hermes managed workers can use a scrubbed PATH without the Hermes venv. Their
# `python3` therefore resolves to /usr/local/bin/python3, so both interpreters
# must contain the same pinned task dependencies. Installing at image build time
# also keeps native modules on the executable container filesystem rather than
# the potentially noexec tmpfs mounted at /opt/data.

# Artifact sandbox on the container layer (NOT a tmpfs, so docker cp can read it).
RUN mkdir -p /workspace \
 && chown 10001:10001 /workspace

# In-container smoke check: generates a PDF + XLSX and verifies their structure.
COPY smoke_check.py /opt/acceptance-smoke.py
RUN chmod 0755 /opt/acceptance-smoke.py

# Back to the non-root worker user; run the smoke check as 10001 so the check
# exercises the same permissions the runner will use at runtime.
USER 10001:10001
RUN mkdir -p /tmp/acc-smoke /tmp/acc-smoke-system \
 && /opt/hermes/.venv/bin/python /opt/acceptance-smoke.py --out-dir /tmp/acc-smoke \
 && /usr/local/bin/python /opt/acceptance-smoke.py --out-dir /tmp/acc-smoke-system \
 && rm -rf /tmp/acc-smoke /tmp/acc-smoke-system

# Default working directory for the acceptance session (the runner also passes -w).
WORKDIR /workspace

# Base image ENTRYPOINT/CMD are inherited unchanged.
