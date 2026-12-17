"""Watchdog checks added 2026-12-17: the spam-rescue relay and the abstract backfill.

Both were added after green runs hid real losses:
  * spam-rescue's hourly cron fired only 1~2 times a day, so a legitimate mail
    sat in spam for 14 hours; the relay (spam-relay.yml) now dispatches it
    every 20 minutes, and the watchdog must notice when that chain dies;
  * Europe PMC timed out on 36 batches in a week without anyone being told;
    PubMed now covers it, and the watchdog must notice when both fail.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from synbee_bot.watchdog import backfill_findings, spam_relay_verdict  # noqa: E402

NOW = datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc)


def runs_every(minutes: int, *, hours: int = 24, last_ago: int = 5,
               failures: int = 0) -> list[tuple[datetime, str]]:
    out = []
    t = NOW - timedelta(minutes=last_ago)
    while t > NOW - timedelta(hours=hours):
        out.append((t, "success"))
        t -= timedelta(minutes=minutes)
    for i in range(failures):
        out[i] = (out[i][0], "failure")
    return out


# --- spam relay ---------------------------------------------------------------

def test_a_healthy_relay_is_quiet():
    v = spam_relay_verdict(runs_every(20), relay_active=True, now=NOW)
    assert v.status == "ok"
    assert not v.should_restart


def test_a_stalled_relay_is_restarted_when_none_is_running():
    v = spam_relay_verdict(runs_every(20, last_ago=200), relay_active=False, now=NOW)
    assert v.status == "stalled"
    assert v.should_restart
    assert "200분" in v.detail


def test_a_stalled_relay_is_reported_but_not_doubled_when_one_is_queued():
    v = spam_relay_verdict(runs_every(20, last_ago=200), relay_active=True, now=NOW)
    assert v.status == "stalled"
    assert not v.should_restart


def test_no_runs_at_all_counts_as_stalled():
    v = spam_relay_verdict([], relay_active=False, now=NOW)
    assert v.status == "stalled"
    assert v.should_restart


def test_repeated_failures_are_reported():
    v = spam_relay_verdict(runs_every(20, failures=3), relay_active=True, now=NOW)
    assert v.status == "failing"
    assert "3" in v.detail


def test_a_single_failure_is_tolerated():
    v = spam_relay_verdict(runs_every(20, failures=1), relay_active=True, now=NOW)
    assert v.status == "ok"


def test_runs_older_than_a_day_are_ignored():
    old = [(NOW - timedelta(hours=30), "failure")] * 5
    v = spam_relay_verdict(runs_every(20) + old, relay_active=True, now=NOW)
    assert v.status == "ok"


# --- abstract backfill ----------------------------------------------------------

HEALTHY = """\
Abstract backfill: 12 of 40 papers have no abstract…
  recovered 9 abstracts (0 via PubMed), 3 still title-only
[16:26:47] Title-only re-check: 528 waiting → 6 now have an abstract
"""

EPMC_DOWN = """\
  ! Europe PMC batch failed (HTTPError: HTTP Error 503: ); 25 papers go to PubMed instead
  ! Europe PMC batch failed (HTTPError: HTTP Error 503: ); 25 papers go to PubMed instead
  ! Europe PMC batch failed (HTTPError: HTTP Error 503: ); 25 papers go to PubMed instead
  Europe PMC failed 3x in a row; sending the remaining 450 straight to PubMed
  recovered 31 abstracts (31 via PubMed), 497 still title-only, 3 batch failures
"""

BOTH_DOWN = EPMC_DOWN + """\
  ! PubMed abstract batch failed (SourceFetchError: NCBI esearch: HTTP 503); 100 papers keep their empty abstract
  ! PubMed abstract batch failed (SourceFetchError: NCBI esearch: HTTP 503); 100 papers keep their empty abstract
"""


def test_a_healthy_backfill_says_nothing():
    assert backfill_findings(HEALTHY) == ([], [])


def test_europe_pmc_down_with_pubmed_covering_is_a_note_not_a_problem():
    problems, notes = backfill_findings(EPMC_DOWN)
    assert problems == []
    assert len(notes) == 1 and "Europe PMC" in notes[0] and "PubMed" in notes[0]


def test_both_sources_down_is_a_problem():
    problems, _ = backfill_findings(BOTH_DOWN)
    assert len(problems) == 1
    assert "PubMed" in problems[0] and "2" in problems[0]


def test_github_log_prefixes_do_not_hide_the_lines():
    prefixed = "\n".join(f"2026-12-18T07:00:00.0000000Z {line}"
                         for line in BOTH_DOWN.splitlines())
    problems, _ = backfill_findings(prefixed)
    assert len(problems) == 1
