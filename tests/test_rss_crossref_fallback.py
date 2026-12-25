"""A publisher outage must not cost the digest that publisher's papers.

2026-12-24/25: all of Springer Nature (nature.com, link.springer.com,
idp.nature.com) answered 503 "Backend is unhealthy", so all five Nature feeds
failed while Crossref, which lists the same articles, stayed up.
"""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

pytest.importorskip("feedparser")

from synbee_bot import crossref, sources  # noqa: E402
from synbee_bot.models import Paper  # noqa: E402
from synbee_bot.slack_dispatch import build_source_alert_blocks  # noqa: E402
from synbee_bot.sources import PartialSourceError, SourceFetchError  # noqa: E402

NATURE_FEEDS = {"Nature", "Nature Biotechnology", "Nature Chemical Biology",
                "Nature Microbiology", "Nature Methods"}


def _crossref_paper(doi: str) -> Paper:
    return Paper(id=f"doi:{doi}", source=crossref.SOURCE_NAME, title="T", authors=["A"],
                 journal="Nature Portfolio Journal", year=2026, abstract="", doi=doi,
                 url=f"https://doi.org/{doi}", published="2026-12-24")


@pytest.fixture
def nature_is_down(monkeypatch):
    def down(url, **kw):
        raise OSError("503 Backend is unhealthy")
    monkeypatch.setattr(sources, "_download_feed", down)
    monkeypatch.setattr(sources, "_load_yaml", lambda p: {"rss_feeds": [
        {"name": "Nature", "url": "https://feed/n", "issn": "1476-4687"}]})


def test_a_dead_feed_with_an_issn_is_served_by_crossref(monkeypatch, nature_is_down):
    calls = []

    def fetch(issn, name, date_from, date_to, datefield="pub"):
        calls.append((issn, date_from, date_to, datefield))
        return [_crossref_paper("10.1038/x")]
    monkeypatch.setattr(crossref, "fetch_journal_window", fetch)

    with pytest.raises(PartialSourceError) as exc:   # still raised: watermark held
        sources.fetch_from_rss(3)

    [got] = exc.value.papers
    assert (got.doi, got.source, got.journal) == ("10.1038/x", "rss", "Nature")
    assert "503" in str(exc.value) and "Crossref 대체 수집 1편" in str(exc.value)
    [(issn, start, end, datefield)] = calls
    assert (issn, datefield) == ("1476-4687", "created")
    window = dt.date.fromisoformat(end) - dt.date.fromisoformat(start)
    assert window.days > 3, "Crossref lags publication, so the window needs slack"


def test_both_paths_down_reports_both(monkeypatch, nature_is_down):
    def fetch(*a, **kw):
        raise SourceFetchError("crossref HTTP 500")
    monkeypatch.setattr(crossref, "fetch_journal_window", fetch)

    with pytest.raises(PartialSourceError) as exc:
        sources.fetch_from_rss(3)
    assert exc.value.papers == []
    assert "503" in str(exc.value) and "crossref HTTP 500" in str(exc.value)


def test_a_dead_crossref_is_tried_once_not_once_per_feed(monkeypatch, nature_is_down):
    monkeypatch.setattr(sources, "_load_yaml", lambda p: {"rss_feeds": [
        {"name": n, "url": "https://feed/n", "issn": "1476-4687"} for n in "ABC"]})
    calls = []

    def fetch(*a, **kw):
        calls.append(a)
        raise SourceFetchError("timeout")
    monkeypatch.setattr(crossref, "fetch_journal_window", fetch)

    with pytest.raises(PartialSourceError) as exc:
        sources.fetch_from_rss(1)
    assert len(calls) == 1
    assert all(f"{n}: 503" in str(exc.value) for n in "ABC")


def test_every_nature_feed_has_a_fallback_issn():
    feeds = sources._load_yaml(ROOT / "config" / "journals.yml")["rss_feeds"]
    assert {f["name"] for f in feeds if f.get("issn")} >= NATURE_FEEDS


def test_the_alert_does_not_claim_stood_in_papers_are_missing():
    text = build_source_alert_blocks(
        {"rss": "Nature: 503 → Crossref 대체 수집 2편"}, "2026-12-26")[0]["text"]["text"]
    assert "이 소스의 논문은 오늘 다이제스트에 포함되지 않았습니다" not in text
    assert "대체 수집" in text
