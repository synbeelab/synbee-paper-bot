"""Gemini was removed after the 2026-12 Claude migration (PR after #33).

A stale config that still names Gemini must fail loudly, never quietly turn
every paper or message into an error verdict.
"""
import pytest

from synbee_bot import config as cfgmod
from synbee_bot.spam_rescue import classify


def test_gemini_provider_is_rejected_at_load_time():
    with pytest.raises(ValueError, match="Gemini was removed"):
        cfgmod._provider({"provider": "gemini"}, "llm_filter")


def test_anthropic_is_the_default_provider():
    assert cfgmod._provider({}, "llm_filter") == "anthropic"


def test_non_claude_model_fails_the_call_without_network():
    text, err = classify.generate_text("{}", "gemini-2.5-flash", "k", 5)
    assert text is None
    assert "unsupported model" in err
