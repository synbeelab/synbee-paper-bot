"""The ToC routine must not re-announce papers the bot already delivered.

On 2026-11-28 all three ToC "TOP 3" picks had been pushed by the bot weeks
earlier (print issue vs online-first). scripts/delivered_index.py bridges
seen.db to the routine; these tests pin what counts as "already delivered".
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from synbee_bot.dedup import title_key as bot_title_key  # noqa: E402
from synbee_bot.models import Paper, Verdict  # noqa: E402
from synbee_bot.storage import SeenDB  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "delivered_index", ROOT / "scripts" / "delivered_index.py")
di = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(di)

NOW = dt.datetime(2026, 11, 28, 0, 0, tzinfo=dt.timezone.utc)
RFD3 = "Atomic functional site scaffolding in biopolymers with RFdiffusion3"


def _seed(tmp_path: Path, rows) -> SeenDB:
    db = SeenDB(tmp_path / "seen.db")
    for i, (title, doi, verdict, score) in enumerate(rows):
        p = Paper(id=f"x:{i}", source="rss", title=title, authors=[], journal="J",
                  year=2026, abstract="", doi=doi, url="u", published=None)
        db.mark_seen(p, Verdict(verdict, 1, score, "k"))
    db.conn.execute("UPDATE seen SET pushed_at = '2026-10-15 00:00:00'")
    db.conn.commit()
    return db


def _index(tmp_path, rows):
    db = _seed(tmp_path, rows)
    try:
        return di.build_index(db.conn, now=NOW)
    finally:
        db.close()


def test_title_key_matches_bot_dedup():
    for t in [RFD3, "Chiral oxazolidinones <i>via</i> biocatalytic aziridination of x",
              "Δ-Δ G effects – a “quoted” title, with punctuation!!", "short"]:
        assert di.title_key(t) == bot_title_key(t)


def test_only_delivered_papers_are_indexed(tmp_path):
    idx = _index(tmp_path, [
        (RFD3, None, "YES", 9),
        ("A paper the bot rejected outright as irrelevant to us", "10.1/no", "NO", 3),
        ("A YES paper that scored under the delivery threshold", "10.1/low", "YES", 5),
    ])
    assert [e["t"] for e in idx["entries"]] == [RFD3]
    assert idx["entries"][0]["date"] == "2026-10-15"


def test_filter_matches_by_doi_title_and_truncated_title(tmp_path):
    idx = _index(tmp_path, [
        (RFD3, None, "YES", 9),
        ("Engineering commensal Lachnospiraceae for programmable therapeutic "
         "delivery in the mouse gut", "10.1038/s41564-026-02527-9", "YES", 8),
        ("Structural basis of RNA-guided DNA integration by type I CAST systems",
         None, "YES", 7),
    ])
    res = di.apply_filter([
        {"title": "Atomic functional site scaffolding in biopolymers with RFdiffusion3"},
        {"title": "something reworded", "doi": "https://doi.org/10.1038/S41564-026-02527-9"},
        {"title": "Structural basis of RNA-guided DNA integration by type I CAST "
                  "systems (+licensing mechanism)"},
        {"title": "Lariocidin and other lasso peptide antibiotics: a review"},
    ], idx, now=NOW)
    assert [p["matched_by"] for p in res["papers"]] == ["title", "doi", "title-prefix", None]
    assert res["delivered"] == 3 and res["index_status"] == "ok"


def test_preprint_never_hides_its_journal_version(tmp_path):
    title = "Scalable biophysical constraints link steady-state and kinetic models"
    idx = _index(tmp_path, [(title, "10.64898/2026.07.03.736321", "YES", 6)])
    res = di.apply_filter([{"title": title, "doi": "10.1016/j.ymben.2026.11.001"}],
                          idx, now=NOW)
    assert res["papers"][0]["delivered_on"] is None


def test_unavailable_index_excludes_nothing():
    res = di.apply_filter([{"title": RFD3}], None, now=NOW)
    assert res["index_status"] == "unavailable" and res["delivered"] == 0


def test_stale_index_still_filters_but_says_so(tmp_path):
    idx = _index(tmp_path, [(RFD3, None, "YES", 9)])
    res = di.apply_filter([{"title": RFD3}], idx, now=NOW + dt.timedelta(days=5))
    assert res["index_status"] == "stale" and res["delivered"] == 1


def test_export_refuses_an_implausibly_small_index(tmp_path):
    _seed(tmp_path, [(RFD3, None, "YES", 9)]).close()
    out = tmp_path / "d.json"
    rc = di.main(["export", "--db", str(tmp_path / "seen.db"), "--out", str(out)])
    assert rc == 1 and not out.exists()
