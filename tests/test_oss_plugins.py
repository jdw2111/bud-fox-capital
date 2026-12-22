"""Unit tests for open-source localhost edition: BYOK providers, DataConnector & YAML desks."""

from __future__ import annotations

from pathlib import Path

from bfc.config import Settings
from bfc.llm.router import LLMRouter
from bfc.plugins.base import ConnectorReceipt, DataConnector


class _DummyConnector(DataConnector):
    name = "dummy_paid"
    required_env_vars = ("DUMMY_PAID_KEY",)
    provides_domains = ("short_interest_snap",)

    def sync(self, db, tickers):
        return ConnectorReceipt(connector_name=self.name, tickers_processed=len(tickers), snapshots_written=0)


def test_byok_provider_routing_modes(monkeypatch) -> None:
    s = Settings(
        openrouter_api_key="or-k",
        gemini_api_key="gem-k",
        openai_api_key="oa-k",
        anthropic_api_key="an-k",
    )
    r = LLMRouter(s)

    monkeypatch.setenv("BFC_LLM_PROVIDER", "openai")
    assert r._provider_chain("reasoning", desk_code="fundamentals")[0][0] == "openai"

    monkeypatch.setenv("BFC_LLM_PROVIDER", "anthropic")
    assert r._provider_chain("reasoning", desk_code="bear_critic")[0][0] == "anthropic"

    monkeypatch.setenv("BFC_LLM_PROVIDER", "gemini")
    assert r._provider_chain("fast", desk_code="technicals")[0][0] == "gemini"

    monkeypatch.setenv("BFC_LLM_PROVIDER", "ollama")
    assert r._provider_chain("fast", desk_code="technicals")[0][0] == "ollama"

    monkeypatch.setenv("BFC_LLM_PROVIDER", "auto")
    assert r._provider_chain("reasoning", desk_code="bear_critic", high_priority=False) == [
        ("openrouter", "google/gemini-3.5-flash-lite"),
        ("openrouter", "deepseek/deepseek-v4.1-flash-1214"),
    ]


def test_data_connector_env_detection(monkeypatch) -> None:
    c = _DummyConnector()
    monkeypatch.delenv("DUMMY_PAID_KEY", raising=False)
    assert c.is_configured() is False
    monkeypatch.setenv("DUMMY_PAID_KEY", "secret-123")
    assert c.is_configured() is True


def test_oss_mit_license_and_agents_md_present() -> None:
    root = Path(__file__).resolve().parent.parent
    lic = (root / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in lic
    assert "Permission is hereby granted, free of charge" in lic
    assert (root / "AGENTS.md").exists()
    assert (root / "desks" / "example_saas_nrr.yaml").exists()
    assert (root / "connectors" / "example_paid_data.py").exists()
