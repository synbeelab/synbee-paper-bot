"""Backfill may only ever ADD information — never drop, never overwrite, never raise."""
from __future__ import annotations

import sys
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from synbee_bot import abstracts  # noqa: E402
from synbee_bot.models import Paper  # noqa: E402
from synbee_bot.sources import SourceFetchError  # noqa: E402

REAL = "A" * 200


def paper(pid: str, doi: str | None, abstract: str = "") -> Paper:
    return Paper(id=pid, source="crossref_toc", title=f"T-{pid}", authors=["A B"],
                 journal="Cell Reports", year=2026, abstract=abstract,
                 doi=doi, url="https://e.org", published="2026-08-30")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Every test stubs its own sources; PubMed answers nothing unless told to."""
    monkeypatch.setattr(abstracts, "_lookup_pubmed", lambda dois, *, timeout: {})
    monkeypatch.setattr(abstracts, "SLEEP_BETWEEN_BATCHES", 0)


def test_only_missing_abstracts_are_looked_up(monkeypatch):
    seen: list[list[str]] = []

    def fake_lookup(dois, *, timeout):
        seen.append(list(dois))
        return {d: REAL for d in dois}

    monkeypatch.setattr(abstracts, "_lookup", fake_lookup)
    papers = [paper("a", "10.1/a"), paper("b", "10.1/b", REAL), paper("c", "10.1/c")]
    out = abstracts.backfill_abstracts(papers, log=lambda m: None)

    assert seen == [["10.1/a", "10.1/c"]]
    assert out[0].abstract == REAL
    assert out[1].abstract == REAL      # untouched
    assert out[2].abstract == REAL


def test_papers_without_a_doi_are_skipped(monkeypatch):
    monkeypatch.setattr(abstracts, "_lookup",
                        lambda dois, *, timeout: {d: REAL for d in dois})
    out = abstracts.backfill_abstracts([paper("a", None)], log=lambda m: None)
    assert out[0].abstract == ""


def test_inputs_are_not_mutated(monkeypatch):
    monkeypatch.setattr(abstracts, "_lookup",
                        lambda dois, *, timeout: {d: REAL for d in dois})
    original = paper("a", "10.1/a")
    out = abstracts.backfill_abstracts([original], log=lambda m: None)
    assert original.abstract == ""      # the caller's object is untouched
    assert out[0] is not original
    assert out[0].abstract == REAL


def test_a_paper_europepmc_does_not_know_keeps_its_empty_abstract(monkeypatch):
    monkeypatch.setattr(abstracts, "_lookup", lambda dois, *, timeout: {})
    papers = [paper("a", "10.1/a")]
    out = abstracts.backfill_abstracts(papers, log=lambda m: None)
    assert len(out) == 1 and out[0].abstract == ""


def test_a_dead_batch_costs_nobody_their_paper(monkeypatch):
    calls = {"n": 0}

    def flaky(dois, *, timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            raise urllib.error.URLError("europepmc down")
        return {d: REAL for d in dois}

    monkeypatch.setattr(abstracts, "_lookup", flaky)
    monkeypatch.setattr(abstracts, "SLEEP_BETWEEN_BATCHES", 0)
    papers = [paper(f"p{i}", f"10.1/{i}") for i in range(4)]
    out = abstracts.backfill_abstracts(papers, batch_size=2, log=lambda m: None)

    assert len(out) == len(papers)                 # nothing dropped
    assert [p.abstract for p in out[:2]] == ["", ""]   # the dead batch
    assert [p.abstract for p in out[2:]] == [REAL, REAL]


def test_lookups_are_chunked(monkeypatch):
    sizes: list[int] = []
    monkeypatch.setattr(abstracts, "_lookup",
                        lambda dois, *, timeout: sizes.append(len(dois)) or {})
    monkeypatch.setattr(abstracts, "SLEEP_BETWEEN_BATCHES", 0)
    papers = [paper(f"p{i}", f"10.1/{i}") for i in range(7)]
    abstracts.backfill_abstracts(papers, batch_size=3, log=lambda m: None)
    assert sizes == [3, 3, 1]


def test_no_work_means_no_network(monkeypatch):
    def boom(dois, *, timeout):
        raise AssertionError("must not be called")

    monkeypatch.setattr(abstracts, "_lookup", boom)
    papers = [paper("a", "10.1/a", REAL)]
    assert abstracts.backfill_abstracts(papers, log=lambda m: None) == papers


def test_doi_case_does_not_matter(monkeypatch):
    monkeypatch.setattr(abstracts, "_lookup",
                        lambda dois, *, timeout: {d.lower(): REAL for d in dois})
    out = abstracts.backfill_abstracts([paper("a", "10.1/ABC")], log=lambda m: None)
    assert out[0].abstract == REAL


def test_markup_is_stripped():
    assert abstracts._clean("<p>Hello   <i>world</i></p>") == "Hello world"


def test_a_stub_abstract_still_counts_as_missing():
    assert abstracts.needs_abstract(paper("a", "10.1/a", "Abstract"))
    assert not abstracts.needs_abstract(paper("a", "10.1/a", REAL))


# --- PubMed fallback (2026-12-17) ---------------------------------------------
# Europe PMC's search service timed out on 36 batches in one week and was
# answering 503 outright on 12-17, while PubMed returned 9 of 10 abstracts in
# 2.8 s. A single flaky source must not cost a paper its second judgement.

def test_pubmed_fills_what_europe_pmc_could_not(monkeypatch):
    def down(dois, *, timeout):
        raise TimeoutError("The read operation timed out")

    monkeypatch.setattr(abstracts, "_lookup", down)
    monkeypatch.setattr(abstracts, "_lookup_pubmed",
                        lambda dois, *, timeout: {d: REAL for d in dois})
    papers = [paper("a", "10.1/a"), paper("b", "10.1/b")]
    out = abstracts.backfill_abstracts(papers, log=lambda m: None)
    assert [p.abstract for p in out] == [REAL, REAL]


def test_pubmed_is_asked_only_for_what_is_still_missing(monkeypatch):
    asked: list[list[str]] = []
    monkeypatch.setattr(abstracts, "_lookup",
                        lambda dois, *, timeout: {"10.1/a": REAL})

    def pubmed(dois, *, timeout):
        asked.append(list(dois))
        return {}

    monkeypatch.setattr(abstracts, "_lookup_pubmed", pubmed)
    abstracts.backfill_abstracts([paper("a", "10.1/a"), paper("b", "10.1/b")],
                                 log=lambda m: None)
    assert asked == [["10.1/b"]]


def test_europe_pmc_is_abandoned_after_consecutive_failures(monkeypatch):
    calls = {"n": 0}

    def down(dois, *, timeout):
        calls["n"] += 1
        raise urllib.error.URLError("503 Search service is temporarily unavailable")

    pubmed_asked: list[str] = []

    def pubmed(dois, *, timeout):
        pubmed_asked.extend(dois)
        return {}

    monkeypatch.setattr(abstracts, "_lookup", down)
    monkeypatch.setattr(abstracts, "_lookup_pubmed", pubmed)
    papers = [paper(f"p{i}", f"10.1/{i}") for i in range(10)]
    out = abstracts.backfill_abstracts(papers, batch_size=1, log=lambda m: None)

    assert calls["n"] == abstracts.EUROPEPMC_MAX_CONSECUTIVE_FAILURES
    assert sorted(pubmed_asked) == sorted(p.doi for p in papers)   # nobody skipped
    assert len(out) == len(papers)


def test_a_success_resets_the_failure_count(monkeypatch):
    pattern = iter([True, True, False, True, True, False, True, True, False])
    calls = {"n": 0}

    def flaky(dois, *, timeout):
        calls["n"] += 1
        if next(pattern):
            raise TimeoutError("slow")
        return {}

    monkeypatch.setattr(abstracts, "_lookup", flaky)
    papers = [paper(f"p{i}", f"10.1/{i}") for i in range(9)]
    abstracts.backfill_abstracts(papers, batch_size=1, log=lambda m: None)
    assert calls["n"] == 9          # never three in a row, so every batch was tried


def test_a_pubmed_failure_never_raises(monkeypatch):
    def down(dois, *, timeout):
        raise TimeoutError("slow")

    def pubmed_down(dois, *, timeout):
        raise SourceFetchError("NCBI esearch: HTTP 503")

    monkeypatch.setattr(abstracts, "_lookup", down)
    monkeypatch.setattr(abstracts, "_lookup_pubmed", pubmed_down)
    papers = [paper("a", "10.1/a")]
    assert abstracts.backfill_abstracts(papers, log=lambda m: None) == papers


ESEARCH_XML = """<eSearchResult><IdList><Id>111</Id><Id>222</Id></IdList></eSearchResult>"""
EFETCH_XML = """<PubmedArticleSet>
<PubmedArticle><MedlineCitation><PMID>111</PMID><Article>
  <ArticleTitle>One</ArticleTitle>
  <Abstract><AbstractText Label="BACKGROUND">{real}</AbstractText></Abstract>
</Article></MedlineCitation>
<PubmedData><ArticleIdList><ArticleId IdType="doi">10.1/ABC</ArticleId></ArticleIdList></PubmedData>
</PubmedArticle>
<PubmedArticle><MedlineCitation><PMID>222</PMID><Article>
  <ArticleTitle>Two</ArticleTitle>
  <Abstract><AbstractText>Short.</AbstractText></Abstract>
</Article></MedlineCitation>
<PubmedData><ArticleIdList><ArticleId IdType="doi">10.1/def</ArticleId></ArticleIdList></PubmedData>
</PubmedArticle>
</PubmedArticleSet>""".format(real=REAL)


def test_pubmed_lookup_maps_doi_to_abstract(monkeypatch):
    sent: list[dict] = []

    def fake_post(url, params, timeout=60, **kw):
        sent.append(dict(params))
        return ESEARCH_XML if "esearch" in url else EFETCH_XML

    monkeypatch.undo()   # use the real _lookup_pubmed, not the autouse stub
    monkeypatch.setattr(abstracts, "_ncbi_post", fake_post)
    out = abstracts._lookup_pubmed(["10.1/abc", "10.1/def"], timeout=5)

    assert out == {"10.1/abc": "BACKGROUND: " + REAL}   # short stub skipped
    assert '"10.1/abc"[doi]' in sent[0]["term"]
    assert sent[1]["id"] == "111,222"
