"""Stage 2 filter over the Claude Message Batches API — same verdicts, half the price.

Same contract as gemini_batch.filter_batch_offline: identical model, prompt and
effort as the interactive path, billed at 50%, with latency as the only cost.
The weekly digest has latency to spare.

The delivery guarantee is unchanged
-----------------------------------
Everything here is best-effort. Submission failure, a batch still running at
the deadline, an errored or expired request, an unparseable reply — every path
returns the affected papers as "unfinished" so the caller filters them the
interactive way and posts on time. No path drops a paper because the batch was
slow. A batch we stop waiting for is cancelled, so it is not billed alongside
the interactive re-run that replaced it.

Every request carries an explicit custom_id: batch results come back in any
order, and a verdict attached to the wrong paper is worse than any overspend.
"""
from __future__ import annotations

import sys
import time

from . import claude_llm
from .filter import PLACEHOLDERS, _parse_verdict, _render_prompt
from .models import Paper, Verdict


def build_requests(papers: list[Paper], prompt: str, model: str) -> list[dict]:
    """One request per paper, keyed by position."""
    requests = []
    for i, paper in enumerate(papers):
        rendered = _render_prompt(prompt, paper)
        prefix, rest = claude_llm.split_cacheable(prompt, rendered, PLACEHOLDERS)
        requests.append({
            "custom_id": f"p{i}",
            "params": claude_llm.request_params(
                claude_llm.user_content(prefix, rest), model),
        })
    return requests


def collect_results(results, papers: list[Paper], model: str
                    ) -> tuple[dict[int, Verdict], claude_llm.ClaudeUsage]:
    """Map batch results back to paper positions; skip anything unusable."""
    verdicts: dict[int, Verdict] = {}
    usage = claude_llm.ClaudeUsage()
    for row in results:
        try:
            idx = int(str(row.custom_id).lstrip("p"))
        except (TypeError, ValueError):
            continue
        if not 0 <= idx < len(papers):
            continue
        if getattr(row.result, "type", "") != "succeeded":
            continue                      # errored/expired/canceled → interactive
        message = row.result.message
        text, _ = claude_llm.response_text(message)
        if text is None:
            continue                      # refusal/truncation → interactive
        verdict = _parse_verdict(text, model_used=model)
        if verdict.is_error:
            continue                      # unparseable → interactive
        verdicts[idx] = verdict
        usage = usage.plus(claude_llm.usage_from(getattr(message, "usage", None)))
    return verdicts, usage


def _cancel(client, batch_id: str, log) -> None:
    try:
        client.messages.batches.cancel(batch_id)
        log(f"  batch {batch_id} cancelled (not billed for the interactive re-run)")
    except Exception as exc:  # cancellation is a courtesy, not a requirement
        sys.stderr.write(f"  ! could not cancel batch {batch_id}: {exc}\n")


def filter_batch_offline(
    papers: list[Paper], *, prompt: str, model: str, api_key: str,
    deadline_seconds: int, poll_seconds: int = 30,
    log=lambda msg: None, client=None,
) -> tuple[list[tuple[Paper, Verdict]], list[Paper]]:
    """Filter `papers` through the Message Batches API.

    Returns (results, unfinished). Both lists together always cover every
    input paper; the caller runs `unfinished` through the interactive filter.
    """
    if not papers:
        return [], []
    started = time.monotonic()
    try:
        if client is None:
            import anthropic
            client = anthropic.Anthropic(api_key=api_key or None)
        log(f"Batch filter: submitting {len(papers)} papers to {model} "
            f"(deadline {deadline_seconds // 60} min)…")
        batch = client.messages.batches.create(
            requests=build_requests(papers, prompt, model))
    except Exception as exc:
        sys.stderr.write(f"[batch] submit failed ({type(exc).__name__}: {exc}) — "
                         f"falling back to interactive for all {len(papers)}\n")
        return [], list(papers)

    batch_id = batch.id
    log(f"  batch {batch_id} submitted")

    status = ""
    while True:
        try:
            status = client.messages.batches.retrieve(batch_id).processing_status
        except Exception as exc:
            sys.stderr.write(f"[batch] poll failed ({type(exc).__name__}: {exc})\n")
            status = ""
        if status == "ended":
            break
        elapsed = time.monotonic() - started
        if elapsed >= deadline_seconds:
            log(f"  ⏱ batch still {status or 'unknown'} after {elapsed / 60:.0f} min "
                f"— falling back to interactive")
            _cancel(client, batch_id, log)
            return [], list(papers)
        time.sleep(poll_seconds)

    log(f"  ✓ batch ended in {(time.monotonic() - started) / 60:.1f} min")
    try:
        verdicts, usage = collect_results(
            client.messages.batches.results(batch_id), papers, model)
    except Exception as exc:
        sys.stderr.write(f"[batch] result download failed ({type(exc).__name__}: {exc})\n")
        return [], list(papers)

    results = [(papers[i], v) for i, v in sorted(verdicts.items())]
    unfinished = [p for i, p in enumerate(papers) if i not in verdicts]
    if usage.calls:
        log(f"  batch tokens: {usage.summary()} (billed at 50%)")
    log(f"  batch delivered {len(results)}/{len(papers)} verdicts"
        + (f", {len(unfinished)} to interactive" if unfinished else ""))
    return results, unfinished
