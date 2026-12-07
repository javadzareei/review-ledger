"""Unified command-line interface for review-ledger."""

from __future__ import annotations

import argparse
import sys

from review_ledger import __version__, brief, triage


def build_parser() -> argparse.ArgumentParser:
    """Build and return the top-level ``review-ledger`` argument parser."""
    parser = argparse.ArgumentParser(
        prog="review-ledger",
        description="Git-versioned LLM review briefs and structured multi-reviewer triage.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    top = parser.add_subparsers(dest="group", required=True)

    p_brief = top.add_parser("brief", help="run queued review briefs or probe provider models")
    brief_sub = p_brief.add_subparsers(dest="brief_cmd", required=True)
    brief.register_subparsers(brief_sub)

    p_triage = top.add_parser("triage", help="validate, extract, scan, and triage review records")
    triage_sub = p_triage.add_subparsers(dest="triage_cmd", required=True)
    triage.register_subparsers(triage_sub)

    return parser


def main(argv: list[str] | None = None) -> int:
    """Parse CLI arguments and dispatch to ``brief`` or ``triage`` subcommands."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.group == "brief":
        return brief.dispatch(args)
    if args.group == "triage":
        return triage.dispatch(args)
    parser.error(f"unknown command group {args.group!r}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
