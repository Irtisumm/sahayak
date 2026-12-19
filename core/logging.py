"""Structured (JSON) logging configuration via structlog.

All log lines include a ``trace_id`` when a :class:`apps.api.middleware.TraceIdMiddleware`
has bound one, plus ``event``, ``level`` and ``timestamp`` fields.
"""

from __future__ import annotations

import logging
import sys

import structlog

# Reference any log method dynamically so mypy stays quiet across structlog versions.
_TIMESTAMPER = structlog.processors.TimeStamper(fmt="iso", utc=True)


def configure_logging(level: str = "INFO", *, json_logs: bool = True) -> None:
    """Idempotently configure the process-wide structlog pipeline."""
    resolved = logging.getLevelName(level.upper())
    min_level = resolved if isinstance(resolved, int) else logging.INFO

    shared_processors: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        _TIMESTAMPER,
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
    ]

    renderer: structlog.types.Processor
    if json_logs:
        renderer = structlog.processors.JSONRenderer()
    else:
        renderer = structlog.dev.ConsoleRenderer()

    structlog.configure(
        processors=[*shared_processors, renderer],
        wrapper_class=structlog.make_filtering_bound_logger(min_level),
        logger_factory=structlog.PrintLoggerFactory(sys.stderr),
        # Resolve the active pipeline per call so runtime reconfiguration and
        # test log capture cannot retain a stale cached processor chain.
        cache_logger_on_first_use=False,
    )
