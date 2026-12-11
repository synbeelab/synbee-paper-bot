#!/usr/bin/env python
"""Screen the Gmail spam folder and pull legitimate mail back to the inbox.

    python scripts/run_spam_rescue.py --dry-run     # inspect, change nothing
    python scripts/run_spam_rescue.py               # apply

Exits non-zero when the run should be looked at: missing credentials, the
rescue circuit breaker tripping, or too many messages failing to classify.
"""
from __future__ import annotations

import argparse
import os
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from synbee_bot import claude_llm  # noqa: E402
from synbee_bot.spam_rescue.applicant import (  # noqa: E402
    load_decline_config,
    run_decline,
)
from synbee_bot.spam_rescue.gmail import GmailClient, GmailError  # noqa: E402
from synbee_bot.spam_rescue.rescue import (  # noqa: E402
    load_rescue_config,
    run_rescue,
)
from synbee_bot.spam_rescue.sweep import (  # noqa: E402
    InboxSweep,
    load_sweep_config,
)

try:
    from dotenv import load_dotenv
except ImportError:  # optional locally, absent in CI
    load_dotenv = None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Gmail spam-folder rescue")
    parser.add_argument("--dry-run", action="store_true",
                        help="classify and print, change no labels")
    parser.add_argument("--config", type=Path, default=None,
                        help="override config/spam_rescue.yml")
    parser.add_argument("--max-messages", type=int, default=None,
                        help="override limits.max_messages_per_run")
    parser.add_argument("--max-rescues", type=int, default=None,
                        help="override the rescue circuit breaker")
    parser.add_argument("--min-confidence", type=int, default=None,
                        help="override llm.min_confidence")
    parser.add_argument("--no-sweep", action="store_true",
                        help="skip the inbox -> spam learn/sweep stages")
    parser.add_argument("--no-decline", action="store_true",
                        help="skip the applicant decline-draft stage")
    parser.add_argument("--decline-since", default=None,
                        help="dry-run only: judge inbox mail since this ISO time "
                             "(e.g. 2026-09-27T00:00:00+09:00) instead of start_after")
    return parser.parse_args()


def key_name_for(model: str) -> str:
    """Env var holding the key for the provider serving `model`."""
    return "ANTHROPIC_API_KEY" if claude_llm.is_claude_model(model) else "GEMINI_API_KEY"


def api_key_for(model: str) -> str:
    """Raises KeyError when the key is missing, so a misconfigured run fails
    loudly instead of classifying nothing."""
    return os.environ[key_name_for(model)]


def _run(args: argparse.Namespace) -> int:
    if load_dotenv is not None:
        load_dotenv(Path(__file__).resolve().parent.parent / ".env")

    missing = [name for name in
               ("GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN")
               if not os.environ.get(name)]
    cfg = load_rescue_config(args.config)
    key_name = key_name_for(cfg.model)
    if not os.environ.get(key_name):
        missing.append(key_name)
    if missing:
        sys.stderr.write(f"missing environment variable(s): {', '.join(missing)}\n")
        return 2

    overrides = {
        name: value for name, value in (
            ("max_messages_per_run", args.max_messages),
            ("max_rescues_per_run", args.max_rescues),
            ("min_confidence", args.min_confidence),
        ) if value is not None
    }
    if overrides:
        cfg = replace(cfg, **overrides)

    client = GmailClient(
        client_id=os.environ["GMAIL_CLIENT_ID"],
        client_secret=os.environ["GMAIL_CLIENT_SECRET"],
        refresh_token=os.environ["GMAIL_REFRESH_TOKEN"],
        timeout=cfg.timeout,
    )

    # The sweep stages are isolated: a failure there turns the run red but
    # never stops the rescue or the decline drafts, which must not miss mail.
    sweeper = None
    sweep_failed = False
    try:
        sweep_cfg = load_sweep_config(args.config)
        if sweep_cfg.enabled and not args.no_sweep:
            sweeper = InboxSweep(
                client, sweep_cfg,
                checked_label_id=client.ensure_label(cfg.checked_label),
                dry_run=args.dry_run,
            )
            # Learn first: a message he just moved to spam must be marked
            # checked before the rescue stage gets a chance to pull it back.
            sweeper.learn()
            cfg = replace(cfg, never_rescue_senders=sweeper.senders)
    except (GmailError, OSError, ValueError) as exc:
        sys.stderr.write(f"inbox sweep (learn) failed: {exc}\n")
        sweeper, sweep_failed = None, True

    try:
        summary = run_rescue(
            client, cfg, api_key=api_key_for(cfg.model), dry_run=args.dry_run
        )
    except GmailError as exc:
        sys.stderr.write(f"Gmail API error: {exc}\n")
        return 1

    if sweeper is not None:
        try:
            sweeper.honour_undos()
            sweeper.sweep()
            sweeper.stamp()
        except GmailError as exc:
            sys.stderr.write(f"inbox sweep failed: {exc}\n")
            sweep_failed = True

    status = 0
    if summary.aborted or sweep_failed or (
            sweeper is not None and sweeper.summary.aborted):
        status = 1
    elif summary.scanned and summary.error_ratio > cfg.max_error_ratio:
        sys.stderr.write(
            f"{summary.retry}/{summary.scanned} messages failed to classify "
            f"(> {cfg.max_error_ratio:.0%}); they were left in spam unmarked "
            f"and will be retried, but the cause needs checking.\n"
        )
        status = 1

    # Runs even when the rescue stage flagged a problem: a tripped rescue
    # breaker changed nothing, and the two stages touch different mail.
    if args.no_decline:
        return status
    try:
        dcfg = load_decline_config(args.config)
        if args.decline_since:
            # Never allowed to write: start_after is what keeps old inquiries
            # from being drafted, so an override is for inspection only.
            if not args.dry_run:
                raise ValueError("--decline-since requires --dry-run")
            since = datetime.fromisoformat(args.decline_since)
            if since.tzinfo is None:
                raise ValueError("--decline-since needs a UTC offset")
            dcfg = replace(dcfg, start_after=since)
        decline = run_decline(
            client, dcfg, api_key=api_key_for(dcfg.model), dry_run=args.dry_run
        )
    except (GmailError, ValueError) as exc:
        sys.stderr.write(f"applicant decline stage failed: {exc}\n")
        return 1
    if decline.aborted:
        return 1
    if decline.scanned and decline.error_ratio > cfg.max_error_ratio:
        sys.stderr.write(
            f"{decline.retry}/{decline.scanned} inbox messages failed to "
            f"classify for the decline stage; left unmarked for retry.\n"
        )
        return 1
    return status


def usage_line() -> str:
    """Token line in the same shape run_daily prints, for cost comparison."""
    return f"LLM tokens — Claude {claude_llm.USAGE.total().summary()}"


def main() -> int:
    args = parse_args()
    try:
        return _run(args)
    finally:
        # Printed on every exit path, failed runs included: a partial run
        # still spent tokens.
        print(usage_line(), flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
