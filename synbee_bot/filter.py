"""Stage 2 LLM relevance filter — Claude, with a model fallback chain."""
from __future__ import annotations

import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import claude_llm
from .models import Paper, Verdict


PLACEHOLDERS = ("{title}", "{journal}", "{year}", "{authors}", "{abstract}")


def usage_report() -> str:
    """One line with what this process spent on Claude."""
    claude = claude_llm.USAGE.total()
    return f"Claude {claude.summary()}" if claude.calls else "no LLM calls"


def _render_prompt(template: str, paper: Paper) -> str:
    return (template
            .replace("{title}", paper.title or "")
            .replace("{journal}", paper.journal or "")
            .replace("{year}", str(paper.year or ""))
            .replace("{authors}", paper.authors_short(5))
            .replace("{abstract}", paper.abstract or "(abstract unavailable)"))


def _parse_verdict(text: str, *, model_used: str = "") -> Verdict:
    """Extract the JSON line from LLM output."""
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.M)
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        sys.stderr.write(f"[filter] parse failed (no JSON). raw: {text[:200]!r}\n")
        return Verdict(verdict="NO", mission=None, score=0,
                       one_liner="(parse failed: no JSON)",
                       one_liner_en="(parse failed)", raw_response=text,
                       is_error=True, model_used=model_used)
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError as e:
        sys.stderr.write(f"[filter] bad JSON: {e}. raw: {m.group(0)[:200]!r}\n")
        return Verdict(verdict="NO", mission=None, score=0,
                       one_liner="(parse failed: bad JSON)",
                       one_liner_en="(parse failed)", raw_response=text,
                       is_error=True, model_used=model_used)
    return Verdict(
        verdict=str(data.get("verdict", "NO")).upper(),
        mission=data.get("mission"),
        score=int(data.get("score", 0)) if data.get("score") is not None else 0,
        one_liner=str(data.get("one_liner", "")),
        one_liner_en=str(data.get("one_liner_en", "")),
        raw_response=text,
        is_error=False,
        model_used=model_used,
    )


# ---------------------------------------------------------------------------
# Provider: Anthropic Claude
# ---------------------------------------------------------------------------
def _filter_with_anthropic(paper: Paper, prompt: str, model: str, api_key: str,
                           timeout: int = 30) -> Verdict:
    """Single-model Claude call. The fixed rubric before the first placeholder
    is sent as a cached block; the SDK retries transient errors itself.
    is_error=True on any failure so the caller can try a fallback model."""
    rendered = _render_prompt(prompt, paper)
    prefix, rest = claude_llm.split_cacheable(prompt, rendered, PLACEHOLDERS)
    text, err = claude_llm.generate(claude_llm.user_content(prefix, rest),
                                    model, api_key, timeout)
    if text is None:
        sys.stderr.write(f"[claude:{model}] failed on {paper.id[:40]}: {err}\n")
        return Verdict(verdict="NO", mission=None, score=0,
                       one_liner=err[:300], one_liner_en="(claude error)",
                       is_error=True, model_used=model)
    return _parse_verdict(text, model_used=model)


# ---------------------------------------------------------------------------
# Public API — single paper (with fallback chain)
# ---------------------------------------------------------------------------
def filter_paper(paper: Paper, prompt: str, *, provider: str, model: str,
                 fallback_models: list[str] | None = None,
                 api_key: str, timeout: int = 30) -> Verdict:
    """Filter a paper using `model`; on transient/SDK errors, try each model
    in `fallback_models` in order. Returns first successful (non-error) verdict,
    or the last error verdict if all attempts fail."""
    chain = [model] + list(fallback_models or [])
    last_v: Verdict | None = None
    for i, m in enumerate(chain):
        if provider == "anthropic":
            v = _filter_with_anthropic(paper, prompt, m, api_key, timeout)
        else:
            raise ValueError(f"Unknown provider: {provider}")
        last_v = v
        if not v.is_error:
            return v
        # Error → try next model in chain
        if i < len(chain) - 1:
            sys.stderr.write(f"[filter] {m} failed; falling back to {chain[i+1]}\n")
    return last_v  # all failed — return last error verdict


def filter_batch(papers: list[Paper], *, prompt: str, provider: str,
                 model: str, fallback_models: list[str] | None = None,
                 api_key: str, parallel: int = 4,
                 timeout: int = 30) -> list[tuple[Paper, Verdict]]:
    if not papers:
        return []
    out: list[tuple[Paper, Verdict]] = []
    with ThreadPoolExecutor(max_workers=parallel) as ex:
        futs = {
            ex.submit(filter_paper, p, prompt, provider=provider,
                      model=model, fallback_models=fallback_models,
                      api_key=api_key, timeout=timeout): p
            for p in papers
        }
        for fut in as_completed(futs):
            p = futs[fut]
            try:
                v = fut.result()
            except Exception as e:
                v = Verdict(verdict="NO", mission=None, score=0,
                            one_liner=f"(future error: {e!r})",
                            one_liner_en="(future error)",
                            is_error=True)
            out.append((p, v))
    return out


def load_prompt(path: Path) -> str:
    return path.read_text(encoding="utf-8")
