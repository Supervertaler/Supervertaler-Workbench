"""Custom OpenAI-compatible endpoints get a max_tokens they can accept.

Many OpenAI-compatible servers (Ollama, llama.cpp, vLLM, LiteLLM) cap
max_tokens at 8192 and answer HTTP 400 ("max_tokens must be in the range
1-8192") for the 16384 default. The value comes from the active custom
endpoint profile ("Max output tokens" in Settings → AI Settings), defaults to
8192, and can be overridden with SUPERVERTALER_CUSTOM_MAX_TOKENS.
"""

from __future__ import annotations

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from modules import llm_clients
from modules.llm_clients import LLMClient


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.delenv("SUPERVERTALER_CUSTOM_MAX_TOKENS", raising=False)
    llm_clients._custom_max_tokens_cache.clear()
    yield tmp_path
    llm_clients._custom_max_tokens_cache.clear()


def write_settings(tmp_path, profiles, active=""):
    root = tmp_path / "data"
    settings_dir = root / "workbench" / "settings"
    settings_dir.mkdir(parents=True, exist_ok=True)
    (settings_dir / "settings.json").write_text(json.dumps({
        "ui": {
            "llm_settings": {
                "custom_openai_profiles": profiles,
                "custom_openai_active_profile": active,
            }
        }
    }), encoding="utf-8")
    config_dir = tmp_path / "home" / "Library" / "Application Support" / "Supervertaler"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.json").write_text(
        json.dumps({"user_data_path": str(root)}), encoding="utf-8")


def custom_client(**kwargs):
    return LLMClient(
        api_key="x",
        provider="custom_openai",
        model="gemma-translate",
        base_url="http://localhost:4000/v1",
        **kwargs,
    )


def test_custom_endpoint_default_is_capped_at_8192():
    client = custom_client()
    assert client.max_tokens == 8192


def test_custom_endpoint_explicit_max_tokens_is_still_capped():
    client = custom_client(max_tokens=16384)
    assert client.max_tokens == 8192


def test_custom_endpoint_cap_can_be_overridden_by_env(monkeypatch):
    monkeypatch.setenv("SUPERVERTALER_CUSTOM_MAX_TOKENS", "4096")
    client = custom_client()
    assert client.max_tokens == 4096


def test_invalid_custom_cap_falls_back_to_8192(monkeypatch):
    monkeypatch.setenv("SUPERVERTALER_CUSTOM_MAX_TOKENS", "not-a-number")
    client = custom_client()
    assert client.max_tokens == 8192


def test_cloud_default_is_unchanged():
    client = LLMClient(api_key="x", provider="openai", model="gpt-6.2-sol")
    assert client.max_tokens == 16384


def test_active_profile_max_tokens_is_used(tmp_path):
    write_settings(tmp_path, [
        {"name": "A", "max_tokens": 4096},
        {"name": "B", "max_tokens": 16384},
    ], active="A")
    assert custom_client().max_tokens == 4096


def test_explicit_max_tokens_cannot_exceed_profile(tmp_path):
    write_settings(tmp_path, [{"name": "A", "max_tokens": 4096}], active="A")
    assert custom_client(max_tokens=16384).max_tokens == 4096
    assert custom_client(max_tokens=2048).max_tokens == 2048


def test_profile_max_tokens_can_raise_the_limit(tmp_path):
    write_settings(tmp_path, [{"name": "A", "max_tokens": 16384}], active="A")
    assert custom_client().max_tokens == 16384


def test_profile_without_max_tokens_falls_back_to_8192(tmp_path):
    write_settings(tmp_path, [{"name": "Old", "endpoint": "https://x/v1"}], active="Old")
    assert custom_client().max_tokens == 8192


def test_invalid_profile_max_tokens_falls_back_to_8192(tmp_path):
    for bad in ("not-a-number", 0, -5, None):
        write_settings(tmp_path, [{"name": "A", "max_tokens": bad}], active="A")
        llm_clients._custom_max_tokens_cache.clear()
        assert custom_client().max_tokens == 8192


def test_switching_active_profile_changes_limit(tmp_path):
    write_settings(tmp_path, [
        {"name": "A", "max_tokens": 4096},
        {"name": "B", "max_tokens": 16384},
    ], active="A")
    assert custom_client().max_tokens == 4096
    write_settings(tmp_path, [
        {"name": "A", "max_tokens": 4096},
        {"name": "B", "max_tokens": 16384},
    ], active="B")
    assert custom_client().max_tokens == 16384


def test_env_overrides_profile_value(tmp_path, monkeypatch):
    write_settings(tmp_path, [{"name": "A", "max_tokens": 4096}], active="A")
    monkeypatch.setenv("SUPERVERTALER_CUSTOM_MAX_TOKENS", "2048")
    assert custom_client().max_tokens == 2048
