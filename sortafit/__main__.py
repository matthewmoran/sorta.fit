#!/usr/bin/env python3
"""Sorta.Fit entry point — python -m sortafit

Supports subcommands:
  (default)                           Run the polling loop
  prompt-history <runner>             List prompt versions for a runner
  prompt-rollback <runner> <version>  Restore a previous prompt version
"""
import argparse
import sys


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser with subcommands."""
    parser = argparse.ArgumentParser(
        prog="sortafit",
        description="Sorta.Fit — AI-powered sprint automation",
    )
    parser.add_argument(
        "--validate", action="store_true",
        help="Validate configuration without running",
    )

    subparsers = parser.add_subparsers(dest="command")

    run_parser = subparsers.add_parser(
        "run",
        help="Run the polling loop (default when no subcommand given)",
    )
    # SUPPRESS: when the flag is absent after ``run``, don't write a default
    # back -- otherwise ``--validate run`` would have its top-level True
    # overwritten with False and start the live loop.
    run_parser.add_argument(
        "--validate", action="store_true", default=argparse.SUPPRESS,
        help="Validate configuration without running",
    )

    history_parser = subparsers.add_parser(
        "prompt-history",
        help="List stored prompt versions for a runner",
    )
    history_parser.add_argument("runner", help="Runner name (e.g., refine, code)")

    rollback_parser = subparsers.add_parser(
        "prompt-rollback",
        help="Restore a previous prompt version",
    )
    rollback_parser.add_argument("runner", help="Runner name (e.g., refine, code)")
    rollback_parser.add_argument("version", help="Version timestamp (YYYYMMDD-HHMMSS)")

    approve_parser = subparsers.add_parser(
        "approve",
        help="Approve a paused HITL approval-gate request",
    )
    approve_parser.add_argument("card", help="Card key (e.g. PROJ-123)")
    approve_parser.add_argument(
        "checkpoint",
        help="Checkpoint name (e.g. pre-pr, pre-merge)",
    )
    approve_parser.add_argument(
        "--reason", default="",
        help="Optional free-text justification stored alongside the decision",
    )
    approve_parser.add_argument(
        "--by", default="cli",
        help="Identifier for the approver (default: cli)",
    )

    reject_parser = subparsers.add_parser(
        "reject",
        help="Reject a paused HITL approval-gate request",
    )
    reject_parser.add_argument("card", help="Card key (e.g. PROJ-123)")
    reject_parser.add_argument(
        "checkpoint",
        help="Checkpoint name (e.g. pre-pr, pre-merge)",
    )
    reject_parser.add_argument(
        "--reason", default="",
        help="Optional free-text reason for the rejection",
    )
    reject_parser.add_argument(
        "--by", default="cli",
        help="Identifier for the rejector (default: cli)",
    )

    notes_parser = subparsers.add_parser(
        "release-notes",
        help="Generate release notes from the target repo's commits since a tag, date, or SHA",
    )
    notes_parser.add_argument(
        "since", help="Git tag, date (YYYY-MM-DD), or commit SHA to start from",
    )
    notes_parser.add_argument(
        "--output", default="",
        help="Also write the notes to this file",
    )
    notes_parser.add_argument(
        "--repo", default="",
        help="Repository to read commits from (default: TARGET_REPO)",
    )

    return parser


def _load_config_or_exit():
    """Load configuration; on ConfigError print one clear line and exit 1."""
    from sortafit.config import ConfigError, load_config
    from sortafit.utils import log_error

    try:
        return load_config()
    except ConfigError as exc:
        log_error(f"Configuration error: {exc}")
        sys.exit(1)


def _handle_prompt_history(runner_name: str) -> None:
    """List prompt versions for a runner."""
    from sortafit.prompt_versioning import list_versions
    from sortafit.utils import log_info

    config = _load_config_or_exit()
    versions = list_versions(config.sorta_root, runner_name)

    if not versions:
        log_info(f"No prompt versions found for runner '{runner_name}'")
        return

    log_info(f"Prompt versions for '{runner_name}':")
    print(f"{'Timestamp':<20} {'Hash':<14} {'Size':>6}")
    print("-" * 42)
    for v in versions:
        truncated_hash = v.get("hash", "")[:12]
        size = v.get("size", 0)
        print(f"{v['timestamp']:<20} {truncated_hash:<14} {size:>6}")


def _handle_prompt_rollback(runner_name: str, version_timestamp: str) -> None:
    """Restore a previous prompt version."""
    from sortafit.prompt_versioning import rollback_prompt
    from sortafit.utils import log_error, log_info

    config = _load_config_or_exit()
    try:
        result = rollback_prompt(config.sorta_root, runner_name, version_timestamp, config)
        log_info(
            f"Restored prompt for '{runner_name}' to version {result['timestamp']}"
        )
    except ValueError as exc:
        log_error(str(exc))
        sys.exit(1)


def _handle_approval_decision(
    status: str, card: str, checkpoint: str, reason: str, decided_by: str,
) -> None:
    """Persist a CLI-driven approval-gate decision."""
    from sortafit.approval_store import record_decision
    from sortafit.utils import log_info

    config = _load_config_or_exit()
    record = record_decision(
        config.sorta_root, card, checkpoint,
        status=status, decided_by=decided_by, reason=reason,
    )
    log_info(
        f"Recorded approval decision: {card}/{checkpoint} -> {record.status} "
        f"(corr={record.correlation_id or 'unset'})."
    )


def _handle_release_notes(since: str, output_file: str, repo_path: str) -> None:
    """Generate release notes; exit non-zero when nothing was produced."""
    from sortafit.runners.release_notes import release_notes
    from sortafit.utils import log_error

    config = _load_config_or_exit()
    notes = release_notes(
        since, output_file=output_file, config=config, repo_path=repo_path,
    )
    if not notes:
        log_error("No release notes were generated (see the messages above).")
        sys.exit(1)


def main():
    from sortafit.utils import configure_utf8_stdio

    configure_utf8_stdio()

    if "--dashboard" in sys.argv:
        from sortafit.setup.server import main as serve
        serve(dashboard_only=True)
        return

    from sortafit.loop import run_loop

    parser = build_parser()
    args = parser.parse_args()

    if args.command == "prompt-history":
        _handle_prompt_history(args.runner)
        return

    if args.command == "prompt-rollback":
        _handle_prompt_rollback(args.runner, args.version)
        return

    if args.command == "release-notes":
        _handle_release_notes(args.since, args.output, args.repo)
        return

    if args.command == "approve":
        _handle_approval_decision(
            "approved", args.card, args.checkpoint, args.reason, args.by,
        )
        return

    if args.command == "reject":
        _handle_approval_decision(
            "rejected", args.card, args.checkpoint, args.reason, args.by,
        )
        return

    validate = getattr(args, "validate", False)
    config = _load_config_or_exit()
    run_loop(config, validate=validate)


if __name__ == "__main__":
    main()
