"""Index of papers the bot has already delivered, for the Saturday ToC routine.

The ToC summary routine (a cloud Claude routine reading the journals' ToC
e-mails) has no access to seen.db, which lives in the Actions cache. ToC mail
follows the PRINT issue, so it re-announces papers the bot pushed weeks earlier
as online-first — on 2026-11-28 all three of its "TOP 3" had already been
delivered (10/15, 11/04, 11/25). This script bridges the two:

  export  seen.db → delivered.json   (run by export-delivered.yml, pushed to the
                                      `delivered-index` branch)
  filter  candidates + delivered.json → which candidates were already delivered
                                      (run by the routine, fetched raw from main)

Stdlib only, no synbee_bot imports: the routine downloads this one file and runs
it in a bare sandbox. `title_key` must stay identical to synbee_bot.dedup's —
tests/test_delivered_index.py pins that.

"Delivered" = verdict YES with score >= min_score, i.e. what actually reached
Slack. Papers the bot judged NO are NOT in the index: the routine's independent
read of those is a second opinion, and hiding them would cost recall.

Usage:
    python scripts/delivered_index.py export --db data/seen.db --out delivered.json
    python scripts/delivered_index.py filter --index <url-or-path> --in cands.json
      cands.json = [{"title": "...", "doi": "10.1038/..." | null}, ...]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sqlite3
import sys
import urllib.request
from pathlib import Path

INDEX_URL = ("https://raw.githubusercontent.com/synbeelab/synbee-paper-bot/"
             "delivered-index/delivered.json")

_TAGS = re.compile(r"<[^>]+>")
_NON_ALNUM = re.compile(r"[^0-9a-z]+")
MIN_TITLE_KEY = 30          # same as synbee_bot.dedup.MIN_TITLE_KEY
MIN_PREFIX_KEY = 50         # a truncated ToC title may match by prefix only above this
PREPRINT_DOI_PREFIXES = ("10.1101/", "10.64898/")
DEFAULT_MIN_SCORE = 6
DEFAULT_LOOKBACK_DAYS = 400
STALE_AFTER_HOURS = 72
MIN_PLAUSIBLE_ENTRIES = 100  # fewer means the cache restore failed — never publish that


def title_key(title: str | None) -> str | None:
    key = _NON_ALNUM.sub("", _TAGS.sub("", title or "").lower())
    return key if len(key) >= MIN_TITLE_KEY else None


def norm_doi(doi: str | None) -> str:
    d = (doi or "").strip().lower()
    for pre in ("https://doi.org/", "http://doi.org/", "doi.org/", "doi:"):
        if d.startswith(pre):
            d = d[len(pre):]
    return d


def is_preprint(doi: str) -> bool:
    return doi.startswith(PREPRINT_DOI_PREFIXES)


# --- export -----------------------------------------------------------------
def build_index(conn: sqlite3.Connection, *, min_score: int = DEFAULT_MIN_SCORE,
                lookback_days: int = DEFAULT_LOOKBACK_DAYS,
                now: dt.datetime | None = None) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    since = (now - dt.timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    rows = conn.execute(
        "SELECT title, doi, journal, date(pushed_at, '+9 hours') AS day FROM seen "
        "WHERE verdict = 'YES' AND score >= ? AND pushed_at >= ? ORDER BY pushed_at",
        (min_score, since)).fetchall()
    entries = []
    for title, doi, journal, day in rows:
        key, d = title_key(title), norm_doi(doi)
        if not key and not d:
            continue
        entries.append({"k": key, "d": d or None, "date": day,
                        "j": (journal or "").replace("\n", " ")[:60],
                        "t": (title or "")[:200]})
    return {"generated_at": now.isoformat(timespec="seconds"),
            "min_score": min_score, "count": len(entries), "entries": entries}


def cmd_export(args: argparse.Namespace) -> int:
    db = Path(args.db)
    if not db.exists():
        print(f"seen.db not found at {db} — refusing to publish an empty index",
              file=sys.stderr)
        return 1
    conn = sqlite3.connect(str(db))
    try:
        index = build_index(conn, min_score=args.min_score)
    finally:
        conn.close()
    if index["count"] < MIN_PLAUSIBLE_ENTRIES:
        # An empty or truncated index would make the routine re-show everything,
        # or worse, hide nothing while claiming it checked. Keep the old one.
        print(f"only {index['count']} delivered papers — cache restore looks "
              f"broken; not publishing", file=sys.stderr)
        return 1
    Path(args.out).write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    print(f"exported {index['count']} delivered papers → {args.out}")
    return 0


# --- filter -----------------------------------------------------------------
def _lookup_tables(entries: list[dict]):
    by_doi: dict[str, str] = {}
    by_key: dict[str, str] = {}
    for e in entries:
        if e.get("d"):
            by_doi.setdefault(e["d"], e["date"])
        # A preprint shares its title with the later journal version, which the
        # bot deliberately announces again — so preprints never title-match.
        if e.get("k") and not (e.get("d") and is_preprint(e["d"])):
            by_key.setdefault(e["k"], e["date"])
    long_keys = sorted(k for k in by_key if len(k) >= MIN_PREFIX_KEY)
    return by_doi, by_key, long_keys


def match(title: str | None, doi: str | None, tables) -> tuple[str | None, str | None]:
    """(delivered date, how) or (None, None)."""
    by_doi, by_key, long_keys = tables
    d = norm_doi(doi)
    if d and d in by_doi:
        return by_doi[d], "doi"
    key = title_key(title)
    if not key:
        return None, None
    if key in by_key:
        return by_key[key], "title"
    if len(key) >= MIN_PREFIX_KEY:
        # ToC mail sometimes truncates or extends a title (subtitle, "(+해설)").
        for k in long_keys:
            if k.startswith(key) or key.startswith(k):
                return by_key[k], "title-prefix"
    return None, None


def load_index(src: str) -> dict:
    if src.startswith(("http://", "https://")):
        with urllib.request.urlopen(src, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))
    return json.loads(Path(src).read_text(encoding="utf-8"))


def apply_filter(cands: list[dict], index: dict | None,
                 now: dt.datetime | None = None) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    if not index or not index.get("entries"):
        status, gen = "unavailable", None
        tables = ({}, {}, [])
    else:
        gen = index.get("generated_at")
        try:
            age = now - dt.datetime.fromisoformat(gen)
            status = "stale" if age > dt.timedelta(hours=STALE_AFTER_HOURS) else "ok"
        except (TypeError, ValueError):
            status = "stale"
        tables = _lookup_tables(index["entries"])
    out = []
    for c in cands:
        day, how = match(c.get("title"), c.get("doi"), tables)
        out.append({**c, "delivered_on": day, "matched_by": how})
    return {"index_status": status, "index_generated_at": gen,
            "delivered": sum(1 for p in out if p["delivered_on"]),
            "papers": out}


def cmd_filter(args: argparse.Namespace) -> int:
    raw = sys.stdin.read() if args.inp == "-" else Path(args.inp).read_text(encoding="utf-8")
    cands = json.loads(raw)
    try:
        index = load_index(args.index)
    except Exception as e:  # fail-open: exclude nothing, but say so
        print(f"index unavailable: {type(e).__name__}: {e}", file=sys.stderr)
        index = None
    result = apply_filter(cands, index)
    text = json.dumps(result, ensure_ascii=False, indent=1)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    else:
        print(text)
    print(f"[{result['index_status']}] {result['delivered']}/{len(cands)} already "
          f"delivered (index {result['index_generated_at']})", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8")
        except Exception:
            pass
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export")
    e.add_argument("--db", default="data/seen.db")
    e.add_argument("--out", default="delivered.json")
    e.add_argument("--min-score", type=int, default=DEFAULT_MIN_SCORE)
    f = sub.add_parser("filter")
    f.add_argument("--index", default=INDEX_URL)
    f.add_argument("--in", dest="inp", default="-")
    f.add_argument("--out")
    args = ap.parse_args(argv)
    return cmd_export(args) if args.cmd == "export" else cmd_filter(args)


if __name__ == "__main__":
    sys.exit(main())
