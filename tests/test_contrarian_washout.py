from bfc.ops.credit_context import classify_quality_washout


def test_quality_washout_flags_oversold_fortress_with_contrarian_critic():
    res = classify_quality_washout(
        pct_vs_50d=-21.9,
        dd_65d=-33.9,
        refi_risk_score=8.0,
        refi_tier="fortress_net_cash",
        ttm_fcf_usd=640_000_000.0,
        bear_critic_stance=1,
    )
    assert res["is_quality_washout"] is True
    assert "-21.9% vs 50D" in res["washout_summary"]
    assert "Fortress Net Cash" in res["washout_summary"]
    assert "$640M FCF" in res["washout_summary"]
    assert "Contrarian Bull Critic" in res["washout_summary"]


def test_quality_washout_flags_3m_drawdown_with_insider_buy():
    res = classify_quality_washout(
        pct_vs_50d=-7.2,
        dd_65d=-33.5,
        refi_risk_score=8.0,
        refi_tier="fortress_net_cash",
        ttm_fcf_usd=4_420_000_000.0,
        bear_critic_stance=-1,
        insider_buy_cnt=2,
        insider_buy_usd=830_000.0,
    )
    assert res["is_quality_washout"] is True
    assert "$4.42B FCF" in res["washout_summary"]
    assert "2 Insider(s) $0.8M" in res["washout_summary"]


def test_quality_washout_blocks_leveraged_or_cash_burning_value_traps():
    # High refinancing risk -> blocked
    leveraged = classify_quality_washout(
        pct_vs_50d=-25.0,
        dd_65d=-40.0,
        refi_risk_score=65.0,
        refi_tier="elevated_stress",
        ttm_fcf_usd=200_000_000.0,
        bear_critic_stance=1,
    )
    assert leveraged["is_quality_washout"] is False

    # Negative FCF cash burner -> blocked
    burner = classify_quality_washout(
        pct_vs_50d=-22.0,
        dd_65d=-35.0,
        refi_risk_score=15.0,
        refi_tier="fortress_net_cash",
        ttm_fcf_usd=-120_000_000.0,
        bear_critic_stance=1,
    )
    assert burner["is_quality_washout"] is False

    # Already bounced back to 50D SMA -> blocked even if off 3M high
    bounced = classify_quality_washout(
        pct_vs_50d=-0.5,
        dd_65d=-29.8,
        refi_risk_score=20.0,
        refi_tier="fortress_net_cash",
        ttm_fcf_usd=500_000_000.0,
        insider_buy_cnt=1,
        insider_buy_usd=500_000.0,
    )
    assert bounced["is_quality_washout"] is False

    # Neither Contrarian Bull Critic nor Form 4 insider buying -> blocked
    unconfirmed = classify_quality_washout(
        pct_vs_50d=-18.0,
        dd_65d=-25.0,
        refi_risk_score=12.0,
        refi_tier="fortress_net_cash",
        ttm_fcf_usd=1_000_000_000.0,
        bear_critic_stance=-1,
        insider_buy_cnt=0,
    )
    assert unconfirmed["is_quality_washout"] is False
