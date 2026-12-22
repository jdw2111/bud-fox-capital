from datetime import date

from bfc.agents.tools import (
    ALL_EVIDENCE_DOMAINS,
    get_allowed_evidence_domains,
    slice_vendor_snapshot_for_desk,
)
from bfc.ops.auto_executor import _score_pending_proposal_for_mandate
from bfc.ops.credit_context import evaluate_ticker_short_squeeze_gate


def test_strict_desk_information_walls_prevent_echo_chamber():
    fund = get_allowed_evidence_domains("fundamentals")
    tech = get_allowed_evidence_domains("technicals")
    opt = get_allowed_evidence_domains("options_vol")
    sent = get_allowed_evidence_domains("sentiment_news")
    si = get_allowed_evidence_domains("short_interest")
    critic = get_allowed_evidence_domains("bear_critic")

    # Fundamentals cannot see price momentum, headlines, short interest, or peer AI consensus
    assert "financials" in fund and "sec_filings" in fund and "sec_diffs" in fund
    assert "price_momentum" not in fund
    assert "recent_bars" not in fund
    assert "news_snap" not in fund
    assert "short_interest_snap" not in fund
    assert "peer_consensus" not in fund

    # Technicals cannot see GAAP financials, SEC filings, transcripts, news, Form 4, or peer AI consensus
    assert "price_momentum" in tech and "recent_bars" in tech
    assert "financials" not in tech
    assert "sec_filings" not in tech
    assert "transcripts" not in tech
    assert "news_snap" not in tech
    assert "form4" not in tech
    assert "peer_consensus" not in tech

    # Options_vol and sentiment_news cannot see price momentum / SMAs
    assert "options_chain" in opt and "options_surface" in opt
    assert "price_momentum" not in opt and "financials" not in opt and "news_snap" not in opt
    assert "news_snap" in sent and "fmp_sentiment" in sent
    assert "price_momentum" not in sent and "financials" not in sent and "options_chain" not in sent

    # Short interest gets positioning/FTDs/smart-money, not price momentum or news
    assert "short_interest_snap" in si and "ftd" in si and "finra_short_vol" in si
    assert "price_momentum" not in si and "news_snap" not in si

    # Only Bear Critic gets omniscient cross-domain view + peer verdicts
    assert critic == ALL_EVIDENCE_DOMAINS
    assert "peer_verdicts" in critic and "peer_consensus" in critic


def test_multi_domain_vendor_snapshot_slicing():
    yahoo_bundle = {
        "ticker": "NVDA",
        "as_of_utc": "2026-12-19T00:00:00Z",
        "fundamentals_and_estimates": {"pe": 32.0},
        "short_interest": {"short_pct_of_float": 0.015, "short_ratio": 1.2},
        "recent_news": [{"title": "Headline"}],
    }
    fund_slice = slice_vendor_snapshot_for_desk(
        "yahoo_free", "fundamentals_short_news", yahoo_bundle, get_allowed_evidence_domains("fundamentals")
    )
    assert fund_slice is not None
    assert "fundamentals_and_estimates" in fund_slice
    assert "short_interest" not in fund_slice and "recent_news" not in fund_slice

    si_slice = slice_vendor_snapshot_for_desk(
        "yahoo_free", "fundamentals_short_news", yahoo_bundle, get_allowed_evidence_domains("short_interest")
    )
    assert si_slice is not None
    assert "short_interest" in si_slice
    assert "fundamentals_and_estimates" not in si_slice and "recent_news" not in si_slice

    tech_slice = slice_vendor_snapshot_for_desk(
        "yahoo_free", "fundamentals_short_news", yahoo_bundle, get_allowed_evidence_domains("technicals")
    )
    assert tech_slice is None

    fmp_bundle = {
        "ticker": "NVDA",
        "as_of_date": "2026-12-19",
        "forward_estimates": [{"fy": 2027, "eps": 5.5}],
        "fwd_eps_growth_pct": 28.0,
        "analyst_grades": [{"firm": "GS", "action": "buy"}],
        "news": [{"title": "Analyst note"}],
    }
    fmp_fund = slice_vendor_snapshot_for_desk(
        "fmp_stable", "fmp_street_intel", fmp_bundle, get_allowed_evidence_domains("fundamentals")
    )
    assert fmp_fund is not None and "forward_estimates" in fmp_fund and "news" not in fmp_fund
    fmp_sent = slice_vendor_snapshot_for_desk(
        "fmp_stable", "fmp_street_intel", fmp_bundle, get_allowed_evidence_domains("sentiment_news")
    )
    assert fmp_sent is not None and "analyst_grades" in fmp_sent and "forward_estimates" not in fmp_sent


def test_ticker_short_squeeze_gate_tiers():
    # Extreme SI >= 25% -> hard block even alone
    extreme = evaluate_ticker_short_squeeze_gate(short_pct_float=0.275, days_to_cover=4.2)
    assert extreme["block_short"] is True
    assert extreme["level"] == "extreme_squeeze_block"
    assert extreme["short_size_multiplier"] == 0.0

    # Combined crowding: SI 19% + DTC 6.5d + FTD z=2.6 -> hard block
    crowded = evaluate_ticker_short_squeeze_gate(
        short_pct_float=19.0, days_to_cover=6.5, ftd_zscore_60d=2.6
    )
    assert crowded["block_short"] is True
    assert crowded["squeeze_score"] >= 65.0

    # Elevated risk: SI 15% + DTC 4.0d -> not hard blocked, raises bar + shrinks size
    elevated = evaluate_ticker_short_squeeze_gate(short_pct_float=0.15, days_to_cover=4.0)
    assert elevated["block_short"] is False
    assert elevated["level"] == "elevated_squeeze_risk"
    assert elevated["extra_short_threshold"] == 0.08
    assert elevated["short_size_multiplier"] == 0.60

    # Normal mega-cap positioning -> clean pass
    normal = evaluate_ticker_short_squeeze_gate(short_pct_float=0.024, days_to_cover=1.6, ftd_zscore_60d=0.4)
    assert normal["block_short"] is False
    assert normal["level"] == "normal"
    assert normal["short_size_multiplier"] == 1.0


def test_auto_executor_enforces_squeeze_gate_only_on_bearish_trades():
    extreme_sq = evaluate_ticker_short_squeeze_gate(short_pct_float=0.26, days_to_cover=6.2)
    prefs = {"min_consensus_buy": 0.55, "max_sector_pct": 30.0, "target_positions": 15}

    bear_prop = {
        "ticker": "GME",
        "sector": "Consumer Discretionary",
        "proposed_structure": {
            "structure_kind": "equity_short",
            "direction": "bearish",
            "consensus_score": -0.72,
        },
    }
    ok_bear, _, why_bear = _score_pending_proposal_for_mandate(
        bear_prop,
        held_tickers=set(),
        sector_counts={},
        total_open=3,
        prefs=prefs,
        today=date(2026, 12, 19),
        squeeze_gate=extreme_sq,
    )
    assert ok_bear is False
    assert "Short-squeeze gate" in why_bear

    bull_prop = {
        "ticker": "GME",
        "sector": "Consumer Discretionary",
        "proposed_structure": {
            "structure_kind": "equity_long",
            "direction": "bullish",
            "consensus_score": 0.72,
        },
    }
    ok_bull, _, _ = _score_pending_proposal_for_mandate(
        bull_prop,
        held_tickers=set(),
        sector_counts={},
        total_open=3,
        prefs=prefs,
        today=date(2026, 12, 19),
        squeeze_gate=extreme_sq,
    )
    assert ok_bull is True
