"""Retired and withdrawn models (Dec 2026, the plugins' 215).

A model its provider has shut down, or now routes to another, is moved to the
provider's named replacement: the same table as Supervertaler for Trados and
for memoQ (core LlmModels.RetiredModels, tests/RetiredModelTests.cs there).
It is applied where a saved model is read (load_llm_settings) and where a
client is made (LLMClient), so a setting saved long ago, a typed-in id or a
project's own model all get an answer instead of an error.

The free Qwen 3.8 27B that OpenRouter withdrew is NOT moved to the paid route
of the same model (Michael, 17 Dec 2026): that would cost money nobody agreed
to. A request for it is refused before anything is sent, saying to choose
another model.

The user's own servers (Ollama, a custom endpoint) name their models as they
like, so neither table touches them.

Nothing here goes to a provider: the OpenAI SDK is a stand-in that fails if
it is ever called.
"""

from __future__ import annotations

import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import pytest

from modules.llm_clients import (LLMClient, RETIRED_MODELS, WITHDRAWN_MODELS,
                                 current_model_id, withdrawn_model_notice)
from modules.llm_pricing import estimate_cost

FREE_QWEN = "qwen/qwen3.8-27b:free"


# The plugins' table (core 5ac72d1), entry for entry.
@pytest.mark.parametrize("provider, saved, now", [
    ("gemini", "gemini-2.5-pro", "gemini-3.8-flash"),
    ("gemini", "gemini-2.5-flash", "gemini-3.5-flash-lite"),
    ("gemini", "gemini-4-argon", "gemini-4-carbon"),
    ("gemini", "gemini-3.5-flash", "gemini-3.6-flash"),
    ("gemini", "gemini-3.7-flash", "gemini-3.8-flash"),
    ("gemini", "gemini-3-flash-preview", "gemini-3.6-flash"),
    ("openrouter", "google/gemini-2.5-pro", "google/gemini-3.8-flash"),
    ("openrouter", "google/gemini-2.5-flash", "google/gemini-3.5-flash-lite"),
    ("openrouter", "google/gemini-4-argon", "google/gemini-4-carbon"),
    ("openai", "gpt-5", "gpt-6.2-sol"),
    ("openai", "gpt-5-mini", "gpt-6.1-terra"),
    ("openai", "o4-mini", "gpt-5.6-terra"),
    ("openai", "gpt-4.1", "gpt-6-luna"),
    ("openai", "gpt-4.1-mini", "gpt-6-luna"),
    ("openai", "gpt-4o", "gpt-6-luna"),
    ("openai", "gpt-4o-mini", "gpt-6-luna"),
    ("claude", "claude-sonnet-4-5", "claude-sonnet-5-5"),
    ("claude", "claude-sonnet-4-5-20250929", "claude-sonnet-5-5"),
    ("claude", "claude-opus-4-5", "claude-opus-5-5"),
    ("claude", "claude-opus-4-5-20251101", "claude-opus-5-5"),
    ("deepseek", "deepseek-v4-flash", "deepseek-flash"),
    ("mistral", "mistral-large-latest", "mistral-large"),
])
def test_a_retired_model_moves_to_its_replacement(provider, saved, now):
    assert current_model_id(provider, saved) == now
    assert LLMClient(api_key="x", provider=provider, model=saved).model == now


def test_the_table_is_the_plugins_table():
    # 22 entries in core 5ac72d1; a new one there belongs here too.
    assert len(RETIRED_MODELS) == 22


@pytest.mark.parametrize("now", sorted(set(RETIRED_MODELS.values())))
def test_every_replacement_answers_and_is_costed(now):
    provider = ("openrouter" if "/" in now else "gemini" if now.startswith("gemini") else
                "claude" if now.startswith("claude") else "deepseek" if now.startswith("deepseek") else
                "mistral" if now.startswith("mistral") else "openai")
    assert now not in RETIRED_MODELS, f"{now} is itself retired: one step must be enough"
    assert estimate_cost(provider, now, 1_000, 1_000), f"{now} has no price"


@pytest.mark.parametrize("model", [
    "gpt-6.1-sol", "gpt-6-astra", "gemini-3.1-flash-lite", "gemini-3.1-pro-preview",
    "claude-haiku-4-5-20251001", "mistral-small-latest", "deepseek-v4-pro",
    "deepseek/deepseek-v4.1-flash-1017", "google/gemini-3.5-flash",
])
def test_a_superseded_model_that_still_answers_is_kept(model):
    provider = "openrouter" if "/" in model else "openai"
    assert current_model_id(provider, model) == model


def test_the_name_is_matched_however_it_is_written():
    assert current_model_id("openai", " GPT-4o ") == "gpt-6-luna"
    assert current_model_id("gemini", "Gemini-4-Argon") == "gemini-4-carbon"


@pytest.mark.parametrize("value", [None, ""])
def test_no_model_passes_through(value):
    assert current_model_id("openai", value) == value
    assert withdrawn_model_notice("openrouter", value) is None


@pytest.mark.parametrize("provider", ["ollama", "custom_openai", "Ollama"])
def test_the_users_own_servers_are_left_alone(provider):
    # An Azure deployment may well be called "gpt-4o"; a local model "qwen/...".
    assert current_model_id(provider, "gpt-4o") == "gpt-4o"
    assert current_model_id(provider, "mistral-large-latest") == "mistral-large-latest"
    assert withdrawn_model_notice(provider, FREE_QWEN) is None


# ── the withdrawn free Qwen ──────────────────────────────────────────────

@pytest.fixture
def no_network(monkeypatch):
    """A stand-in OpenAI SDK that records any request; none is expected."""
    sent = []

    class Completions:
        def create(self, **kw):
            sent.append(kw)
            raise AssertionError("a request was sent for a withdrawn model")

    class OpenAI:
        def __init__(self, **kw):
            self.chat = types.SimpleNamespace(completions=Completions())

    fake = types.ModuleType("openai")
    fake.OpenAI = OpenAI
    monkeypatch.setitem(sys.modules, "openai", fake)
    return sent


def test_the_free_qwen_is_not_moved_to_the_paid_one():
    assert FREE_QWEN in WITHDRAWN_MODELS
    assert FREE_QWEN not in RETIRED_MODELS
    assert current_model_id("openrouter", FREE_QWEN) == FREE_QWEN
    assert LLMClient(api_key="x", provider="openrouter", model=FREE_QWEN).model == FREE_QWEN


@pytest.mark.parametrize("call", ["translate", "translate_with_usage"])
def test_a_request_for_the_free_qwen_says_what_to_do_and_sends_nothing(no_network, call):
    client = LLMClient(api_key="x", provider="openrouter", model=FREE_QWEN)
    with pytest.raises(ValueError) as e:
        getattr(client, call)("text", custom_prompt="Translate: text")
    message = str(e.value)
    assert message.startswith("OpenRouter has withdrawn the free Qwen 3.8 27B model")
    assert "choose another model in Settings" in message
    assert "\u2014" not in message          # no em dash in what a user reads
    assert no_network == []


def test_the_paid_qwen_is_still_sent(no_network):
    client = LLMClient(api_key="x", provider="openrouter", model="qwen/qwen3.8-27b")
    with pytest.raises(AssertionError, match="a request was sent"):
        client.translate_with_usage("text", custom_prompt="Translate: text")
    assert len(no_network) == 1 and no_network[0]["model"] == "qwen/qwen3.8-27b"


# ── where a saved model is read ──────────────────────────────────────────

def load(saved):
    from modules.main_window.ai_translation import AITranslationMixin
    window = types.SimpleNamespace(_load_settings_section=lambda section: {"llm_settings": saved})
    return AITranslationMixin.load_llm_settings(window)


def test_saved_settings_are_read_as_the_replacement():
    settings = load({"provider": "openai", "openai_model": "gpt-4o",
                     "gemini_model": "gemini-4-argon", "mistral_model": "mistral-large-latest",
                     "claude_model": "claude-sonnet-5-5"})
    assert settings["openai_model"] == "gpt-6-luna"
    assert settings["gemini_model"] == "gemini-4-carbon"
    assert settings["mistral_model"] == "mistral-large"
    assert settings["claude_model"] == "claude-sonnet-5-5"
    assert settings["provider"] == "openai"


def test_saved_settings_keep_the_free_qwen_and_the_users_own_models():
    settings = load({"provider": "openrouter", "openrouter_model": FREE_QWEN,
                     "ollama_model": "gpt-4o", "custom_openai_model": "gpt-4o"})
    assert settings["openrouter_model"] == FREE_QWEN
    assert settings["ollama_model"] == "gpt-4o"
    assert settings["custom_openai_model"] == "gpt-4o"
