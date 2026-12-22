"""Interactive Brokers (IBKR) Execution Bridge — Paper Tracking & Human-Gated Live Safety.

Connects to an internal headless IB Gateway (`ib_async`, port 4002 Paper / 4001 Live).
Design guarantees:
  1. Paper-First Lock: `trading_mode='paper'` refuses live ports (4001/7496) and refuses any
     connected IBKR account whose ID does not start with `DU` (IBKR's paper account prefix).
  2. Human-Gated Live Lock: `trading_mode='live'` requires `IBKR_LIVE_TRADING_ENABLED=true`,
     explicit `live_confirmed=True` on the human approval request, and PERMANENTLY blocks
     automated Model Portfolios (`source_type='model_portfolio'`) from routing live orders.
  3. Multi-Portfolio Attribution via `orderRef`: One IBKR Paper account (`DU...`) can execute
     and attribute fills across all 6 Model Portfolios + manual approvals using tags like
     `bfc:big3_options_050` and `bfc:manual_bud`.
  4. Atomic Vertical Option Spreads (`BAG` combos) + Equity Bracket Orders (Entry + SL + TP).
  5. Persistent Emergency Kill Switch (`broker_settings.kill_switch`) + `reqGlobalCancel()`.
"""

from __future__ import annotations

import json
import logging
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator, Mapping, Sequence

from bfc.config import Settings
from bfc.db import Database

log = logging.getLogger("bfc.ops.ibkr")

LIVE_PORTS = {4001, 7496}
PAPER_PORTS = {4002, 4004, 7497}


def format_order_ref(source_type: str, code_or_handle: str) -> str:
    """Builds a clean IBKR `orderRef` tag (<= 32 chars) for multi-portfolio attribution."""
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(code_or_handle or "unknown")).strip("_")
    prefix = "bfc_m" if source_type == "model_portfolio" else ("bfc_a" if source_type == "approval" else "bfc")
    return f"{prefix}:{clean}"[:32]


def normalize_ibkr_expiry(expiry: str) -> str:
    """Converts `YYYY-MM-DD` or `YYYYMMDD` into IBKR `YYYYMMDD` contract date."""
    digits = re.sub(r"[^0-9]", "", str(expiry or ""))
    if len(digits) != 8:
        raise ValueError(f"Invalid option expiry date for IBKR: {expiry!r}")
    return digits


def build_combo_legs_spec(ticker: str, legs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Validates and normalizes a 2-leg vertical option spread specification for IBKR BAG routing."""
    if len(legs) != 2:
        raise ValueError(f"IBKR vertical spread requires exactly 2 legs, got {len(legs)}")
    sym = ticker.strip().upper()
    out: list[dict[str, Any]] = []
    for raw in legs:
        side = str(raw.get("side") or "").upper()
        if side not in ("BUY", "SELL"):
            raise ValueError(f"Invalid leg side: {side!r}")
        right_raw = str(raw.get("right") or "").upper()
        right = "C" if right_raw.startswith("C") else ("P" if right_raw.startswith("P") else "")
        if not right:
            raise ValueError(f"Invalid option right: {right_raw!r}")
        strike = float(raw.get("strike") or 0.0)
        if strike <= 0:
            raise ValueError(f"Invalid strike price: {strike}")
        expiry = normalize_ibkr_expiry(str(raw.get("expiry") or ""))
        mid = float(raw.get("mid") or 0.0)
        out.append(
            {
                "symbol": sym,
                "side": side,
                "right": right,
                "strike": strike,
                "expiry": expiry,
                "ratio": 1,
                "mid": round(mid, 4),
            }
        )
    sides = {l["side"] for l in out}
    if sides != {"BUY", "SELL"}:
        raise ValueError("Vertical spread must have one BUY leg and one SELL leg")
    return out


def validate_order_safety(
    *,
    trading_mode: str,
    live_trading_enabled: bool,
    port: int,
    account_id: str,
    source_type: str,
    notional_usd: float,
    max_order_usd: float,
    daily_orders_submitted: int,
    max_daily_orders: int,
    kill_switch: bool,
    live_confirmed: bool = False,
) -> tuple[bool, str | None]:
    """Pure institutional safety validator enforced before ANY order touches IBKR."""
    if kill_switch:
        return False, "BLOCKED: Emergency Kill Switch is ACTIVE. Disable Kill Switch before routing orders."

    mode = (trading_mode or "paper").strip().lower()
    if mode not in ("paper", "live"):
        return False, f"BLOCKED: Unsupported IBKR trading mode '{mode}'."

    if mode == "paper":
        if int(port) in LIVE_PORTS:
            return False, f"BLOCKED: Paper mode cannot connect to live IBKR port {port}."
        if account_id and not account_id.upper().startswith("DU"):
            return False, f"BLOCKED: Paper mode requires a DU* paper account ID (got '{account_id}')."
    else:
        if not live_trading_enabled:
            return False, "BLOCKED: IBKR_LIVE_TRADING_ENABLED is false — live execution is locked."
        if source_type == "model_portfolio":
            return False, "BLOCKED: Automated Model Portfolios are strictly paper-only and cannot route LIVE orders."
        if not live_confirmed:
            return False, "BLOCKED: Live orders require explicit human confirmation (`live_confirmed=true`)."
        if account_id and account_id.upper().startswith("DU"):
            return False, f"BLOCKED: Live mode connected to paper account '{account_id}'."

    if notional_usd <= 0:
        return False, "BLOCKED: Order notional must be positive."
    if notional_usd > max_order_usd:
        return False, f"BLOCKED: Order notional ${notional_usd:,.2f} exceeds max cap ${max_order_usd:,.2f}."
    if daily_orders_submitted >= max_daily_orders:
        return False, f"BLOCKED: Daily IBKR order cap reached ({daily_orders_submitted}/{max_daily_orders})."

    return True, None


def get_broker_settings(db: Database, settings: Settings) -> dict[str, Any]:
    """Reads persistent `broker_settings` row merged with env defaults."""
    with db.connection() as conn:
        row = conn.execute("SELECT * FROM broker_settings WHERE id = 1").fetchone()
    if row:
        return {
            "kill_switch": bool(row["kill_switch"]),
            "max_order_usd": float(row["max_order_usd"]),
            "max_daily_orders": int(row["max_daily_orders"]),
            "auto_mirror_enabled": bool(row["auto_mirror_enabled"]),
            "updated_by": row["updated_by"],
            "updated_at": str(row["updated_at"]),
        }
    return {
        "kill_switch": False,
        "max_order_usd": float(settings.ibkr_max_order_usd),
        "max_daily_orders": int(settings.ibkr_max_daily_orders),
        "auto_mirror_enabled": False,
        "updated_by": "env_default",
        "updated_at": None,
    }


def update_broker_settings(
    db: Database,
    *,
    actor: str,
    kill_switch: bool | None = None,
    max_order_usd: float | None = None,
    max_daily_orders: int | None = None,
    auto_mirror_enabled: bool | None = None,
) -> dict[str, Any]:
    """Updates persistent runtime broker guardrails."""
    with db.connection() as conn:
        row = conn.execute(
            """
            UPDATE broker_settings
            SET kill_switch = COALESCE(%s, kill_switch),
                max_order_usd = COALESCE(%s, max_order_usd),
                max_daily_orders = COALESCE(%s, max_daily_orders),
                auto_mirror_enabled = COALESCE(%s, auto_mirror_enabled),
                updated_by = %s,
                updated_at = now()
            WHERE id = 1
            RETURNING *
            """,
            (kill_switch, max_order_usd, max_daily_orders, auto_mirror_enabled, actor),
        ).fetchone()
        conn.commit()
    assert row is not None
    return {
        "kill_switch": bool(row["kill_switch"]),
        "max_order_usd": float(row["max_order_usd"]),
        "max_daily_orders": int(row["max_daily_orders"]),
        "auto_mirror_enabled": bool(row["auto_mirror_enabled"]),
        "updated_by": row["updated_by"],
        "updated_at": str(row["updated_at"]),
    }


def list_broker_orders(
    db: Database,
    *,
    limit: int = 80,
    created_by: str | None = None,
    include_system_for_founder: bool = False,
) -> list[dict[str, Any]]:
    """Lists recent broker order previews, submissions, fills, and blocked attempts (optionally user-scoped)."""
    where_sql = ""
    params: list[Any] = []
    if created_by:
        actor = created_by.strip().lower()
        if include_system_for_founder and actor == "bud":
            where_sql = "WHERE LOWER(COALESCE(created_by, '')) IN (%s, 'model_rebalancer', 'admin', 'system', '')"
            params.append(actor)
        else:
            where_sql = "WHERE LOWER(COALESCE(created_by, '')) = %s"
            params.append(actor)
    params.append(limit)
    with db.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT id, broker, trading_mode, account_id, order_ref, source_type, source_id,
                   ticker, structure_kind, side, quantity::float8 AS quantity, order_type,
                   limit_px::float8 AS limit_px, stop_px::float8 AS stop_px, target_px::float8 AS target_px,
                   notional_usd::float8 AS notional_usd, legs_json, ibkr_order_id, ibkr_perm_id,
                   status, fill_px::float8 AS fill_px, commission_usd::float8 AS commission_usd,
                   whatif_margin_impact_usd::float8 AS whatif_margin_impact_usd,
                   error_message, created_by, created_at
            FROM broker_orders
            {where_sql}
            ORDER BY created_at DESC
            LIMIT %s
            """,
            tuple(params),
        ).fetchall()
    return [dict(r) for r in rows]


class IBKRBridge:
    """Headless Interactive Brokers Gateway bridge (`ib_async`)."""

    def __init__(self, settings: Settings) -> None:
        self._s = settings

    @property
    def is_enabled(self) -> bool:
        return bool(self._s.ibkr_enabled)

    @property
    def trading_mode(self) -> str:
        return (self._s.ibkr_trading_mode or "paper").strip().lower()

    @contextmanager
    def _connect(self, *, client_id_offset: int = 0, timeout: float = 4.0) -> Iterator[Any]:
        """Opens a short-lived thread-safe `ib_async.IB` session to internal IB Gateway."""
        if not self.is_enabled:
            raise RuntimeError("IBKR Gateway is not enabled (set IBKR_ENABLED=true in .env).")
        from ib_async import IB  # lazy import so unit tests run with zero event-loop overhead

        ib = IB()
        try:
            ib.connect(
                host=self._s.ibkr_host,
                port=int(self._s.ibkr_port),
                clientId=int(self._s.ibkr_client_id) + int(client_id_offset),
                timeout=timeout,
                readonly=False,
            )
            yield ib
        finally:
            if ib.isConnected():
                ib.disconnect()

    def _count_daily_orders(self, db: Database) -> int:
        with db.connection() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM broker_orders
                WHERE status IN ('submitted', 'filled')
                  AND created_at >= date_trunc('day', now() AT TIME ZONE 'UTC')
                """
            ).fetchone()
        return int(row["cnt"] or 0) if row else 0

    def _record_order(self, db: Database, payload: dict[str, Any]) -> int:
        with db.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO broker_orders (
                    broker, trading_mode, account_id, order_ref, source_type, source_id,
                    company_id, ticker, structure_kind, side, quantity, order_type,
                    limit_px, stop_px, target_px, notional_usd, legs_json,
                    ibkr_order_id, ibkr_perm_id, status, fill_px, commission_usd,
                    whatif_margin_impact_usd, error_message, created_by
                )
                VALUES (
                    'ibkr', %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s::jsonb,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s
                )
                RETURNING id
                """,
                (
                    payload.get("trading_mode", self.trading_mode),
                    payload.get("account_id", ""),
                    payload["order_ref"],
                    payload["source_type"],
                    payload.get("source_id"),
                    payload.get("company_id"),
                    payload["ticker"],
                    payload["structure_kind"],
                    payload["side"],
                    payload["quantity"],
                    payload.get("order_type", "LMT"),
                    payload.get("limit_px"),
                    payload.get("stop_px"),
                    payload.get("target_px"),
                    payload.get("notional_usd"),
                    json.dumps(payload.get("legs_json") or []),
                    payload.get("ibkr_order_id"),
                    payload.get("ibkr_perm_id"),
                    payload["status"],
                    payload.get("fill_px"),
                    payload.get("commission_usd"),
                    payload.get("whatif_margin_impact_usd"),
                    payload.get("error_message"),
                    payload.get("created_by", "system"),
                ),
            ).fetchone()
            conn.commit()
        assert row is not None
        return int(row["id"])

    def get_status_and_account(self, db: Database) -> dict[str, Any]:
        """Returns live IBKR Gateway connection status, NAV, buying power, positions, and guardrails."""
        cfg_db = get_broker_settings(db, self._s)
        daily_orders = self._count_daily_orders(db)
        base: dict[str, Any] = {
            "broker": "Interactive Brokers (IBKR)",
            "enabled": self.is_enabled,
            "connected": False,
            "trading_mode": self.trading_mode,
            "live_trading_enabled": bool(self._s.ibkr_live_trading_enabled),
            "host": self._s.ibkr_host,
            "port": int(self._s.ibkr_port),
            "account_id": self._s.ibkr_account_id or None,
            "guardrails": {
                **cfg_db,
                "daily_orders_submitted": daily_orders,
            },
            "account": None,
            "positions": [],
            "open_orders": [],
            "connection_note": (
                "IB Gateway standby — add IBKR_ENABLED=true + TWS_USERID/TWS_PASSWORD in .env and start the `ib-gateway` profile to connect."
                if not self.is_enabled
                else None
            ),
            "as_of_ts": datetime.now(timezone.utc).isoformat(),
        }
        if not self.is_enabled:
            return base

        try:
            with self._connect(client_id_offset=1, timeout=3.5) as ib:
                accts = ib.managedAccounts() or []
                acct_id = self._s.ibkr_account_id or (accts[0] if accts else "")
                summary_map: dict[str, float] = {}
                for row in ib.accountSummary(acct_id):
                    if row.tag in (
                        "NetLiquidation",
                        "BuyingPower",
                        "TotalCashValue",
                        "GrossPositionValue",
                        "MaintMarginReq",
                        "InitMarginReq",
                        "UnrealizedPnL",
                        "RealizedPnL",
                    ):
                        try:
                            summary_map[row.tag] = round(float(row.value), 2)
                        except (TypeError, ValueError):
                            pass

                positions = []
                for pos in ib.positions():
                    if acct_id and pos.account != acct_id:
                        continue
                    c = pos.contract
                    positions.append(
                        {
                            "symbol": c.symbol,
                            "sec_type": c.secType,
                            "expiry": getattr(c, "lastTradeDateOrContractMonth", None) or None,
                            "strike": float(c.strike) if getattr(c, "strike", 0) else None,
                            "right": getattr(c, "right", None) or None,
                            "quantity": float(pos.position),
                            "avg_cost": round(float(pos.avgCost), 4),
                        }
                    )

                open_orders = []
                for tr in ib.openTrades():
                    open_orders.append(
                        {
                            "order_id": tr.order.orderId,
                            "symbol": tr.contract.symbol,
                            "action": tr.order.action,
                            "qty": float(tr.order.totalQuantity),
                            "order_type": tr.order.orderType,
                            "lmt_price": float(tr.order.lmtPrice) if tr.order.lmtPrice else None,
                            "order_ref": tr.order.orderRef,
                            "status": tr.orderStatus.status,
                        }
                    )

                base["connected"] = True
                base["account_id"] = acct_id
                base["account"] = summary_map
                base["positions"] = positions
                base["open_orders"] = open_orders
                base["connection_note"] = f"Connected to IB Gateway ({self.trading_mode.upper()} · {acct_id})"
        except Exception as exc:  # noqa: BLE001
            base["connection_note"] = f"IB Gateway unreachable at {self._s.ibkr_host}:{self._s.ibkr_port} ({exc})"
        return base

    def preview_order_whatif(
        self,
        db: Database,
        *,
        ticker: str,
        structure_kind: str,
        direction: str,
        notional_usd: float,
        spot_px: float | None = None,
        legs: Sequence[Mapping[str, Any]] | None = None,
        source_type: str = "approval",
        code_or_handle: str = "bud",
    ) -> dict[str, Any]:
        """Simulates margin impact & commission via IBKR `whatIfOrder` (with deterministic offline fallback)."""
        sym = ticker.strip().upper()
        order_ref = format_order_ref(source_type, code_or_handle)
        cfg_db = get_broker_settings(db, self._s)
        daily_orders = self._count_daily_orders(db)

        is_spread = structure_kind in ("call_spread", "put_spread") and legs and len(legs) == 2
        side = "BUY" if (is_spread or direction == "bullish") else "SELL"
        norm_legs = build_combo_legs_spec(sym, legs) if is_spread and legs else []

        if is_spread:
            buy_leg = next(l for l in norm_legs if l["side"] == "BUY")
            sell_leg = next(l for l in norm_legs if l["side"] == "SELL")
            net_debit = round(max(0.05, buy_leg["mid"] - sell_leg["mid"]), 2)
            qty = max(1, int(round(notional_usd / max(10.0, net_debit * 100.0))))
            est_notional = round(qty * net_debit * 100.0, 2)
            est_commission = round(qty * 2 * 0.65, 2)
            est_margin = est_notional  # debit spread max risk = debit paid
        else:
            px = max(0.01, float(spot_px or 100.0))
            qty = max(1, int(round(notional_usd / px)))
            est_notional = round(qty * px, 2)
            est_commission = round(max(1.0, qty * 0.005), 2)
            est_margin = round(est_notional * (0.50 if side == "SELL" else 0.25), 2)

        acct_id = self._s.ibkr_account_id or ""
        safe_ok, safe_err = validate_order_safety(
            trading_mode=self.trading_mode,
            live_trading_enabled=self._s.ibkr_live_trading_enabled,
            port=int(self._s.ibkr_port),
            account_id=acct_id,
            source_type=source_type,
            notional_usd=est_notional,
            max_order_usd=cfg_db["max_order_usd"],
            daily_orders_submitted=daily_orders,
            max_daily_orders=cfg_db["max_daily_orders"],
            kill_switch=cfg_db["kill_switch"],
            live_confirmed=(self.trading_mode == "paper"),
        )

        # Try real IBKR `whatIfOrder` if connected
        live_whatif = False
        if self.is_enabled:
            try:
                from ib_async import Bag, ComboLeg, LimitOrder, MarketOrder, Option, Stock

                with self._connect(client_id_offset=2, timeout=4.0) as ib:
                    accts = ib.managedAccounts() or []
                    acct_id = acct_id or (accts[0] if accts else "")
                    if is_spread:
                        opt_contracts = [
                            Option(sym, l["expiry"], l["strike"], l["right"], "SMART") for l in norm_legs
                        ]
                        qualified = ib.qualifyContracts(*opt_contracts)
                        if len(qualified) == 2:
                            bag = Bag(
                                symbol=sym,
                                exchange="SMART",
                                currency="USD",
                                comboLegs=[
                                    ComboLeg(conId=q.conId, ratio=1, action=l["side"], exchange="SMART")
                                    for q, l in zip(qualified, norm_legs)
                                ],
                            )
                            order = LimitOrder("BUY", qty, net_debit, orderRef=order_ref)
                            state = ib.whatIfOrder(bag, order)
                            if state:
                                est_margin = round(abs(float(state.initMarginChange or est_margin)), 2)
                                if state.commission and float(state.commission) < 1e9:
                                    est_commission = round(float(state.commission), 2)
                                live_whatif = True
                    else:
                        stk = Stock(sym, "SMART", "USD")
                        ib.qualifyContracts(stk)
                        order = MarketOrder(side, qty, orderRef=order_ref)
                        state = ib.whatIfOrder(stk, order)
                        if state:
                            est_margin = round(abs(float(state.initMarginChange or est_margin)), 2)
                            if state.commission and float(state.commission) < 1e9:
                                est_commission = round(float(state.commission), 2)
                            live_whatif = True
            except Exception as exc:  # noqa: BLE001
                log.warning("IBKR whatIf fallback for %s: %s", sym, exc)

        return {
            "ticker": sym,
            "structure_kind": structure_kind,
            "side": side,
            "quantity": qty,
            "order_ref": order_ref,
            "trading_mode": self.trading_mode,
            "account_id": acct_id or "(pending IB Gateway)",
            "estimated_notional_usd": est_notional,
            "estimated_margin_impact_usd": est_margin,
            "estimated_commission_usd": est_commission,
            "ibkr_live_whatif": live_whatif,
            "legs": norm_legs,
            "safety_ok": safe_ok,
            "safety_message": safe_err,
        }

    def submit_order(
        self,
        db: Database,
        *,
        company_id: int | None,
        ticker: str,
        structure_kind: str,
        direction: str,
        notional_usd: float,
        spot_px: float | None = None,
        stop_px: float | None = None,
        target_px: float | None = None,
        legs: Sequence[Mapping[str, Any]] | None = None,
        source_type: str = "approval",
        source_id: str | None = None,
        code_or_handle: str = "bud",
        created_by: str = "bud",
        live_confirmed: bool = False,
    ) -> dict[str, Any]:
        """Routes a validated equity (with optional bracket) or atomic 2-leg option spread to IBKR."""
        sym = ticker.strip().upper()
        order_ref = format_order_ref(source_type, code_or_handle)
        cfg_db = get_broker_settings(db, self._s)
        daily_orders = self._count_daily_orders(db)

        is_spread = structure_kind in ("call_spread", "put_spread") and legs and len(legs) == 2
        side = "BUY" if (is_spread or direction == "bullish") else "SELL"
        norm_legs = build_combo_legs_spec(sym, legs) if is_spread and legs else []

        if is_spread:
            buy_leg = next(l for l in norm_legs if l["side"] == "BUY")
            sell_leg = next(l for l in norm_legs if l["side"] == "SELL")
            limit_px = round(max(0.05, buy_leg["mid"] - sell_leg["mid"]), 2)
            qty = max(1, int(round(notional_usd / max(10.0, limit_px * 100.0))))
            actual_notional = round(qty * limit_px * 100.0, 2)
            order_type = "LMT"
        else:
            px = max(0.01, float(spot_px or 100.0))
            qty = max(1, int(round(notional_usd / px)))
            actual_notional = round(qty * px, 2)
            limit_px = None
            order_type = "MKT"

        # Pre-connect safety check
        safe_ok, safe_err = validate_order_safety(
            trading_mode=self.trading_mode,
            live_trading_enabled=self._s.ibkr_live_trading_enabled,
            port=int(self._s.ibkr_port),
            account_id=self._s.ibkr_account_id or "",
            source_type=source_type,
            notional_usd=actual_notional,
            max_order_usd=cfg_db["max_order_usd"],
            daily_orders_submitted=daily_orders,
            max_daily_orders=cfg_db["max_daily_orders"],
            kill_switch=cfg_db["kill_switch"],
            live_confirmed=live_confirmed,
        )
        if not safe_ok:
            oid = self._record_order(
                db,
                {
                    "trading_mode": self.trading_mode,
                    "account_id": self._s.ibkr_account_id or "",
                    "order_ref": order_ref,
                    "source_type": source_type,
                    "source_id": source_id,
                    "company_id": company_id,
                    "ticker": sym,
                    "structure_kind": structure_kind,
                    "side": side,
                    "quantity": qty,
                    "order_type": order_type,
                    "limit_px": limit_px,
                    "stop_px": stop_px,
                    "target_px": target_px,
                    "notional_usd": actual_notional,
                    "legs_json": norm_legs,
                    "status": "blocked",
                    "error_message": safe_err,
                    "created_by": created_by,
                },
            )
            return {"broker_order_id": oid, "status": "blocked", "error": safe_err}

        if not self.is_enabled:
            msg = "IB Gateway not enabled yet (set IBKR_ENABLED=true in .env to route orders)."
            oid = self._record_order(
                db,
                {
                    "trading_mode": self.trading_mode,
                    "account_id": "",
                    "order_ref": order_ref,
                    "source_type": source_type,
                    "source_id": source_id,
                    "company_id": company_id,
                    "ticker": sym,
                    "structure_kind": structure_kind,
                    "side": side,
                    "quantity": qty,
                    "order_type": order_type,
                    "limit_px": limit_px,
                    "stop_px": stop_px,
                    "target_px": target_px,
                    "notional_usd": actual_notional,
                    "legs_json": norm_legs,
                    "status": "blocked",
                    "error_message": msg,
                    "created_by": created_by,
                },
            )
            return {"broker_order_id": oid, "status": "blocked", "error": msg}

        try:
            from ib_async import Bag, ComboLeg, LimitOrder, MarketOrder, Option, Stock, StopOrder

            with self._connect(client_id_offset=3, timeout=5.0) as ib:
                accts = ib.managedAccounts() or []
                acct_id = self._s.ibkr_account_id or (accts[0] if accts else "")

                # Re-validate with live connected account ID (hard DU* check in paper mode!)
                safe_ok2, safe_err2 = validate_order_safety(
                    trading_mode=self.trading_mode,
                    live_trading_enabled=self._s.ibkr_live_trading_enabled,
                    port=int(self._s.ibkr_port),
                    account_id=acct_id,
                    source_type=source_type,
                    notional_usd=actual_notional,
                    max_order_usd=cfg_db["max_order_usd"],
                    daily_orders_submitted=daily_orders,
                    max_daily_orders=cfg_db["max_daily_orders"],
                    kill_switch=cfg_db["kill_switch"],
                    live_confirmed=live_confirmed,
                )
                if not safe_ok2:
                    oid = self._record_order(
                        db,
                        {
                            "trading_mode": self.trading_mode,
                            "account_id": acct_id,
                            "order_ref": order_ref,
                            "source_type": source_type,
                            "source_id": source_id,
                            "company_id": company_id,
                            "ticker": sym,
                            "structure_kind": structure_kind,
                            "side": side,
                            "quantity": qty,
                            "order_type": order_type,
                            "limit_px": limit_px,
                            "notional_usd": actual_notional,
                            "legs_json": norm_legs,
                            "status": "blocked",
                            "error_message": safe_err2,
                            "created_by": created_by,
                        },
                    )
                    return {"broker_order_id": oid, "status": "blocked", "error": safe_err2}

                if is_spread:
                    opt_contracts = [Option(sym, l["expiry"], l["strike"], l["right"], "SMART") for l in norm_legs]
                    qualified = ib.qualifyContracts(*opt_contracts)
                    if len(qualified) != 2:
                        raise RuntimeError(f"Could not qualify both IBKR option contracts for {sym}")
                    contract = Bag(
                        symbol=sym,
                        exchange="SMART",
                        currency="USD",
                        comboLegs=[
                            ComboLeg(conId=q.conId, ratio=1, action=l["side"], exchange="SMART")
                            for q, l in zip(qualified, norm_legs)
                        ],
                    )
                    order = LimitOrder("BUY", qty, limit_px, account=acct_id, orderRef=order_ref)
                    trade = ib.placeOrder(contract, order)
                else:
                    contract = Stock(sym, "SMART", "USD")
                    ib.qualifyContracts(contract)
                    parent = MarketOrder(side, qty, account=acct_id, orderRef=order_ref)
                    if stop_px and target_px:
                        parent.transmit = False
                        trade = ib.placeOrder(contract, parent)
                        exit_side = "SELL" if side == "BUY" else "BUY"
                        tp = LimitOrder(exit_side, qty, round(float(target_px), 2), account=acct_id, orderRef=order_ref)
                        tp.parentId = parent.orderId
                        tp.transmit = False
                        sl = StopOrder(exit_side, qty, round(float(stop_px), 2), account=acct_id, orderRef=order_ref)
                        sl.parentId = parent.orderId
                        sl.transmit = True
                        ib.placeOrder(contract, tp)
                        ib.placeOrder(contract, sl)
                    else:
                        trade = ib.placeOrder(contract, parent)

                ib.sleep(1.0)
                st = str(trade.orderStatus.status or "Submitted")
                mapped_status = "filled" if st.lower() == "filled" else "submitted"
                fill_px = float(trade.orderStatus.avgFillPrice) if trade.orderStatus.avgFillPrice else None
                oid = self._record_order(
                    db,
                    {
                        "trading_mode": self.trading_mode,
                        "account_id": acct_id,
                        "order_ref": order_ref,
                        "source_type": source_type,
                        "source_id": source_id,
                        "company_id": company_id,
                        "ticker": sym,
                        "structure_kind": structure_kind,
                        "side": side,
                        "quantity": qty,
                        "order_type": order_type,
                        "limit_px": limit_px,
                        "stop_px": stop_px,
                        "target_px": target_px,
                        "notional_usd": actual_notional,
                        "legs_json": norm_legs,
                        "ibkr_order_id": int(trade.order.orderId),
                        "ibkr_perm_id": int(trade.orderStatus.permId or 0) or None,
                        "status": mapped_status,
                        "fill_px": fill_px,
                        "created_by": created_by,
                    },
                )
                return {
                    "broker_order_id": oid,
                    "ibkr_order_id": int(trade.order.orderId),
                    "account_id": acct_id,
                    "order_ref": order_ref,
                    "status": mapped_status,
                    "fill_px": fill_px,
                }
        except Exception as exc:  # noqa: BLE001
            oid = self._record_order(
                db,
                {
                    "trading_mode": self.trading_mode,
                    "account_id": self._s.ibkr_account_id or "",
                    "order_ref": order_ref,
                    "source_type": source_type,
                    "source_id": source_id,
                    "company_id": company_id,
                    "ticker": sym,
                    "structure_kind": structure_kind,
                    "side": side,
                    "quantity": qty,
                    "order_type": order_type,
                    "limit_px": limit_px,
                    "notional_usd": actual_notional,
                    "legs_json": norm_legs,
                    "status": "rejected",
                    "error_message": str(exc)[:400],
                    "created_by": created_by,
                },
            )
            return {"broker_order_id": oid, "status": "rejected", "error": str(exc)}

    def trigger_kill_switch(self, db: Database, *, enabled: bool, actor: str) -> dict[str, Any]:
        """Activates/deactivates persistent Emergency Kill Switch; cancels all open IBKR orders when enabled."""
        updated = update_broker_settings(db, actor=actor, kill_switch=enabled)
        cancelled_remote = False
        if enabled and self.is_enabled:
            try:
                with self._connect(client_id_offset=4, timeout=3.5) as ib:
                    ib.reqGlobalCancel()
                    ib.sleep(0.5)
                    cancelled_remote = True
            except Exception as exc:  # noqa: BLE001
                log.warning("Kill switch remote cancel skipped: %s", exc)
        return {**updated, "cancelled_remote_orders": cancelled_remote}
