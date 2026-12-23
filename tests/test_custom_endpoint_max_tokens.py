"""Custom OpenAI-compatible endpoints get a max_tokens they can accept.

Many OpenAI-compatible servers (Ollama, llama.cpp, vLLM, LiteLLM) cap
max_tokens at 8192 and answer HTTP 400 ("max_tokens must be in the range
1-8192") for the 16384 default. custom_openai must stay at or below 8192
unless SUPERVERTALER_CUSTOM_MAX_TOKENS raises or lowers the cap.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from modules.llm_clients import LLMClient


def test_custom_endpoint_default_is_capped_at_8192():
    client = LLMClient(
        api_key="x",
        provider="custom_openai",
        model="gemma-translate",
        base_url="http://localhost:4000/v1",
    )
    assert client.max_tokens == 8192


def test_custom_endpoint_explicit_max_tokens_is_still_capped():
    client = LLMClient(
        api_key="x",
        provider="custom_openai",
        model="gemma-translate",
        max_tokens=16384,
    )
    assert client.max_tokens == 8192


def test_custom_endpoint_cap_can_be_overridden_by_env(monkeypatch):
    monkeypatch.setenv("SUPERVERTALER_CUSTOM_MAX_TOKENS", "4096")
    client = LLMClient(api_key="x", provider="custom_openai", model="gemma-translate")
    assert client.max_tokens == 4096


def test_invalid_custom_cap_falls_back_to_8192(monkeypatch):
    monkeypatch.setenv("SUPERVERTALER_CUSTOM_MAX_TOKENS", "not-a-number")
    client = LLMClient(api_key="x", provider="custom_openai", model="gemma-translate")
    assert client.max_tokens == 8192


def test_cloud_default_is_unchanged():
    client = LLMClient(api_key="x", provider="openai", model="gpt-6.2-sol")
    assert client.max_tokens == 16384
