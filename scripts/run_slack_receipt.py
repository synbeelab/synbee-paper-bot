#!/usr/bin/env python
"""Draft forwards of Slack billing mail with the Stripe receipt and invoice.

    python scripts/run_slack_receipt.py --dry-run   # find + download, write nothing
    python scripts/run_slack_receipt.py             # save drafts, mark originals unread
    python scripts/run_slack_receipt.py --preview <gmail message id>  # draft to self

Never sends. Exits non-zero when a billing mail could not be drafted, so the
red run (GitHub mails him) is the alert.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from synbee_bot.receipts.slack_billing import (
    ReceiptError,
    load_receipt_config,
    preview_draft,
    run_slack_receipts,
)
from synbee_bot.spam_rescue.gmail import GmailClient, GmailError

try:
    from dotenv import load_dotenv
except ImportError:  # optional locally, absent in CI
    load_dotenv = None


def main() -> int:
    parser = argparse.ArgumentParser(description="Slack receipt forward drafts")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--preview", metavar="MESSAGE_ID", default="",
                        help="draft this one mail to yourself, touch no labels")
    args = parser.parse_args()
    if load_dotenv is not None:
        load_dotenv(Path(__file__).resolve().parent.parent / ".env")

    try:
        cfg = load_receipt_config(args.config, env=dict(os.environ))
        if not cfg.enabled:
            print("[receipt] disabled in config")
            return 0
        client = GmailClient(
            client_id=os.environ.get("GMAIL_CLIENT_ID", ""),
            client_secret=os.environ.get("GMAIL_CLIENT_SECRET", ""),
            refresh_token=os.environ.get("GMAIL_REFRESH_TOKEN", ""),
        )
        if args.preview:
            preview_draft(client, cfg, args.preview)
            return 0
        summary = run_slack_receipts(client, cfg, dry_run=args.dry_run)
    except (ReceiptError, GmailError, ValueError) as exc:
        sys.stderr.write(f"slack receipt stage failed: {exc}\n")
        return 1
    return 1 if summary.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
