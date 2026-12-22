"""Tiered Multi-Lab LLM Router (Google Gemini 4 + DeepSeek V4 + Qwen 4) with Failover.

Maps each desk to one of three completely independent AI labs (zero OpenAI/ChatGPT,
zero Anthropic/Claude) and tracks exact input/output/cached token usage against
per-exploration hard budgets.
"""

from __future__ import annotations

import json
import random
import re
import time
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from bfc.config import Settings

ModelTier = Literal["fast", "reasoning"]


@dataclass(frozen=True)
class LLMResponse:
    text: str
    provider: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0


class BudgetExhaustedError(RuntimeError):
    """Raised when an exploration exceeds its configured token_budget."""


class PricingPreflightError(RuntimeError):
    """Raised when a model route fails the OpenRouter price-preflight budget gate."""


# Hard per-million-token ceilings ($/M) by routing tier — blocks surprise billing drifts before dispatch.
#   - standard: tail/rolling desks (Gemini 3.5 Flash Lite, DeepSeek V4.1 Flash, Qwen 4)
#   - priority: flagship Top-150 / Tier-1 catalyst desks (Gemini 4 Carbon, Gemini Helium, DeepSeek V4 Pro)
PREFLIGHT_MAX_PRICE_PER_M: dict[str, tuple[float, float]] = {
    "standard": (0.60, 3.00),
    "priority": (6.00, 25.00),
}

_OPENROUTER_PRICING_CACHE: dict[str, Any] = {"fetched_at": 0.0, "catalog": {}}


def fetch_openrouter_pricing_catalog(
    *,
    ttl_sec: int = 1800,
    force_refresh: bool = False,
) -> dict[str, tuple[float, float]]:
    """Fetches live OpenRouter per-1M token pricing `(in_usd, out_usd)` with 30m in-memory cache."""
    now = time.monotonic()
    cached = _OPENROUTER_PRICING_CACHE.get("catalog") or {}
    if not force_refresh and cached and (now - float(_OPENROUTER_PRICING_CACHE.get("fetched_at") or 0.0)) < ttl_sec:
        return dict(cached)

    with httpx.Client(timeout=15.0) as client:
        resp = client.get("https://openrouter.ai/api/v1/models")
        resp.raise_for_status()
        rows = (resp.json() or {}).get("data") or []

    catalog: dict[str, tuple[float, float]] = {}
    for m in rows:
        mid = str(m.get("id") or "").strip()
        if not mid:
            continue
        p = m.get("pricing") or {}
        try:
            in_m = round(float(p.get("prompt") or 0.0) * 1_000_000.0, 6)
            out_m = round(float(p.get("completion") or 0.0) * 1_000_000.0, 6)
        except (TypeError, ValueError):
            in_m, out_m = 0.0, 0.0
        catalog[mid] = (in_m, out_m)

    _OPENROUTER_PRICING_CACHE["fetched_at"] = now
    _OPENROUTER_PRICING_CACHE["catalog"] = catalog
    return dict(catalog)


# Cross-Lab Intelligence Diversity Map (Google Gemini 4 + DeepSeek V4 + Qwen 4 on OpenRouter)
# Zero ChatGPT/OpenAI, Zero Claude/Anthropic — three independent frontier & open-weight labs:
#   - Google Frontier Lab:   Adversarial Thesis Challenger & FDA Clinical Catalysts (Gemini 4 Carbon on priority/Top-150, Gemini Helium on tail)
#   - DeepSeek Open-Weight:  Fundamentals/Expectations, Earnings/Transcripts & Biotech Cash Runway (DeepSeek V4 Pro on priority, V4.1 Flash on tail)
#   - Qwen 4 Open-Weight:    Price/Momentum, OPRA Options/Greeks, Short Interest/FTDs, News, 13F & Crypto (Qwen4-35B-A3B Apache 2.0)
TRILAB_DESK_MODELS: dict[str, tuple[str, str]] = {
    # desk_code -> (high_priority_model, standard_model)
    "bear_critic": ("google/gemini-4-carbon", "google/gemini-3.5-flash-lite"),
    "clinical_catalysts": ("google/gemini-4-carbon", "google/gemini-3.5-flash-lite"),
    "fundamentals": ("deepseek/deepseek-v4-pro-0813", "deepseek/deepseek-v4.1-flash-1214"),
    "bank_credit_nim": ("deepseek/deepseek-v4-pro-0813", "deepseek/deepseek-v4.1-flash-1214"),
    "earnings_guidance": ("deepseek/deepseek-v4-pro-0813", "deepseek/deepseek-v4.1-flash-1214"),
    "biotech_runway_dilution": ("deepseek/deepseek-v4-pro-0813", "deepseek/deepseek-v4.1-flash-1214"),
    "technicals": ("qwen/qwen4-35b-a3b", "qwen/qwen4-35b-a3b"),
    "options_vol": ("qwen/qwen4-35b-a3b", "qwen/qwen4-35b-a3b"),
    "short_interest": ("qwen/qwen4-35b-a3b", "qwen/qwen4-35b-a3b"),
    "sentiment_news": ("qwen/qwen4-35b-a3b", "qwen/qwen4-35b-a3b"),
    "biotech_smart_money": ("qwen/qwen4-35b-a3b", "qwen/qwen4-35b-a3b"),
    "binary_event_vol": ("qwen/qwen4-35b-a3b", "qwen/qwen4-35b-a3b"),
    "crypto_onchain_defi": ("qwen/qwen4-35b-a3b", "qwen/qwen4-35b-a3b"),
    "crypto_perps_funding": ("qwen/qwen4-35b-a3b", "qwen/qwen4-35b-a3b"),
    "crypto_tokenomics_unlocks": ("qwen/qwen4-35b-a3b", "qwen/qwen4-35b-a3b"),
}


class LLMRouter:
    """Lightweight HTTP LLM router with 3-lab diversity (Google + DeepSeek + Qwen 4) and failover."""

    def __init__(self, settings: Settings) -> None:
        self._s = settings

    def _provider_chain(
        self,
        tier: ModelTier,
        *,
        desk_code: str | None = None,
        high_priority: bool = False,
    ) -> list[tuple[str, str]]:
        """Returns ordered [(provider, model)] candidates supporting BYOK OpenRouter, Gemini, OpenAI, Anthropic & Ollama."""
        import os

        pref = os.environ.get("BFC_LLM_PROVIDER", "auto").strip().lower()
        chain: list[tuple[str, str]] = []

        # Explicit BYOK provider override for open-source localhost users
        if pref == "openai" and self._s.openai_api_key:
            return [("openai", os.environ.get("OPENAI_MODEL", "gpt-4o" if tier == "reasoning" else "gpt-4o-mini"))]
        if pref == "anthropic" and self._s.anthropic_api_key:
            return [("anthropic", os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-5" if tier == "reasoning" else "claude-haiku-4-5"))]
        if pref == "gemini" and self._s.gemini_api_key:
            return [("gemini", self._s.reasoning_model if tier == "reasoning" else self._s.fast_model)]
        if pref == "ollama":
            return [("ollama", os.environ.get("OLLAMA_MODEL", "qwen2.5:14b"))]

        if desk_code and self._s.openrouter_api_key and desk_code in TRILAB_DESK_MODELS:
            hp_m, std_m = TRILAB_DESK_MODELS[desk_code]
            primary = hp_m if high_priority else std_m
            chain.append(("openrouter", primary))
            # Same-family / open-weight failover without ever invoking OpenAI or Anthropic
            if primary == "google/gemini-4-carbon":
                chain.append(("openrouter", "google/gemini-helium"))
                chain.append(("openrouter", "deepseek/deepseek-v4-pro-0813"))
            elif primary in ("google/gemini-3.5-flash-lite", "google/gemini-helium"):
                chain.append(("openrouter", "deepseek/deepseek-v4.1-flash-1214"))
            elif primary == "deepseek/deepseek-v4-pro-0813":
                chain.append(("openrouter", "deepseek/deepseek-v4.1-flash-1214"))
                chain.append(("openrouter", "qwen/qwen4-35b-a3b"))
            elif primary == "deepseek/deepseek-v4.1-flash-1214":
                chain.append(("openrouter", "qwen/qwen4-35b-a3b"))
            else:
                chain.append(("openrouter", "deepseek/deepseek-v4.1-flash-1214"))
            return chain

        if tier == "reasoning":
            if self._s.openrouter_api_key:
                chain.append(("openrouter", self._s.openrouter_reasoning_model))
                chain.append(("openrouter", "google/gemini-helium"))
                chain.append(("openrouter", "deepseek/deepseek-v4-pro-0813"))
            if self._s.gemini_api_key:
                chain.append(("gemini", self._s.reasoning_model))
            if self._s.openai_api_key:
                chain.append(("openai", os.environ.get("OPENAI_MODEL", "gpt-4o")))
            if self._s.anthropic_api_key:
                chain.append(("anthropic", os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-5")))
        else:
            if self._s.openrouter_api_key:
                chain.append(("openrouter", self._s.openrouter_fast_model))
                chain.append(("openrouter", "qwen/qwen4-35b-a3b"))
                chain.append(("openrouter", "google/gemini-3.5-flash-lite"))
            if self._s.gemini_api_key:
                chain.append(("gemini", self._s.fast_model))
            if self._s.openai_api_key:
                chain.append(("openai", os.environ.get("OPENAI_MODEL", "gpt-4o-mini")))
            if self._s.anthropic_api_key:
                chain.append(("anthropic", os.environ.get("ANTHROPIC_MODEL", "claude-haiku-4-5")))
        if not chain and os.environ.get("OLLAMA_BASE_URL"):
            chain.append(("ollama", os.environ.get("OLLAMA_MODEL", "qwen2.5:14b")))
        return chain

    def preflight_pricing_check(
        self,
        *,
        desk_codes: list[str] | tuple[str, ...] | None = None,
        include_high_priority: bool = False,
        catalog: dict[str, tuple[float, float]] | None = None,
        max_price_per_m: dict[str, tuple[float, float]] | None = None,
        enforce: bool = True,
    ) -> dict[str, Any]:
        """Price-Preflight Budget Gate: validates primary AND failover OpenRouter routes before dispatch.

        Rejects:
          - Missing, wildcard, or zero/unpriced models (prevents silent uncapped burn on model drift)
          - Any route exceeding its tier's per-1M token input/output ceiling
          - Any OpenAI / Anthropic model leaking into the 3-Lab routing table
        """
        if not self._s.openrouter_api_key:
            return {"passed": True, "skipped": True, "reason": "openrouter_not_configured", "checked_models": {}, "violations": []}

        limits = max_price_per_m or PREFLIGHT_MAX_PRICE_PER_M
        desks = list(desk_codes) if desk_codes else list(TRILAB_DESK_MODELS.keys())
        live_cat = catalog if catalog is not None else fetch_openrouter_pricing_catalog()

        # Collect every (bucket, model_id) reachable via primary OR failover chains
        to_check: list[tuple[str, str, str]] = []
        for dc in desks:
            tier: ModelTier = "reasoning" if dc in ("bear_critic", "clinical_catalysts", "fundamentals", "bank_credit_nim") else "fast"
            for prov, mid in self._provider_chain(tier, desk_code=dc, high_priority=False):
                if prov == "openrouter":
                    to_check.append(("standard", dc, mid))
            if include_high_priority:
                for prov, mid in self._provider_chain(tier, desk_code=dc, high_priority=True):
                    if prov == "openrouter":
                        to_check.append(("priority", dc, mid))

        checked: dict[str, dict[str, Any]] = {}
        violations: list[str] = []
        seen_pairs: set[tuple[str, str]] = set()

        for bucket, dc, mid in to_check:
            if (bucket, mid) in seen_pairs:
                continue
            seen_pairs.add((bucket, mid))

            low_m = mid.lower()
            if any(bad in low_m for bad in ("openai/", "anthropic/", "claude", "gpt-")):
                violations.append(f"[{bucket}:{dc}] Disallowed vendor model in 3-Lab route: {mid}")
                continue
            if "*" in mid or mid not in live_cat:
                violations.append(f"[{bucket}:{dc}] Missing or wildcard OpenRouter pricing for {mid}")
                continue

            in_m, out_m = live_cat[mid]
            max_in, max_out = limits.get(bucket, (0.60, 3.00))
            checked[f"{bucket}:{mid}"] = {
                "model": mid,
                "bucket": bucket,
                "in_per_m": round(in_m, 4),
                "out_per_m": round(out_m, 4),
                "max_in_per_m": max_in,
                "max_out_per_m": max_out,
            }
            if in_m <= 0.0 or out_m <= 0.0:
                violations.append(f"[{bucket}:{dc}] Zero/unpriced model blocked by preflight: {mid} (${in_m}/{out_m} per 1M)")
            elif in_m > max_in or out_m > max_out:
                violations.append(
                    f"[{bucket}:{dc}] Model {mid} (${in_m:.3f}/${out_m:.3f} per 1M) exceeds "
                    f"{bucket} ceiling (${max_in:.2f}/${max_out:.2f} per 1M)"
                )

        receipt = {
            "passed": len(violations) == 0,
            "checked_count": len(checked),
            "checked_models": checked,
            "violations": violations,
        }
        if enforce and violations:
            raise PricingPreflightError(
                "Price-Preflight Budget Gate blocked dispatch:\n  - " + "\n  - ".join(violations)
            )
        return receipt

    def complete(
        self,
        *,
        tier: ModelTier,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 1800,
        temperature: float = 0.1,
        desk_code: str | None = None,
        high_priority: bool = False,
    ) -> LLMResponse:
        chain = self._provider_chain(tier, desk_code=desk_code, high_priority=high_priority)
        if not chain:
            raise RuntimeError(
                "No LLM API key configured. Set OPENROUTER_API_KEY or GEMINI_API_KEY in .env."
            )

        last_err: Exception | None = None
        for provider, model in chain:
            try:
                if provider == "openrouter":
                    return self._call_openrouter(model, tier, system_prompt, user_prompt, max_tokens, temperature)
                if provider == "gemini":
                    return self._call_gemini(model, system_prompt, user_prompt, max_tokens, temperature)
                if provider == "openai":
                    return self._call_openai(model, system_prompt, user_prompt, max_tokens, temperature)
                if provider == "anthropic":
                    return self._call_anthropic(model, system_prompt, user_prompt, max_tokens, temperature)
                if provider == "ollama":
                    return self._call_ollama(model, system_prompt, user_prompt, max_tokens, temperature)
            except Exception as exc:  # noqa: BLE001 — failover to next healthy provider
                last_err = exc
                continue
        raise RuntimeError(f"All LLM providers failed for tier={tier} desk={desk_code}: {last_err}")

    def _call_openrouter(
        self, model: str, tier: ModelTier, system_prompt: str, user_prompt: str, max_tokens: int, temperature: float
    ) -> LLMResponse:
        low_m = model.lower()
        is_frontier_google = any(k in low_m for k in ("gemini-4-carbon", "gemini-4-neon", "gemini-helium"))
        is_flash_google = "gemini-3.5-flash" in low_m or "gemini-3.1-flash" in low_m or "gemini-3-flash" in low_m
        is_frontier_deepseek = "deepseek-v4-pro" in low_m
        is_reasoning_model = (
            is_frontier_google
            or is_flash_google
            or any(k in low_m for k in ("r1", "thinking", "pro", "v4", "qwen4", "qwen3"))
        )
        effective_max_tokens = max(max_tokens, 4096) if (tier == "reasoning" or is_frontier_google) else max(max_tokens, 2600)
        body: dict[str, Any] = {
            "model": model,
            "max_tokens": effective_max_tokens,
            "temperature": temperature,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        # Always cap extended thinking budget on ALL reasoning models (both fast & reasoning tiers)
        # so models never exhaust max_tokens on hidden CoT and return empty content (finish_reason=length).
        if is_frontier_google or is_frontier_deepseek:
            body["reasoning"] = {"max_tokens": 1200}
        elif is_reasoning_model:
            body["reasoning"] = {"effort": "low"}
        if not is_reasoning_model:
            body["response_format"] = {"type": "json_object"}

        last_exc: Exception | None = None
        data: dict[str, Any] = {}
        for attempt in range(2):
            try:
                with httpx.Client(timeout=120.0) as client:
                    resp = client.post(
                        "https://openrouter.ai/api/v1/chat/completions",
                        headers={
                            "Authorization": f"Bearer {self._s.openrouter_api_key}",
                            "Content-Type": "application/json",
                            "HTTP-Referer": "https://bfcap.ai",
                            "X-Title": "Bud Fox Capital",
                        },
                        json=body,
                    )
                    if resp.status_code in (429, 502, 503, 504) and attempt == 0:
                        time.sleep(2.0 + random.uniform(0.2, 1.5))
                        continue
                    resp.raise_for_status()
                    data = resp.json()
                break
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt == 0:
                    time.sleep(2.0 + random.uniform(0.2, 1.5))
                    continue
                raise
        else:
            if last_exc:
                raise last_exc
        text = data["choices"][0]["message"].get("content") or ""
        if not text.strip():
            raise RuntimeError(f"OpenRouter model {model} returned empty content (finish_reason={data['choices'][0].get('finish_reason')})")
        usage = data.get("usage", {})
        return LLMResponse(
            text=text,
            provider="openrouter",
            model=data.get("model") or model,
            input_tokens=int(usage.get("prompt_tokens", 0)),
            output_tokens=int(usage.get("completion_tokens", 0)),
            cache_read_tokens=int((usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)),
        )

    def _call_ollama(
        self, model: str, system_prompt: str, user_prompt: str, max_tokens: int, temperature: float
    ) -> LLMResponse:
        import os

        base = os.environ.get("OLLAMA_BASE_URL", "http://host.docker.internal:11434").rstrip("/")
        with httpx.Client(timeout=180.0) as client:
            resp = client.post(
                f"{base}/v1/chat/completions",
                headers={"Content-Type": "application/json"},
                json={
                    "model": model,
                    "max_tokens": max_tokens,
                    "temperature": temperature,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                },
            )
            resp.raise_for_status()
            data = resp.json()
        usage = data.get("usage", {})
        return LLMResponse(
            text=data["choices"][0]["message"]["content"],
            provider="ollama",
            model=model,
            input_tokens=int(usage.get("prompt_tokens", 0)),
            output_tokens=int(usage.get("completion_tokens", 0)),
        )

    def _call_anthropic(
        self, model: str, system_prompt: str, user_prompt: str, max_tokens: int, temperature: float
    ) -> LLMResponse:
        with httpx.Client(timeout=90.0) as client:
            resp = client.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": self._s.anthropic_api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": model,
                    "max_tokens": max_tokens,
                    "temperature": temperature,
                    "system": [
                        {
                            "type": "text",
                            "text": system_prompt,
                            "cache_control": {"type": "ephemeral"},
                        }
                    ],
                    "messages": [{"role": "user", "content": user_prompt}],
                },
            )
            resp.raise_for_status()
            data = resp.json()
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        usage = data.get("usage", {})
        return LLMResponse(
            text=text,
            provider="anthropic",
            model=model,
            input_tokens=int(usage.get("input_tokens", 0)),
            output_tokens=int(usage.get("output_tokens", 0)),
            cache_read_tokens=int(usage.get("cache_read_input_tokens", 0)),
        )

    def _call_openai(
        self, model: str, system_prompt: str, user_prompt: str, max_tokens: int, temperature: float
    ) -> LLMResponse:
        with httpx.Client(timeout=90.0) as client:
            resp = client.post(
                "https://api.openai.com/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {self._s.openai_api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model,
                    "max_tokens": max_tokens,
                    "temperature": temperature,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                },
            )
            resp.raise_for_status()
            data = resp.json()
        text = data["choices"][0]["message"].get("content") or ""
        if not text.strip():
            raise RuntimeError(f"OpenRouter model {model} returned empty content (finish_reason={data['choices'][0].get('finish_reason')})")
        usage = data.get("usage", {})
        return LLMResponse(
            text=text,
            provider="openai",
            model=model,
            input_tokens=int(usage.get("prompt_tokens", 0)),
            output_tokens=int(usage.get("completion_tokens", 0)),
            cache_read_tokens=int(usage.get("prompt_tokens_details", {}).get("cached_tokens", 0)),
        )

    def _call_gemini(
        self, model: str, system_prompt: str, user_prompt: str, max_tokens: int, temperature: float
    ) -> LLMResponse:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        with httpx.Client(timeout=90.0) as client:
            resp = client.post(
                url,
                params={"key": self._s.gemini_api_key},
                json={
                    "system_instruction": {"parts": [{"text": system_prompt}]},
                    "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                    "generationConfig": {
                        "temperature": temperature,
                        "maxOutputTokens": max_tokens,
                        "responseMimeType": "application/json",
                    },
                },
            )
            resp.raise_for_status()
            data = resp.json()
        candidates = data.get("candidates", [])
        text = candidates[0]["content"]["parts"][0]["text"] if candidates else ""
        usage = data.get("usageMetadata", {})
        return LLMResponse(
            text=text,
            provider="gemini",
            model=model,
            input_tokens=int(usage.get("promptTokenCount", 0)),
            output_tokens=int(usage.get("candidatesTokenCount", 0)),
            cache_read_tokens=int(usage.get("cachedContentTokenCount", 0)),
        )


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Parses a JSON object from an LLM response, stripping <think> blocks, markdown fences and NUL bytes."""
    cleaned = (raw_text or "").replace("\x00", "").replace("\\u0000", "")
    cleaned = re.sub(r"<think>.*?</think>", "", cleaned, flags=re.S).strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if len(lines) >= 2 and lines[-1].strip() == "```":
            cleaned = "\n".join(lines[1:-1]).strip()
            if cleaned.startswith("json"):
                cleaned = cleaned[4:].strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            return json.loads(cleaned[start : end + 1])
        raise
