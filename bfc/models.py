"""Structured domain models for Bud Fox Capital's dual-graph engine."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator


class DeskVerdict(BaseModel):
    """Structured verdict emitted by every specialist desk worker."""

    ticker: str
    desk_code: str
    stance: int = Field(ge=-2, le=2, description="-2 strong bear .. +2 strong bull")
    confidence: float = Field(ge=0.0, le=1.0)
    horizon_days: int = Field(default=30, ge=1, le=730)
    liquidity_ok: bool = True
    invalidation_rule: str = Field(default="None specified (neutral/no-trade)", min_length=3, max_length=500)
    summary: str = Field(min_length=10, max_length=1800)
    evidence_quotes: list[str] = Field(
        default_factory=list,
        description="Verbatim lines quoted from tool outputs that justify this verdict",
    )
    evidence_snapshot_id: UUID | None = None
    as_of_ts: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    valid_until: datetime | None = None

    @field_validator("ticker")
    @classmethod
    def normalize_ticker(cls, v: str) -> str:
        return v.strip().upper()


class HypothesisPayload(BaseModel):
    """Thesis lifecycle payload enforcing close_reason and reopen_reason hygiene."""

    status: Literal["open", "closed", "reopened"] = "open"
    thesis: str = Field(min_length=8)
    direction: Literal["bullish", "bearish", "neutral"] = "bullish"
    close_reason: str | None = None
    new_evidence: str | None = None
    reopen_reason: str | None = None

    def validate_transition(self, previous: HypothesisPayload | None) -> None:
        if self.status == "closed" and not (self.close_reason and self.close_reason.strip()):
            raise ValueError("Closing a hypothesis requires a non-empty close_reason")
        if previous and previous.status == "closed" and self.status in ("open", "reopened"):
            if not (self.new_evidence and self.new_evidence.strip()):
                raise ValueError("Reopening a closed hypothesis requires new_evidence")
            if not (self.reopen_reason and self.reopen_reason.strip()):
                raise ValueError("Reopening a closed hypothesis requires reopen_reason")


class TradeStructureProposal(BaseModel):
    """Structured trade recommendation produced by the Tier-3 Trade Structurer."""

    ticker: str
    direction: Literal["bullish", "bearish", "neutral"]
    structure_kind: Literal[
        "equity_long",
        "equity_short",
        "call_spread",
        "put_spread",
        "long_call",
        "long_put",
        "collar",
        "credit_play",
        "no_trade",
    ]
    rationale: str
    legs: list[dict[str, Any]] = Field(default_factory=list)
    max_risk_pct: float = Field(ge=0.0, le=10.0)
    target_rr: float = Field(ge=0.0, default=2.0)
    liquidity_checked: bool = False
    invalidation_level: str = ""
    consensus_score: float = 0.0
    desks_aligned: str = ""  # e.g. "13/15 bullish"


class UserStyleProfile(BaseModel):
    """Per-user personalization overlay for Tier-3 scoring and structuring."""

    user_id: UUID
    universe_packs: list[str] = Field(default_factory=lambda: ["sp500", "nasdaq100", "dow30"])
    include_sectors: list[str] | None = None
    exclude_sectors: list[str] = Field(default_factory=list)
    allowed_instruments: list[str] = Field(default_factory=lambda: ["equity", "call_spread", "put_spread"])
    desk_weights: dict[str, float] = Field(default_factory=dict)
    min_consensus_score: float = Field(default=0.65, ge=0.0, le=1.0)
    min_desks_reporting: int = Field(default=8, ge=1)
    require_bear_critic: bool = True
    min_adv_usd: int = 25_000_000
    exclude_binary_days: int | None = None
    max_risk_per_trade_pct: float = 1.5
    telegram_chat_id: str | None = None
    sharing_default: Literal["private", "trusted_circle", "verified_club"] = "private"
