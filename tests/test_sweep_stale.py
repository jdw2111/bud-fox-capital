"""Unit tests for low-cost rolling staleness sweep routing (never uses Gemini 4 Carbon or OpenAI/Claude on routine refreshes)."""

from bfc.config import Settings
from bfc.llm.router import LLMRouter, TRILAB_DESK_MODELS


def test_standard_trilab_routing_excludes_frontier_tier_and_openai_claude():
    router = LLMRouter(Settings(OPENROUTER_API_KEY="test-key"))
    banned = ("openai", "gpt", "anthropic", "claude", "opus")
    for desk_code in TRILAB_DESK_MODELS:
        for hp in (False, True):
            chain = router._provider_chain("reasoning", desk_code=desk_code, high_priority=hp)
            models = [m for _, m in chain]
            for b in banned:
                assert all(b not in m.lower() for m in models), f"{desk_code} (hp={hp}) routed to banned {b}: {models}"
            assert len(models) >= 2
        # Routine nightly sweeps (high_priority=False) must stay off flagship Gemini 4 Carbon / V4 Pro
        std_models = [m for _, m in router._provider_chain("reasoning", desk_code=desk_code, high_priority=False)]
        assert all("gemini-4-carbon" not in m.lower() for m in std_models)
        assert all("deepseek-v4-pro" not in m.lower() for m in std_models)
