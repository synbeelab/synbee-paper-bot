"""run_spam_rescue prints the same `LLM tokens —` line as run_daily.

2026-12-11: the first post-migration check could read the digest's cache hit
rate from its log but had nothing to go on for the spam sweep.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from synbee_bot import claude_llm

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "run_spam_rescue.py"


@pytest.fixture()
def script(monkeypatch):
    spec = importlib.util.spec_from_file_location("run_spam_rescue_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(claude_llm, "USAGE", claude_llm._Ledger())
    monkeypatch.setattr(sys, "argv", ["run_spam_rescue.py"])
    return module


def test_usage_line_is_printed_after_a_successful_run(script, monkeypatch, capsys):
    def fake_run(args):
        claude_llm.USAGE.add(claude_llm.ClaudeUsage(
            calls=2, input=100, cache_read=900, cache_write=0, output=40))
        return 0
    monkeypatch.setattr(script, "_run", fake_run)

    assert script.main() == 0

    out = capsys.readouterr().out
    assert "LLM tokens — Claude 2 calls" in out
    assert "cached 90%" in out


def test_usage_line_is_printed_even_when_the_run_raises(script, monkeypatch, capsys):
    def boom(args):
        raise RuntimeError("gmail down")
    monkeypatch.setattr(script, "_run", boom)

    with pytest.raises(RuntimeError):
        script.main()

    assert "LLM tokens — Claude no Claude calls" in capsys.readouterr().out
