"""Claude call path: prompt caching split, reply extraction, routing, batch."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from synbee_bot import claude_batch, claude_llm
from synbee_bot import filter as flt
from synbee_bot.models import Paper
from synbee_bot.spam_rescue import classify

TEMPLATE = "RUBRIC " * 50 + "\nTitle: {title}\nJournal: {journal} ({year})\n{abstract}\n"
YES_JSON = ('{"verdict": "YES", "mission": 1, "score": 8, '
            '"one_liner": "좋음", "one_liner_en": "good"}')


def paper(pid: str, title: str = "A polyketide paper") -> Paper:
    return Paper(id=pid, source="pubmed", title=title, abstract="abs", authors=["A B"],
                 journal="Nat Chem Biol", year=2026, doi=None,
                 url=f"https://example.org/{pid}", published="2026-12-01")


def message(text: str = YES_JSON, stop: str = "end_turn", category=None):
    return SimpleNamespace(
        stop_reason=stop,
        stop_details=SimpleNamespace(category=category) if category else None,
        content=[SimpleNamespace(type="thinking", thinking=""),
                 SimpleNamespace(type="text", text=text)],
        usage=SimpleNamespace(input_tokens=100, cache_read_input_tokens=900,
                              cache_creation_input_tokens=0, output_tokens=50),
    )


# --- prompt caching split ---------------------------------------------------
def test_fixed_rubric_becomes_the_cached_prefix():
    rendered = flt._render_prompt(TEMPLATE, paper("p1"))
    prefix, rest = claude_llm.split_cacheable(TEMPLATE, rendered, flt.PLACEHOLDERS)

    assert prefix == TEMPLATE[:TEMPLATE.index("{title}")]
    assert prefix + rest == rendered
    assert "A polyketide paper" in rest and "A polyketide paper" not in prefix


def test_prefix_is_identical_across_papers_so_the_cache_hits():
    a = claude_llm.split_cacheable(
        TEMPLATE, flt._render_prompt(TEMPLATE, paper("p1", "X")), flt.PLACEHOLDERS)[0]
    b = claude_llm.split_cacheable(
        TEMPLATE, flt._render_prompt(TEMPLATE, paper("p2", "Y")), flt.PLACEHOLDERS)[0]
    assert a == b


def test_no_placeholder_means_no_cached_block():
    prefix, rest = claude_llm.split_cacheable("plain", "plain", flt.PLACEHOLDERS)
    assert (prefix, rest) == ("", "plain")
    content = claude_llm.user_content(prefix, rest)
    assert content == [{"type": "text", "text": "plain"}]


def test_cached_block_carries_cache_control():
    content = claude_llm.user_content("rubric", "paper")
    assert content[0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in content[1]


def test_request_params_send_no_sampling_parameters():
    params = claude_llm.request_params([{"type": "text", "text": "x"}], "claude-sonnet-5-5")
    assert "temperature" not in params and "top_p" not in params
    assert params["output_config"] == {"effort": claude_llm.DEFAULT_EFFORT}


# --- reply extraction -------------------------------------------------------
def test_text_blocks_are_read_and_thinking_blocks_skipped():
    assert claude_llm.response_text(message()) == (YES_JSON, "")


def test_refusal_is_an_error_not_a_verdict():
    text, err = claude_llm.response_text(message(stop="refusal", category="cyber"))
    assert text is None and "refusal" in err and "cyber" in err


def test_truncated_reply_is_an_error():
    text, err = claude_llm.response_text(message(stop="max_tokens"))
    assert text is None and "max_tokens" in err


# --- filter wiring ----------------------------------------------------------
def test_anthropic_filter_sends_cached_prefix_and_parses(monkeypatch):
    sent = {}

    def fake_generate(content, model, api_key, timeout, **kw):
        sent["content"], sent["model"] = content, model
        return YES_JSON, ""

    monkeypatch.setattr(claude_llm, "generate", fake_generate)
    v = flt._filter_with_anthropic(paper("p1"), TEMPLATE, "claude-sonnet-5-5", "k")

    assert not v.is_error and v.verdict == "YES" and v.score == 8
    assert v.model_used == "claude-sonnet-5-5"
    assert sent["content"][0]["cache_control"] == {"type": "ephemeral"}


def test_anthropic_filter_error_walks_the_fallback_chain(monkeypatch):
    calls = []

    def fake_generate(content, model, api_key, timeout, **kw):
        calls.append(model)
        return (None, "(claude HTTP 529)") if model == "claude-sonnet-5-5" else (YES_JSON, "")

    monkeypatch.setattr(claude_llm, "generate", fake_generate)
    v = flt.filter_paper(paper("p1"), TEMPLATE, provider="anthropic",
                         model="claude-sonnet-5-5", fallback_models=["claude-sonnet-5"],
                         api_key="k")
    assert calls == ["claude-sonnet-5-5", "claude-sonnet-5"]
    assert v.model_used == "claude-sonnet-5" and not v.is_error


def test_spam_classifier_routes_claude_models_to_anthropic(monkeypatch):
    routed = []
    monkeypatch.setattr(claude_llm, "generate_text",
                        lambda prompt, model, key, timeout: routed.append(model) or ("{}", ""))
    assert classify.generate_text("p", "claude-sonnet-5-5", "k", 30) == ("{}", "")
    assert routed == ["claude-sonnet-5-5"]


def test_usage_report_names_the_provider_that_ran():
    claude_llm.USAGE.add(claude_llm.usage_from(message().usage))
    assert "Claude" in flt.usage_report()


# --- batch ------------------------------------------------------------------
class FakeBatches:
    def __init__(self, results, statuses=("in_progress", "ended")):
        self._results, self._statuses = results, list(statuses)
        self.created, self.cancelled = None, False

    def create(self, requests):
        self.created = requests
        return SimpleNamespace(id="msgbatch_1")

    def retrieve(self, batch_id):
        status = self._statuses.pop(0) if len(self._statuses) > 1 else self._statuses[0]
        return SimpleNamespace(processing_status=status)

    def cancel(self, batch_id):
        self.cancelled = True

    def results(self, batch_id):
        return iter(self._results)


def fake_client(batches):
    return SimpleNamespace(messages=SimpleNamespace(batches=batches))


def ok(custom_id, text=YES_JSON):
    return SimpleNamespace(custom_id=custom_id,
                           result=SimpleNamespace(type="succeeded", message=message(text)))


def run_batch(papers, batches, deadline=60):
    return claude_batch.filter_batch_offline(
        papers, prompt=TEMPLATE, model="claude-sonnet-5-5", api_key="k",
        deadline_seconds=deadline, poll_seconds=0, client=fake_client(batches))


def test_batch_requests_are_keyed_and_cached():
    papers = [paper("a"), paper("b")]
    reqs = claude_batch.build_requests(papers, TEMPLATE, "claude-sonnet-5-5")
    assert [r["custom_id"] for r in reqs] == ["p0", "p1"]
    content = reqs[0]["params"]["messages"][0]["content"]
    assert content[0]["cache_control"] == {"type": "ephemeral"}
    assert "fallbacks" not in reqs[0]["params"], "the Batches API rejects fallbacks"


def test_batch_results_map_back_by_id_not_position():
    papers = [paper("a"), paper("b"), paper("c")]
    errored = SimpleNamespace(custom_id="p1", result=SimpleNamespace(type="errored"))
    bad_json = ok("p2", text="not json")
    batches = FakeBatches([ok("p0"), errored, bad_json, ok("p9")])

    done, unfinished = run_batch(papers, batches)

    assert [p.id for p, _ in done] == ["a"]
    assert [p.id for p in unfinished] == ["b", "c"]


def test_batch_past_deadline_is_cancelled_and_everything_goes_interactive():
    papers = [paper("a"), paper("b")]
    batches = FakeBatches([ok("p0")], statuses=("in_progress",))

    done, unfinished = run_batch(papers, batches, deadline=0)

    assert done == [] and unfinished == papers
    assert batches.cancelled


def test_batch_submit_failure_sends_everything_interactive():
    class Broken(FakeBatches):
        def create(self, requests):
            raise RuntimeError("boom")

    papers = [paper("a")]
    done, unfinished = run_batch(papers, Broken([]))
    assert done == [] and unfinished == papers
