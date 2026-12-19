"""Operator CLI for the optional Cloudflare public-site gateway.

Configuration is read only from ``SAHAYAK_R2_*`` and ``SAHAYAK_CF_PUBLISH_*``
environment variables; credentials are never accepted on the command line and
never printed. When publishing is disabled the command exits ``2`` without
importing boto3, reading credentials, or contacting storage.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

from core.cloud.errors import CloudArtifactError
from core.cloudflare.publish import PublishSiteResult, publish_public_site


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m core.cloudflare.publish_site",
        description=(
            "Publish a local static directory to the existing private R2 bucket "
            "and its optional Cloudflare Worker public-site gateway. Disabled by "
            "default; configuration comes only from SAHAYAK_R2_* and "
            "SAHAYAK_CF_PUBLISH_* environment variables."
        ),
    )
    parser.add_argument("site_dir", type=Path, help="local directory to publish")
    return parser


def _print_result(result: PublishSiteResult) -> None:
    print(
        f"Published site {result.site}: {len(result.files)} file(s), "
        f"{result.uploaded_files} uploaded, {result.total_bytes} byte(s); "
        f"manifest {'already present' if result.manifest_already_present else 'uploaded'} "
        f"at {result.manifest_key}."
    )


async def _run(site_dir: Path) -> int:
    try:
        result = await publish_public_site(site_dir)
        if result is None:
            print("Cloudflare public-site publishing is disabled; nothing uploaded.")
            return 2
        _print_result(result)
        return 0
    except CloudArtifactError as exc:
        print(
            f"Cloudflare public-site operation failed [{exc.code}] {exc} "
            f"(attempts={exc.attempts}, ambiguous={str(exc.ambiguous).lower()}).",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:
        # Never print raw exception text; it may contain provider details.
        print(
            f"Cloudflare public-site operation failed [{type(exc).__name__}].",
            file=sys.stderr,
        )
        return 1


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    return asyncio.run(_run(args.site_dir))


if __name__ == "__main__":
    raise SystemExit(main())
