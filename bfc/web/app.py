"""FastAPI backend serving the Bud Fox Capital Web Terminal & Multi-User API.

Security defaults:
  - Bound to 127.0.0.1:8080 inside Docker (fronted by Caddy HTTPS on budfox.capital or SSH tunnel).
  - Supports Google OAuth 2.0 + HMAC-SHA256 HttpOnly session cookies with a strict
    invite-only email allowlist (`invited_emails`), plus optional Bearer token (`BFC_WEB_TOKEN`).
  - Uses PostgreSQL Row-Level Security (`user_rls_transaction`) on all user-owned
    portfolio/trade reads & writes via the non-superuser `budfox_app` role.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field

from bfc.agents.consensus import ConsensusEvaluator
from bfc.config import Settings, load_settings
from bfc.db import Database
from bfc.ops.alpaca import (
    AlpacaAccountRouter,
    AlpacaPaperBridge,
    delete_user_alpaca_slot,
    list_all_alpaca_user_handles,
    upsert_user_alpaca_slot,
)
from bfc.ops.alpaca_market_data import (
    fetch_live_equity_quotes,
    price_live_vertical_spread,
    probe_alpaca_market_data_entitlement,
    resolve_platform_market_data_credentials,
    sync_live_marks_and_monitor,
)
from bfc.ops.analytics import (
    compare_tickers,
    compute_portfolio_attribution,
    fetch_catalyst_invalidations,
    run_post_catalyst_invalidation,
)
from bfc.ops.backtest import run_strategy_backtest
from bfc.ops.copilot import ask_bud_copilot, list_copilot_history
from bfc.ops.email_digest import build_user_digest, send_digest_via_resend
from bfc.ops.ibkr import IBKRBridge, list_broker_orders, update_broker_settings
from bfc.ops.tradelab import compute_custom_strategy_payoff, execute_trade_lab_order, fetch_trade_lab_chain
from bfc.ops.watchlists_alerts import (
    add_watchlist_ticker,
    build_morning_briefing,
    create_watchlist,
    list_user_alerts,
    list_user_watchlists,
    mark_alerts_read,
    remove_watchlist_ticker,
    scan_and_generate_alerts,
)
from bfc.ops.model_portfolios import (
    close_model_position_manual,
    create_custom_model_portfolio,
    fetch_model_portfolio_detail,
    fetch_model_portfolios_overview,
    rebalance_all_model_portfolios,
    sync_all_models_to_master_alpaca,
    sync_open_model_positions_to_alpaca,
)
from bfc.ops.risk import compute_model_portfolio_risk, list_upcoming_catalysts
from bfc.ops.performance import (
    close_paper_trade,
    compute_desk_scorecard,
    compute_recommended_desk_weights,
    fetch_company_benchmarks,
    fetch_desk_dossier,
    fetch_desks_market_views,
    fetch_evidence_snapshot,
    fetch_integrity_scorecard,
    fetch_price_context_batch,
    fetch_user_paper_book,
)
from bfc.ops.scanner import (
    scan_elite_13f_flows,
    scan_insider_transactions,
    search_sec_filings,
)
from bfc.screener.tier1 import Tier1Screener
from bfc.web.auth import (
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    STATE_COOKIE_NAME,
    STATE_TTL_SECONDS,
    build_google_authorize_url,
    ensure_bootstrap_admin_invite,
    exchange_google_code,
    new_oauth_state,
    normalize_email,
    resolve_or_provision_invited_user,
    sign_token,
    verify_token,
)

log = logging.getLogger("bfc.web")
STATIC_DIR = Path(__file__).resolve().parent / "static"


class ProfileUpdateRequest(BaseModel):
    universe_packs: list[str] | None = None
    include_sectors: list[str] | None = None
    exclude_sectors: list[str] | None = None
    allowed_instruments: list[str] | None = None
    desk_weights: dict[str, float] | None = None
    min_consensus_score: float | None = Field(default=None, ge=0.0, le=1.0)
    min_desks_reporting: int | None = Field(default=None, ge=1, le=25)
    require_bear_critic: bool | None = None
    min_adv_usd: int | None = Field(default=None, ge=0)
    exclude_binary_days: int | None = None
    max_risk_per_trade_pct: float | None = Field(default=None, ge=0.1, le=10.0)
    telegram_chat_id: str | None = None
    sharing_default: Literal["private", "trusted_circle", "verified_club"] | None = None


class ApprovalDecisionRequest(BaseModel):
    decision: Literal["approved", "rejected"]
    note: str = ""
    route_to_ibkr: bool = False
    notional_usd: float = Field(default=5000.0, ge=250.0, le=250000.0)
    live_confirmed: bool = False


class BrokerSettingsUpdateRequest(BaseModel):
    max_order_usd: float | None = Field(default=None, ge=500.0, le=500000.0)
    max_daily_orders: int | None = Field(default=None, ge=1, le=200)
    auto_mirror_enabled: bool | None = None


class KillSwitchRequest(BaseModel):
    enabled: bool


class AlpacaSlotConnectRequest(BaseModel):
    slot: int = Field(ge=1, le=3)
    label: str = Field(default="", max_length=60)
    bound_model: str = Field(default="manual", max_length=40)
    api_key: str = Field(min_length=12, max_length=128)
    api_secret: str = Field(min_length=20, max_length=256)
    base_url: str = Field(default="https://paper-api.alpaca.markets", max_length=120)


class TradeLabPayoffRequest(BaseModel):
    spot_px: float = Field(gt=0)
    legs: list[dict[str, Any]]
    account_nav_usd: float = Field(default=100000.0, ge=1000.0)
    risk_pct: float = Field(default=2.0, ge=0.2, le=25.0)


class TradeLabExecuteRequest(BaseModel):
    ticker: str
    legs: list[dict[str, Any]]
    qty: int = Field(default=1, ge=1, le=200)
    limit_price: float | None = None
    slot_index: int = Field(default=1, ge=1, le=3)


class WatchlistCreateRequest(BaseModel):
    name: str = Field(min_length=2, max_length=60)
    description: str = ""
    color: str = "#f5c249"
    tickers: list[str] = Field(default_factory=list)


class WatchlistItemRequest(BaseModel):
    ticker: str
    note: str = ""


class BacktestRunRequest(BaseModel):
    days: int = Field(default=252, ge=90, le=730)
    universe_pack: str = "sp500"
    min_abs_score: float = Field(default=0.50, ge=0.35, le=0.90)
    direction_mode: Literal["long_short", "long_only", "short_only"] = "long_short"
    stop_loss_pct: float = Field(default=8.0, ge=2.0, le=30.0)
    take_profit_pct: float = Field(default=20.0, ge=5.0, le=100.0)
    max_hold_days: int = Field(default=35, ge=5, le=180)
    max_positions: int = Field(default=12, ge=2, le=30)
    position_size_pct: float = Field(default=8.0, ge=2.0, le=25.0)
    run_grid: bool = True


class CopilotAskRequest(BaseModel):
    question: str = Field(min_length=2, max_length=1200)
    handle: str = "bud"


class ModelPortfolioCreateRequest(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    tagline: str = ""
    style_badge: str = "Custom Model"
    starting_capital_usd: float = Field(default=100000.0, ge=1000.0, le=100000000.0)
    min_abs_score: float = Field(default=0.50, ge=0.20, le=0.95)
    min_desks_reporting: int = Field(default=10, ge=3, le=19)
    min_directional_pct: float = Field(default=0.58, ge=0.50, le=0.95)
    direction_mode: Literal["long_short", "long_only", "short_only"] = "long_short"
    instrument_mode: Literal["equity", "options_preferred"] = "equity"
    universe_packs: list[str] | None = None
    sector_filter: list[str] | None = None
    require_bear_critic: bool = True
    require_liquidity_ok: bool = True
    max_positions: int = Field(default=15, ge=2, le=40)
    position_size_pct: float = Field(default=6.5, ge=2.0, le=25.0)
    stop_loss_pct: float = Field(default=8.0, ge=2.0, le=30.0)
    take_profit_pct: float = Field(default=20.0, ge=5.0, le=100.0)
    max_hold_days: int = Field(default=45, ge=5, le=180)
    auto_exit_on_reversal: bool = True


class PortfolioPreferencesRequest(BaseModel):
    preset: str | None = None
    target_positions: int | None = None
    max_sector_pct: float | None = None
    max_single_pct: float | None = None
    min_cash_pct: float | None = None
    max_risk_per_trade_pct: float | None = None
    catalyst_guard_days: int | None = None
    min_consensus_buy: float | None = None
    instrument_pref: str | None = None
    cadence: str | None = None
    nav_usd: float | None = None
    auto_execute_enabled: bool | None = None


class TradeCreateRequest(BaseModel):
    handle: str = "bud"
    ticker: str
    structure_kind: Literal[
        "equity_long",
        "equity_short",
        "call_spread",
        "put_spread",
        "long_call",
        "long_put",
        "collar",
        "credit_play",
        "other",
    ]
    direction: Literal["bullish", "bearish", "neutral"] = "bullish"
    visibility: Literal["private", "trusted_circle", "verified_club"] = "private"
    pct_portfolio_wt: float = Field(ge=0.0, le=100.0, default=2.0)
    risk_r_budget: float = Field(ge=0.0, le=10.0, default=1.0)
    entry_px: float | None = None
    private_notional_usd: float | None = None
    thesis_note: str = ""


class InviteCreateRequest(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    role: Literal["admin", "member"] = "member"
    default_handle: str | None = Field(default=None, max_length=40)
    default_packs: list[str] = Field(default_factory=lambda: ["sp500", "nasdaq100", "dow30"])
    note: str = Field(default="", max_length=300)


def _fetch_company_research_status(db: Database, company_id: int) -> dict[str, Any]:
    """Returns current research freshness, as-of timestamps, and any active exploration progress."""
    with db.connection() as conn:
        v_row = conn.execute(
            """
            SELECT COUNT(*)::int AS fresh_desks,
                   MAX(as_of_ts) AS latest_fresh_ts,
                   MIN(as_of_ts) AS oldest_fresh_ts
            FROM v_latest_fresh_verdicts
            WHERE company_id = %s
            """,
            (company_id,),
        ).fetchone()
        latest_any = conn.execute(
            "SELECT MAX(as_of_ts) AS latest_any_ts FROM desk_verdicts WHERE company_id = %s",
            (company_id,),
        ).fetchone()
        exp = conn.execute(
            """
            SELECT e.id, e.status, e.trigger_source, e.created_at, e.updated_at,
                   COUNT(n.id) FILTER (WHERE n.kind = 'intent')::int AS total_intents,
                   COUNT(n.id) FILTER (WHERE n.kind = 'intent' AND n.state = 'done')::int AS done_intents,
                   COUNT(n.id) FILTER (WHERE n.kind = 'intent' AND n.state = 'running')::int AS running_intents,
                   COUNT(n.id) FILTER (WHERE n.kind = 'intent' AND n.state = 'open')::int AS open_intents,
                   COUNT(n.id) FILTER (WHERE n.kind = 'intent' AND n.state = 'blocked')::int AS blocked_intents
            FROM explorations e
            LEFT JOIN exploration_nodes n ON n.exploration_id = e.id
            WHERE e.company_id = %s
            GROUP BY e.id
            ORDER BY (e.status IN ('open', 'running')) DESC, e.created_at DESC
            LIMIT 1
            """,
            (company_id,),
        ).fetchone()

    fresh_cnt = int(v_row["fresh_desks"] or 0) if v_row else 0
    latest_ts = (v_row["latest_fresh_ts"] if v_row and v_row["latest_fresh_ts"] else None) or (
        latest_any["latest_any_ts"] if latest_any else None
    )
    oldest_ts = v_row["oldest_fresh_ts"] if v_row else None

    active_exp: dict[str, Any] | None = None
    state = "fresh" if fresh_cnt > 0 else "stale"
    if exp:
        active_exp = {
            "id": int(exp["id"]),
            "status": str(exp["status"]),
            "trigger_source": exp["trigger_source"],
            "created_at": exp["created_at"].isoformat() if exp.get("created_at") else None,
            "updated_at": exp["updated_at"].isoformat() if exp.get("updated_at") else None,
            "total_intents": int(exp["total_intents"] or 0),
            "done_intents": int(exp["done_intents"] or 0),
            "running_intents": int(exp["running_intents"] or 0),
            "open_intents": int(exp["open_intents"] or 0),
            "blocked_intents": int(exp["blocked_intents"] or 0),
        }
        if exp["status"] in ("open", "running"):
            if active_exp["total_intents"] > 0:
                state = "running"
            else:
                state = "queued"

    return {
        "state": state,
        "fresh_desks_count": fresh_cnt,
        "latest_verdict_at": latest_ts.isoformat() if latest_ts else None,
        "oldest_verdict_at": oldest_ts.isoformat() if oldest_ts else None,
        "latest_exploration": active_exp,
    }


def create_app(
    settings: Settings | None = None,
    admin_db: Database | None = None,
    app_db: Database | None = None,
) -> FastAPI:
    cfg = settings or load_settings()
    web_token = os.environ.get("BFC_WEB_TOKEN", "").strip()
    google_oauth_enabled = bool(cfg.google_client_id and cfg.google_client_secret)
    session_secret = (
        cfg.session_secret
        or hashlib.sha256(f"{cfg.google_client_secret}:{cfg.postgres_password}:bfc".encode()).hexdigest()
    )

    app = FastAPI(title="Bud Fox Capital Terminal", version="0.2.0")
    state: dict[str, Any] = {"admin_db": admin_db, "app_db": app_db}

    def get_admin_db() -> Database:
        if state["admin_db"] is None:
            state["admin_db"] = Database.from_settings(cfg, use_app_role=False)
        return state["admin_db"]

    def get_app_db() -> Database:
        if state["app_db"] is None:
            state["app_db"] = Database.from_settings(cfg, use_app_role=True)
        return state["app_db"]

    def _public_base_url(request: Request) -> str:
        if cfg.public_base_url:
            return cfg.public_base_url.rstrip("/")
        proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "http"
        host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
        return f"{proto}://{host}"

    def _resolve_session_user(request: Request) -> dict[str, Any] | None:
        raw_cookie = request.cookies.get(SESSION_COOKIE_NAME)
        if not raw_cookie:
            return None
        claims = verify_token(raw_cookie, session_secret)
        if not claims or not claims.get("uid"):
            return None
        db = get_admin_db()
        with db.connection() as conn:
            row = conn.execute(
                """
                SELECT id, handle, display_name, email, role, avatar_url, is_active
                FROM users WHERE id = %s
                """,
                (claims["uid"],),
            ).fetchone()
        if not row or not row["is_active"]:
            return None
        return dict(row)

    public_showcase_enabled = os.environ.get("BFC_PUBLIC_SHOWCASE", "true").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )

    def require_user(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        # 1. Optional Bearer token bypass for automation / CLI scripts
        if web_token and authorization == f"Bearer {web_token}":
            return {
                "id": None,
                "handle": "bud",
                "display_name": "API Operator",
                "email": None,
                "role": "admin",
                "avatar_url": None,
                "auth_via": "token",
                "is_public_viewer": False,
            }

        # 2. Google OAuth session cookie (enforced whenever Google OAuth is configured)
        if google_oauth_enabled:
            user = _resolve_session_user(request)
            if not user:
                raise HTTPException(status_code=401, detail="Sign in with an invited Google account")
            user["auth_via"] = "google"
            user["is_public_viewer"] = False
            return user

        # 3. Bearer-only mode (when BFC_WEB_TOKEN is set without Google OAuth)
        if web_token:
            raise HTTPException(status_code=401, detail="Invalid or missing Bearer token")

        # 4. Local/tunnel mode (neither Google OAuth nor Bearer token configured)
        return {
            "id": None,
            "handle": "bud",
            "display_name": "Bud (Local)",
            "email": None,
            "role": "admin",
            "avatar_url": None,
            "auth_via": "local_dev",
            "is_public_viewer": False,
        }

    def allow_public_read(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Allows anonymous read-only access to public research & model portfolios when BFC_PUBLIC_SHOWCASE=true.

        Mutations, private user books, broker controls, and licensed live SIP/transcript feeds ALWAYS use require_user/require_admin.
        """
        if web_token and authorization == f"Bearer {web_token}":
            return {
                "id": None,
                "handle": "bud",
                "display_name": "API Operator",
                "email": None,
                "role": "admin",
                "avatar_url": None,
                "auth_via": "token",
                "is_public_viewer": False,
            }
        if google_oauth_enabled:
            user = _resolve_session_user(request)
            if user:
                user["auth_via"] = "google"
                user["is_public_viewer"] = False
                return user
            if public_showcase_enabled:
                return {
                    "id": None,
                    "handle": "bud",
                    "display_name": "Public Showcase",
                    "email": None,
                    "role": "viewer",
                    "avatar_url": None,
                    "auth_via": "public_showcase",
                    "is_public_viewer": True,
                }
            raise HTTPException(status_code=401, detail="Sign in with an invited Google account")
        return require_user(request, authorization)

    def require_admin(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        if user.get("role") != "admin":
            raise HTTPException(status_code=403, detail="Admin privileges required")
        return user

    def ensure_handle_access(user: dict[str, Any], handle: str) -> str:
        if user.get("is_public_viewer"):
            return "bud"
        if user.get("role") != "admin" and handle != user.get("handle"):
            raise HTTPException(status_code=403, detail="You may only access your own profile")
        return handle

    @app.on_event("startup")
    def _startup() -> None:
        if cfg.bootstrap_admin_email:
            try:
                ensure_bootstrap_admin_invite(get_admin_db(), cfg.bootstrap_admin_email)
            except Exception:
                log.warning("Could not seed BFC_ADMIN_EMAIL on startup (migration may not be applied yet).")

    @app.on_event("shutdown")
    def _shutdown() -> None:
        for k in ("admin_db", "app_db"):
            if state[k] is not None:
                state[k].close()
                state[k] = None

    @app.get("/", include_in_schema=False)
    def serve_index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    _ALLOWED_BRAND_ASSETS = {
        "budfox-mark.png",
        "budfox-icon-512.png",
        "budfox-logo-full.png",
        "apple-touch-icon.png",
        "favicon-64.png",
        "favicon-32.png",
    }

    @app.get("/brand/{asset_name}", include_in_schema=False)
    def serve_brand_asset(asset_name: str) -> FileResponse:
        if asset_name not in _ALLOWED_BRAND_ASSETS:
            raise HTTPException(status_code=404, detail="Brand asset not found")
        asset_path = STATIC_DIR / "brand" / asset_name
        if not asset_path.exists():
            raise HTTPException(status_code=404, detail="Brand asset missing")
        return FileResponse(
            asset_path,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/favicon.ico", include_in_schema=False)
    def serve_favicon() -> FileResponse:
        fav = STATIC_DIR / "brand" / "favicon-32.png"
        if not fav.exists():
            raise HTTPException(status_code=404, detail="Favicon not found")
        return FileResponse(
            fav,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    # -------------------------------------------------------------------------
    # Google OAuth 2.0 + Invite-Only Auth Routes
    # -------------------------------------------------------------------------
    @app.get("/auth/login", include_in_schema=False)
    def auth_login(request: Request) -> RedirectResponse:
        if not google_oauth_enabled:
            return RedirectResponse(url="/?auth_error=oauth_not_configured", status_code=302)
        base = _public_base_url(request)
        redirect_uri = f"{base}/auth/callback"
        oauth_state = new_oauth_state()
        signed_state = sign_token({"s": oauth_state}, session_secret, ttl_sec=STATE_TTL_SECONDS)
        url = build_google_authorize_url(cfg.google_client_id, redirect_uri, oauth_state)
        resp = RedirectResponse(url=url, status_code=302)
        resp.set_cookie(
            key=STATE_COOKIE_NAME,
            value=signed_state,
            max_age=STATE_TTL_SECONDS,
            httponly=True,
            secure=base.startswith("https://"),
            samesite="lax",
            path="/",
        )
        return resp

    @app.get("/auth/callback", include_in_schema=False)
    def auth_callback(
        request: Request,
        code: str | None = None,
        state: str | None = None,
        error: str | None = None,
    ) -> RedirectResponse:
        if error or not code or not state:
            return RedirectResponse(url="/?auth_error=google_cancelled", status_code=302)
        if not google_oauth_enabled:
            return RedirectResponse(url="/?auth_error=oauth_not_configured", status_code=302)

        cookie_state = request.cookies.get(STATE_COOKIE_NAME, "")
        verified = verify_token(cookie_state, session_secret)
        if not verified or verified.get("s") != state:
            return RedirectResponse(url="/?auth_error=invalid_state", status_code=302)

        base = _public_base_url(request)
        redirect_uri = f"{base}/auth/callback"
        try:
            info = exchange_google_code(
                client_id=cfg.google_client_id,
                client_secret=cfg.google_client_secret,
                code=code,
                redirect_uri=redirect_uri,
            )
        except Exception as exc:
            log.warning("Google OAuth exchange failed: %s", exc)
            return RedirectResponse(url="/?auth_error=google_exchange_failed", status_code=302)

        user = resolve_or_provision_invited_user(
            get_admin_db(),
            email=info["email"],
            google_sub=info["sub"],
            display_name=info.get("name") or info["email"].split("@", 1)[0],
            avatar_url=info.get("picture"),
        )
        if not user:
            log.warning("Blocked non-invited login attempt for email=%s", info.get("email"))
            resp = RedirectResponse(url="/?auth_error=not_invited", status_code=302)
            resp.delete_cookie(STATE_COOKIE_NAME, path="/")
            return resp

        session_tok = sign_token(
            {"uid": str(user["id"]), "handle": user["handle"], "role": user["role"]},
            session_secret,
            ttl_sec=SESSION_TTL_SECONDS,
        )
        resp = RedirectResponse(url="/", status_code=302)
        resp.delete_cookie(STATE_COOKIE_NAME, path="/")
        resp.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=session_tok,
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            secure=base.startswith("https://"),
            samesite="lax",
            path="/",
        )
        return resp

    @app.post("/auth/logout")
    def auth_logout(response: Response) -> dict[str, Any]:
        response.delete_cookie(SESSION_COOKIE_NAME, path="/")
        return {"ok": True}

    @app.get("/api/me")
    def api_me(request: Request, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        if google_oauth_enabled:
            if web_token and authorization == f"Bearer {web_token}":
                return {
                    "authenticated": True,
                    "auth_mode": "google",
                    "invite_only": True,
                    "user": {"handle": "bud", "display_name": "API Operator", "role": "admin"},
                }
            user = _resolve_session_user(request)
            if not user:
                return {
                    "authenticated": False,
                    "public_showcase": public_showcase_enabled,
                    "auth_mode": "google",
                    "invite_only": True,
                    "google_enabled": True,
                    "user": (
                        {
                            "handle": "bud",
                            "display_name": "Public Showcase",
                            "role": "viewer",
                            "is_public_viewer": True,
                        }
                        if public_showcase_enabled
                        else None
                    ),
                }
            return {
                "authenticated": True,
                "public_showcase": public_showcase_enabled,
                "auth_mode": "google",
                "invite_only": True,
                "google_enabled": True,
                "user": {
                    "id": str(user["id"]),
                    "handle": user["handle"],
                    "display_name": user["display_name"],
                    "email": user["email"],
                    "role": user["role"],
                    "avatar_url": user.get("avatar_url"),
                    "is_public_viewer": False,
                },
            }

        if web_token:
            authed = authorization == f"Bearer {web_token}"
            return {
                "authenticated": authed,
                "auth_mode": "token",
                "invite_only": True,
                "google_enabled": False,
                "user": {"handle": "bud", "display_name": "Operator", "role": "admin"} if authed else None,
            }

        return {
            "authenticated": True,
            "auth_mode": "local_dev",
            "invite_only": True,
            "google_enabled": False,
            "user": {"handle": "bud", "display_name": "Bud (Local)", "role": "admin"},
        }

    # -------------------------------------------------------------------------
    # Admin Invite-Only Allowlist API
    # -------------------------------------------------------------------------
    @app.get("/api/admin/invites")
    def list_invites(_admin: dict[str, Any] = Depends(require_admin)) -> list[dict[str, Any]]:
        db = get_admin_db()
        with db.connection() as conn:
            rows = conn.execute(
                """
                SELECT i.email, i.role, i.default_handle, i.default_packs, i.note,
                       i.created_at, i.accepted_at,
                       u.handle AS linked_handle, u.display_name AS linked_name, u.last_login_at
                FROM invited_emails i
                LEFT JOIN users u ON lower(u.email) = i.email
                ORDER BY i.created_at DESC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    @app.post("/api/admin/invites")
    def add_invite(body: InviteCreateRequest, admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        email = normalize_email(body.email)
        if "@" not in email or "." not in email.split("@", 1)[-1]:
            raise HTTPException(status_code=400, detail="Enter a valid email address")
        default_handle = (body.default_handle or "").strip().lower() or None
        packs = body.default_packs or ["sp500", "nasdaq100", "dow30"]
        db = get_admin_db()
        with db.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO invited_emails (email, role, default_handle, default_packs, invited_by, note)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (email) DO UPDATE
                SET role = EXCLUDED.role,
                    default_handle = EXCLUDED.default_handle,
                    default_packs = EXCLUDED.default_packs,
                    note = EXCLUDED.note
                RETURNING email, role, default_handle, default_packs, note, created_at, accepted_at
                """,
                (email, body.role, default_handle, packs, admin.get("id"), body.note.strip()),
            ).fetchone()
            conn.commit()
        return dict(row or {})

    @app.delete("/api/admin/invites/{email:path}")
    def remove_invite(email: str, _admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        norm = normalize_email(email)
        db = get_admin_db()
        with db.connection() as conn:
            res = conn.execute("DELETE FROM invited_emails WHERE email = %s RETURNING email", (norm,)).fetchone()
            conn.commit()
        if not res:
            raise HTTPException(status_code=404, detail=f"Invite '{norm}' not found")
        return {"deleted": norm}

    # -------------------------------------------------------------------------
    # Health & Core Multi-User Terminal API
    # -------------------------------------------------------------------------
    @app.get("/api/health")
    def health() -> dict[str, Any]:
        from bfc.ops.alpaca_market_data import is_us_market_open_window

        db = get_admin_db()
        with db.connection() as conn:
            stats = conn.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM companies WHERE is_active) AS companies,
                    (SELECT COUNT(*) FROM desk_registry WHERE enabled) AS desks,
                    (SELECT COUNT(*) FROM corporate_events) AS events,
                    (SELECT COUNT(*) FROM evidence_snapshots) AS snapshots,
                    (SELECT COUNT(*) FROM explorations WHERE status IN ('open','running')) AS active_explorations,
                    (SELECT COUNT(*) FROM trade_approvals WHERE decision = 'pending') AS pending_approvals
                """
            ).fetchone()
            px_meta = conn.execute(
                """
                SELECT
                    (SELECT b.ts::date FROM market_bars_1m b JOIN companies c ON c.id = b.company_id
                     WHERE c.ticker = 'SPY' ORDER BY b.ts DESC LIMIT 1) AS latest_bar_date,
                    (SELECT b.close::float8 FROM market_bars_1m b JOIN companies c ON c.id = b.company_id
                     WHERE c.ticker = 'SPY' ORDER BY b.ts DESC LIMIT 1) AS spy_close,
                    GREATEST(
                        (SELECT MAX(updated_at) FROM model_portfolio_positions),
                        (SELECT MAX(finished_at) FROM job_runs
                         WHERE status = 'ok' AND job_name IN ('daily-close', 'monitor-intraday', 'sync-live-prices')),
                        (SELECT MAX(ts) FROM market_bars_1h)
                    ) AS last_live_sip_at
                """
            ).fetchone()
        return {
            "status": "ok",
            "auth_required": bool(google_oauth_enabled or web_token),
            "google_oauth_configured": google_oauth_enabled,
            "invite_only": True,
            "llm_configured": bool(
                cfg.openrouter_api_key or cfg.gemini_api_key
            ),
            "fmp_configured": bool(cfg.fmp_api_key),
            "massive_options_configured": bool(cfg.massive_api_key),
            "fred_configured": bool(cfg.fred_api_key),
            "resend_configured": bool(cfg.resend_api_key),
            "alpaca_paper_configured": bool(cfg.alpaca_api_key and cfg.alpaca_api_secret),
            "live_prices": {
                "market_open": is_us_market_open_window(),
                "latest_bar_date": str(px_meta["latest_bar_date"]) if (px_meta and px_meta["latest_bar_date"]) else None,
                "spy_close": px_meta["spy_close"] if px_meta else None,
                "last_live_sip_at": px_meta["last_live_sip_at"].isoformat() if (px_meta and px_meta["last_live_sip_at"]) else None,
            },
            "stats": dict(stats or {}),
        }

    @app.get("/api/users")
    def list_users(user: dict[str, Any] = Depends(require_user)) -> list[dict[str, Any]]:
        db = get_admin_db()
        with db.connection() as conn:
            if user.get("role") == "admin":
                rows = conn.execute(
                    "SELECT id, handle, display_name, role, created_at FROM users WHERE is_active ORDER BY created_at ASC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, handle, display_name, role, created_at FROM users WHERE handle = %s AND is_active",
                    (user["handle"],),
                ).fetchall()
        return [dict(r) for r in rows]

    @app.get("/api/desks")
    def list_desks(_user: dict[str, Any] = Depends(allow_public_read)) -> list[dict[str, Any]]:
        db = get_admin_db()
        with db.connection() as conn:
            rows = conn.execute(
                """
                SELECT code, name, category, sector_filter, model_tier, default_weight, default_ttl_hrs, is_mandatory, enabled
                FROM desk_registry
                ORDER BY category, code
                """
            ).fetchall()
        return [dict(r) for r in rows]

    @app.get("/api/users/{handle}/profile")
    def get_profile(handle: str, user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        ensure_handle_access(user, handle)
        db = get_admin_db()
        with db.connection() as conn:
            row = conn.execute(
                """
                SELECT u.id AS user_id, u.handle, u.display_name,
                       up.universe_packs, up.include_sectors, up.exclude_sectors,
                       up.allowed_instruments, up.desk_weights, up.min_consensus_score,
                       up.min_desks_reporting, up.require_bear_critic, up.min_adv_usd,
                       up.exclude_binary_days, up.max_risk_per_trade_pct,
                       up.telegram_chat_id, up.sharing_default
                FROM users u
                JOIN user_profiles up ON up.user_id = u.id
                WHERE u.handle = %s
                """,
                (handle,),
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=f"User '{handle}' not found")
        return dict(row)

    @app.put("/api/users/{handle}/profile")
    def update_profile(
        handle: str,
        body: ProfileUpdateRequest,
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        ensure_handle_access(user, handle)
        admin = get_admin_db()
        with admin.connection() as conn:
            u = conn.execute("SELECT id FROM users WHERE handle = %s", (handle,)).fetchone()
        if not u:
            raise HTTPException(status_code=404, detail=f"User '{handle}' not found")
        user_id = u["id"]

        updates = body.model_dump(exclude_unset=True)
        if not updates:
            return get_profile(handle, user)

        set_clauses: list[str] = []
        params: list[Any] = []
        for col, val in updates.items():
            if col == "desk_weights":
                set_clauses.append(f"{col} = %s::jsonb")
                params.append(json.dumps(val))
            else:
                set_clauses.append(f"{col} = %s")
                params.append(val)
        params.append(user_id)

        app_db_inst = get_app_db()
        with app_db_inst.user_rls_transaction(user_id) as conn:
            conn.execute(f"UPDATE user_profiles SET {', '.join(set_clauses)} WHERE user_id = %s", params)

        return get_profile(handle, user)

    @app.get("/api/consensus")
    def get_consensus(
        handle: str = Query(default="bud"),
        limit: int = Query(default=40, le=200),
        contrarian: bool = Query(default=False),
        user: dict[str, Any] = Depends(allow_public_read),
    ) -> list[dict[str, Any]]:
        from bfc.ops.credit_context import classify_quality_washout

        target_handle = ensure_handle_access(user, handle)
        db = get_admin_db()
        with db.connection() as conn:
            rows = conn.execute(
                """
                WITH daily_bars AS (
                    SELECT company_id, ts::date AS d,
                           (ARRAY_AGG(close ORDER BY ts DESC))[1]::float8 AS close_px
                    FROM market_bars_1m
                    WHERE ts >= NOW() - INTERVAL '140 days'
                    GROUP BY company_id, ts::date
                ),
                ranked AS (
                    SELECT company_id, close_px,
                           ROW_NUMBER() OVER (PARTITION BY company_id ORDER BY d DESC) AS rn
                    FROM daily_bars
                ),
                px_stats AS (
                    SELECT company_id,
                           MAX(close_px) FILTER (WHERE rn = 1) AS last_px,
                           AVG(close_px) FILTER (WHERE rn <= 50) AS sma50,
                           MAX(close_px) FILTER (WHERE rn <= 65) AS hi_65d
                    FROM ranked
                    WHERE rn <= 65
                    GROUP BY company_id
                ),
                ins AS (
                    SELECT company_id,
                           COUNT(DISTINCT insider_name)::int AS ins_cnt,
                           SUM(dollar_value_usd)::float8 AS ins_usd
                    FROM insider_transactions
                    WHERE tx_code = 'P'
                      AND COALESCE(is_10b5_1, FALSE) = FALSE
                      AND dollar_value_usd >= 50000
                      AND transaction_date >= CURRENT_DATE - INTERVAL '120 days'
                    GROUP BY company_id
                )
                SELECT s.ticker, s.name, s.sector, s.desks_reporting, s.bullish_desks, s.bearish_desks,
                       s.consensus_score, s.all_liquidity_ok, s.has_bear_critic, s.bear_critic_stance,
                       s.qualifies_for_structuring, s.latest_verdict_ts,
                       c.is_etf,
                       CASE WHEN p.last_px IS NOT NULL AND p.sma50 IS NOT NULL AND p.sma50 > 0
                            THEN ROUND((((p.last_px / p.sma50) - 1) * 100)::numeric, 1)::float8
                            ELSE NULL END AS pct_vs_50d,
                       CASE WHEN p.last_px IS NOT NULL AND p.hi_65d IS NOT NULL AND p.hi_65d > 0
                            THEN ROUND((((p.last_px / p.hi_65d) - 1) * 100)::numeric, 1)::float8
                            ELSE NULL END AS dd_65d,
                       rp.refi_risk_score::float8 AS refi_risk_score,
                       rp.refi_tier,
                       rp.ttm_fcf_usd::float8 AS ttm_fcf_usd,
                       COALESCE(ins.ins_cnt, 0) AS insider_buy_cnt,
                       COALESCE(ins.ins_usd, 0)::float8 AS insider_buy_usd
                FROM v_user_consensus_signals s
                JOIN users u ON u.id = s.user_id
                LEFT JOIN companies c ON c.ticker = s.ticker AND c.is_active = TRUE
                LEFT JOIN px_stats p ON p.company_id = c.id
                LEFT JOIN company_refi_profiles rp ON rp.company_id = c.id
                LEFT JOIN ins ON ins.company_id = c.id
                WHERE u.handle = %s
                ORDER BY s.qualifies_for_structuring DESC, ABS(s.consensus_score) DESC
                """,
                (target_handle,),
            ).fetchall()

        enriched: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            is_etf = bool(item.pop("is_etf", False))
            if is_etf:
                w = {
                    "is_quality_washout": False,
                    "pct_vs_50d": item.get("pct_vs_50d"),
                    "dd_65d": item.get("dd_65d"),
                    "refi_risk_score": item.get("refi_risk_score"),
                    "refi_tier": item.get("refi_tier"),
                    "ttm_fcf_usd": item.get("ttm_fcf_usd"),
                    "insider_buy_cnt": int(item.get("insider_buy_cnt") or 0),
                    "insider_buy_usd": float(item.get("insider_buy_usd") or 0.0),
                    "washout_summary": None,
                }
            else:
                w = classify_quality_washout(
                    pct_vs_50d=item.get("pct_vs_50d"),
                    dd_65d=item.get("dd_65d"),
                    refi_risk_score=item.get("refi_risk_score"),
                    refi_tier=item.get("refi_tier"),
                    ttm_fcf_usd=item.get("ttm_fcf_usd"),
                    bear_critic_stance=item.get("bear_critic_stance"),
                    insider_buy_cnt=int(item.get("insider_buy_cnt") or 0),
                    insider_buy_usd=float(item.get("insider_buy_usd") or 0.0),
                )
            item.update(w)
            enriched.append(item)

        if contrarian:
            washouts = [x for x in enriched if x.get("is_quality_washout")]
            washouts.sort(
                key=lambda x: (
                    float(x.get("pct_vs_50d") if x.get("pct_vs_50d") is not None else 0.0),
                    float(x.get("dd_65d") if x.get("dd_65d") is not None else 0.0),
                )
            )
            return washouts[:limit]

        return enriched[:limit]

    @app.get("/api/search/tickers")
    def search_tickers(_user: dict[str, Any] = Depends(allow_public_read)) -> list[dict[str, Any]]:
        """Lightweight full-universe ticker directory (~695 rows) for instant top-bar autocomplete."""
        db = get_admin_db()
        with db.connection() as conn:
            rows = conn.execute(
                """
                WITH vc AS (
                    SELECT company_id, count(*) AS fresh_verdicts
                    FROM v_latest_fresh_verdicts
                    GROUP BY company_id
                )
                SELECT c.ticker, c.name, COALESCE(c.sector, 'Unknown') AS sector,
                       c.is_etf, COALESCE(vc.fresh_verdicts, 0) AS fresh_verdicts
                FROM companies c
                LEFT JOIN vc ON vc.company_id = c.id
                WHERE c.is_active = true
                ORDER BY COALESCE(vc.fresh_verdicts, 0) DESC, c.ticker ASC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    @app.get("/api/companies")
    def list_companies(
        pack: str | None = None,
        sector: str | None = None,
        q: str | None = None,
        limit: int = Query(default=100, le=500),
        _user: dict[str, Any] = Depends(allow_public_read),
    ) -> list[dict[str, Any]]:
        db = get_admin_db()
        clauses = ["c.is_active = true"]
        params: list[Any] = []
        join_pack = ""
        if pack:
            join_pack = "JOIN universe_pack_members pm ON pm.company_id = c.id AND pm.pack_code = %s"
            params.append(pack)
        if sector:
            clauses.append("c.sector = %s")
            params.append(sector)
        if q:
            clauses.append("(c.ticker ILIKE %s OR c.name ILIKE %s)")
            like = f"%{q.strip()}%"
            params.extend([like, like])
        params.append(limit)

        with db.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT c.id, c.ticker, c.name, c.sector, c.industry, c.cik,
                       c.is_etf, c.is_clinical_stage, c.adv_usd_20d,
                       (SELECT COUNT(*) FROM corporate_events ev WHERE ev.company_id = c.id) AS event_count,
                       (SELECT COUNT(*) FROM v_latest_fresh_verdicts fv WHERE fv.company_id = c.id) AS fresh_verdicts
                FROM companies c
                {join_pack}
                WHERE {' AND '.join(clauses)}
                ORDER BY fresh_verdicts DESC, event_count DESC, c.ticker ASC
                LIMIT %s
                """,
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    @app.get("/api/companies/{ticker}")
    def company_detail(ticker: str, _user: dict[str, Any] = Depends(allow_public_read)) -> dict[str, Any]:
        db = get_admin_db()
        sym = ticker.strip().upper()
        with db.connection() as conn:
            comp = conn.execute("SELECT * FROM companies WHERE ticker = %s", (sym,)).fetchone()
            if not comp:
                raise HTTPException(status_code=404, detail=f"Ticker '{sym}' not found")
            cid = comp["id"]
            verdicts = conn.execute(
                """
                SELECT fv.*, dr.name AS desk_name, dr.category, n.verified_provenance,
                       COALESCE(n.payload -> 'evidence_quotes', '[]'::jsonb) AS evidence_quotes,
                       COALESCE(n.payload ->> 'provenance_reason', '') AS provenance_reason,
                       es.source_vendor AS snapshot_vendor,
                       es.snapshot_kind,
                       es.sha256 AS snapshot_sha256,
                       al.tool_name AS model_used,
                       al.tool_output_sha256 AS response_sha256,
                       b0.close::float8 AS entry_close,
                       b_now.close::float8 AS latest_close,
                       CASE
                           WHEN b0.close > 0 AND b_now.close > 0 AND b_now.ts > b0.ts AND fv.stance <> 0 THEN
                               ROUND((((b_now.close / b0.close) - 1.0) * 100.0 *
                                      CASE WHEN fv.stance > 0 THEN 1.0 ELSE -1.0 END)::NUMERIC, 2)::float8
                           ELSE NULL
                       END AS dir_ret_pct
                FROM v_latest_fresh_verdicts fv
                JOIN desk_registry dr ON dr.code = fv.desk_code
                JOIN exploration_nodes n ON n.id = fv.node_id
                LEFT JOIN evidence_snapshots es ON es.id = fv.evidence_snapshot_id
                LEFT JOIN LATERAL (
                    SELECT tool_name, tool_output_sha256
                    FROM activity_log
                    WHERE exploration_id = fv.exploration_id
                      AND desk_code = fv.desk_code
                      AND kind = 'model_turn'
                    ORDER BY id DESC LIMIT 1
                ) al ON true
                LEFT JOIN LATERAL (
                    SELECT ts, close FROM market_bars_1m
                    WHERE company_id = fv.company_id AND ts <= fv.as_of_ts
                    ORDER BY ts DESC LIMIT 1
                ) b0 ON true
                LEFT JOIN LATERAL (
                    SELECT ts, close FROM market_bars_1m
                    WHERE company_id = fv.company_id
                    ORDER BY ts DESC LIMIT 1
                ) b_now ON true
                WHERE fv.company_id = %s
                ORDER BY dr.category, fv.desk_code
                """,
                (cid,),
            ).fetchall()
            events = conn.execute(
                """
                SELECT id, event_type, title, event_date, is_binary, external_id, payload
                FROM corporate_events
                WHERE company_id = %s
                ORDER BY event_date ASC NULLS LAST
                LIMIT 30
                """,
                (cid,),
            ).fetchall()
            snapshots = conn.execute(
                """
                SELECT id, source_vendor, snapshot_kind, as_of_ts, sha256, payload
                FROM evidence_snapshots
                WHERE company_id = %s
                ORDER BY as_of_ts DESC
                LIMIT 10
                """,
                (cid,),
            ).fetchall()
            packs = [
                r["pack_code"]
                for r in conn.execute(
                    "SELECT pack_code FROM universe_pack_members WHERE company_id = %s ORDER BY 1",
                    (cid,),
                ).fetchall()
            ]
            # Live weighted consensus summary for this company
            con_row = conn.execute(
                """
                WITH w AS (
                    SELECT fv.desk_code, fv.stance, fv.confidence::float8 AS conf,
                           fv.liquidity_ok, dr.default_weight::float8 AS wt,
                           CASE WHEN fv.stance = 0 AND fv.confidence < 0.35 THEN 0.0
                                ELSE fv.confidence::float8 * dr.default_weight::float8
                           END AS eff_w
                    FROM v_latest_fresh_verdicts fv
                    JOIN desk_registry dr ON dr.code = fv.desk_code
                    WHERE fv.company_id = %s AND dr.enabled AND dr.category <> 'structuring'
                )
                SELECT COUNT(*) AS desks_reporting,
                       COUNT(*) FILTER (WHERE stance > 0) AS bullish_desks,
                       COUNT(*) FILTER (WHERE stance < 0) AS bearish_desks,
                       COUNT(*) FILTER (WHERE stance = 0) AS neutral_desks,
                       BOOL_OR(desk_code = 'bear_critic') AS has_bear_critic,
                       MAX(stance) FILTER (WHERE desk_code = 'bear_critic') AS bear_critic_stance,
                       COALESCE(BOOL_AND(liquidity_ok), true) AS all_liquidity_ok,
                       ROUND(COALESCE(SUM((stance::float8 / 2.0) * conf * wt) / NULLIF(SUM(eff_w), 0.0), 0.0)::NUMERIC, 4)::float8 AS consensus_score
                FROM w
                """,
                (cid,),
            ).fetchone()
            # Latest enrichment / valuation / short-interest / news / crypto-intel snapshot
            enr_row = conn.execute(
                """
                SELECT payload, as_of_ts FROM evidence_snapshots
                WHERE company_id = %s
                  AND snapshot_kind IN ('fundamentals_short_news','crypto_market_intel','enrichment_free','fundamentals_quote','enrichment')
                ORDER BY as_of_ts DESC LIMIT 1
                """,
                (cid,),
            ).fetchone()
            # Any open/recent automated Model Portfolio positions in this ticker
            model_pos_rows = conn.execute(
                """
                SELECT p.id, mp.code AS model_code, mp.name AS model_name, mp.style_badge,
                       p.direction, p.structure_kind, p.structure_spec,
                       p.entry_px::float8 AS entry_px, p.mark_px::float8 AS mark_px,
                       p.stop_px::float8 AS stop_px, p.target_px::float8 AS target_px,
                       p.allocated_usd::float8 AS allocated_usd,
                       p.unrealized_pct::float8 AS unrealized_pct,
                       p.realized_pct::float8 AS realized_pct,
                       p.r_multiple::float8 AS r_multiple,
                       p.status, p.exit_reason, p.opened_at
                FROM model_portfolio_positions p
                JOIN model_portfolios mp ON mp.id = p.portfolio_id
                WHERE p.company_id = %s
                ORDER BY (p.status = 'open') DESC, p.opened_at DESC
                LIMIT 10
                """,
                (cid,),
            ).fetchall()
        raw_enr = dict(enr_row["payload"]) if (enr_row and isinstance(enr_row["payload"], dict)) else {}
        enrichment: dict[str, Any] = {}
        if isinstance(raw_enr.get("fundamentals_and_estimates"), dict):
            enrichment.update(raw_enr["fundamentals_and_estimates"])
        if isinstance(raw_enr.get("short_interest"), dict):
            enrichment.update(raw_enr["short_interest"])
        # Flatten native crypto intelligence metrics so Stock Command View renders them as crisp chips
        if isinstance(raw_enr.get("tokenomics"), dict):
            enrichment.update(raw_enr["tokenomics"])
        if isinstance(raw_enr.get("perps_funding"), dict):
            pf = raw_enr["perps_funding"]
            enrichment["funding_ann_pct"] = pf.get("funding_ann_pct")
            enrichment["open_interest_usd"] = pf.get("open_interest_usd")
            enrichment["day_perp_vol_usd"] = pf.get("day_perp_vol_usd")
            enrichment["basis_bps"] = pf.get("basis_bps")
        if isinstance(raw_enr.get("onchain_tvl"), dict):
            oc = raw_enr["onchain_tvl"]
            if oc.get("chain_tvl_usd") is not None:
                enrichment["chain_tvl_usd"] = oc.get("chain_tvl_usd")
            if oc.get("mcap_to_tvl_ratio") is not None:
                enrichment["mcap_to_tvl_ratio"] = oc.get("mcap_to_tvl_ratio")
            st = oc.get("global_stablecoin_m2") or {}
            if st.get("stablecoin_m2_usd") is not None:
                enrichment["stablecoin_m2_usd"] = st.get("stablecoin_m2_usd")
        if isinstance(raw_enr.get("deribit_options"), dict):
            db_opt = raw_enr["deribit_options"]
            if db_opt.get("avg_atm_call_iv_pct") is not None:
                enrichment["deribit_call_iv_pct"] = db_opt.get("avg_atm_call_iv_pct")
            if db_opt.get("put_call_oi_ratio") is not None:
                enrichment["deribit_pc_ratio"] = db_opt.get("put_call_oi_ratio")
        if not enrichment:
            enrichment = {k: v for k, v in raw_enr.items() if not isinstance(v, (dict, list))}
        raw_news = raw_enr.get("recent_news") or raw_enr.get("headlines") or []
        news_items = raw_news[:12] if isinstance(raw_news, list) else []
        pctx = fetch_price_context_batch(db, [cid]).get(cid)

        # Institutional Alpha Intel bundle (Transcripts, Refi-Risk, Earnings Streaks, 13D/G, Vol Surface, QoQ Diffs, FTDs)
        alpha_intel: dict[str, Any] = {}
        try:
            with db.connection() as conn:
                refi_r = conn.execute(
                    """
                    SELECT cash_usd::float8 AS cash_usd, total_debt_usd::float8 AS total_debt_usd,
                           net_debt_usd::float8 AS net_debt_usd, ttm_opinc_usd::float8 AS ttm_opinc_usd,
                           ttm_fcf_usd::float8 AS ttm_fcf_usd, cash_to_debt_ratio::float8 AS cash_to_debt_ratio,
                           net_debt_to_opinc::float8 AS net_debt_to_opinc, has_active_shelf_or_atm,
                           refi_risk_score::float8 AS refi_risk_score, refi_tier, credit_spread_note
                    FROM company_refi_profiles WHERE company_id = %s
                    """,
                    (cid,),
                ).fetchone()
                eh_r = conn.execute(
                    """
                    SELECT reported_date, fiscal_quarter, eps_actual::float8 AS eps_actual,
                           eps_estimate::float8 AS eps_estimate, eps_surprise_pct::float8 AS eps_surprise_pct,
                           rev_surprise_pct::float8 AS rev_surprise_pct, beat_streak
                    FROM earnings_history WHERE company_id = %s
                    ORDER BY reported_date DESC LIMIT 8
                    """,
                    (cid,),
                ).fetchall()
                tr_r = conn.execute(
                    """
                    SELECT id, fiscal_year, fiscal_quarter, report_date, speaker_count, char_count,
                           tone_score::float8 AS tone_score, guidance_raised_flag,
                           uncertainty_hits, key_quotes_json
                    FROM earnings_transcripts WHERE company_id = %s
                    ORDER BY fiscal_year DESC, fiscal_quarter DESC LIMIT 8
                    """,
                    (cid,),
                ).fetchall()
                act_r = conn.execute(
                    """
                    SELECT form_type, filing_date, filer_name, ownership_pct::float8 AS ownership_pct,
                           is_activist, headline_summary, source_url
                    FROM activist_filings_13dg WHERE company_id = %s
                    ORDER BY filing_date DESC LIMIT 6
                    """,
                    (cid,),
                ).fetchall()
                surf_r = conn.execute(
                    """
                    SELECT trade_date, iv30::float8 AS iv30, iv60::float8 AS iv60,
                           term_slope::float8 AS term_slope, skew_25d::float8 AS skew_25d,
                           iv_rank_252d::float8 AS iv_rank_252d, put_call_vol_ratio::float8 AS put_call_vol_ratio,
                           uoa_score::float8 AS uoa_score, unusual_contracts_json
                    FROM options_surface_daily WHERE company_id = %s
                    ORDER BY trade_date DESC LIMIT 1
                    """,
                    (cid,),
                ).fetchone()
                diff_r = conn.execute(
                    """
                    SELECT form_type, new_filing_date, prev_filing_date,
                           novelty_score::float8 AS novelty_score,
                           risk_factors_novelty::float8 AS risk_factors_novelty,
                           mda_novelty::float8 AS mda_novelty,
                           risk_word_delta, dilution_flag,
                           risk_term_deltas, section_diffs, added_excerpts
                    FROM sec_filing_diffs WHERE company_id = %s
                    ORDER BY new_filing_date DESC LIMIT 3
                    """,
                    (cid,),
                ).fetchall()
                ftd_r = conn.execute(
                    """
                    SELECT settlement_date, quantity, price::float8 AS price,
                           dollar_value_usd::float8 AS dollar_value_usd,
                           ftd_zscore_60d::float8 AS ftd_zscore_60d
                    FROM sec_fails_to_deliver WHERE company_id = %s
                    ORDER BY settlement_date DESC LIMIT 6
                    """,
                    (cid,),
                ).fetchall()
                fdic_r = conn.execute(
                    """
                    SELECT b.report_date, b.fdic_cert, m.institution_name, m.state_code,
                           ROUND(b.assets_usd / 1e9, 2)::float8 AS assets_b,
                           ROUND(b.deposits_usd / 1e9, 2)::float8 AS deposits_b,
                           b.uninsured_dep_pct::float8 AS uninsured_dep_pct,
                           b.loan_to_dep_pct::float8 AS loan_to_dep_pct,
                           ROUND(b.tce_usd / 1e9, 2)::float8 AS tce_b,
                           b.tce_usd::float8 AS tce_usd,
                           b.nim_pct::float8 AS nim_pct,
                           b.roa_pct::float8 AS roa_pct,
                           b.roe_pct::float8 AS roe_pct,
                           b.rotce_pct::float8 AS rotce_pct,
                           b.efficiency_ratio_pct::float8 AS efficiency_ratio_pct,
                           b.cet1_pct::float8 AS cet1_pct,
                           b.tier1_leverage_pct::float8 AS tier1_leverage_pct,
                           b.npl_pct::float8 AS npl_pct,
                           b.nco_pct::float8 AS nco_pct,
                           b.reserve_coverage_pct::float8 AS reserve_coverage_pct,
                           b.cre_to_tier1_pct::float8 AS cre_to_tier1_pct,
                           b.cre_to_loans_pct::float8 AS cre_to_loans_pct,
                           b.securities_to_assets_pct::float8 AS securities_to_assets_pct
                    FROM bank_call_report_quarterly b
                    LEFT JOIN bank_fdic_mapping m ON m.company_id = b.company_id
                    WHERE b.company_id = %s
                    ORDER BY b.report_date DESC LIMIT 4
                    """,
                    (cid,),
                ).fetchall()
            fdic_summary = None
            if fdic_r:
                from bfc.ingest.fdic_banks import score_bank_call_report

                mcap_f = float(comp.get("market_cap_usd") or 0) or None
                fdic_summary = score_bank_call_report(
                    fdic_r[0],
                    fdic_r[1] if len(fdic_r) > 1 else None,
                    market_cap_usd=mcap_f,
                )
            is_pub = bool(_user.get("is_public_viewer"))
            tr_clean = [
                ({**dict(r), "key_quotes_json": []} if is_pub else dict(r))
                for r in tr_r
            ]
            alpha_intel = {
                "refi_profile": dict(refi_r) if refi_r else None,
                "earnings_history": [dict(r) for r in eh_r],
                "transcripts": tr_clean,
                "activist_13dg": [dict(r) for r in act_r],
                "options_surface": dict(surf_r) if surf_r else None,
                "sec_diffs": [dict(r) for r in diff_r],
                "ftd_recent": [dict(r) for r in ftd_r],
                "fdic_call_reports": [dict(r) for r in fdic_r],
                "fdic_summary": fdic_summary,
            }
        except Exception:  # noqa: BLE001
            alpha_intel = {}

        research_status = _fetch_company_research_status(db, cid)

        thesis_drift: dict[str, Any] | None = None
        try:
            from bfc.ops.thesis_drift import get_company_thesis_drift

            with db.connection() as conn:
                thesis_drift = get_company_thesis_drift(conn, cid, user_id=uid)
        except Exception:  # noqa: BLE001
            thesis_drift = None

        return {
            "company": dict(comp),
            "price_context": pctx,
            "consensus": dict(con_row) if con_row else None,
            "research_status": research_status,
            "thesis_drift": thesis_drift,
            "enrichment": enrichment,
            "news": news_items,
            "model_positions": [dict(r) for r in model_pos_rows],
            "packs": packs,
            "verdicts": [dict(v) for v in verdicts],
            "events": [dict(e) for e in events],
            "snapshots": [dict(s) for s in snapshots],
            "alpha_intel": alpha_intel,
        }

    @app.get("/api/companies/{ticker}/research-status")
    def company_research_status(ticker: str, _user: dict[str, Any] = Depends(allow_public_read)) -> dict[str, Any]:
        db = get_admin_db()
        sym = ticker.strip().upper()
        with db.connection() as conn:
            comp = conn.execute("SELECT id, ticker FROM companies WHERE ticker = %s", (sym,)).fetchone()
        if not comp:
            raise HTTPException(status_code=404, detail=f"Ticker '{sym}' not found")
        st = _fetch_company_research_status(db, int(comp["id"]))
        st["ticker"] = comp["ticker"]
        return st

    @app.get("/api/companies/{ticker}/raw-metrics")
    def company_raw_metrics(
        ticker: str,
        refresh: bool = Query(default=False),
        _user: dict[str, Any] = Depends(allow_public_read),
    ) -> dict[str, Any]:
        from bfc.ops.raw_metrics import fetch_company_raw_metrics

        try:
            return fetch_company_raw_metrics(get_admin_db(), cfg, ticker, force_refresh=refresh)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/companies/{ticker}/benchmarks")
    def company_benchmarks(ticker: str, _user: dict[str, Any] = Depends(allow_public_read)) -> dict[str, Any]:
        res = fetch_company_benchmarks(get_admin_db(), ticker)
        if not res:
            raise HTTPException(status_code=404, detail=f"Ticker '{ticker}' not found")
        return res

    @app.get("/api/companies/{ticker}/sec-warehouse")
    def company_sec_warehouse(ticker: str, _user: dict[str, Any] = Depends(allow_public_read)) -> dict[str, Any]:
        db = get_admin_db()
        sym = ticker.strip().upper()
        with db.connection() as conn:
            comp = conn.execute("SELECT id, ticker, name FROM companies WHERE ticker = %s", (sym,)).fetchone()
            if not comp:
                raise HTTPException(status_code=404, detail=f"Ticker '{sym}' not found")
            cid = comp["id"]
            financials = conn.execute(
                """
                SELECT * FROM (
                    SELECT DISTINCT ON (period_end)
                           period_end, fiscal_period, form_type, filed_date,
                           revenue_usd::float8 AS revenue_usd,
                           gross_profit_usd::float8 AS gross_profit_usd,
                           operating_income_usd::float8 AS operating_income_usd,
                           rd_expense_usd::float8 AS rd_expense_usd,
                           net_income_usd::float8 AS net_income_usd,
                           eps_diluted::float8 AS eps_diluted,
                           cash_usd::float8 AS cash_usd,
                           total_debt_usd::float8 AS total_debt_usd,
                           operating_cf_usd::float8 AS operating_cf_usd,
                           free_cash_flow_usd::float8 AS free_cash_flow_usd,
                           shares_diluted::float8 AS shares_diluted
                    FROM company_financials
                    WHERE company_id = %s
                      AND COALESCE(
                          revenue_usd, gross_profit_usd, operating_income_usd,
                          net_income_usd, eps_diluted, cash_usd, total_debt_usd, operating_cf_usd
                      ) IS NOT NULL
                    ORDER BY period_end DESC,
                             (revenue_usd IS NOT NULL) DESC,
                             (net_income_usd IS NOT NULL) DESC,
                             (form_type = '10-K') DESC
                ) dedup
                ORDER BY period_end DESC
                LIMIT 40
                """,
                (cid,),
            ).fetchall()
            filings = conn.execute(
                """
                SELECT id, form_type, accession_number, filing_date, report_date,
                       source_url, sha256, char_count,
                       ARRAY(SELECT jsonb_object_keys(sections)) AS section_keys
                FROM sec_filings
                WHERE company_id = %s
                ORDER BY filing_date DESC, id DESC
                LIMIT 15
                """,
                (cid,),
            ).fetchall()
            insiders = conn.execute(
                """
                SELECT transaction_date, filing_date, insider_name, insider_title,
                       is_officer, is_director, tx_code, acquired_disposed,
                       shares::float8 AS shares, price_usd::float8 AS price_usd,
                       dollar_value_usd::float8 AS dollar_value_usd, is_10b5_1
                FROM insider_transactions
                WHERE company_id = %s
                ORDER BY transaction_date DESC NULLS LAST, id DESC
                LIMIT 25
                """,
                (cid,),
            ).fetchall()
            holdings_13f = conn.execute(
                """
                SELECT DISTINCT ON (fund_cik, put_call)
                       fund_name, fund_style, report_date, filing_date,
                       value_usd, shares, put_call,
                       pct_of_fund::float8 AS pct_of_fund,
                       qoq_shares_pct::float8 AS qoq_shares_pct,
                       position_action
                FROM institutional_holdings_13f
                WHERE company_id = %s
                ORDER BY fund_cik, put_call, report_date DESC
                """,
                (cid,),
            ).fetchall()
        return {
            "ticker": sym,
            "financials": [dict(r) for r in financials],
            "filings": [dict(r) for r in filings],
            "insiders": [dict(r) for r in insiders],
            "holdings_13f": [dict(r) for r in holdings_13f],
        }

    @app.get("/api/companies/{ticker}/financials-analytics")
    def get_company_financials_analytics_api(
        ticker: str,
        _user: dict[str, Any] = Depends(allow_public_read),
    ) -> dict[str, Any]:
        from bfc.ops.financials_analytics import get_company_financials_analytics

        data = get_company_financials_analytics(get_admin_db(), cfg, ticker)
        if not data:
            raise HTTPException(status_code=404, detail=f"Ticker '{ticker}' not found")
        return data

    @app.get("/api/sec-filings/{filing_id}")
    def get_sec_filing(filing_id: int, _user: dict[str, Any] = Depends(allow_public_read)) -> dict[str, Any]:
        db = get_admin_db()
        with db.connection() as conn:
            row = conn.execute(
                """
                SELECT sf.id, c.ticker, sf.form_type, sf.accession_number, sf.filing_date,
                       sf.report_date, sf.source_url, sf.sha256, sf.char_count,
                       sf.sections, left(sf.full_text, 40000) AS text_preview
                FROM sec_filings sf
                JOIN companies c ON c.id = sf.company_id
                WHERE sf.id = %s
                """,
                (filing_id,),
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="SEC filing not found")
        return dict(row)

    @app.get("/api/companies/{ticker}/chart")
    def company_chart(
        ticker: str,
        days: int = Query(default=1825, ge=30, le=3650),
        _user: dict[str, Any] = Depends(allow_public_read),
    ) -> dict[str, Any]:
        db = get_admin_db()
        sym = ticker.strip().upper()
        with db.connection() as conn:
            comp = conn.execute("SELECT id, ticker, name FROM companies WHERE ticker = %s", (sym,)).fetchone()
            if not comp:
                raise HTTPException(status_code=404, detail=f"Ticker '{sym}' not found")
            cid = comp["id"]
            # Fetch extra 200 trading days before window so SMA200 is smooth from day 1 of the visible window
            raw_bars = conn.execute(
                """
                SELECT ts::date AS d, close::float8 AS c, high::float8 AS h, low::float8 AS l, volume AS v
                FROM market_bars_1m
                WHERE company_id = %s AND ts >= now() - make_interval(days => %s)
                ORDER BY ts ASC
                """,
                (cid, days + 320),
            ).fetchall()
            events = conn.execute(
                """
                SELECT event_date AS d, event_type, title, is_binary
                FROM corporate_events
                WHERE company_id = %s AND event_date IS NOT NULL
                ORDER BY event_date ASC
                """,
                (cid,),
            ).fetchall()

        closes = [b["c"] for b in raw_bars]
        enriched: list[dict[str, Any]] = []
        for i, b in enumerate(raw_bars):
            sma50 = round(sum(closes[i - 49 : i + 1]) / 50.0, 2) if i >= 49 else None
            sma200 = round(sum(closes[i - 199 : i + 1]) / 200.0, 2) if i >= 199 else None
            enriched.append(
                {
                    "d": str(b["d"]),
                    "c": round(b["c"], 2),
                    "h": round(b["h"], 2),
                    "l": round(b["l"], 2),
                    "v": int(b["v"] or 0),
                    "sma50": sma50,
                    "sma200": sma200,
                }
            )

        # Trim to requested calendar days
        if enriched:
            from datetime import date, timedelta

            cutoff = (date.fromisoformat(enriched[-1]["d"]) - timedelta(days=days)).isoformat()
            enriched = [r for r in enriched if r["d"] >= cutoff]

        return {
            "ticker": sym,
            "name": comp["name"],
            "bars": enriched,
            "events": [
                {"d": str(e["d"]), "event_type": e["event_type"], "title": e["title"], "is_binary": e["is_binary"]}
                for e in events
            ],
        }

    @app.get("/api/companies/{ticker}/graph")
    def company_graph(ticker: str, _user: dict[str, Any] = Depends(allow_public_read)) -> dict[str, Any]:
        db = get_admin_db()
        sym = ticker.strip().upper()
        with db.connection() as conn:
            comp = conn.execute(
                "SELECT id, ticker, name, sector FROM companies WHERE ticker = %s",
                (sym,),
            ).fetchone()
            if not comp:
                raise HTTPException(status_code=404, detail=f"Ticker '{sym}' not found")
            cid = comp["id"]
            relations = conn.execute(
                """
                SELECT r.rel, c2.ticker, c2.name, c2.sector,
                       ROUND(r.confidence::NUMERIC, 3)::float8 AS confidence, r.source,
                       b_now.close::float8 AS peer_close,
                       CASE WHEN b_20.close > 0
                            THEN ROUND(((b_now.close / b_20.close) - 1.0) * 100.0, 2)::float8
                       END AS peer_ret_20d_pct
                FROM company_relations r
                JOIN companies c2 ON c2.id = r.dst_company_id
                LEFT JOIN LATERAL (
                    SELECT close FROM market_bars_1m WHERE company_id = c2.id ORDER BY ts DESC LIMIT 1
                ) b_now ON true
                LEFT JOIN LATERAL (
                    SELECT close FROM market_bars_1m
                    WHERE company_id = c2.id AND ts <= now() - INTERVAL '28 days'
                    ORDER BY ts DESC LIMIT 1
                ) b_20 ON true
                WHERE r.src_company_id = %s
                ORDER BY
                    CASE r.rel WHEN 'sector_etf' THEN 1 WHEN 'credit_proxy' THEN 2 WHEN 'competitor' THEN 3 ELSE 4 END,
                    r.confidence DESC
                LIMIT 14
                """,
                (cid,),
            ).fetchall()
            verdicts = conn.execute(
                """
                SELECT fv.desk_code, dr.name AS desk_name, fv.stance, fv.confidence::float8 AS confidence
                FROM v_latest_fresh_verdicts fv
                JOIN desk_registry dr ON dr.code = fv.desk_code
                WHERE fv.company_id = %s
                ORDER BY fv.stance DESC, fv.confidence DESC
                """,
                (cid,),
            ).fetchall()
        return {
            "ticker": comp["ticker"],
            "name": comp["name"],
            "sector": comp["sector"],
            "relations": [dict(r) for r in relations],
            "verdicts": [dict(v) for v in verdicts],
        }

    @app.get("/api/companies/{ticker}/options")
    def company_options(ticker: str, _user: dict[str, Any] = Depends(allow_public_read)) -> dict[str, Any]:
        db = get_admin_db()
        sym = ticker.strip().upper()
        with db.connection() as conn:
            comp = conn.execute("SELECT id, ticker FROM companies WHERE ticker = %s", (sym,)).fetchone()
            if not comp:
                raise HTTPException(status_code=404, detail=f"Ticker '{sym}' not found")
            cid = comp["id"]
            latest_ts_row = conn.execute(
                "SELECT max(ts) AS max_ts FROM options_chain_snapshots WHERE company_id = %s",
                (cid,),
            ).fetchone()
            if not latest_ts_row or not latest_ts_row["max_ts"]:
                return {"ticker": sym, "spot": None, "as_of_ts": None, "expiries": [], "call_walls": [], "put_walls": []}
            max_ts = latest_ts_row["max_ts"]
            expiries = conn.execute(
                """
                SELECT expiry_date,
                       MAX(underlying_px)::float8 AS spot,
                       COALESCE(SUM(open_interest) FILTER (WHERE option_right = 'C'), 0) AS call_oi,
                       COALESCE(SUM(open_interest) FILTER (WHERE option_right = 'P'), 0) AS put_oi,
                       COALESCE(SUM(volume) FILTER (WHERE option_right = 'C'), 0) AS call_vol,
                       COALESCE(SUM(volume) FILTER (WHERE option_right = 'P'), 0) AS put_vol,
                       ROUND(AVG(iv)::NUMERIC, 4)::float8 AS avg_iv
                FROM options_chain_snapshots
                WHERE company_id = %s AND ts = %s
                GROUP BY expiry_date
                ORDER BY expiry_date ASC
                """,
                (cid, max_ts),
            ).fetchall()
            call_walls = conn.execute(
                """
                SELECT expiry_date, strike::float8 AS strike, open_interest AS oi, volume,
                       ROUND(iv::NUMERIC, 4)::float8 AS iv
                FROM options_chain_snapshots
                WHERE company_id = %s AND ts = %s AND option_right = 'C' AND open_interest > 0
                ORDER BY open_interest DESC
                LIMIT 5
                """,
                (cid, max_ts),
            ).fetchall()
            put_walls = conn.execute(
                """
                SELECT expiry_date, strike::float8 AS strike, open_interest AS oi, volume,
                       ROUND(iv::NUMERIC, 4)::float8 AS iv
                FROM options_chain_snapshots
                WHERE company_id = %s AND ts = %s AND option_right = 'P' AND open_interest > 0
                ORDER BY open_interest DESC
                LIMIT 5
                """,
                (cid, max_ts),
            ).fetchall()

            def _build_modeled_spread(kind: str) -> dict[str, Any] | None:
                legs = ConsensusEvaluator._select_concrete_option_legs(conn, cid, kind)
                if len(legs) != 2:
                    return None
                long_l, short_l = legs[0], legs[1]
                width = round(abs(float(long_l["strike"]) - float(short_l["strike"])), 2)
                debit = round(max(0.05, float(long_l["mid"]) - float(short_l["mid"])), 2)
                max_profit = round(max(0.0, width - debit), 2)
                rr = round(max_profit / debit, 2) if debit > 0 else 0.0
                be = (
                    round(float(long_l["strike"]) + debit, 2)
                    if kind == "call_spread"
                    else round(float(long_l["strike"]) - debit, 2)
                )
                return {
                    "structure_kind": kind,
                    "legs": legs,
                    "width": width,
                    "net_debit": debit,
                    "max_profit": max_profit,
                    "breakeven": be,
                    "target_rr": rr,
                }

            modeled_call = _build_modeled_spread("call_spread")
            modeled_put = _build_modeled_spread("put_spread")

        spot = expiries[0]["spot"] if expiries else None
        return {
            "ticker": sym,
            "spot": spot,
            "as_of_ts": str(max_ts),
            "expiries": [dict(e) for e in expiries],
            "call_walls": [dict(c) for c in call_walls],
            "put_walls": [dict(p) for p in put_walls],
            "modeled_call_spread": modeled_call,
            "modeled_put_spread": modeled_put,
        }

    @app.get("/api/approvals")
    def list_approvals(
        handle: str = Query(default="bud"),
        user: dict[str, Any] = Depends(require_user),
    ) -> list[dict[str, Any]]:
        target_handle = ensure_handle_access(user, handle)
        admin = get_admin_db()
        with admin.connection() as conn:
            u = conn.execute("SELECT id FROM users WHERE handle = %s", (target_handle,)).fetchone()
        if not u:
            raise HTTPException(status_code=404, detail=f"User '{target_handle}' not found")
        with get_app_db().user_rls_transaction(u["id"]) as conn:
            rows = conn.execute(
                """
                SELECT a.id, c.ticker, c.name, c.sector, a.proposed_structure, a.decision,
                       a.decided_via, a.decision_note, a.expires_at, a.created_at, a.decided_at,
                       b.close::float8 AS spot_px,
                       ev.event_date AS next_event_date,
                       ev.event_type AS next_event_type,
                       ev.title AS next_event_title,
                       lead.summary AS lead_thesis,
                       lead.desk_code AS lead_desk,
                       bc.summary AS bear_critic_thesis,
                       bc.stance AS bear_critic_stance,
                       ROUND((osurf.iv30 * 100.0)::numeric, 1)::float8 AS iv30_pct,
                       ROUND(osurf.iv_rank_252d::numeric, 0)::float8 AS iv_rank_52w
                FROM trade_approvals a
                JOIN companies c ON c.id = a.company_id
                LEFT JOIN LATERAL (
                    SELECT close FROM market_bars_1m WHERE company_id = c.id ORDER BY ts DESC LIMIT 1
                ) b ON true
                LEFT JOIN LATERAL (
                    SELECT event_date, event_type, title FROM corporate_events
                    WHERE company_id = c.id AND event_date >= CURRENT_DATE
                    ORDER BY event_date ASC LIMIT 1
                ) ev ON true
                LEFT JOIN LATERAL (
                    SELECT summary, desk_code FROM v_latest_fresh_verdicts
                    WHERE company_id = c.id AND desk_code <> 'bear_critic' AND stance <> 0
                    ORDER BY verified_provenance DESC, confidence DESC LIMIT 1
                ) lead ON true
                LEFT JOIN LATERAL (
                    SELECT summary, stance FROM v_latest_fresh_verdicts
                    WHERE company_id = c.id AND desk_code = 'bear_critic'
                    ORDER BY as_of_ts DESC LIMIT 1
                ) bc ON true
                LEFT JOIN LATERAL (
                    SELECT iv30, iv_rank_252d FROM options_surface_daily
                    WHERE company_id = c.id ORDER BY trade_date DESC LIMIT 1
                ) osurf ON true
                ORDER BY (a.decision = 'pending') DESC, a.created_at DESC
                LIMIT 80
                """
            ).fetchall()
        return [dict(r) for r in rows]

    @app.post("/api/approvals/{approval_id}/decide")
    def decide_approval(
        approval_id: int,
        handle: str,
        body: ApprovalDecisionRequest,
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        target_handle = ensure_handle_access(user, handle)
        admin = get_admin_db()
        with admin.connection() as conn:
            u = conn.execute(
                """
                SELECT u.id, up.sharing_default
                FROM users u
                JOIN user_profiles up ON up.user_id = u.id
                WHERE u.handle = %s
                """,
                (target_handle,),
            ).fetchone()
            circle = (
                conn.execute(
                    "SELECT circle_id FROM user_circle_members WHERE user_id = %s LIMIT 1",
                    (u["id"],),
                ).fetchone()
                if u
                else None
            )
        if not u:
            raise HTTPException(status_code=404, detail=f"User '{target_handle}' not found")
        with get_app_db().user_rls_transaction(u["id"]) as conn:
            row = conn.execute(
                """
                UPDATE trade_approvals
                SET decision = %s, decided_via = %s, decision_note = %s, decided_at = now()
                WHERE id = %s AND decision = 'pending'
                RETURNING id, company_id, trade_idea_node_id, proposed_structure, decision, decided_via, decided_at
                """,
                (body.decision, f"web_ui:{target_handle}", body.note, approval_id),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=409, detail="Approval not found or already decided")

            booked_trade_id = None
            if body.decision == "approved":
                prop = row["proposed_structure"] or {}
                sk = prop.get("structure_kind") or "other"
                if sk == "no_trade":
                    sk = "other"
                direction = prop.get("direction") or "bullish"
                vis = u["sharing_default"] or "private"
                cid_circle = circle["circle_id"] if (circle and vis == "trusted_circle") else None

                # Grab latest close for mark-to-market baseline
                px_row = conn.execute(
                    "SELECT close::float8 AS close FROM market_bars_1m WHERE company_id = %s ORDER BY ts DESC LIMIT 1",
                    (row["company_id"],),
                ).fetchone()
                spot_px = px_row["close"] if px_row else None

                # Alpaca Paper Trading routing -> user's own dedicated Manual Trading Account
                alpaca_receipt: dict[str, Any] | None = None
                alpaca = AlpacaAccountRouter.for_user(cfg, admin, user_handle=target_handle).bridge_for_manual()
                if alpaca and alpaca.is_configured:
                    tkr_row = conn.execute("SELECT ticker, sector FROM companies WHERE id = %s", (row["company_id"],)).fetchone()
                    if tkr_row:
                        try:
                            legs = prop.get("legs") or []
                            if sk in ("call_spread", "put_spread") and len(legs) == 2:
                                alpaca_receipt = alpaca.submit_multi_leg_option_spread(
                                    ticker=tkr_row["ticker"],
                                    structure_kind=sk,
                                    legs=legs,
                                    notional_usd=float(body.notional_usd),
                                    net_debit=prop.get("net_debit"),
                                    db=admin,
                                    company_id=int(row["company_id"]),
                                    source_type="approval",
                                    source_id=str(approval_id),
                                    code_or_handle=target_handle,
                                    created_by=target_handle,
                                )
                            elif sk in ("equity_long", "equity_short"):
                                alpaca_receipt = alpaca.submit_paper_equity_order(
                                    ticker=tkr_row["ticker"],
                                    side="buy" if direction == "bullish" else "sell",
                                    notional_usd=float(body.notional_usd),
                                    spot_px=spot_px,
                                    is_crypto=(tkr_row["sector"] == "Crypto"),
                                    db=admin,
                                    company_id=int(row["company_id"]),
                                    source_type="approval",
                                    source_id=str(approval_id),
                                    code_or_handle=target_handle,
                                    created_by=target_handle,
                                )
                        except Exception as exc:
                            log.warning("Alpaca paper order skipped for %s: %s", tkr_row["ticker"], exc)

                # Optional Interactive Brokers (IBKR) routing when explicitly requested on approval
                ibkr_receipt: dict[str, Any] | None = None
                if body.route_to_ibkr:
                    tkr_row2 = conn.execute("SELECT ticker FROM companies WHERE id = %s", (row["company_id"],)).fetchone()
                    if tkr_row2:
                        ibkr_receipt = IBKRBridge(cfg).submit_order(
                            admin,
                            company_id=int(row["company_id"]),
                            ticker=tkr_row2["ticker"],
                            structure_kind=sk,
                            direction=direction,
                            notional_usd=float(body.notional_usd),
                            spot_px=spot_px,
                            legs=prop.get("legs") or [],
                            source_type="approval",
                            source_id=str(approval_id),
                            code_or_handle=target_handle,
                            created_by=target_handle,
                            live_confirmed=bool(body.live_confirmed),
                        )

                port = conn.execute(
                    "SELECT id FROM user_portfolios WHERE user_id = %s LIMIT 1",
                    (u["id"],),
                ).fetchone()
                if not port:
                    port = conn.execute(
                        """
                        INSERT INTO user_portfolios (user_id, name, is_paper, visibility, shared_circle_id)
                        VALUES (%s, 'Primary Paper Book', true, %s, %s)
                        RETURNING id
                        """,
                        (u["id"], vis, cid_circle),
                    ).fetchone()
                tr = conn.execute(
                    """
                    INSERT INTO user_trades (
                        portfolio_id, user_id, company_id, trade_idea_node_id,
                        structure_kind, structure_spec, direction, visibility, shared_circle_id,
                        pct_portfolio_wt, risk_r_budget, entry_px, thesis_note
                    )
                    VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s)
                    RETURNING id
                    """,
                    (
                        port["id"],
                        u["id"],
                        row["company_id"],
                        row["trade_idea_node_id"],
                        sk,
                        json.dumps(
                            {
                                "legs": prop.get("legs") or [],
                                "consensus_score": prop.get("consensus_score"),
                                "alpaca_paper_order": alpaca_receipt,
                                "ibkr_order": ibkr_receipt,
                            }
                        ),
                        direction,
                        vis,
                        cid_circle,
                        float(prop.get("max_risk_pct") or 1.5),
                        1.0,
                        spot_px,
                        f"[Auto-booked from Approval #{approval_id}] {prop.get('desks_aligned', '')} — {prop.get('rationale', '')}"[:480],
                    ),
                ).fetchone()
                booked_trade_id = str(tr["id"]) if tr else None

        return {
            "id": row["id"],
            "decision": row["decision"],
            "decided_via": row["decided_via"],
            "decided_at": row["decided_at"],
            "booked_trade_id": booked_trade_id,
            "ibkr_order": ibkr_receipt if body.decision == "approved" else None,
        }

    @app.get("/api/trades/tracker")
    def get_trade_tracker(
        handle: str = Query(default="bud"),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        from bfc.ops.auto_executor import fetch_trade_tracker

        target_handle = ensure_handle_access(user, handle)
        admin = get_admin_db()
        with admin.connection() as conn:
            u = conn.execute("SELECT id FROM users WHERE handle = %s", (target_handle,)).fetchone()
        if not u:
            raise HTTPException(status_code=404, detail=f"User '{target_handle}' not found")
        nav_override: float | None = None
        try:
            router = AlpacaAccountRouter.for_user(cfg, admin, user_handle=target_handle)
            bridge = router.bridge_for_manual()
            if bridge and bridge.is_configured:
                summary = bridge.get_account_summary()
                if summary.get("equity_usd") and float(summary["equity_usd"]) > 1000:
                    nav_override = float(summary["equity_usd"])
        except Exception:
            nav_override = None
        return fetch_trade_tracker(admin, get_app_db(), user_id=u["id"], user_handle=target_handle, nav_override_usd=nav_override)

    @app.post("/api/trades/auto-execute")
    def run_auto_execute_now(
        handle: str = Query(default="bud"),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        from bfc.ops.auto_executor import fetch_trade_tracker, run_user_mandate_auto_execution

        target_handle = ensure_handle_access(user, handle)
        admin = get_admin_db()
        app_db = get_app_db()
        res = run_user_mandate_auto_execution(admin, app_db, cfg, user_handle=target_handle)
        with admin.connection() as conn:
            u = conn.execute("SELECT id FROM users WHERE handle = %s", (target_handle,)).fetchone()
        tracker = fetch_trade_tracker(admin, app_db, user_id=u["id"], user_handle=target_handle) if u else None
        return {"execution": res, "tracker": tracker}

    @app.post("/api/trades/auto-execute/toggle")
    def toggle_auto_execute(
        enabled: bool = Query(...),
        handle: str = Query(default="bud"),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        from bfc.ops.portfolio_advisor import save_user_portfolio_prefs

        target_handle = ensure_handle_access(user, handle)
        admin = get_admin_db()
        with admin.connection() as conn:
            u = conn.execute("SELECT id FROM users WHERE handle = %s", (target_handle,)).fetchone()
        if not u:
            raise HTTPException(status_code=404, detail=f"User '{target_handle}' not found")
        prefs = save_user_portfolio_prefs(admin, u["id"], {"auto_execute_enabled": bool(enabled)})
        return {"handle": target_handle, "auto_execute_enabled": bool(prefs.get("auto_execute_enabled", True))}

    @app.get("/api/portfolio")
    def get_portfolio(
        handle: str = Query(default="bud"),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        target_handle = ensure_handle_access(user, handle)
        admin = get_admin_db()
        with admin.connection() as conn:
            u = conn.execute("SELECT id FROM users WHERE handle = %s", (target_handle,)).fetchone()
        if not u:
            raise HTTPException(status_code=404, detail=f"User '{target_handle}' not found")
        return fetch_user_paper_book(admin, get_app_db(), u["id"])

    @app.get("/api/portfolio/advisor")
    def get_portfolio_advisor(
        handle: str = Query(default="bud"),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        from bfc.ops.portfolio_advisor import build_portfolio_advisor

        target_handle = ensure_handle_access(user, handle)
        admin = get_admin_db()
        with admin.connection() as conn:
            u = conn.execute("SELECT id FROM users WHERE handle = %s", (target_handle,)).fetchone()
        if not u:
            raise HTTPException(status_code=404, detail=f"User '{target_handle}' not found")
        nav_override: float | None = None
        try:
            router = AlpacaAccountRouter.for_user(cfg, admin, user_handle=target_handle)
            bridge = router.bridge_for_manual() or (router.configured_slots[0] if router.configured_slots else None)
            if bridge:
                summary = bridge.get_account_summary()
                if summary.get("equity_usd") and float(summary["equity_usd"]) > 1000:
                    nav_override = float(summary["equity_usd"])
        except Exception:
            nav_override = None
        return build_portfolio_advisor(admin, get_app_db(), user_id=u["id"], nav_override_usd=nav_override)

    @app.post("/api/portfolio/preferences")
    def update_portfolio_preferences(
        body: PortfolioPreferencesRequest,
        handle: str = Query(default="bud"),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        from bfc.ops.portfolio_advisor import build_portfolio_advisor, save_user_portfolio_prefs

        target_handle = ensure_handle_access(user, handle)
        admin = get_admin_db()
        with admin.connection() as conn:
            u = conn.execute("SELECT id FROM users WHERE handle = %s", (target_handle,)).fetchone()
        if not u:
            raise HTTPException(status_code=404, detail=f"User '{target_handle}' not found")
        updates = {k: v for k, v in body.model_dump().items() if v is not None}
        save_user_portfolio_prefs(admin, u["id"], updates)
        return build_portfolio_advisor(admin, get_app_db(), user_id=u["id"])

    @app.post("/api/trades/{trade_id}/close")
    def close_trade_endpoint(
        trade_id: str,
        handle: str = Query(default="bud"),
        exit_px: float | None = Query(default=None),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        from uuid import UUID

        target_handle = ensure_handle_access(user, handle)
        admin = get_admin_db()
        with admin.connection() as conn:
            u = conn.execute("SELECT id FROM users WHERE handle = %s", (target_handle,)).fetchone()
        if not u:
            raise HTTPException(status_code=404, detail=f"User '{target_handle}' not found")
        res = close_paper_trade(admin, get_app_db(), user_id=u["id"], trade_id=UUID(trade_id), exit_px=exit_px)
        if not res:
            raise HTTPException(status_code=404, detail="Open trade not found")
        return res

    @app.get("/api/scorecard/desks")
    def get_desk_scorecard(_user: dict[str, Any] = Depends(allow_public_read)) -> list[dict[str, Any]]:
        return compute_desk_scorecard(get_admin_db())

    @app.get("/api/scorecard/recommended-weights")
    def get_recommended_weights(_user: dict[str, Any] = Depends(allow_public_read)) -> dict[str, Any]:
        return compute_recommended_desk_weights(get_admin_db())

    @app.get("/api/scorecard/regime-weights")
    def get_regime_weights_endpoint(_user: dict[str, Any] = Depends(allow_public_read)) -> dict[str, Any]:
        from bfc.ops.meta_weighter import get_active_regime_weights

        return get_active_regime_weights(get_admin_db())

    @app.post("/api/scorecard/regime-weights/refresh")
    def refresh_regime_weights_endpoint(_admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        from bfc.ops.meta_weighter import build_regime_weight_matrix

        return build_regime_weight_matrix(get_admin_db())

    @app.post("/api/scorecard/adopt-regime-weights")
    def adopt_regime_weights_endpoint(
        handle: str | None = Query(default=None),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        from bfc.ops.meta_weighter import get_active_regime_weights

        target = ensure_handle_access(user, handle or user.get("handle") or "bud")
        admin = get_admin_db()
        meta = get_active_regime_weights(admin)
        wmap = meta.get("weights_map") or {}
        if not wmap:
            raise HTTPException(status_code=400, detail="No active regime weights available yet")
        with admin.connection() as conn:
            conn.execute(
                """
                UPDATE user_profiles up
                SET desk_weights = %s::jsonb, updated_at = now()
                FROM users u
                WHERE up.user_id = u.id AND u.handle = %s
                """,
                (json.dumps(wmap), target),
            )
            conn.commit()
        return {
            "adopted": True,
            "handle": target,
            "active_regime": meta.get("active_regime"),
            "active_regime_label": meta.get("active_regime_label"),
            "desks_updated": len(wmap),
            "desk_weights": wmap,
        }

    @app.get("/api/scorecard/integrity")
    def get_integrity_scorecard(_user: dict[str, Any] = Depends(allow_public_read)) -> dict[str, Any]:
        return fetch_integrity_scorecard(get_admin_db())

    @app.get("/api/alpaca/account")
    def get_alpaca_account(
        handle: str | None = Query(default=None),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        target = ensure_handle_access(user, handle or user.get("handle") or "bud")
        try:
            router = AlpacaAccountRouter.for_user(cfg, get_admin_db(), user_handle=target)
            bridge = router.bridge_for_manual() or (router.configured_slots[0] if router.configured_slots else None)
            if not bridge:
                return {"configured": False, "mode": "alpaca_paper", "owner_handle": target}
            summary = bridge.get_account_summary()
            summary["owner_handle"] = target
            return summary
        except Exception as exc:
            return {"configured": True, "mode": "alpaca_paper", "owner_handle": target, "error": str(exc)[:180]}

    @app.get("/api/alpaca/market-data/status")
    def get_alpaca_market_data_status(
        handle: str | None = Query(default=None),
        force: bool = Query(default=False),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        target = ensure_handle_access(user, handle or user.get("handle") or "bud")
        # Platform-shared paid SIP+OPRA feed serves ALL users (e.g. Bud + Harry);
        # personal Alpaca keys remain strictly isolated for per-user trade execution.
        router = AlpacaAccountRouter.for_user(cfg, get_admin_db(), user_handle=target)
        bridge = router.bridge_for_manual() or (router.configured_slots[0] if router.configured_slots else None)
        fb_k = bridge._key if (bridge and bridge.is_configured) else ""  # noqa: SLF001
        fb_s = bridge._secret if (bridge and bridge.is_configured) else ""  # noqa: SLF001
        api_key, api_secret = resolve_platform_market_data_credentials(cfg, fb_k, fb_s)
        res = probe_alpaca_market_data_entitlement(api_key, api_secret, force_refresh=force)
        res["owner_handle"] = target
        res["feed_scope"] = "platform_shared" if bool(cfg.alpaca_api_key and cfg.alpaca_api_secret) else "user_slot"
        return res

    @app.get("/api/companies/{ticker}/live-quote")
    def get_company_live_quote(
        ticker: str,
        _user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        sym = ticker.strip().upper()
        api_key, api_secret = resolve_platform_market_data_credentials(cfg)
        if not api_key or not api_secret:
            return {"available": False, "ticker": sym, "reason": "market_data_not_configured"}
        with get_admin_db().connection() as conn:
            row = conn.execute("SELECT sector FROM companies WHERE ticker = %s LIMIT 1", (sym,)).fetchone()
        if row and str(row["sector"] or "") == "Crypto":
            return {"available": False, "ticker": sym, "reason": "crypto_24_7_feed"}
        qmap, feed = fetch_live_equity_quotes(api_key, api_secret, [sym], prefer_sip=True)
        q = qmap.get(sym)
        if not q:
            return {"available": False, "ticker": sym, "feed": feed}
        return {"available": True, "ticker": sym, "feed": feed, "feed_scope": "platform_shared", "quote": q}

    @app.get("/api/approvals/{approval_id}/live-quote")
    def get_approval_live_quote(
        approval_id: int,
        handle: str | None = Query(default=None),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        target = ensure_handle_access(user, handle or user.get("handle") or "bud")
        admin = get_admin_db()
        with admin.connection() as conn:
            row = conn.execute(
                """
                SELECT a.id, a.proposed_structure, c.ticker, c.sector
                FROM trade_approvals a
                JOIN companies c ON c.id = a.company_id
                JOIN users u ON u.id = a.user_id
                WHERE a.id = %s AND u.handle = %s
                """,
                (approval_id, target),
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Approval not found")

        router = AlpacaAccountRouter.for_user(cfg, admin, user_handle=target)
        bridge = router.bridge_for_manual() or (router.configured_slots[0] if router.configured_slots else None)
        fb_k = bridge._key if (bridge and bridge.is_configured) else ""  # noqa: SLF001
        fb_s = bridge._secret if (bridge and bridge.is_configured) else ""  # noqa: SLF001
        api_key, api_secret = resolve_platform_market_data_credentials(cfg, fb_k, fb_s)
        if not api_key or not api_secret:
            return {"available": False, "reason": "alpaca_not_configured"}

        ticker = str(row["ticker"]).upper()
        prop = row["proposed_structure"] or {}
        legs = prop.get("legs") or []
        sk = str(prop.get("structure_kind") or "")

        eq_map, eq_feed = fetch_live_equity_quotes(api_key, api_secret, [ticker], prefer_sip=True)
        spread_q = None
        if sk in ("call_spread", "put_spread") and len(legs) == 2:
            spread_q = price_live_vertical_spread(api_key, api_secret, ticker, legs, prefer_opra=True)

        return {
            "available": True,
            "approval_id": approval_id,
            "ticker": ticker,
            "structure_kind": sk,
            "stocks_feed": eq_feed,
            "feed_scope": "platform_shared" if bool(cfg.alpaca_api_key and cfg.alpaca_api_secret) else "user_slot",
            "equity_quote": eq_map.get(ticker),
            "spread_quote": spread_q,
        }

    @app.post("/api/broker/alpaca/monitor-intraday")
    def trigger_alpaca_intraday_monitor(
        execute_exits: bool = Query(default=False),
        force: bool = Query(default=True),
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        return sync_live_marks_and_monitor(
            get_admin_db(),
            cfg,
            user_handle=_admin.get("handle") or "bud",
            execute_exits=execute_exits,
            force=force,
        )

    @app.get("/api/digest/preview")
    def preview_digest(
        handle: str = Query(default="bud"),
        session: str = Query(default="Pre-Market Briefing"),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        target = ensure_handle_access(user, handle)
        return build_user_digest(
            get_admin_db(),
            target,
            session_label=session,
            settings=cfg,
            app_db=get_app_db(),
        )

    @app.post("/api/admin/digest/send")
    def send_digest_endpoint(
        handle: str | None = Query(default=None),
        session: str = Query(default="Pre-Market Briefing"),
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        try:
            sent = send_digest_via_resend(
                cfg,
                get_admin_db(),
                handle=handle,
                session_label=session,
                app_db=get_app_db(),
            )
            return {"sent": sent}
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/markets/overview")
    def markets_overview(
        refresh: bool = Query(default=False),
        _user: dict[str, Any] = Depends(allow_public_read),
    ) -> dict[str, Any]:
        from bfc.ops.market_overview import fetch_market_overview
        from bfc.ops.premarket_pulse import get_premarket_pulse

        db = get_admin_db()
        res = fetch_market_overview(db)
        try:
            res["premarket"] = get_premarket_pulse(db, cfg, force=refresh)
        except Exception:
            res["premarket"] = None
        return res

    @app.get("/api/coverage/matrix")
    def coverage_matrix(_user: dict[str, Any] = Depends(allow_public_read)) -> dict[str, Any]:
        from bfc.ops.coverage_audit import fetch_coverage_matrix

        return fetch_coverage_matrix(get_admin_db())

    @app.post("/api/sec/poll-live")
    def poll_sec_live_endpoint(
        lookback_days: int = Query(default=1, ge=0, le=5),
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        from bfc.ingest.sec_live_poller import poll_sec_live_filings

        return poll_sec_live_filings(get_admin_db(), cfg, lookback_days=lookback_days)

    @app.get("/api/desks/market-views")
    def desks_market_views(_user: dict[str, Any] = Depends(allow_public_read)) -> dict[str, Any]:
        return fetch_desks_market_views(get_admin_db())

    @app.get("/api/desks/{desk_code}/dossier")
    def get_desk_dossier(
        desk_code: str,
        limit: int = Query(default=80, ge=1, le=250),
        _user: dict[str, Any] = Depends(allow_public_read),
    ) -> dict[str, Any]:
        dossier = fetch_desk_dossier(get_admin_db(), desk_code, limit=limit)
        if not dossier:
            raise HTTPException(status_code=404, detail=f"Desk '{desk_code}' not found")
        return dossier

    @app.get("/api/evidence/{snapshot_id}")
    def get_evidence_snapshot(
        snapshot_id: str,
        _user: dict[str, Any] = Depends(allow_public_read),
    ) -> dict[str, Any]:
        from uuid import UUID

        try:
            uid = UUID(snapshot_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid snapshot UUID") from exc
        snap = fetch_evidence_snapshot(get_admin_db(), uid)
        if not snap:
            raise HTTPException(status_code=404, detail="Evidence snapshot not found")
        return snap

    # -------------------------------------------------------------------------
    # Smart Money & Full-Text SEC Filing Scanner Endpoints
    # -------------------------------------------------------------------------
    @app.get("/api/scanner/filings")
    def scanner_filings(
        q: str = Query(default=""),
        form: str | None = Query(default=None),
        sector: str | None = Query(default=None),
        limit: int = Query(default=40, ge=1, le=120),
        _user: dict[str, Any] = Depends(allow_public_read),
    ) -> dict[str, Any]:
        return search_sec_filings(get_admin_db(), q=q, form_type=form, sector=sector, limit=limit)

    @app.get("/api/scanner/insiders")
    def scanner_insiders(
        tx_code: str = Query(default="P"),
        discretionary_only: bool = Query(default=True),
        min_value: float = Query(default=0.0, ge=0.0),
        sector: str | None = Query(default=None),
        limit: int = Query(default=60, ge=1, le=150),
        _user: dict[str, Any] = Depends(allow_public_read),
    ) -> dict[str, Any]:
        return scan_insider_transactions(
            get_admin_db(),
            tx_code=tx_code,
            discretionary_only=discretionary_only,
            min_value_usd=min_value,
            sector=sector,
            limit=limit,
        )

    @app.get("/api/scanner/13f")
    def scanner_13f(
        style: str | None = Query(default=None),
        action: str | None = Query(default=None),
        fund_cik: str | None = Query(default=None),
        sector: str | None = Query(default=None),
        limit: int = Query(default=80, ge=1, le=200),
        _user: dict[str, Any] = Depends(allow_public_read),
    ) -> dict[str, Any]:
        return scan_elite_13f_flows(
            get_admin_db(),
            fund_style=style,
            action=action,
            fund_cik=fund_cik,
            sector=sector,
            limit=limit,
        )

    @app.get("/api/trades/shared")
    def list_shared_trades(
        handle: str = Query(default="bud"),
        user: dict[str, Any] = Depends(require_user),
    ) -> list[dict[str, Any]]:
        """Returns opt-in Trusted Circle & Verified Club trades (RLS enforced; % and R only)."""
        target_handle = ensure_handle_access(user, handle)
        admin = get_admin_db()
        with admin.connection() as conn:
            u = conn.execute("SELECT id FROM users WHERE handle = %s", (target_handle,)).fetchone()
        if not u:
            raise HTTPException(status_code=404, detail=f"User '{target_handle}' not found")
        with get_app_db().user_rls_transaction(u["id"]) as conn:
            rows = conn.execute(
                """
                SELECT trade_id, trader_handle, trader_name, ticker, sector, structure_kind,
                       direction, visibility, pct_portfolio_wt, risk_r_budget, entry_px,
                       exit_px, realized_r, realized_pct, status, thesis_note, opened_at
                FROM v_shared_peer_trades
                ORDER BY opened_at DESC
                LIMIT 50
                """
            ).fetchall()
        return [dict(r) for r in rows]

    @app.post("/api/trades")
    def log_trade(
        body: TradeCreateRequest,
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        target_handle = ensure_handle_access(user, body.handle)
        admin = get_admin_db()
        with admin.connection() as conn:
            u = conn.execute("SELECT id FROM users WHERE handle = %s", (target_handle,)).fetchone()
            c = conn.execute("SELECT id FROM companies WHERE ticker = %s", (body.ticker.strip().upper(),)).fetchone()
            circle = (
                conn.execute(
                    "SELECT circle_id FROM user_circle_members WHERE user_id = %s LIMIT 1",
                    (u["id"],),
                ).fetchone()
                if u
                else None
            )
        if not u:
            raise HTTPException(status_code=404, detail=f"User '{target_handle}' not found")
        if not c:
            raise HTTPException(status_code=404, detail=f"Ticker '{body.ticker}' not found")

        circle_id = circle["circle_id"] if (circle and body.visibility == "trusted_circle") else None
        with get_app_db().user_rls_transaction(u["id"]) as conn:
            port = conn.execute("SELECT id FROM user_portfolios WHERE user_id = %s LIMIT 1", (u["id"],)).fetchone()
            if not port:
                port = conn.execute(
                    """
                    INSERT INTO user_portfolios (user_id, name, is_paper, visibility, shared_circle_id)
                    VALUES (%s, 'Primary Paper Book', true, %s, %s)
                    RETURNING id
                    """,
                    (u["id"], body.visibility, circle_id),
                ).fetchone()
            row = conn.execute(
                """
                INSERT INTO user_trades (
                    portfolio_id, user_id, company_id, structure_kind, direction,
                    visibility, shared_circle_id, pct_portfolio_wt, risk_r_budget,
                    entry_px, private_notional_usd, thesis_note
                )
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                RETURNING id, visibility, pct_portfolio_wt, opened_at
                """,
                (
                    port["id"],
                    u["id"],
                    c["id"],
                    body.structure_kind,
                    body.direction,
                    body.visibility,
                    circle_id,
                    body.pct_portfolio_wt,
                    body.risk_r_budget,
                    body.entry_px,
                    body.private_notional_usd,
                    body.thesis_note,
                ),
            ).fetchone()
        return dict(row or {})

    # -------------------------------------------------------------------------
    # Automated Model Paper Portfolios (Competing Threshold & Style Books)
    # -------------------------------------------------------------------------
    @app.get("/api/model-portfolios")
    def list_model_portfolios(_user: dict[str, Any] = Depends(allow_public_read)) -> dict[str, Any]:
        return fetch_model_portfolios_overview(get_admin_db())

    @app.get("/api/model-portfolios/attribution")
    def get_model_portfolio_attribution(
        code: str | None = Query(default=None),
        _user: dict[str, Any] = Depends(allow_public_read),
    ) -> dict[str, Any]:
        return compute_portfolio_attribution(
            get_admin_db(),
            portfolio_code=code.strip().lower() if code and code.strip() else None,
        )

    @app.get("/api/model-portfolios/{code}")
    def get_model_portfolio(code: str, _user: dict[str, Any] = Depends(allow_public_read)) -> dict[str, Any]:
        detail = fetch_model_portfolio_detail(get_admin_db(), code.strip().lower())
        if not detail:
            raise HTTPException(status_code=404, detail=f"Model portfolio '{code}' not found")
        return detail

    @app.get("/api/model-portfolios/{code}/risk")
    def get_model_portfolio_risk(code: str, _user: dict[str, Any] = Depends(allow_public_read)) -> dict[str, Any]:
        risk = compute_model_portfolio_risk(get_admin_db(), code.strip().lower())
        if not risk:
            raise HTTPException(status_code=404, detail=f"Model portfolio '{code}' not found")
        return risk

    @app.get("/api/catalysts/upcoming")
    def get_upcoming_catalysts(
        handle: str = Query(default="bud"),
        days: int = Query(default=30, ge=1, le=365),
        event_type: str | None = Query(default=None),
        sector: str | None = Query(default=None),
        only_held: bool = Query(default=False),
        limit: int = Query(default=250, ge=1, le=500),
        user: dict[str, Any] = Depends(allow_public_read),
    ) -> dict[str, Any]:
        target_handle = ensure_handle_access(user, handle)
        if user.get("is_public_viewer"):
            only_held = False
        return list_upcoming_catalysts(
            get_admin_db(),
            user_handle=target_handle,
            days=days,
            event_type=event_type,
            sector=sector,
            only_held=only_held,
            limit=limit,
        )

    @app.post("/api/model-portfolios")
    def create_model_portfolio_api(
        body: ModelPortfolioCreateRequest,
        _user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        db = get_admin_db()
        try:
            created = create_custom_model_portfolio(db, body.model_dump())
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        rebal = rebalance_all_model_portfolios(db, portfolio_code=created["code"])
        return {"portfolio": created, "rebalance": rebal}

    @app.post("/api/model-portfolios/rebalance")
    def rebalance_model_portfolios_api(
        code: str | None = Query(default=None),
        _user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        return rebalance_all_model_portfolios(get_admin_db(), portfolio_code=code)

    @app.post("/api/model-portfolios/{code}/toggle")
    def toggle_model_portfolio_api(
        code: str,
        _user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        db = get_admin_db()
        with db.connection() as conn:
            row = conn.execute(
                """
                UPDATE model_portfolios
                SET is_active = NOT is_active, updated_at = now()
                WHERE code = %s
                RETURNING code, is_active
                """,
                (code.strip().lower(),),
            ).fetchone()
            conn.commit()
        if not row:
            raise HTTPException(status_code=404, detail=f"Model portfolio '{code}' not found")
        return dict(row)

    @app.post("/api/model-portfolios/positions/{pos_id}/close")
    def close_model_position_api(
        pos_id: int,
        _user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        res = close_model_position_manual(get_admin_db(), pos_id)
        if not res:
            raise HTTPException(status_code=404, detail="Open model position not found")
        return res

    @app.post("/api/model-portfolios/{code}/toggle-ibkr")
    def toggle_model_portfolio_ibkr_api(
        code: str,
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        db = get_admin_db()
        with db.connection() as conn:
            row = conn.execute(
                """
                UPDATE model_portfolios
                SET mirror_to_ibkr = NOT mirror_to_ibkr, updated_at = now()
                WHERE code = %s
                RETURNING code, mirror_to_ibkr
                """,
                (code.strip().lower(),),
            ).fetchone()
            conn.commit()
        if not row:
            raise HTTPException(status_code=404, detail=f"Model portfolio '{code}' not found")
        return dict(row)

    @app.get("/api/compare")
    def compare_tickers_api(
        tickers: str = Query(..., description="Comma-separated 2-4 tickers (e.g. NVDA,AMD,TSM)"),
        days: int = Query(default=180, ge=30, le=1825),
        handle: str = Query(default="bud"),
        user: dict[str, Any] = Depends(allow_public_read),
    ) -> dict[str, Any]:
        target_handle = ensure_handle_access(user, handle)
        tlist = [t.strip().upper() for t in tickers.split(",") if t.strip()]
        try:
            return compare_tickers(get_admin_db(), tlist, user_handle=target_handle, days=days)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/catalysts/invalidations")
    def get_catalyst_invalidations(
        limit: int = Query(default=40, ge=1, le=120),
        _user: dict[str, Any] = Depends(allow_public_read),
    ) -> dict[str, Any]:
        return fetch_catalyst_invalidations(get_admin_db(), limit=limit)

    @app.post("/api/catalysts/invalidate-now")
    def run_catalyst_invalidation_api(
        lookback_days: int = Query(default=7, ge=1, le=30),
        trigger_rescreen: bool = Query(default=True),
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        return run_post_catalyst_invalidation(
            get_admin_db(),
            cfg,
            lookback_days=lookback_days,
            trigger_rescreen=trigger_rescreen,
        )

    # -------------------------------------------------------------------------
    # Interactive Brokers (IBKR) Execution Bridge & Safety Endpoints
    # -------------------------------------------------------------------------
    @app.get("/api/broker/ibkr/status")
    def ibkr_status(_user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        return IBKRBridge(cfg).get_status_and_account(get_admin_db())

    @app.get("/api/broker/ibkr/orders")
    def ibkr_orders(
        limit: int = Query(default=80, ge=1, le=200),
        handle: str | None = Query(default=None),
        user: dict[str, Any] = Depends(require_user),
    ) -> list[dict[str, Any]]:
        target = ensure_handle_access(user, handle or user.get("handle") or "bud")
        return list_broker_orders(
            get_admin_db(),
            limit=limit,
            created_by=target,
            include_system_for_founder=(target == "bud"),
        )

    @app.post("/api/broker/ibkr/settings")
    def ibkr_update_settings(
        body: BrokerSettingsUpdateRequest,
        admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        return update_broker_settings(
            get_admin_db(),
            actor=admin.get("handle") or admin.get("email") or "admin",
            max_order_usd=body.max_order_usd,
            max_daily_orders=body.max_daily_orders,
            auto_mirror_enabled=body.auto_mirror_enabled,
        )

    @app.get("/api/alpaca/accounts")
    def alpaca_accounts(
        handle: str | None = Query(default=None),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        import re as _re

        target = ensure_handle_access(user, handle or user.get("handle") or "bud")
        summary = AlpacaAccountRouter.for_user(cfg, get_admin_db(), user_handle=target).get_all_accounts_summary()
        positions = summary.get("positions") or []
        if positions:
            def _root(sym: str) -> str:
                s = str(sym or "").upper().strip()
                m = _re.match(r"^([A-Z]+)\d{6}[CP]\d{8}$", s)
                if m:
                    return m.group(1)
                if s.endswith("USD") and len(s) > 4:
                    return s[:-3]
                return s

            roots = sorted({_root(p.get("symbol", "")) for p in positions if p.get("symbol")})
            if roots:
                with get_admin_db().connection() as conn:
                    name_rows = conn.execute(
                        "SELECT ticker, name FROM companies WHERE ticker = ANY(%s)",
                        (roots,),
                    ).fetchall()
                name_map = {str(r["ticker"]).upper(): str(r["name"]) for r in name_rows}
                for p in positions:
                    rt = _root(p.get("symbol", ""))
                    p["root_ticker"] = rt
                    if rt in name_map:
                        p["company_name"] = name_map[rt]
        return summary

    @app.post("/api/alpaca/accounts/connect")
    def alpaca_connect_slot(
        body: AlpacaSlotConnectRequest,
        handle: str | None = Query(default=None),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        target = ensure_handle_access(user, handle or user.get("handle") or "bud")
        try:
            return upsert_user_alpaca_slot(
                cfg,
                get_admin_db(),
                user_handle=target,
                slot=body.slot,
                api_key=body.api_key,
                api_secret=body.api_secret,
                label=body.label,
                bound_model=body.bound_model,
                base_url=body.base_url,
                verify_live=True,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/alpaca/accounts/{slot}")
    def alpaca_disconnect_slot(
        slot: int,
        handle: str | None = Query(default=None),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        if slot not in (1, 2, 3):
            raise HTTPException(status_code=400, detail="slot must be 1, 2, or 3")
        target = ensure_handle_access(user, handle or user.get("handle") or "bud")
        try:
            return delete_user_alpaca_slot(get_admin_db(), user_handle=target, slot=slot)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/broker/ibkr/kill-switch")
    def ibkr_kill_switch(
        body: KillSwitchRequest,
        admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        db = get_admin_db()
        res = IBKRBridge(cfg).trigger_kill_switch(
            db,
            enabled=body.enabled,
            actor=admin.get("handle") or admin.get("email") or "admin",
        )
        if body.enabled:
            cancelled: list[dict[str, Any]] = []
            for h in list_all_alpaca_user_handles(db):
                for item in AlpacaAccountRouter.for_user(cfg, db, user_handle=h).cancel_all_open_orders_everywhere():
                    cancelled.append({"handle": h, **item})
            res["alpaca_cancel"] = cancelled
        return res

    @app.post("/api/broker/alpaca/sync-all-models")
    def alpaca_sync_all_models(
        per_symbol_usd: float = Query(default=3500.0, ge=500.0, le=15000.0),
        handle: str | None = Query(default=None),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        target = ensure_handle_access(user, handle or user.get("handle") or "bud")
        try:
            return sync_all_models_to_master_alpaca(
                get_admin_db(),
                cfg,
                actor=target,
                per_symbol_usd=per_symbol_usd,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/broker/alpaca/sync-model/{code}")
    def alpaca_sync_model(
        code: str,
        handle: str | None = Query(default=None),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        target = ensure_handle_access(user, handle or user.get("handle") or "bud")
        try:
            return sync_open_model_positions_to_alpaca(
                get_admin_db(),
                cfg,
                code.strip().lower(),
                actor=target,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/broker/ibkr/preview-approval/{approval_id}")
    def ibkr_preview_approval(
        approval_id: int,
        notional_usd: float = Query(default=5000.0, ge=250.0, le=250000.0),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        db = get_admin_db()
        with db.connection() as conn:
            row = conn.execute(
                """
                SELECT a.id, a.company_id, c.ticker, a.proposed_structure,
                       b.close::float8 AS spot_px
                FROM trade_approvals a
                JOIN companies c ON c.id = a.company_id
                LEFT JOIN LATERAL (
                    SELECT close FROM market_bars_1m WHERE company_id = c.id ORDER BY ts DESC LIMIT 1
                ) b ON true
                WHERE a.id = %s
                """,
                (approval_id,),
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Approval not found")
        prop = row["proposed_structure"] or {}
        return IBKRBridge(cfg).preview_order_whatif(
            db,
            ticker=row["ticker"],
            structure_kind=prop.get("structure_kind") or "equity_long",
            direction=prop.get("direction") or "bullish",
            notional_usd=notional_usd,
            spot_px=row["spot_px"],
            legs=prop.get("legs") or [],
            source_type="approval",
            code_or_handle=user.get("handle") or "bud",
        )

    # -------------------------------------------------------------------------
    # Interactive Options Trade Lab, Watchlists, Alerts, Briefing, Backtest & Copilot
    # -------------------------------------------------------------------------
    @app.get("/api/tradelab/chain/{ticker}")
    def tradelab_chain(
        ticker: str,
        handle: str = Query(default="bud"),
        user: dict[str, Any] = Depends(allow_public_read),
    ) -> dict[str, Any]:
        target_handle = ensure_handle_access(user, handle)
        data = fetch_trade_lab_chain(get_admin_db(), ticker, user_handle=target_handle)
        if not data:
            raise HTTPException(status_code=404, detail=f"Ticker '{ticker}' not found")
        return data

    @app.get("/api/tradelab/vol-profile/{ticker}")
    def tradelab_vol_profile(
        ticker: str,
        days: int = Query(default=365, ge=60, le=1260),
        _user: dict[str, Any] = Depends(allow_public_read),
    ) -> dict[str, Any]:
        from bfc.ops.options_vol_history import get_ticker_vol_profile

        data = get_ticker_vol_profile(get_admin_db(), ticker, days=days)
        if not data:
            raise HTTPException(status_code=404, detail=f"Ticker '{ticker}' not found")
        return data

    @app.get("/api/tradelab/scanner")
    def tradelab_scanner(
        strategy: str = Query(default="call_spread"),
        min_rr: float = Query(default=1.5, ge=0.0, le=15.0),
        direction: str = Query(default="aligned"),
        vol_filter: str = Query(default="smart"),
        sector: str = Query(default=""),
        avoid_catalyst: bool = Query(default=False),
        limit: int = Query(default=25, ge=5, le=50),
        handle: str = Query(default="bud"),
        user: dict[str, Any] = Depends(allow_public_read),
    ) -> dict[str, Any]:
        from bfc.ops.options_scanner import scan_options_opportunities

        target_handle = ensure_handle_access(user, handle)
        return scan_options_opportunities(
            get_admin_db(),
            strategy=strategy,
            user_handle=target_handle,
            min_rr=min_rr,
            direction=direction,
            vol_filter=vol_filter,
            sector=sector,
            avoid_catalyst=avoid_catalyst,
            limit=limit,
        )

    @app.post("/api/tradelab/payoff")
    def tradelab_payoff(
        body: TradeLabPayoffRequest,
        _user: dict[str, Any] = Depends(allow_public_read),
    ) -> dict[str, Any]:
        try:
            return compute_custom_strategy_payoff(
                body.spot_px,
                body.legs,
                account_nav_usd=body.account_nav_usd,
                risk_pct=body.risk_pct,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/tradelab/execute")
    def tradelab_execute(
        body: TradeLabExecuteRequest,
        handle: str | None = Query(default=None),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        target = ensure_handle_access(user, handle or user.get("handle") or "bud")
        try:
            return execute_trade_lab_order(
                get_admin_db(),
                cfg,
                ticker=body.ticker,
                legs=body.legs,
                qty=body.qty,
                limit_price=body.limit_price,
                slot_index=body.slot_index,
                actor=target,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/briefing")
    def get_morning_briefing(
        handle: str = Query(default="bud"),
        user: dict[str, Any] = Depends(allow_public_read),
    ) -> dict[str, Any]:
        target_handle = ensure_handle_access(user, handle)
        data = build_morning_briefing(get_admin_db(), cfg, user_handle=target_handle, app_db=get_app_db())
        if user.get("is_public_viewer") and isinstance(data, dict):
            # Keep public Today showcase strictly free of private book/watchlists/broker balances/pending trade approvals
            data["pending_approvals"] = []
            data["alerts"] = []
            data["watchlists"] = []
            data["my_book"] = None
            data["portfolio_advisor"] = None
            data["alpaca_accounts"] = []
            data["public_showcase"] = True
        return data

    @app.get("/api/watchlists")
    def get_watchlists(
        handle: str = Query(default="bud"),
        user: dict[str, Any] = Depends(require_user),
    ) -> list[dict[str, Any]]:
        target_handle = ensure_handle_access(user, handle)
        return list_user_watchlists(get_admin_db(), user_handle=target_handle)

    @app.post("/api/watchlists")
    def create_watchlist_api(
        body: WatchlistCreateRequest,
        handle: str = Query(default="bud"),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        target_handle = ensure_handle_access(user, handle)
        try:
            return create_watchlist(
                get_admin_db(),
                user_handle=target_handle,
                name=body.name,
                description=body.description,
                color=body.color,
                tickers=body.tickers,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/watchlists/{wl_id}/items")
    def add_watchlist_item_api(
        wl_id: int,
        body: WatchlistItemRequest,
        handle: str = Query(default="bud"),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        target_handle = ensure_handle_access(user, handle)
        try:
            return add_watchlist_ticker(
                get_admin_db(),
                user_handle=target_handle,
                watchlist_id=wl_id,
                ticker=body.ticker,
                note=body.note,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/watchlists/{wl_id}/items/{ticker}")
    def remove_watchlist_item_api(
        wl_id: int,
        ticker: str,
        handle: str = Query(default="bud"),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        target_handle = ensure_handle_access(user, handle)
        ok = remove_watchlist_ticker(get_admin_db(), user_handle=target_handle, watchlist_id=wl_id, ticker=ticker)
        return {"removed": ok}

    @app.get("/api/alerts")
    def get_alerts_api(
        handle: str = Query(default="bud"),
        limit: int = Query(default=40, ge=1, le=100),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        target_handle = ensure_handle_access(user, handle)
        return list_user_alerts(get_admin_db(), user_handle=target_handle, limit=limit)

    @app.post("/api/alerts/scan")
    def scan_alerts_api(
        handle: str = Query(default="bud"),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        target_handle = ensure_handle_access(user, handle)
        res = scan_and_generate_alerts(get_admin_db(), user_handle=target_handle)
        cur = list_user_alerts(get_admin_db(), user_handle=target_handle, limit=40)
        return {**res, **cur}

    @app.post("/api/alerts/check-held")
    def check_held_alerts_api(
        handle: str = Query(default="bud"),
        send_email: bool = Query(default=False),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        from bfc.ops.held_alerts import scan_and_dispatch_held_alerts

        target_handle = ensure_handle_access(user, handle)
        res = scan_and_dispatch_held_alerts(
            get_admin_db(),
            get_app_db(),
            cfg,
            user_handle=target_handle,
            send_email=send_email,
        )
        cur = list_user_alerts(get_admin_db(), user_handle=target_handle, limit=40)
        return {**res, **cur}

    @app.post("/api/alerts/read")
    def read_alerts_api(
        alert_id: int | None = Query(default=None),
        handle: str = Query(default="bud"),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        target_handle = ensure_handle_access(user, handle)
        n = mark_alerts_read(get_admin_db(), user_handle=target_handle, alert_id=alert_id)
        return {"marked_read": n}

    @app.post("/api/backtest/run")
    def backtest_run_api(
        body: BacktestRunRequest,
        _user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        return run_strategy_backtest(
            get_admin_db(),
            days=body.days,
            universe_pack=body.universe_pack,
            min_abs_score=body.min_abs_score,
            direction_mode=body.direction_mode,
            stop_loss_pct=body.stop_loss_pct,
            take_profit_pct=body.take_profit_pct,
            max_hold_days=body.max_hold_days,
            max_positions=body.max_positions,
            position_size_pct=body.position_size_pct,
            run_grid=body.run_grid,
        )

    @app.get("/api/copilot/history")
    def copilot_history_api(
        handle: str = Query(default="bud"),
        user: dict[str, Any] = Depends(require_user),
    ) -> list[dict[str, Any]]:
        target_handle = ensure_handle_access(user, handle)
        return list_copilot_history(get_admin_db(), user_handle=target_handle)

    @app.post("/api/copilot/ask")
    def copilot_ask_api(
        body: CopilotAskRequest,
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        target_handle = ensure_handle_access(user, body.handle)
        try:
            return ask_bud_copilot(get_admin_db(), cfg, user_handle=target_handle, question=body.question)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # -------------------------------------------------------------------------
    # Self-Improvement Learning Engine & Data Intelligence Radar Endpoints
    # -------------------------------------------------------------------------
    @app.get("/api/learning/overview")
    def learning_overview_api(_user: dict[str, Any] = Depends(allow_public_read)) -> dict[str, Any]:
        from bfc.ops.learning import fetch_learning_overview

        return fetch_learning_overview(get_admin_db())

    @app.post("/api/learning/calibrate")
    def learning_calibrate_api(
        lookback_days: int = Query(default=180, ge=7, le=730),
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        from bfc.ops.learning import calibrate_all_desks

        return calibrate_all_desks(get_admin_db(), lookback_days=lookback_days)

    @app.post("/api/learning/postmortems/run")
    def learning_postmortems_api(
        limit: int = Query(default=12, ge=1, le=50),
        use_llm: bool = Query(default=True),
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        from bfc.llm.router import LLMRouter
        from bfc.ops.learning import generate_postmortems

        router = LLMRouter(cfg) if use_llm else None
        return generate_postmortems(get_admin_db(), router=router, limit=limit)

    @app.post("/api/learning/apply-weights")
    def learning_apply_weights_api(
        min_resolved: int = Query(default=20, ge=5, le=200),
        admin_user: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        from bfc.ops.learning import apply_calibrated_weights

        return apply_calibrated_weights(
            get_admin_db(),
            min_resolved=min_resolved,
            actor=str(admin_user.get("email") or "admin"),
        )

    @app.get("/api/data-intel/search")
    def data_intel_search_api(
        q: str = Query(default=""),
        ticker: str | None = Query(default=None),
        limit: int = Query(default=12, ge=1, le=30),
        _user: dict[str, Any] = Depends(allow_public_read),
    ) -> dict[str, Any]:
        from bfc.ingest.sec_intelligence import hybrid_search_filings

        hits = hybrid_search_filings(get_admin_db(), q, ticker=ticker, limit=limit)
        return {"query": q, "ticker": ticker, "count": len(hits), "matches": hits}

    @app.get("/api/data-intel/overview")
    def data_intel_overview_api(_user: dict[str, Any] = Depends(allow_public_read)) -> dict[str, Any]:
        db = get_admin_db()
        with db.connection() as conn:
            stats = conn.execute(
                """
                SELECT
                    (SELECT count(*) FROM document_embeddings) AS embedding_chunks,
                    (SELECT count(DISTINCT company_id) FROM document_embeddings) AS embedding_symbols,
                    (SELECT count(*) FROM sec_filing_diffs) AS sec_diffs_count,
                    (SELECT count(*) FROM sec_dilution_filings) AS dilution_count,
                    (SELECT count(*) FROM options_surface_daily) AS surface_rows,
                    (SELECT count(DISTINCT company_id) FROM options_surface_daily) AS surface_symbols,
                    (SELECT count(*) FROM sec_fails_to_deliver) AS ftd_rows,
                    (SELECT count(DISTINCT fund_cik) FROM institutional_holdings_13f) AS funds_13f_count,
                    (SELECT count(*) FROM earnings_history) AS earnings_rows,
                    (SELECT count(*) FROM macro_regime_daily) AS macro_regime_days,
                    (SELECT count(*) FROM activist_filings_13dg) AS activist_13dg_rows,
                    (SELECT count(*) FROM market_bars_1h) AS hourly_bars_rows,
                    (SELECT count(*) FROM earnings_transcripts) AS transcripts_count,
                    (SELECT count(DISTINCT company_id) FROM earnings_transcripts) AS transcripts_symbols
                """
            ).fetchone()

            recent_transcripts = conn.execute(
                """
                SELECT DISTINCT ON (et.company_id)
                       et.ticker, c.name, c.sector, et.fiscal_year, et.fiscal_quarter,
                       et.report_date, et.speaker_count, et.char_count,
                       et.tone_score::float8 AS tone_score, et.guidance_raised_flag,
                       et.uncertainty_hits, et.key_quotes_json
                FROM earnings_transcripts et
                JOIN companies c ON c.id = et.company_id
                ORDER BY et.company_id, et.fiscal_year DESC, et.fiscal_quarter DESC
                """
            ).fetchall()
            transcripts_sorted = sorted(
                [dict(r) for r in recent_transcripts],
                key=lambda x: (str(x["report_date"] or ""), abs(float(x["tone_score"] or 0.0))),
                reverse=True,
            )[:25]

            macro_regime = conn.execute(
                """
                SELECT obs_date, regime_label, yield_curve_10y2y, hy_oas_pct,
                       hy_oas_chg_20d, hy_oas_chg_60d, hy_oas_1y_peak, hy_oas_off_peak,
                       spread_phase, capitulation_index, vix, fed_funds, nfci, dgs10, summary
                FROM macro_regime_daily
                ORDER BY obs_date DESC
                LIMIT 1
                """
            ).fetchone()

            refi_stressed = conn.execute(
                """
                SELECT rp.ticker, c.name, c.sector, rp.refi_risk_score::float8 AS refi_risk_score,
                       rp.refi_tier, rp.net_debt_usd::float8 AS net_debt_usd,
                       rp.ttm_fcf_usd::float8 AS ttm_fcf_usd, rp.has_active_shelf_or_atm,
                       rp.credit_spread_note
                FROM company_refi_profiles rp
                JOIN companies c ON c.id = rp.company_id
                ORDER BY rp.refi_risk_score DESC, rp.net_debt_usd DESC NULLS LAST
                LIMIT 20
                """
            ).fetchall()

            activist_feed = conn.execute(
                """
                SELECT c.ticker, c.name, c.sector, a.form_type, a.filing_date,
                       a.filer_name, a.ownership_pct::float8 AS ownership_pct,
                       a.is_activist, a.headline_summary
                FROM activist_filings_13dg a
                JOIN companies c ON c.id = a.company_id
                ORDER BY a.is_activist DESC, a.filing_date DESC
                LIMIT 25
                """
            ).fetchall()

            earnings_streaks = conn.execute(
                """
                SELECT DISTINCT ON (eh.company_id)
                       c.ticker, c.name, c.sector, eh.reported_date, eh.fiscal_quarter,
                       eh.eps_actual::float8 AS eps_actual,
                       eh.eps_estimate::float8 AS eps_estimate,
                       eh.eps_surprise_pct::float8 AS eps_surprise_pct,
                       eh.beat_streak
                FROM earnings_history eh
                JOIN companies c ON c.id = eh.company_id
                ORDER BY eh.company_id, eh.reported_date DESC
                """
            ).fetchall()
            streaks_sorted = sorted(
                [dict(r) for r in earnings_streaks],
                key=lambda x: (abs(int(x["beat_streak"] or 0)), abs(float(x["eps_surprise_pct"] or 0.0))),
                reverse=True,
            )[:25]

            top_diffs = conn.execute(
                """
                SELECT c.ticker, c.name, c.sector, d.form_type, d.new_filing_date,
                       d.prev_filing_date, d.novelty_score::float8 AS novelty_score,
                       d.cosine_similarity::float8 AS cosine_similarity,
                       d.risk_word_delta, d.dilution_flag, d.added_excerpts
                FROM sec_filing_diffs d
                JOIN companies c ON c.id = d.company_id
                ORDER BY d.novelty_score DESC, d.new_filing_date DESC
                LIMIT 20
                """
            ).fetchall()

            dilution_feed = conn.execute(
                """
                SELECT c.ticker, c.name, c.sector, df.form_type, df.filing_date,
                       df.offering_usd::float8 AS offering_usd, df.is_atm_program,
                       df.is_shelf_reg, df.is_earnings_8k, df.headline_summary
                FROM sec_dilution_filings df
                JOIN companies c ON c.id = df.company_id
                WHERE df.is_shelf_reg OR df.is_atm_program OR df.offering_usd IS NOT NULL
                ORDER BY df.filing_date DESC
                LIMIT 25
                """
            ).fetchall()

            uoa_top = conn.execute(
                """
                SELECT DISTINCT ON (s.company_id)
                       c.ticker, c.name, c.sector, s.trade_date,
                       s.spot_price::float8 AS spot_price,
                       s.iv30::float8 AS iv30, s.skew_25d::float8 AS skew_25d,
                       s.term_slope::float8 AS term_slope,
                       s.iv_rank_252d::float8 AS iv_rank_252d,
                       s.put_call_vol_ratio::float8 AS put_call_vol_ratio,
                       s.uoa_score::float8 AS uoa_score, s.unusual_contracts_json
                FROM options_surface_daily s
                JOIN companies c ON c.id = s.company_id
                WHERE s.uoa_score > 0
                ORDER BY s.company_id, s.trade_date DESC
                """
            ).fetchall()
            uoa_sorted = sorted([dict(r) for r in uoa_top], key=lambda x: x["uoa_score"], reverse=True)[:25]

            ftd_top = conn.execute(
                """
                SELECT c.ticker, c.name, c.sector, f.settlement_date,
                       f.quantity, f.price::float8 AS price,
                       f.dollar_value_usd::float8 AS dollar_value_usd,
                       f.ftd_zscore_60d::float8 AS ftd_zscore_60d
                FROM sec_fails_to_deliver f
                JOIN companies c ON c.id = f.company_id
                WHERE f.settlement_date >= (SELECT max(settlement_date) - INTERVAL '21 days' FROM sec_fails_to_deliver)
                ORDER BY COALESCE(f.ftd_zscore_60d, 0) DESC, f.dollar_value_usd DESC NULLS LAST
                LIMIT 25
                """
            ).fetchall()

        return {
            "stats": dict(stats) if stats else {},
            "macro_regime": dict(macro_regime) if macro_regime else None,
            "sec_diffs": [dict(r) for r in top_diffs],
            "dilution_feed": [dict(r) for r in dilution_feed],
            "uoa_radar": uoa_sorted,
            "ftd_spikes": [dict(r) for r in ftd_top],
            "activist_13dg": [dict(r) for r in activist_feed],
            "earnings_streaks": streaks_sorted,
            "recent_transcripts": transcripts_sorted,
            "refi_stressed": [dict(r) for r in refi_stressed],
        }

    @app.get("/api/transcripts/{ticker}")
    def get_company_transcripts_api(
        ticker: str,
        limit: int = Query(default=12, ge=1, le=40),
        _user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        sym = ticker.strip().upper()
        with get_admin_db().connection() as conn:
            rows = conn.execute(
                """
                SELECT id, ticker, fiscal_year, fiscal_quarter, report_date, speaker_count,
                       char_count, tone_score::float8 AS tone_score, guidance_raised_flag,
                       uncertainty_hits, key_quotes_json,
                       left(transcript_text, 45000) AS transcript_text
                FROM earnings_transcripts
                WHERE ticker = %s
                ORDER BY fiscal_year DESC, fiscal_quarter DESC
                LIMIT %s
                """,
                (sym, int(limit)),
            ).fetchall()
        return {"ticker": sym, "count": len(rows), "transcripts": [dict(r) for r in rows]}

    # -------------------------------------------------------------------------
    # Regime-Conditioned Analog Matcher & 10-Year Cross-Regime Backtester
    # -------------------------------------------------------------------------
    @app.get("/api/analogs/match")
    def analogs_match_api(
        ticker: str = Query(default="NVDA"),
        window: int = Query(default=60, ge=15, le=120),
        min_chart_sim: float = Query(default=0.50, ge=0.1, le=0.95),
        top_k: int = Query(default=12, ge=3, le=25),
        _user: dict[str, Any] = Depends(allow_public_read),
    ) -> dict[str, Any]:
        from bfc.ops.regime_analogs import find_regime_conditioned_analogs

        try:
            return find_regime_conditioned_analogs(
                get_admin_db(),
                ticker=ticker,
                window_days=window,
                min_chart_sim=min_chart_sim,
                top_k=top_k,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/backtest/regime-matrix")
    def regime_backtest_matrix_api(
        universe_pack: str = Query(default="sp500"),
        years: int = Query(default=10, ge=3, le=15),
        signal_type: str = Query(default="trend_pullback"),
        hold_days: int = Query(default=40, ge=10, le=120),
        _user: dict[str, Any] = Depends(allow_public_read),
    ) -> dict[str, Any]:
        from bfc.ops.regime_analogs import run_regime_conditioned_backtest

        if signal_type not in ("trend_pullback", "breakout_52w", "oversold_bounce"):
            raise HTTPException(status_code=400, detail="Invalid signal_type")
        return run_regime_conditioned_backtest(
            get_admin_db(),
            universe_pack=universe_pack,
            years=years,
            signal_type=signal_type,
            hold_days=hold_days,
        )

    # -------------------------------------------------------------------------
    # Goldman-Style Thematic Basket & Autonomous Desk-Weight Tournament Lab
    # -------------------------------------------------------------------------
    @app.get("/api/themes/leaderboard")
    def themes_leaderboard_api(
        years: int = Query(default=5, ge=1, le=10),
        handle: str = Query(default="bud"),
        user: dict[str, Any] = Depends(allow_public_read),
    ) -> dict[str, Any]:
        from bfc.ops.thematic_lab import run_all_themes_leaderboard

        target = ensure_handle_access(user, handle)
        return run_all_themes_leaderboard(get_admin_db(), years=years, user_handle=target)

    @app.get("/api/themes/{basket_code}/tournament")
    def themes_tournament_api(
        basket_code: str,
        years: int = Query(default=5, ge=1, le=10),
        handle: str = Query(default="bud"),
        user: dict[str, Any] = Depends(allow_public_read),
    ) -> dict[str, Any]:
        from bfc.ops.thematic_lab import run_thematic_basket_tournament

        target = ensure_handle_access(user, handle)
        try:
            return run_thematic_basket_tournament(
                get_admin_db(), basket_code=basket_code, years=years, user_handle=target
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/primer/pdf")
    def download_primer_pdf(_user: dict[str, Any] = Depends(allow_public_read)):
        from fastapi.responses import FileResponse

        pdf_path = STATIC_DIR / "Bud_Fox_Capital_Quick_Start_Primer.pdf"
        if not pdf_path.exists():
            raise HTTPException(status_code=404, detail="Quick-Start Primer PDF not generated yet")
        return FileResponse(
            path=str(pdf_path),
            media_type="application/pdf",
            filename="Bud_Fox_Capital_Quick_Start_Primer.pdf",
        )

    @app.get("/api/primer/dual-graph-pdf")
    def download_dual_graph_pdf(_user: dict[str, Any] = Depends(allow_public_read)):
        from fastapi.responses import FileResponse

        pdf_path = STATIC_DIR / "Bud_Fox_Capital_Dual_Graph_Architecture.pdf"
        if not pdf_path.exists():
            raise HTTPException(status_code=404, detail="Dual-Graph Architecture PDF not generated yet")
        return FileResponse(
            path=str(pdf_path),
            media_type="application/pdf",
            filename="Bud_Fox_Capital_Dual_Graph_Architecture.pdf",
        )

    @app.post("/api/ops/screen")
    def trigger_screen(_admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        screener = Tier1Screener(cfg, get_admin_db())
        cands = screener.scan_candidates()
        exps = screener.spawn_triggered_explorations(cands)
        return {
            "candidates": [
                {"ticker": c.ticker, "bucket": c.pack_bucket, "score": c.score, "reasons": c.reasons}
                for c in cands
            ],
            "spawned_explorations": exps,
        }

    @app.post("/api/ops/trigger-company/{ticker}")
    def trigger_single_company(ticker: str, _admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        db = get_admin_db()
        sym = ticker.strip().upper()
        with db.connection() as conn:
            comp = conn.execute("SELECT id, ticker, sector FROM companies WHERE ticker = %s", (sym,)).fetchone()
            if not comp:
                raise HTTPException(status_code=404, detail=f"Ticker '{sym}' not found")
            row = conn.execute(
                """
                INSERT INTO explorations (company_id, title, mandate, trigger_source, status, token_budget)
                VALUES (%s, %s, %s, 'manual', 'open', %s)
                RETURNING id
                """,
                (
                    comp["id"],
                    f"{sym} Manual Multi-Desk Deep Dive",
                    f"Operator-triggered full multi-desk investigation of {sym} ({comp['sector']}).",
                    cfg.ticker_budget_tokens,
                ),
            ).fetchone()
            assert row is not None
            exp_id = row["id"]
            node = conn.execute(
                """
                INSERT INTO exploration_nodes (exploration_id, kind, state, origin, payload)
                VALUES (%s, 'mandate', 'open', 'human', %s::jsonb)
                RETURNING id
                """,
                (exp_id, json.dumps({"ticker": sym, "manual": True, "force_refresh": True, "high_priority": True})),
            ).fetchone()
            assert node is not None
            conn.execute(
                "INSERT INTO exploration_anchors (node_id, company_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (node["id"], comp["id"]),
            )
            conn.commit()
        rs = _fetch_company_research_status(db, int(comp["id"]))
        return {"exploration_id": exp_id, "ticker": sym, "status": "open", "research_status": rs}

    return app


app = create_app()
