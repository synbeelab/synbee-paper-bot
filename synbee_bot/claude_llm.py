"""Shared Claude (Anthropic API) call path for every JSON-verdict job.

The paper filter, the spam-folder classifier and the applicant-decline
classifier all do the same thing: send one prompt, get one JSON object back.
This module owns that call so the three jobs share one retry, refusal and
token-accounting policy.

Prompt caching
--------------
The filter prompt is ~5k tokens of fixed rubric followed by one paper. The
rubric is sent as its own content block marked `cache_control`, so every call
after the first in a 5-minute window reads it at 0.05x the input price instead
of paying full price for it again. `split_cacheable` finds that boundary: the
template text before the first placeholder is byte-identical on every call.

Errors never raise. Callers get `(None, reason)` and walk their own fallback
chain, exactly as they did with the Gemini path.
"""
from __future__ import annotations

import sys
import threading
from dataclasses import dataclass, replace
from functools import lru_cache

# Effort controls thinking depth on Claude Sonnet 5.5 (its default is "high").
# Verdict-style classification against a written rubric does not need the
# extra depth; "medium" keeps the judgment while trimming thinking tokens.
DEFAULT_EFFORT = "medium"
# Thinking counts toward max_tokens, so leave room well past the ~200-token
# JSON reply.
DEFAULT_MAX_TOKENS = 16000
# The SDK retries 408/409/429/5xx and connection errors itself.
MAX_RETRIES = 4
# On a safety-classifier refusal the API re-runs the request on a fallback
# model chosen by refusal category, inside the same call.
FALLBACK_BETA = "server-side-fallback-2026-07-01"


@dataclass(frozen=True)
class ClaudeUsage:
    """Token counts as the API reports them (thinking is inside `output`)."""

    calls: int = 0
    input: int = 0           # uncached input
    cache_read: int = 0
    cache_write: int = 0
    output: int = 0

    def plus(self, other: ClaudeUsage) -> ClaudeUsage:
        return ClaudeUsage(
            calls=self.calls + other.calls,
            input=self.input + other.input,
            cache_read=self.cache_read + other.cache_read,
            cache_write=self.cache_write + other.cache_write,
            output=self.output + other.output,
        )

    @property
    def prompt_total(self) -> int:
        return self.input + self.cache_read + self.cache_write

    def summary(self) -> str:
        if not self.calls:
            return "no Claude calls"
        n = self.calls
        hit = (self.cache_read / self.prompt_total * 100) if self.prompt_total else 0.0
        return (f"{n} calls | prompt {self.prompt_total / n:,.0f}/call "
                f"(cached {hit:.0f}%) | output incl. thinking {self.output / n:,.0f}/call")


class _Ledger:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._total = ClaudeUsage()

    def add(self, usage: ClaudeUsage) -> None:
        with self._lock:
            self._total = self._total.plus(usage)

    def total(self) -> ClaudeUsage:
        with self._lock:
            return replace(self._total)


USAGE = _Ledger()


def usage_from(resp_usage) -> ClaudeUsage:
    """Convert an SDK `usage` object; never let accounting break a call."""
    try:
        return ClaudeUsage(
            calls=1,
            input=getattr(resp_usage, "input_tokens", 0) or 0,
            cache_read=getattr(resp_usage, "cache_read_input_tokens", 0) or 0,
            cache_write=getattr(resp_usage, "cache_creation_input_tokens", 0) or 0,
            output=getattr(resp_usage, "output_tokens", 0) or 0,
        )
    except Exception:  # pragma: no cover - accounting must never raise
        return ClaudeUsage()


def split_cacheable(template: str, rendered: str,
                    placeholders: tuple[str, ...]) -> tuple[str, str]:
    """Split `rendered` into (fixed prefix, per-item remainder).

    The prefix is the template text before its first placeholder. If rendering
    somehow changed that text, return no prefix rather than cache a prefix
    that differs per call.
    """
    positions = [template.find(p) for p in placeholders if p in template]
    if not positions:
        return "", rendered
    prefix = template[:min(positions)]
    if not prefix.strip() or not rendered.startswith(prefix):
        return "", rendered
    return prefix, rendered[len(prefix):]


def user_content(prefix: str, rest: str) -> list[dict]:
    """Message content with the fixed prefix as a cached block."""
    blocks: list[dict] = []
    if prefix:
        blocks.append({"type": "text", "text": prefix,
                       "cache_control": {"type": "ephemeral"}})
    blocks.append({"type": "text", "text": rest or "(empty)"})
    return blocks


def request_params(content: list[dict], model: str, *,
                   effort: str = DEFAULT_EFFORT,
                   max_tokens: int = DEFAULT_MAX_TOKENS) -> dict:
    """Messages API parameters shared by the interactive and batch paths.

    No `temperature`: current Claude models reject non-default sampling
    parameters.
    """
    return {
        "model": model,
        "max_tokens": max_tokens,
        "output_config": {"effort": effort},
        "messages": [{"role": "user", "content": content}],
    }


def response_text(message) -> tuple[str | None, str]:
    """(text, "") for a usable reply, (None, reason) otherwise."""
    stop = getattr(message, "stop_reason", None)
    if stop == "refusal":
        details = getattr(message, "stop_details", None)
        category = getattr(details, "category", None) if details else None
        return None, f"(claude refusal: {category or 'unspecified'})"
    if stop == "max_tokens":
        return None, "(claude hit max_tokens before finishing)"
    text = "".join(getattr(b, "text", "") for b in (message.content or [])
                   if getattr(b, "type", "") == "text")
    if not text.strip():
        return None, "(claude returned no text)"
    return text, ""


@lru_cache(maxsize=4)
def _client(api_key: str, timeout: int):
    import anthropic
    return anthropic.Anthropic(api_key=api_key or None, timeout=float(timeout),
                               max_retries=MAX_RETRIES)


def generate(content: list[dict], model: str, api_key: str, timeout: int, *,
             effort: str = DEFAULT_EFFORT,
             max_tokens: int = DEFAULT_MAX_TOKENS) -> tuple[str | None, str]:
    """One Claude call. Returns (text, "") or (None, error description)."""
    try:
        import anthropic
    except ImportError:
        return None, "(anthropic sdk missing — pip install anthropic)"
    try:
        msg = _client(api_key, timeout).beta.messages.create(
            **request_params(content, model, effort=effort, max_tokens=max_tokens),
            betas=[FALLBACK_BETA],
            fallbacks="default",
        )
    except anthropic.APIStatusError as exc:
        sys.stderr.write(f"[claude:{model}] HTTP {exc.status_code}: {str(exc)[:200]}\n")
        return None, f"(claude HTTP {exc.status_code}: {str(exc)[:150]})"
    except anthropic.APIError as exc:
        sys.stderr.write(f"[claude:{model}] {type(exc).__name__}: {str(exc)[:200]}\n")
        return None, f"(claude {type(exc).__name__}: {str(exc)[:150]})"
    USAGE.add(usage_from(getattr(msg, "usage", None)))
    return response_text(msg)


def generate_text(prompt: str, model: str, api_key: str, timeout: int, *,
                  effort: str = DEFAULT_EFFORT) -> tuple[str | None, str]:
    """Plain-string convenience wrapper (no cached prefix)."""
    return generate(user_content("", prompt), model, api_key, timeout, effort=effort)


def is_claude_model(model: str) -> bool:
    return model.strip().lower().startswith("claude")
