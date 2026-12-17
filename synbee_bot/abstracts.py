"""Abstract backfill — the filter cannot judge what the source never sent.

Measured 2026-08-30 over one full week of the Crossref ToC sweep (848 papers):
**498 of them (58.7%) reached the LLM with no abstract at all**, so the prompt
carried `(abstract unavailable)` and the verdict rested on the title alone.

  iScience, Cell Reports, Cell, Molecular Cell, Cell Host & Microbe,
  Cell Chemical Biology, Cell Systems, Trends in Biotechnology / Microbiology
  / Chemistry ...... 220 papers, 100% missing. Elsevier deposits no abstract
                     to Crossref at all.
  Nature Communications ... 255 of 414 missing (61.6%)
  PNAS .................... 15 of 118 missing (12.7%)
  JACS / JACS Au / J Nat Prod / Biochemistry ... 0% missing

The daily bot has the same hole from a different direction: the RSS source
returns entries with no summary at all (see sources.py).

Europe PMC carries the abstract for most of them and is free and unauthenticated.
Spot-checked over 21 of the missing DOIs: 13 recovered (Cell Press near-complete;
Nature Communications and iScience miss only because PMC has not indexed them
yet). A paper still title-only here is judged anyway and, if rejected, marked
seen like any reject — so no later SOURCE can bring it back. Only the queue in
rejudge.py gives it a second, abstract-backed judgement (until 2026-10-10 this
said "a later run picks them up"; none did).

Cost note: this ADDS input tokens. That is the right direction. Input is ~7% of
what a filter call costs (the 1,384 thinking tokens dominate), so filling 59% of
the papers back in moves the bill by pennies and moves recall by a lot.

Second source, PubMed (2026-12-17): Europe PMC's search service timed out on 36
batches in the week of 12-10 (all in the title-only re-check of rejudge.py, 400~600
DOIs a day) and answered 503 outright on 12-17, while PubMed's E-utilities returned
9 of 10 abstracts in 2.8 s. So every DOI still missing after Europe PMC — whether
its batch failed or Europe PMC simply has not indexed it — is looked up in PubMed
too, and after a few consecutive Europe PMC failures the remaining batches go
straight to PubMed instead of each waiting out its own timeout.

Failure policy: every lookup is best-effort. A paper whose abstract cannot be
recovered keeps its empty abstract and goes to the filter exactly as it does
today — this step can only add information, never drop a paper.
"""
from __future__ import annotations

import dataclasses
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from .models import Paper
from .sources import EFETCH, ESEARCH, SourceFetchError, _ncbi_post, _parse_pubmed_article

EUROPEPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"

# Shorter than this is a stub ("Abstract", a copyright line), not an abstract.
# Same threshold the measurement above used, so the numbers stay comparable.
MIN_ABSTRACT_CHARS = 40

# DOIs per Europe PMC query. 25 keeps the OR-query URL near 1.5 kB — well inside
# any gateway limit — and turns ~500 lookups into ~20 requests.
BATCH_SIZE = 25

# Europe PMC asks for courtesy, not a key. One request every 200 ms is far under
# their published guidance and keeps a 20-request backfill under 5 seconds.
SLEEP_BETWEEN_BATCHES = 0.2

# Europe PMC failures in a row before the rest of the run skips it. When its
# search service is down, every batch otherwise burns a full timeout (12 batches
# x 30 s = 6+ minutes on 2026-12-15) and recovers nothing; PubMed picks them up.
EUROPEPMC_MAX_CONSECUTIVE_FAILURES = 3

# DOIs per PubMed esearch. Sent by POST, so length is not the limit; 100 keeps
# one efetch response small.
PUBMED_BATCH_SIZE = 100

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


def _clean(text: str) -> str:
    """Europe PMC returns HTML-ish markup inside abstractText."""
    return _WS.sub(" ", _TAG.sub(" ", text or "")).strip()


def needs_abstract(paper: Paper) -> bool:
    """True when the filter would see `(abstract unavailable)` for this paper."""
    if not paper.doi:
        return False
    return len((paper.abstract or "").strip()) < MIN_ABSTRACT_CHARS


def _lookup(dois: list[str], *, timeout: int) -> dict[str, str]:
    """Map lowercase DOI -> abstract for whichever of `dois` Europe PMC knows."""
    query = " OR ".join(f'DOI:"{d}"' for d in dois)
    url = EUROPEPMC + "?" + urllib.parse.urlencode({
        "query": query,
        "resultType": "core",
        "format": "json",
        "pageSize": max(len(dois), 25),
    })
    req = urllib.request.Request(url, headers={"User-Agent": "synbee-paper-bot"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.load(resp)

    out: dict[str, str] = {}
    for item in payload.get("resultList", {}).get("result", []) or []:
        doi = (item.get("doi") or "").strip().lower()
        abstract = _clean(item.get("abstractText") or "")
        if doi and len(abstract) >= MIN_ABSTRACT_CHARS:
            out[doi] = abstract
    return out


def _lookup_pubmed(dois: list[str], *, timeout: int) -> dict[str, str]:
    """Map lowercase DOI -> abstract for whichever of `dois` PubMed knows.

    Raises SourceFetchError (NCBI retries exhausted) or ET.ParseError; the
    caller treats either as "this source found nothing".
    """
    term = " OR ".join(f'"{d}"[doi]' for d in dois)
    found = ET.fromstring(_ncbi_post(ESEARCH, {
        "db": "pubmed", "term": term, "retmax": len(dois) * 2,
    }, timeout=timeout))
    pmids = [el.text for el in found.findall(".//IdList/Id") if el.text]
    if not pmids:
        return {}
    records = ET.fromstring(_ncbi_post(EFETCH, {
        "db": "pubmed", "id": ",".join(pmids), "retmode": "xml", "rettype": "abstract",
    }, timeout=timeout))

    wanted = {d.lower() for d in dois}
    out: dict[str, str] = {}
    for art in records.findall(".//PubmedArticle"):
        parsed = _parse_pubmed_article(art)
        if parsed is None or not parsed.doi:
            continue
        doi = parsed.doi.strip().lower()
        abstract = _clean(parsed.abstract)
        if doi in wanted and len(abstract) >= MIN_ABSTRACT_CHARS:
            out[doi] = abstract
    return out


def _europepmc_pass(dois: list[str], *, timeout: int, batch_size: int,
                    log) -> tuple[dict[str, str], int]:
    """Europe PMC lookups, abandoned after consecutive failures. Never raises."""
    found: dict[str, str] = {}
    failures = consecutive = 0
    for i in range(0, len(dois), batch_size):
        chunk = dois[i:i + batch_size]
        try:
            found.update(_lookup(chunk, timeout=timeout))
            consecutive = 0
        except (urllib.error.URLError, OSError, ValueError, TimeoutError) as e:
            # One dead batch must not cost the other batches their abstracts,
            # and must not cost anyone their paper.
            failures += 1
            consecutive += 1
            sys.stderr.write(f"  ! Europe PMC batch failed ({type(e).__name__}: {e}); "
                             f"{len(chunk)} papers go to PubMed instead\n")
            if consecutive >= EUROPEPMC_MAX_CONSECUTIVE_FAILURES:
                left = len(dois) - (i + batch_size)
                if left > 0:
                    log(f"  Europe PMC failed {consecutive}x in a row; "
                        f"sending the remaining {left} straight to PubMed")
                break
        if i + batch_size < len(dois):
            time.sleep(SLEEP_BETWEEN_BATCHES)
    return found, failures


def _pubmed_pass(dois: list[str], *, timeout: int) -> tuple[dict[str, str], int]:
    """PubMed lookups for whatever Europe PMC did not return. Never raises."""
    found: dict[str, str] = {}
    failures = 0
    for i in range(0, len(dois), PUBMED_BATCH_SIZE):
        chunk = dois[i:i + PUBMED_BATCH_SIZE]
        try:
            found.update(_lookup_pubmed(chunk, timeout=timeout))
        except (SourceFetchError, ET.ParseError, OSError, ValueError) as e:
            failures += 1
            sys.stderr.write(f"  ! PubMed abstract batch failed ({type(e).__name__}: {e}); "
                             f"{len(chunk)} papers keep their empty abstract\n")
    return found, failures


def backfill_abstracts(papers: list[Paper], *, timeout: int = 30,
                       batch_size: int = BATCH_SIZE,
                       log=lambda msg: None) -> list[Paper]:
    """Return `papers` with missing abstracts filled in from Europe PMC, then PubMed.

    Never raises and never drops: a batch that fails leaves its papers exactly
    as they arrived, and the run continues. Returns new Paper objects rather
    than mutating the inputs.
    """
    wanted = [p for p in papers if needs_abstract(p)]
    if not wanted:
        return list(papers)

    by_doi = {p.doi.strip().lower(): p for p in wanted if p.doi}
    dois = list(by_doi)
    log(f"Abstract backfill: {len(dois)} of {len(papers)} papers have no abstract…")

    found, epmc_failures = _europepmc_pass(dois, timeout=timeout,
                                           batch_size=batch_size, log=log)
    still = [d for d in dois if d not in found]
    from_pubmed, pubmed_failures = (_pubmed_pass(still, timeout=timeout)
                                    if still else ({}, 0))
    found.update(from_pubmed)
    failures = epmc_failures + pubmed_failures

    if not found:
        log(f"  recovered 0 abstracts ({failures} batch failures)"
            if failures else "  recovered 0 abstracts")
        return list(papers)

    out = [
        dataclasses.replace(p, abstract=found[p.doi.strip().lower()])
        if (needs_abstract(p) and p.doi and p.doi.strip().lower() in found)
        else p
        for p in papers
    ]
    still_missing = len(dois) - len(found)
    suffix = f", {failures} batch failures" if failures else ""
    log(f"  recovered {len(found)} abstracts ({len(from_pubmed)} via PubMed), "
        f"{still_missing} still title-only{suffix}")
    return out
