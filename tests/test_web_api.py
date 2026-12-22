"""Static, route, and Google OAuth / invite-only auth tests for Bud Fox Capital."""

from pathlib import Path

from bfc.config import Settings
from bfc.ingest.funds_13f import parse_13f_infotable_xml
from bfc.ingest.sec_warehouse import clean_sec_html_to_text, extract_filing_sections, parse_form4_xml
from bfc.ingest.yahoo_free import YahooFreeIngestor
from bfc.ops.alpaca import AlpacaPaperBridge
from bfc.ops.performance import compute_directional_return_pct, compute_r_multiple
from bfc.web.auth import (
    build_google_authorize_url,
    normalize_email,
    sign_token,
    verify_token,
)

ROOT = Path(__file__).resolve().parent.parent


def test_static_web_ui_exists_and_calls_core_endpoints():
    html_path = ROOT / "bfc" / "web" / "static" / "index.html"
    assert html_path.exists()
    html = html_path.read_text(encoding="utf-8")
    for expected in [
        "BUD FOX CAPITAL",
        "/api/health",
        "/api/me",
        "/auth/login",
        "/api/admin/invites",
        "/api/consensus",
        "/api/companies",
        "/api/approvals",
        "/api/portfolio",
        "/api/scorecard/desks",
        "/api/desks/",
        "/api/evidence/",
        "/api/scanner/filings",
        "/api/scanner/insiders",
        "/api/scanner/13f",
        "/api/digest/preview",
        "/api/alpaca/account",
        "/api/scorecard/recommended-weights",
        "/api/trades/shared",
        "/api/ops/screen",
        "/chart?days=",
        "/graph",
        "/options",
        "/benchmarks",
        "Review Desks",
        "Continue with Google",
        "Trusted Circle",
        "Allowed Instruments",
    ]:
        assert expected in html, f"Missing expected UI element/route: {expected}"


def test_web_app_source_enforces_rls_and_optional_bearer_auth():
    src = (ROOT / "bfc" / "web" / "app.py").read_text(encoding="utf-8")
    assert "user_rls_transaction" in src
    assert "BFC_WEB_TOKEN" in src
    assert "v_user_consensus_signals" in src
    assert "v_shared_peer_trades" in src
    assert "private_notional_usd" in src
    assert "invited_emails" in src
    assert "resolve_or_provision_invited_user" in src


def test_hmac_session_token_roundtrip_tamper_and_expiry():
    secret = "test-super-secret-key"
    tok = sign_token({"uid": "abc", "role": "admin"}, secret, ttl_sec=60)
    claims = verify_token(tok, secret)
    assert claims is not None
    assert claims["uid"] == "abc"
    assert claims["role"] == "admin"

    # Wrong secret or tampered signature must fail
    assert verify_token(tok, "wrong-secret") is None
    assert verify_token(tok[:-2] + "xx", secret) is None

    # Expired token must fail
    expired = sign_token({"uid": "abc"}, secret, ttl_sec=-10)
    assert verify_token(expired, secret) is None


def test_google_authorize_url_and_email_normalization():
    url = build_google_authorize_url(
        "12345.apps.googleusercontent.com",
        "https://budfox.capital/auth/callback",
        "nonce-xyz",
    )
    assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    assert "redirect_uri=https%3A%2F%2Fbudfox.capital%2Fauth%2Fcallback" in url
    assert "state=nonce-xyz" in url
    assert normalize_email("  Founder@Gmail.COM ") == "founder@gmail.com"


def test_performance_pnl_math_and_swing_expiry_selector():
    # Bullish & bearish return + R-multiple math
    assert compute_directional_return_pct(100.0, 110.0, "bullish") == 10.0
    assert compute_directional_return_pct(100.0, 90.0, "bearish") == 10.0
    assert compute_directional_return_pct(100.0, 110.0, "bearish") == -10.0
    assert compute_r_multiple(10.0, risk_r_budget=1.0, stop_pct=5.0) == 2.0

    # Swing expiry selector prefers 25-65 DTE monthlies alongside a near-term expiry
    from datetime import date, timedelta

    today = date.today()
    exps = [(today + timedelta(days=d)).isoformat() for d in (3, 10, 17, 38, 66, 94)]
    picked = YahooFreeIngestor._pick_target_expiries(exps, max_expiries=3)
    assert len(picked) == 3
    assert (today + timedelta(days=38)).isoformat() in picked
    assert (today + timedelta(days=10)).isoformat() in picked


def test_sec_warehouse_parsers_html_form4_and_13f():
    raw_html = "<html><body><h1>Item 1A. Risk Factors</h1><p>Supply chain risk.</p><h1>Item 7. Management's Discussion</h1><p>Revenue grew 42%.</p></body></html>"
    txt = clean_sec_html_to_text(raw_html)
    assert "Revenue grew 42%." in txt
    secs = extract_filing_sections(txt, "10-K")
    assert "risk_factors" in secs and "mda" in secs

    form4 = """<ownershipDocument><reportingOwner><reportingOwnerId><rptOwnerName>Jane CEO</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship><isOfficer>1</isOfficer><officerTitle>CEO</officerTitle></reportingOwnerRelationship></reportingOwner>
    <nonDerivativeTable><nonDerivativeTransaction><transactionDate><value>2026-12-10</value></transactionDate>
    <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
    <transactionAmounts><transactionShares><value>10000</value></transactionShares>
    <transactionPricePerShare><value>42.50</value></transactionPricePerShare>
    <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode></transactionAmounts>
    </nonDerivativeTransaction></nonDerivativeTable></ownershipDocument>"""
    txs = parse_form4_xml(form4)
    assert len(txs) == 1
    assert txs[0]["tx_code"] == "P"
    assert txs[0]["dollar_value_usd"] == 425000.0

    f13 = """<informationTable xmlns="http://www.sec.gov/edgar/document/thirteenf/informationtable">
    <infoTable><nameOfIssuer>REGENERON PHARMACEUTICALS</nameOfIssuer><cusip>75886F107</cusip>
    <value>520000000</value><shrsOrPrnAmt><sshPrnamt>500000</sshPrnamt></shrsOrPrnAmt></infoTable></informationTable>"""
    holds = parse_13f_infotable_xml(f13)
    assert len(holds) == 1
    assert holds[0]["cusip"] == "75886F107"
    assert holds[0]["value_usd"] == 520000000


def test_alpaca_bridge_enforces_paper_only_url():
    s_paper = Settings(ALPACA_BASE_URL="https://paper-api.alpaca.markets")
    bridge = AlpacaPaperBridge(s_paper)
    assert bridge.is_configured is False
    assert bridge.get_account_summary()["mode"] == "local_paper_book"

    import pytest

    s_live = Settings(ALPACA_BASE_URL="https://api.alpaca.markets")
    with pytest.raises(ValueError, match="paper-api"):
        AlpacaPaperBridge(s_live)
