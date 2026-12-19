"""Read-only SQLite preflight for permanent Lite deployments.

The audit never prints stored messages, memories, preferences, credentials, or
other row values. It reports only schema/integrity metadata and row counts.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path
from typing import Any

from core.db import models as _models  # noqa: F401  # register every table
from core.db.base import Base


class PersistenceAuditError(RuntimeError):
    """The database could not be audited without weakening safety checks."""


def _required_path(database: str | Path) -> Path:
    candidate = Path(database).expanduser()
    if not candidate.is_absolute():
        raise PersistenceAuditError("SQLite audit requires an explicit absolute path")
    if candidate.is_symlink():
        raise PersistenceAuditError("SQLite audit refuses a symbolic-link database path")
    if not candidate.is_file():
        raise PersistenceAuditError("SQLite audit requires an existing database file")
    return candidate.resolve(strict=True)


def audit_sqlite(database: str | Path) -> dict[str, Any]:
    """Inspect one existing SQLite file through a read-only, query-only connection."""

    path = _required_path(database)
    uri = f"{path.as_uri()}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise PersistenceAuditError("SQLite database could not be opened read-only") from exc

    try:
        connection.execute("PRAGMA query_only = ON")
        integrity_rows = connection.execute("PRAGMA integrity_check").fetchall()
        integrity_findings = [str(row[0]) for row in integrity_rows if str(row[0]) != "ok"]
        foreign_key_violations = len(connection.execute("PRAGMA foreign_key_check").fetchall())
        table_rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        present_tables = {str(row[0]) for row in table_rows}
        required_tables = set(Base.metadata.tables)
        row_counts: dict[str, int] = {}
        for table in sorted(required_tables & present_tables):
            quoted = table.replace('"', '""')
            row_counts[table] = int(
                connection.execute(f'SELECT COUNT(*) FROM "{quoted}"').fetchone()[0]
            )
        outbox_columns: set[str] = set()
        if "outbox" in present_tables:
            outbox_columns = {
                str(row[1]) for row in connection.execute("PRAGMA table_info(outbox)").fetchall()
            }
    except sqlite3.Error as exc:
        raise PersistenceAuditError("SQLite metadata audit failed") from exc
    finally:
        connection.close()

    unsafe_legacy_outbox = "outbox" in present_tables and "locked_until" not in outbox_columns
    missing_tables = sorted(required_tables - present_tables)
    return {
        "schema": "sahayak.persistence-audit.v1",
        "database": str(path),
        "integrity_ok": not integrity_findings,
        "integrity_findings": integrity_findings,
        "foreign_key_violations": foreign_key_violations,
        "required_tables": sorted(required_tables),
        "missing_tables": missing_tables,
        "row_counts": row_counts,
        "unsafe_legacy_outbox": unsafe_legacy_outbox,
        # Missing tables are additive create_all work. Existing corruption,
        # foreign-key violations, and the legacy outbox are not safe to auto-fix.
        "startup_safe": not integrity_findings
        and foreign_key_violations == 0
        and not unsafe_legacy_outbox,
    }


def require_startup_safe(report: dict[str, Any]) -> None:
    """Reject unsafe state without modifying it; missing tables remain additive."""

    if report.get("startup_safe") is not True:
        raise PersistenceAuditError(
            "SQLite preflight is unsafe; preserve the database and review the audit before startup"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, help="Existing absolute SQLite file")
    args = parser.parse_args()
    try:
        report = audit_sqlite(args.database)
        require_startup_safe(report)
    except PersistenceAuditError as exc:
        print(json.dumps({"startup_safe": False, "error": str(exc)}))
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
