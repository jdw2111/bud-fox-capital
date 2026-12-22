"""Unit tests for Per-User Multi-Tenant Encrypted Alpaca Paper Accounts."""

import pytest

from bfc.config import Settings
from bfc.ops.alpaca import AlpacaAccountRouter, mask_api_key, validate_paper_alpaca_url


class _EmptyVaultDB:
    """Mock DB returning zero rows in user_alpaca_accounts to prove strict tenant isolation."""

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def execute(self, *_a, **_kw):
            class _Cur:
                def fetchall(self):
                    return []

            return _Cur()

    def connection(self):
        return self._Conn()


def test_mask_api_key_and_strict_paper_url_guard():
    assert mask_api_key("PK379XO8V12345678") == "PK37••••5678"
    assert mask_api_key("short") == "••••"
    assert validate_paper_alpaca_url("https://paper-api.alpaca.markets/v2") == "https://paper-api.alpaca.markets"
    with pytest.raises(ValueError):
        validate_paper_alpaca_url("https://api.alpaca.markets")
    with pytest.raises(ValueError):
        validate_paper_alpaca_url("http://paper-api.alpaca.markets")


def test_strict_tenant_isolation_non_bud_user_never_inherits_env_keys():
    s = Settings(
        ALPACA_API_KEY="PK_BUD_SECRET_KEY_1",
        ALPACA_API_SECRET="BUD_SUPER_SECRET_VALUE_1234567890",
    )
    db = _EmptyVaultDB()

    # @bud seamlessly inherits .env default keys when no vault rows exist
    r_bud = AlpacaAccountRouter.for_user(s, db, user_handle="bud")  # type: ignore[arg-type]
    assert len(r_bud.configured_slots) == 1
    assert r_bud.owner_handle == "bud"

    # Harry (@biotech_partner) MUST NEVER see or inherit @bud's .env keys!
    r_harry = AlpacaAccountRouter.for_user(s, db, user_handle="biotech_partner")  # type: ignore[arg-type]
    assert len(r_harry.configured_slots) == 0
    assert r_harry.owner_handle == "biotech_partner"
    assert r_harry.bridge_for_manual() is None
    assert r_harry.bridge_for_all_models() is None

    # Verify summary key_hint masking works on configured slots without AttributeError
    r_bud._slots[0].get_account_summary = lambda: {  # type: ignore[method-assign]
        "configured": True,
        "slot": "Account #1",
        "bound_model": "big3_options_050",
        "account_number": "PA3TEST01",
        "status": "ACTIVE",
        "equity_usd": 100000.0,
        "buying_power_usd": 200000.0,
        "options_buying_power_usd": 100000.0,
        "day_pnl_usd": 0.0,
        "open_positions": 0,
        "positions": [],
    }
    summary = r_bud.get_all_accounts_summary()
    assert summary["configured_count"] == 1
    assert summary["accounts"][0]["key_hint"] == "PK_B••••EY_1"
