"""Institutional Alpaca Paper Trading Execution Bridge (Equities, Shorts, Level-3 Multi-Leg Options & Crypto).

Strictly enforces paper-trading URLs (`paper-api.alpaca.markets`) by default,
logs every submitted/blocked order into `broker_orders` with `order_ref`
multi-portfolio attribution, respects the persistent `broker_settings` Kill
Switch & order caps, and supports:
  - US Equities (Long & Short) with optional Stop-Loss / Take-Profit brackets
  - Atomic Level-3 Multi-Leg Options Spreads (`order_class="mleg"`) via OCC symbols
  - 24/7 Spot Crypto (`BTC/USD`, `ETH/USD`, `SOL/USD`, long spot)
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from typing import Any, Mapping, Sequence

import httpx

from bfc.config import Settings
from bfc.db import Database
from bfc.ops.ibkr import format_order_ref, get_broker_settings

log = logging.getLogger("bfc.ops.alpaca")


def mask_api_key(api_key: str) -> str:
    """Returns a non-sensitive display hint like 'PK35••••9YE1'."""
    k = (api_key or "").strip()
    if len(k) <= 8:
        return "••••"
    return f"{k[:4]}••••{k[-4:]}"


def validate_paper_alpaca_url(url: str | None) -> str:
    """Strictly allows ONLY Alpaca Paper Trading endpoints (blocks live-money URLs)."""
    raw = (url or "https://paper-api.alpaca.markets").strip().rstrip("/")
    if raw.endswith("/v2"):
        raw = raw[:-3]
    if not raw.startswith("https://") or "paper-api.alpaca.markets" not in raw.lower():
        raise ValueError("Only Alpaca Paper Trading URLs (https://paper-api.alpaca.markets) are permitted.")
    return "https://paper-api.alpaca.markets"


def _vault_passphrase(settings: Settings) -> str:
    """Derives the pgcrypto symmetric key strictly from dedicated BFC_VAULT_KEY (never session_secret)."""
    raw = (settings.vault_key or "").strip()
    if len(raw) < 16:
        raise ValueError(
            "BFC_VAULT_KEY is not configured (min 16 chars). Refusing to encrypt/decrypt user broker keys."
        )
    return hashlib.sha256(f"{raw}:alpaca-vault-v1".encode("utf-8")).hexdigest()


def format_occ_option_symbol(ticker: str, expiry: str, right: str, strike: float) -> str:
    """Formats an OCC option contract symbol for Alpaca (e.g. `NVDA270122P00120000`)."""
    root = re.sub(r"[^A-Z0-9]", "", ticker.strip().upper())
    digits = re.sub(r"[^0-9]", "", str(expiry or ""))
    if len(digits) == 8:
        yymmdd = digits[2:]
    elif len(digits) == 6:
        yymmdd = digits
    else:
        raise ValueError(f"Invalid option expiry for OCC symbol: {expiry!r}")
    r_char = "C" if str(right or "").upper().startswith("C") else "P"
    strike_int = int(round(float(strike) * 1000.0))
    if strike_int <= 0:
        raise ValueError(f"Invalid option strike: {strike}")
    return f"{root}{yymmdd}{r_char}{strike_int:08d}"


def build_alpaca_mleg_payload(
    *,
    ticker: str,
    legs: Sequence[Mapping[str, Any]],
    qty: int,
    limit_price: float | None = None,
    client_order_id: str | None = None,
    closing: bool = False,
) -> dict[str, Any]:
    """Builds an atomic Alpaca Level-3 multi-leg (`mleg`) vertical spread order payload.

    When `closing=True`, reverses each leg side and uses `sell_to_close` / `buy_to_close`.
    """
    if len(legs) != 2:
        raise ValueError(f"Vertical spread requires exactly 2 legs, got {len(legs)}")
    alp_legs = []
    for raw in legs:
        orig_side = str(raw.get("side") or "").lower()
        if orig_side not in ("buy", "sell"):
            raise ValueError(f"Invalid leg side: {orig_side!r}")
        if closing:
            side = "sell" if orig_side == "buy" else "buy"
            intent = "sell_to_close" if side == "sell" else "buy_to_close"
        else:
            side = orig_side
            intent = "buy_to_open" if side == "buy" else "sell_to_open"
        occ = format_occ_option_symbol(
            ticker,
            str(raw.get("expiry") or ""),
            str(raw.get("right") or ""),
            float(raw.get("strike") or 0.0),
        )
        alp_legs.append(
            {
                "symbol": occ,
                "ratio_qty": "1",
                "side": side,
                "position_intent": intent,
            }
        )
    payload: dict[str, Any] = {
        "order_class": "mleg",
        "qty": str(max(1, int(qty))),
        "type": "limit" if (limit_price and limit_price > 0) else "market",
        "time_in_force": "day",
        "legs": alp_legs,
    }
    if limit_price and limit_price > 0:
        payload["limit_price"] = str(round(float(limit_price), 2))
    if client_order_id:
        payload["client_order_id"] = client_order_id[:48]
    return payload


class AlpacaPaperBridge:
    """Institutional HTTP client for Alpaca Paper Trading API v2."""

    def __init__(
        self,
        settings: Settings,
        *,
        api_key: str | None = None,
        api_secret: str | None = None,
        slot_label: str = "slot_1",
        bound_model: str | None = None,
    ) -> None:
        self._s = settings
        self._key = (api_key if api_key is not None else settings.alpaca_api_key).strip()
        self._secret = (api_secret if api_secret is not None else settings.alpaca_api_secret).strip()
        self.slot_label = slot_label
        self.bound_model = (bound_model or "").strip().lower() or None
        base = (settings.alpaca_base_url or "https://paper-api.alpaca.markets").rstrip("/")
        # Safety guardrail: strictly refuse live brokerage endpoint
        if "paper-api" not in base:
            raise ValueError("AlpacaPaperBridge strictly allows paper-api.alpaca.markets only.")
        self._base = base

    @property
    def is_configured(self) -> bool:
        return bool(self._key and self._secret)

    def _headers(self) -> dict[str, str]:
        return {
            "APCA-API-KEY-ID": self._key,
            "APCA-API-SECRET-KEY": self._secret,
            "Content-Type": "application/json",
        }

    def _data_credentials(self) -> tuple[str, str]:
        """Always prefer platform-shared Algo Trader Plus (SIP+OPRA) feed for quotes; keep self._key for execution."""
        from bfc.ops.alpaca_market_data import resolve_platform_market_data_credentials

        return resolve_platform_market_data_credentials(self._s, self._key, self._secret)

    def get_account_summary(self) -> dict[str, Any]:
        """Returns paper account equity, cash, buying power, positions & recent orders."""
        if not self.is_configured:
            return {"configured": False, "mode": "local_paper_book", "positions": [], "orders": []}
        with httpx.Client(timeout=15.0) as client:
            acc_r = client.get(f"{self._base}/v2/account", headers=self._headers())
            acc_r.raise_for_status()
            acc = acc_r.json()
            pos_r = client.get(f"{self._base}/v2/positions", headers=self._headers())
            pos_r.raise_for_status()
            raw_pos = pos_r.json()
            ord_r = client.get(
                f"{self._base}/v2/orders",
                headers=self._headers(),
                params={"status": "all", "limit": 200, "direction": "desc"},
            )
            orders_error = None if ord_r.status_code == 200 else f"HTTP {ord_r.status_code}"
            raw_orders = ord_r.json() if ord_r.status_code == 200 else []

        equity = float(acc.get("equity") or 0)
        last_equity = float(acc.get("last_equity") or equity)
        day_pnl = round(equity - last_equity, 2)
        day_pnl_pct = round(((equity / last_equity) - 1.0) * 100.0, 2) if last_equity > 0 else 0.0

        positions = [
            {
                "symbol": p.get("symbol"),
                "asset_class": p.get("asset_class"),
                "side": p.get("side"),
                "qty": float(p.get("qty") or 0),
                "avg_entry_price": round(float(p.get("avg_entry_price") or 0), 4),
                "current_price": round(float(p.get("current_price") or 0), 4),
                "market_value": round(float(p.get("market_value") or 0), 2),
                "unrealized_pl": round(float(p.get("unrealized_pl") or 0), 2),
                "unrealized_plpc": round(float(p.get("unrealized_plpc") or 0) * 100.0, 2),
            }
            for p in raw_pos
        ]
        orders = [
            {
                "id": o.get("id"),
                "client_order_id": o.get("client_order_id"),
                "symbol": o.get("symbol") or (o.get("legs") or [{}])[0].get("symbol"),
                "order_class": o.get("order_class"),
                "side": o.get("side"),
                "qty": o.get("qty"),
                "notional": o.get("notional"),
                "type": o.get("type"),
                "status": o.get("status"),
                "filled_avg_price": o.get("filled_avg_price"),
                "created_at": o.get("created_at"),
            }
            for o in raw_orders
        ]
        return {
            "configured": True,
            "mode": "alpaca_paper",
            "slot": self.slot_label,
            "bound_model": self.bound_model,
            "account_number": acc.get("account_number"),
            "status": acc.get("status"),
            "options_approved_level": acc.get("options_approved_level"),
            "equity_usd": round(equity, 2),
            "cash_usd": round(float(acc.get("cash") or 0), 2),
            "buying_power_usd": round(float(acc.get("buying_power") or 0), 2),
            "options_buying_power_usd": round(float(acc.get("options_buying_power") or 0), 2),
            "day_pnl_usd": day_pnl,
            "day_pnl_pct": day_pnl_pct,
            "open_positions": len(positions),
            "positions": positions,
            "orders": orders,
            "orders_error": orders_error,
        }

    def preflight_check(
        self,
        *,
        symbol: str,
        side: str,
        notional_usd: float,
        is_option: bool = False,
        is_crypto: bool = False,
    ) -> tuple[bool, str | None]:
        """Checks live Alpaca Paper buying power & shortability before submitting an order."""
        try:
            with httpx.Client(timeout=10.0) as client:
                acc_r = client.get(f"{self._base}/v2/account", headers=self._headers())
                if acc_r.status_code == 200:
                    acc = acc_r.json()
                    bp = float(acc.get("options_buying_power") if is_option else acc.get("buying_power") or 0.0)
                    if bp < float(notional_usd) * 1.02:
                        kind = "options buying power" if is_option else "buying power"
                        return False, f"Preflight skipped: insufficient {kind} (${bp:,.2f} < ${notional_usd:,.2f})"
                if not is_option and not is_crypto and side.lower() == "sell":
                    ast_r = client.get(f"{self._base}/v2/assets/{symbol}", headers=self._headers())
                    if ast_r.status_code == 200:
                        ast = ast_r.json()
                        if not ast.get("tradable", True):
                            return False, f"Preflight skipped: {symbol} is not tradable on Alpaca"
                        if not ast.get("shortable", True):
                            return False, f"Preflight skipped: {symbol} is not shortable (HTB/restricted) on Alpaca"
        except Exception as exc:  # noqa: BLE001
            log.debug("Alpaca preflight check warning for %s: %s", symbol, exc)
        return True, None

    def close_position_or_spread(
        self,
        *,
        ticker: str,
        structure_kind: str,
        legs: Sequence[Mapping[str, Any]] | None = None,
        is_crypto: bool = False,
        db: Database | None = None,
        company_id: int | None = None,
        source_id: str | None = None,
        exit_reason: str = "model_exit",
        created_by: str = "auto_model",
    ) -> dict[str, Any]:
        """Mirrors a model portfolio exit cleanly to Alpaca Paper (equity/crypto close or mleg close)."""
        if not self.is_configured:
            return {"closed": False, "reason": "alpaca_not_configured"}

        sym_raw = ticker.strip().upper()
        alp_sym = f"{sym_raw}USD" if is_crypto else sym_raw
        order_ref = format_order_ref("model_exit", source_id or sym_raw)
        coid = f"{order_ref}_{sym_raw}_{int(time.time())}"[:48]

        try:
            with httpx.Client(timeout=15.0) as client:
                if structure_kind in ("call_spread", "put_spread") and legs and len(legs) == 2:
                    pos_r = client.get(f"{self._base}/v2/positions", headers=self._headers())
                    if pos_r.status_code != 200:
                        return {"closed": False, "reason": f"positions HTTP {pos_r.status_code}"}
                    pos_map = {str(p.get("symbol") or "").upper(): p for p in pos_r.json()}
                    occ_syms = [
                        format_occ_option_symbol(
                            sym_raw, str(l.get("expiry") or ""), str(l.get("right") or ""), float(l.get("strike") or 0.0)
                        )
                        for l in legs
                    ]
                    if not all(o in pos_map for o in occ_syms):
                        return {"closed": False, "reason": "spread_not_held_on_alpaca"}
                    qty = min(max(1, int(abs(float(pos_map[o].get("qty") or 1)))) for o in occ_syms)
                    body = build_alpaca_mleg_payload(
                        ticker=sym_raw,
                        legs=legs,
                        qty=qty,
                        limit_price=None,
                        client_order_id=coid,
                        closing=True,
                    )
                    resp = client.post(f"{self._base}/v2/orders", headers=self._headers(), json=body)
                    if resp.status_code >= 400:
                        err = resp.text[:300]
                        self._log_order(
                            db,
                            {
                                "order_ref": order_ref,
                                "source_type": "model_exit",
                                "source_id": source_id,
                                "company_id": company_id,
                                "ticker": sym_raw,
                                "structure_kind": structure_kind,
                                "side": "CLOSE",
                                "quantity": qty,
                                "legs_json": list(legs),
                                "status": "rejected",
                                "error_message": f"Exit ({exit_reason}) failed: {err}",
                                "created_by": created_by,
                            },
                        )
                        return {"closed": False, "status": "rejected", "error": err}
                    order = resp.json()
                    self._log_order(
                        db,
                        {
                            "order_ref": order_ref,
                            "source_type": "model_exit",
                            "source_id": source_id,
                            "company_id": company_id,
                            "ticker": sym_raw,
                            "structure_kind": structure_kind,
                            "side": "CLOSE",
                            "quantity": qty,
                            "legs_json": list(legs),
                            "status": "submitted",
                            "error_message": f"Exit ({exit_reason}) mleg #{str(order.get('id') or '')[:8]}",
                            "created_by": created_by,
                        },
                    )
                    return {"closed": True, "order_id": order.get("id"), "qty": qty}

                # Equity / Crypto close: verify position exists, cancel open working bracket children, close position
                pos_r = client.get(f"{self._base}/v2/positions/{alp_sym}", headers=self._headers())
                if pos_r.status_code == 404:
                    return {"closed": False, "reason": "position_not_held_on_alpaca"}
                if pos_r.status_code >= 400:
                    return {"closed": False, "reason": f"position lookup HTTP {pos_r.status_code}"}
                pos_obj = pos_r.json()
                qty = abs(float(pos_obj.get("qty") or 0.0))

                # Cancel any open working orders (e.g. bracket legs) for this symbol before closing
                ord_r = client.get(
                    f"{self._base}/v2/orders",
                    headers=self._headers(),
                    params={"status": "open", "symbols": alp_sym},
                )
                if ord_r.status_code == 200:
                    for o in ord_r.json():
                        if o.get("id"):
                            client.delete(f"{self._base}/v2/orders/{o['id']}", headers=self._headers())

                del_r = client.delete(f"{self._base}/v2/positions/{alp_sym}", headers=self._headers())
                if del_r.status_code >= 400:
                    err = del_r.text[:300]
                    return {"closed": False, "status": "rejected", "error": err}
                order = del_r.json() if del_r.text.strip().startswith("{") else {}
                self._log_order(
                    db,
                    {
                        "order_ref": order_ref,
                        "source_type": "model_exit",
                        "source_id": source_id,
                        "company_id": company_id,
                        "ticker": sym_raw,
                        "structure_kind": structure_kind,
                        "side": "CLOSE",
                        "quantity": qty,
                        "status": "submitted",
                        "error_message": f"Exit ({exit_reason}) #{str(order.get('id') or '')[:8]}",
                        "created_by": created_by,
                    },
                )
                return {"closed": True, "order_id": order.get("id"), "qty": qty}
        except Exception as exc:  # noqa: BLE001
            log.warning("Alpaca exit mirror failed for %s: %s", sym_raw, exc)
            return {"closed": False, "error": str(exc)[:250]}

    def cancel_all_open_orders(self) -> dict[str, Any]:
        """Cancels all open working orders on Alpaca Paper (used by Emergency Kill Switch)."""
        if not self.is_configured:
            return {"cancelled": False, "reason": "not_configured"}
        with httpx.Client(timeout=15.0) as client:
            r = client.delete(f"{self._base}/v2/orders", headers=self._headers())
            r.raise_for_status()
            return {"cancelled": True, "count": len(r.json()) if r.text.strip().startswith("[") else 0}

    def _log_order(self, db: Database | None, payload: dict[str, Any]) -> int | None:
        if db is None:
            return None
        with db.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO broker_orders (
                    broker, trading_mode, account_id, order_ref, source_type, source_id,
                    company_id, ticker, structure_kind, side, quantity, order_type,
                    limit_px, stop_px, target_px, notional_usd, legs_json,
                    status, fill_px, error_message, created_by
                )
                VALUES (
                    'alpaca', 'paper', %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s::jsonb,
                    %s, %s, %s, %s
                )
                RETURNING id
                """,
                (
                    payload.get("account_id", "PAPER"),
                    payload["order_ref"],
                    payload["source_type"],
                    payload.get("source_id"),
                    payload.get("company_id"),
                    payload["ticker"],
                    payload["structure_kind"],
                    payload["side"],
                    payload["quantity"],
                    payload.get("order_type", "MKT"),
                    payload.get("limit_px"),
                    payload.get("stop_px"),
                    payload.get("target_px"),
                    payload.get("notional_usd"),
                    json.dumps(payload.get("legs_json") or []),
                    payload["status"],
                    payload.get("fill_px"),
                    payload.get("error_message"),
                    payload.get("created_by", "system"),
                ),
            ).fetchone()
            conn.commit()
        return int(row["id"]) if row else None

    def submit_paper_equity_order(
        self,
        *,
        ticker: str,
        side: str,
        notional_usd: float,
        spot_px: float | None = None,
        stop_px: float | None = None,
        target_px: float | None = None,
        is_crypto: bool = False,
        db: Database | None = None,
        company_id: int | None = None,
        source_type: str = "approval",
        source_id: str | None = None,
        code_or_handle: str = "bud",
        created_by: str = "bud",
        use_live_quote: bool = True,
    ) -> dict[str, Any]:
        """Submits a simulated equity (long/short + optional bracket) or spot crypto order on Alpaca Paper."""
        if not self.is_configured:
            return {"submitted": False, "reason": "alpaca_not_configured"}

        if db is not None:
            bcfg = get_broker_settings(db, self._s)
            if bcfg["kill_switch"]:
                return {"submitted": False, "status": "blocked", "reason": "Emergency Kill Switch is ACTIVE"}
            if notional_usd > bcfg["max_order_usd"]:
                return {
                    "submitted": False,
                    "status": "blocked",
                    "reason": f"Notional ${notional_usd:,.0f} exceeds cap ${bcfg['max_order_usd']:,.0f}",
                }

        sym_raw = ticker.strip().upper()
        alp_sym = f"{sym_raw}/USD" if is_crypto else sym_raw
        alp_side = "buy" if side.lower() == "buy" else "sell"
        order_ref = format_order_ref(source_type, code_or_handle)
        coid = f"{order_ref}_{sym_raw}_{int(time.time())}"[:48]

        if is_crypto and alp_side == "sell":
            msg = "Alpaca Paper Crypto supports long spot orders only (short crypto tracked in local ledger)."
            self._log_order(
                db,
                {
                    "order_ref": order_ref,
                    "source_type": source_type,
                    "source_id": source_id,
                    "company_id": company_id,
                    "ticker": sym_raw,
                    "structure_kind": "crypto_short",
                    "side": "SELL",
                    "quantity": 0,
                    "notional_usd": notional_usd,
                    "status": "blocked",
                    "error_message": msg,
                    "created_by": created_by,
                },
            )
            return {"submitted": False, "status": "blocked", "reason": msg}

        ok_pre, pre_reason = self.preflight_check(
            symbol=sym_raw,
            side=alp_side,
            notional_usd=notional_usd,
            is_option=False,
            is_crypto=is_crypto,
        )
        if not ok_pre:
            self._log_order(
                db,
                {
                    "order_ref": order_ref,
                    "source_type": source_type,
                    "source_id": source_id,
                    "company_id": company_id,
                    "ticker": sym_raw,
                    "structure_kind": "equity_long" if alp_side == "buy" else "equity_short",
                    "side": alp_side.upper(),
                    "quantity": 0,
                    "notional_usd": notional_usd,
                    "status": "blocked",
                    "error_message": pre_reason,
                    "created_by": created_by,
                },
            )
            return {"submitted": False, "status": "blocked", "reason": pre_reason}

        # Refresh live NBBO quote from platform-shared Alpaca Market Data (SIP -> IEX fallback) for accurate sizing & brackets
        live_quote: dict[str, Any] | None = None
        if use_live_quote and not is_crypto:
            try:
                from bfc.ops.alpaca_market_data import fetch_live_equity_quotes

                dk, ds = self._data_credentials()
                qmap, _feed = fetch_live_equity_quotes(dk, ds, [sym_raw], prefer_sip=True)
                live_quote = qmap.get(sym_raw)
                if live_quote and live_quote.get("mark_px"):
                    spot_px = float(live_quote["mark_px"])
            except Exception as exc:  # noqa: BLE001
                log.debug("Pre-trade live equity quote lookup skipped for %s: %s", sym_raw, exc)

        # Alpaca requires integer `qty` (not `notional`) for short sales & bracket orders!
        use_qty = (not is_crypto) and (alp_side == "sell" or (stop_px and target_px))
        qty_val = 0.0
        if use_qty and spot_px and spot_px > 0:
            qty_int = max(1, int(round(notional_usd / float(spot_px))))
            qty_val = float(qty_int)
            body: dict[str, Any] = {
                "symbol": alp_sym,
                "qty": str(qty_int),
                "side": alp_side,
                "type": "market",
                "time_in_force": "day",
                "client_order_id": coid,
            }
            if stop_px and target_px:
                body["order_class"] = "bracket"
                body["take_profit"] = {"limit_price": str(round(float(target_px), 2))}
                body["stop_loss"] = {"stop_price": str(round(float(stop_px), 2))}
        else:
            qty_val = round(notional_usd / max(0.01, float(spot_px or 100.0)), 4)
            body = {
                "symbol": alp_sym,
                "notional": str(round(max(10.0, notional_usd), 2)),
                "side": alp_side,
                "type": "market",
                "time_in_force": "gtc" if is_crypto else "day",
                "client_order_id": coid,
            }

        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.post(f"{self._base}/v2/orders", headers=self._headers(), json=body)
                # Auto re-anchor bracket stop/target if Alpaca live base_price shifted past stored stop/target
                if resp.status_code == 422 and body.get("order_class") == "bracket" and "base_price" in resp.text:
                    try:
                        err_obj = resp.json()
                        bp = float(err_obj.get("base_price") or 0.0)
                        if bp > 0.05:
                            if alp_side == "buy":
                                new_sl = round(max(0.01, bp * 0.92), 2)
                                new_tp = round(bp * 1.20, 2)
                            else:
                                new_sl = round(bp * 1.08, 2)
                                new_tp = round(max(0.01, bp * 0.80), 2)
                            body["stop_loss"] = {"stop_price": str(new_sl)}
                            body["take_profit"] = {"limit_price": str(new_tp)}
                            body["client_order_id"] = f"{coid[:44]}_r2"
                            stop_px, target_px = new_sl, new_tp
                            resp = client.post(f"{self._base}/v2/orders", headers=self._headers(), json=body)
                    except Exception:  # noqa: BLE001
                        pass
                if resp.status_code >= 400:
                    err_txt = resp.text[:350]
                    self._log_order(
                        db,
                        {
                            "order_ref": order_ref,
                            "source_type": source_type,
                            "source_id": source_id,
                            "company_id": company_id,
                            "ticker": sym_raw,
                            "structure_kind": "equity_long" if alp_side == "buy" else "equity_short",
                            "side": alp_side.upper(),
                            "quantity": qty_val,
                            "stop_px": stop_px,
                            "target_px": target_px,
                            "notional_usd": notional_usd,
                            "status": "rejected",
                            "error_message": err_txt,
                            "created_by": created_by,
                        },
                    )
                    return {"submitted": False, "status": "rejected", "error": err_txt}
                order = resp.json()
            fill_px = float(order["filled_avg_price"]) if order.get("filled_avg_price") else None
            self._log_order(
                db,
                {
                    "order_ref": order_ref,
                    "source_type": source_type,
                    "source_id": source_id,
                    "company_id": company_id,
                    "ticker": sym_raw,
                    "structure_kind": "equity_long" if alp_side == "buy" else "equity_short",
                    "side": alp_side.upper(),
                    "quantity": float(order.get("qty") or qty_val or 0),
                    "stop_px": stop_px,
                    "target_px": target_px,
                    "notional_usd": notional_usd,
                    "status": "filled" if order.get("status") == "filled" else "submitted",
                    "fill_px": fill_px,
                    "error_message": f"Alpaca #{str(order.get('id') or '')[:8]}",
                    "created_by": created_by,
                },
            )
            return {
                "submitted": True,
                "order_id": order.get("id"),
                "client_order_id": order.get("client_order_id"),
                "symbol": order.get("symbol"),
                "side": order.get("side"),
                "status": order.get("status"),
                "qty": order.get("qty"),
                "notional": order.get("notional"),
                "live_quote": live_quote,
            }
        except Exception as exc:  # noqa: BLE001
            log.warning("Alpaca order failed for %s: %s", sym_raw, exc)
            return {"submitted": False, "status": "rejected", "error": str(exc)}

    def submit_multi_leg_option_spread(
        self,
        *,
        ticker: str,
        structure_kind: str,
        legs: Sequence[Mapping[str, Any]],
        notional_usd: float,
        net_debit: float | None = None,
        db: Database | None = None,
        company_id: int | None = None,
        source_type: str = "approval",
        source_id: str | None = None,
        code_or_handle: str = "bud",
        created_by: str = "bud",
        use_live_quote: bool = True,
    ) -> dict[str, Any]:
        """Submits an atomic Level-3 multi-leg vertical option spread (`order_class='mleg'`) to Alpaca Paper."""
        if not self.is_configured:
            return {"submitted": False, "reason": "alpaca_not_configured"}

        if db is not None:
            bcfg = get_broker_settings(db, self._s)
            if bcfg["kill_switch"]:
                return {"submitted": False, "status": "blocked", "reason": "Emergency Kill Switch is ACTIVE"}

        sym_raw = ticker.strip().upper()
        order_ref = format_order_ref(source_type, code_or_handle)
        coid = f"{order_ref}_{sym_raw}_{int(time.time())}"[:48]

        # Refresh live OPRA (or indicative) vertical spread midpoint from platform-shared feed right before submitting!
        live_spread_quote: dict[str, Any] | None = None
        effective_limit = net_debit
        if use_live_quote and len(legs) == 2:
            try:
                from bfc.ops.alpaca_market_data import price_live_vertical_spread

                dk, ds = self._data_credentials()
                live_spread_quote = price_live_vertical_spread(
                    dk, ds, sym_raw, legs, prefer_opra=True
                )
                if live_spread_quote and live_spread_quote.get("mid_debit"):
                    effective_limit = max(0.05, round(float(live_spread_quote["mid_debit"]), 2))
            except Exception as exc:  # noqa: BLE001
                log.debug("Pre-trade live option spread quote lookup skipped for %s: %s", sym_raw, exc)

        debit_est = float(effective_limit or net_debit or 2.0)
        qty = max(1, int(round(notional_usd / max(50.0, debit_est * 100.0))))
        est_cost = round(qty * debit_est * 100.0, 2)
        ok_pre, pre_reason = self.preflight_check(
            symbol=sym_raw,
            side="buy",
            notional_usd=est_cost,
            is_option=True,
            is_crypto=False,
        )
        if not ok_pre:
            self._log_order(
                db,
                {
                    "order_ref": order_ref,
                    "source_type": source_type,
                    "source_id": source_id,
                    "company_id": company_id,
                    "ticker": sym_raw,
                    "structure_kind": structure_kind,
                    "side": "BUY",
                    "quantity": qty,
                    "notional_usd": est_cost,
                    "legs_json": list(legs),
                    "status": "blocked",
                    "error_message": pre_reason,
                    "created_by": created_by,
                },
            )
            return {"submitted": False, "status": "blocked", "reason": pre_reason}
        body = build_alpaca_mleg_payload(
            ticker=sym_raw,
            legs=legs,
            qty=qty,
            limit_price=effective_limit,
            client_order_id=coid,
        )

        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.post(f"{self._base}/v2/orders", headers=self._headers(), json=body)
                if resp.status_code >= 400:
                    err_txt = resp.text[:350]
                    self._log_order(
                        db,
                        {
                            "order_ref": order_ref,
                            "source_type": source_type,
                            "source_id": source_id,
                            "company_id": company_id,
                            "ticker": sym_raw,
                            "structure_kind": structure_kind,
                            "side": "BUY",
                            "quantity": qty,
                            "order_type": "LMT" if net_debit else "MKT",
                            "limit_px": net_debit,
                            "notional_usd": round(qty * debit_est * 100.0, 2),
                            "legs_json": list(legs),
                            "status": "rejected",
                            "error_message": err_txt,
                            "created_by": created_by,
                        },
                    )
                    return {"submitted": False, "status": "rejected", "error": err_txt}
                order = resp.json()

            self._log_order(
                db,
                {
                    "order_ref": order_ref,
                    "source_type": source_type,
                    "source_id": source_id,
                    "company_id": company_id,
                    "ticker": sym_raw,
                    "structure_kind": structure_kind,
                    "side": "BUY",
                    "quantity": qty,
                    "order_type": "LMT" if net_debit else "MKT",
                    "limit_px": net_debit,
                    "notional_usd": round(qty * debit_est * 100.0, 2),
                    "legs_json": list(legs),
                    "status": "filled" if order.get("status") == "filled" else "submitted",
                    "error_message": f"Alpaca MLEG #{str(order.get('id') or '')[:8]}",
                    "created_by": created_by,
                },
            )
            return {
                "submitted": True,
                "order_id": order.get("id"),
                "client_order_id": order.get("client_order_id"),
                "structure_kind": structure_kind,
                "qty": qty,
                "limit_price": effective_limit,
                "status": order.get("status"),
                "live_spread_quote": live_spread_quote,
            }
        except Exception as exc:  # noqa: BLE001
            log.warning("Alpaca multi-leg spread failed for %s: %s", sym_raw, exc)
            return {"submitted": False, "status": "rejected", "error": str(exc)}


class AlpacaAccountRouter:
    """Routes each user's Manual & Model Portfolio trades to their own dedicated Alpaca Paper slots (up to 3).

    Multi-tenant isolation:
      - Non-founder users (e.g. Harry / @biotech_partner) ONLY ever load their own encrypted rows
        from `user_alpaca_accounts` — never seeing or touching @bud's `.env` accounts.
      - `@bud` loads from `user_alpaca_accounts` if present, falling back seamlessly to the 3 `.env`
        Alpaca Paper slots so existing live accounts continue uninterrupted.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        custom_slots: list[AlpacaPaperBridge] | None = None,
        owner_handle: str = "bud",
        source_mode: str = "env_default",
    ) -> None:
        self._s = settings
        self.owner_handle = owner_handle
        self.source_mode = source_mode
        if custom_slots is not None:
            self._slots = custom_slots
        else:
            self._slots = [
                AlpacaPaperBridge(
                    settings,
                    api_key=settings.alpaca_api_key,
                    api_secret=settings.alpaca_api_secret,
                    slot_label="Account #1",
                    bound_model=settings.alpaca_slot_1_model,
                ),
                AlpacaPaperBridge(
                    settings,
                    api_key=settings.alpaca_api_key_2,
                    api_secret=settings.alpaca_api_secret_2,
                    slot_label="Account #2",
                    bound_model=settings.alpaca_slot_2_model,
                ),
                AlpacaPaperBridge(
                    settings,
                    api_key=settings.alpaca_api_key_3,
                    api_secret=settings.alpaca_api_secret_3,
                    slot_label="Account #3",
                    bound_model=settings.alpaca_slot_3_model,
                ),
            ]

    @classmethod
    def for_user(cls, settings: Settings, db: Database, *, user_handle: str = "bud") -> AlpacaAccountRouter:
        """Builds a strictly user-scoped AlpacaAccountRouter (tenant-isolated)."""
        handle = (user_handle or "bud").strip().lower()
        rows: list[dict[str, Any]] = []
        vault_error: str | None = None
        if (settings.vault_key or "").strip():
            passphrase = _vault_passphrase(settings)
            try:
                with db.connection() as conn:
                    rows = conn.execute(
                        """
                        SELECT a.slot, a.label, a.bound_model, a.base_url, a.key_hint, a.account_number,
                               pgp_sym_decrypt(a.api_key_enc, %s) AS api_key,
                               pgp_sym_decrypt(a.api_secret_enc, %s) AS api_secret
                        FROM user_alpaca_accounts a
                        JOIN users u ON u.id = a.user_id
                        WHERE u.handle = %s AND a.is_active = TRUE
                        ORDER BY a.slot ASC
                        """,
                        (passphrase, passphrase, handle),
                    ).fetchall()
            except Exception as exc:  # noqa: BLE001
                vault_error = str(exc)
                log.error("CRITICAL user_alpaca_accounts vault decrypt failed for %s: %s", handle, exc)
                rows = []
        else:
            log.warning("BFC_VAULT_KEY not set; per-user Alpaca vault disabled for %s", handle)

        # Backward compatibility: ONLY @bud falls back to .env slots when no DB rows exist
        if not rows and handle == "bud":
            return cls(settings, owner_handle="bud", source_mode="env_default")

        by_slot = {int(r["slot"]): r for r in rows}
        default_bindings = {1: "manual", 2: "all_models", 3: "biotech_alpha_045" if handle == "biotech_partner" else "sniper_062"}
        slots: list[AlpacaPaperBridge] = []
        for s_num in (1, 2, 3):
            r = by_slot.get(s_num)
            if r:
                b = AlpacaPaperBridge(
                    settings,
                    api_key=str(r["api_key"] or ""),
                    api_secret=str(r["api_secret"] or ""),
                    slot_label=f"Account #{s_num} · {r['label']}" if r.get("label") else f"Account #{s_num}",
                    bound_model=str(r["bound_model"] or "manual"),
                )
                b.key_hint = str(r.get("key_hint") or "")  # type: ignore[attr-defined]
                b.slot_num = s_num  # type: ignore[attr-defined]
                b.user_managed = True  # type: ignore[attr-defined]
                slots.append(b)
            else:
                b = AlpacaPaperBridge(
                    settings,
                    api_key="",
                    api_secret="",
                    slot_label=f"Account #{s_num}",
                    bound_model=default_bindings[s_num],
                )
                b.key_hint = ""  # type: ignore[attr-defined]
                b.slot_num = s_num  # type: ignore[attr-defined]
                b.user_managed = True  # type: ignore[attr-defined]
                slots.append(b)

        return cls(settings, custom_slots=slots, owner_handle=handle, source_mode="user_vault")

    @property
    def configured_slots(self) -> list[AlpacaPaperBridge]:
        return [b for b in self._slots if b.is_configured]

    def slot_bindings(self) -> list[dict[str, Any]]:
        """Returns all 3 slot configurations (configured or standby) without exposing secrets."""
        return [
            {
                "slot": b.slot_label,
                "bound_model": b.bound_model,
                "configured": b.is_configured,
            }
            for b in self._slots
        ]

    def bridge_for_model(self, model_code: str, *, fallback_default: bool = False) -> AlpacaPaperBridge | None:
        """Returns the dedicated Alpaca Paper bridge bound to `model_code` (or all_models/slot 1 if fallback)."""
        norm = (model_code or "").strip().lower()
        for b in self._slots:
            if b.is_configured and b.bound_model == norm:
                return b
        if fallback_default:
            am = self.bridge_for_all_models()
            if am:
                return am
            if self._slots[0].is_configured:
                return self._slots[0]
        return None

    def bridge_for_manual(self) -> AlpacaPaperBridge | None:
        """Returns the Alpaca Paper account dedicated to manual user trades (Approvals & Trade Lab)."""
        for b in self._slots:
            if b.is_configured and b.bound_model == "manual":
                return b
        return self._slots[0] if self._slots[0].is_configured else None

    def bridge_for_all_models(self) -> AlpacaPaperBridge | None:
        """Returns the Alpaca Paper account tracking all automated Model Portfolios combined."""
        for b in self._slots:
            if b.is_configured and b.bound_model == "all_models":
                return b
        return None

    def get_all_accounts_summary(self) -> dict[str, Any]:
        """Fetches live summaries across all configured Alpaca Paper slots."""
        accounts: list[dict[str, Any]] = []
        total_eq = 0.0
        total_bp = 0.0
        total_opt_bp = 0.0
        total_day_pnl = 0.0
        total_pos = 0
        all_positions: list[dict[str, Any]] = []

        for idx, b in enumerate(self._slots, 1):
            slot_num = int(getattr(b, "slot_num", idx))
            key_hint = str(getattr(b, "key_hint", "") or (mask_api_key(b._key) if b.is_configured else ""))
            user_managed = bool(getattr(b, "user_managed", self.source_mode == "user_vault"))
            if not b.is_configured:
                accounts.append(
                    {
                        "slot_num": slot_num,
                        "slot": b.slot_label,
                        "bound_model": b.bound_model,
                        "configured": False,
                        "user_managed": user_managed,
                        "key_hint": "",
                        "status": "STANDBY",
                    }
                )
                continue
            try:
                s = b.get_account_summary()
                s["slot_num"] = slot_num
                s["key_hint"] = key_hint
                s["user_managed"] = user_managed
                accounts.append(s)
                total_eq += float(s.get("equity_usd") or 0.0)
                total_bp += float(s.get("buying_power_usd") or 0.0)
                total_opt_bp += float(s.get("options_buying_power_usd") or 0.0)
                total_day_pnl += float(s.get("day_pnl_usd") or 0.0)
                total_pos += int(s.get("open_positions") or 0)
                for p in s.get("positions", []):
                    all_positions.append(
                        {
                            **p,
                            "slot_num": slot_num,
                            "slot": b.slot_label,
                            "bound_model": b.bound_model,
                            "account_number": s.get("account_number"),
                        }
                    )
            except Exception as exc:  # noqa: BLE001
                accounts.append(
                    {
                        "slot_num": slot_num,
                        "slot": b.slot_label,
                        "bound_model": b.bound_model,
                        "configured": True,
                        "user_managed": user_managed,
                        "key_hint": key_hint,
                        "status": "ERROR",
                        "error": str(exc)[:200],
                    }
                )

        return {
            "owner_handle": self.owner_handle,
            "source_mode": self.source_mode,
            "configured_count": len(self.configured_slots),
            "combined_equity_usd": round(total_eq, 2),
            "combined_buying_power_usd": round(total_bp, 2),
            "combined_options_bp_usd": round(total_opt_bp, 2),
            "combined_day_pnl_usd": round(total_day_pnl, 2),
            "total_open_positions": total_pos,
            "accounts": accounts,
            "positions": all_positions,
        }

    def cancel_all_open_orders_everywhere(self) -> list[dict[str, Any]]:
        """Cancels all open working orders across every configured Alpaca Paper account."""
        out: list[dict[str, Any]] = []
        for b in self.configured_slots:
            try:
                res = b.cancel_all_open_orders()
                out.append({"slot": b.slot_label, "bound_model": b.bound_model, **res})
            except Exception as exc:  # noqa: BLE001
                out.append({"slot": b.slot_label, "bound_model": b.bound_model, "cancelled": False, "error": str(exc)})
        return out


# ---------------------------------------------------------------------------
# Per-User Encrypted Alpaca Paper Account Vault CRUD (pgcrypto AES-256)
# ---------------------------------------------------------------------------


def upsert_user_alpaca_slot(
    settings: Settings,
    db: Database,
    *,
    user_handle: str,
    slot: int,
    api_key: str,
    api_secret: str,
    label: str = "",
    bound_model: str = "manual",
    base_url: str = "https://paper-api.alpaca.markets",
    verify_live: bool = True,
) -> dict[str, Any]:
    """Validates, live-tests, and encrypts one user's Alpaca Paper API key/secret into Postgres."""
    s_num = int(slot)
    if s_num not in (1, 2, 3):
        raise ValueError("slot must be 1, 2, or 3")
    key_clean = (api_key or "").strip()
    sec_clean = (api_secret or "").strip()
    if len(key_clean) < 12 or len(sec_clean) < 20:
        raise ValueError("Invalid Alpaca Paper API Key or Secret length.")
    clean_url = validate_paper_alpaca_url(base_url)
    role_clean = (bound_model or "manual").strip().lower()[:40]
    label_clean = (label or f"Paper Slot #{s_num}").strip()[:60]
    handle = user_handle.strip().lower()

    acct_num = None
    live_summary: dict[str, Any] | None = None
    if verify_live:
        test_bridge = AlpacaPaperBridge(
            settings,
            api_key=key_clean,
            api_secret=sec_clean,
            slot_label=f"Account #{s_num}",
            bound_model=role_clean,
        )
        live_summary = test_bridge.get_account_summary()
        if not live_summary.get("configured") or live_summary.get("error"):
            raise ValueError(f"Alpaca Paper rejected credentials: {live_summary.get('error') or 'unauthorized'}")
        acct_num = str(live_summary.get("account_number") or "")

    passphrase = _vault_passphrase(settings)
    hint = mask_api_key(key_clean)

    with db.connection() as conn:
        u = conn.execute("SELECT id FROM users WHERE handle = %s AND is_active = TRUE", (handle,)).fetchone()
        if not u:
            raise ValueError(f"Active user '{handle}' not found.")
        conn.execute(
            """
            INSERT INTO user_alpaca_accounts (
                user_id, slot, label, bound_model, base_url,
                api_key_enc, api_secret_enc, key_hint, account_number, is_active, updated_at
            ) VALUES (
                %s, %s, %s, %s, %s,
                pgp_sym_encrypt(%s, %s), pgp_sym_encrypt(%s, %s),
                %s, %s, TRUE, now()
            )
            ON CONFLICT (user_id, slot) DO UPDATE SET
                label = EXCLUDED.label,
                bound_model = EXCLUDED.bound_model,
                base_url = EXCLUDED.base_url,
                api_key_enc = EXCLUDED.api_key_enc,
                api_secret_enc = EXCLUDED.api_secret_enc,
                key_hint = EXCLUDED.key_hint,
                account_number = COALESCE(EXCLUDED.account_number, user_alpaca_accounts.account_number),
                is_active = TRUE,
                updated_at = now()
            """,
            (
                u["id"],
                s_num,
                label_clean,
                role_clean,
                clean_url,
                key_clean,
                passphrase,
                sec_clean,
                passphrase,
                hint,
                acct_num,
            ),
        )
        conn.commit()

    return {
        "connected": True,
        "handle": handle,
        "slot_num": s_num,
        "label": label_clean,
        "bound_model": role_clean,
        "key_hint": hint,
        "account_number": acct_num,
        "equity_usd": live_summary.get("equity_usd") if live_summary else None,
        "options_approved_level": live_summary.get("options_approved_level") if live_summary else None,
    }


def delete_user_alpaca_slot(db: Database, *, user_handle: str, slot: int) -> dict[str, Any]:
    """Disconnects and permanently deletes one user's encrypted Alpaca Paper credentials for `slot`."""
    s_num = int(slot)
    handle = user_handle.strip().lower()
    with db.connection() as conn:
        u = conn.execute("SELECT id FROM users WHERE handle = %s", (handle,)).fetchone()
        if not u:
            raise ValueError(f"User '{handle}' not found.")
        res = conn.execute(
            "DELETE FROM user_alpaca_accounts WHERE user_id = %s AND slot = %s RETURNING slot",
            (u["id"], s_num),
        ).fetchone()
        conn.commit()
    return {"disconnected": bool(res), "handle": handle, "slot_num": s_num}


def list_all_alpaca_user_handles(db: Database) -> list[str]:
    """Returns '@bud' plus any other active user handles that have configured personal Alpaca accounts."""
    handles: list[str] = ["bud"]
    try:
        with db.connection() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT u.handle
                FROM user_alpaca_accounts a
                JOIN users u ON u.id = a.user_id
                WHERE a.is_active = TRUE AND u.is_active = TRUE
                ORDER BY u.handle
                """
            ).fetchall()
            for r in rows:
                h = str(r["handle"]).lower()
                if h not in handles:
                    handles.append(h)
    except Exception:  # noqa: BLE001
        pass
    return handles
