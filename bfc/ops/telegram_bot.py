"""Per-User Telegram Approval Gate & Peer Feed Bot (ARTEX chatbridge pattern).

Security properties:
  - Only serves chat IDs explicitly registered on `user_profiles.telegram_chat_id`.
  - Uses inline Approve/Reject buttons tied to `trade_approvals.id` and verifies
    that the clicking chat owns the approval row before committing.
  - Shared `/circle` output queries `v_shared_peer_trades` (percentage & R only,
    never exposing `private_notional_usd`).
"""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from bfc.config import Settings
from bfc.db import Database

log = logging.getLogger("bfc.telegram")


class TelegramApprovalBot:
    def __init__(self, settings: Settings, db: Database) -> None:
        if not settings.telegram_bot_token:
            raise ValueError("TELEGRAM_BOT_TOKEN is not configured in .env")
        self._base = f"https://api.telegram.org/bot{settings.telegram_bot_token}"
        self._db = db
        self._sent_approvals: set[int] = set()
        self._offset: int = 0

    def _post(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        with httpx.Client(timeout=30.0) as client:
            resp = client.post(f"{self._base}/{method}", json=payload)
            resp.raise_for_status()
            return resp.json()

    def push_pending_approvals(self) -> int:
        """Dispatches Approve/Reject cards to users who have a linked telegram_chat_id."""
        sent = 0
        with self._db.connection() as conn:
            rows = conn.execute(
                """
                SELECT a.id, a.proposed_structure, c.ticker, up.telegram_chat_id
                FROM trade_approvals a
                JOIN companies c ON c.id = a.company_id
                JOIN user_profiles up ON up.user_id = a.user_id
                WHERE a.decision = 'pending'
                  AND a.expires_at > now()
                  AND up.telegram_chat_id IS NOT NULL
                ORDER BY a.id ASC
                """
            ).fetchall()

        for r in rows:
            aid = int(r["id"])
            if aid in self._sent_approvals:
                continue
            prop = r["proposed_structure"] or {}
            text = (
                f"Bud Fox Capital — Trade Approval #{aid}\n"
                f"Ticker: {r['ticker']} ({prop.get('direction', '')})\n"
                f"Structure: {prop.get('structure_kind', '')}\n"
                f"Alignment: {prop.get('desks_aligned', '')} (score {prop.get('consensus_score', '')})\n"
                f"Max Risk: {prop.get('max_risk_pct', '')}% | Target R:R {prop.get('target_rr', '')}x\n"
                f"Rationale: {prop.get('rationale', '')}"
            )
            self._post(
                "sendMessage",
                {
                    "chat_id": r["telegram_chat_id"],
                    "text": text,
                    "reply_markup": {
                        "inline_keyboard": [
                            [
                                {"text": "Approve", "callback_data": f"approve:{aid}"},
                                {"text": "Reject", "callback_data": f"reject:{aid}"},
                            ]
                        ]
                    },
                },
            )
            self._sent_approvals.add(aid)
            sent += 1
        return sent

    def _lookup_user_by_chat(self, chat_id: str) -> dict[str, Any] | None:
        with self._db.connection() as conn:
            return conn.execute(
                """
                SELECT u.id, u.handle, u.display_name
                FROM users u
                JOIN user_profiles up ON up.user_id = u.id
                WHERE up.telegram_chat_id = %s AND u.is_active
                """,
                (chat_id,),
            ).fetchone()

    def _handle_callback(self, cb: dict[str, Any]) -> None:
        cb_id = cb["id"]
        data = str(cb.get("data", ""))
        msg = cb.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id", ""))
        user = self._lookup_user_by_chat(chat_id)
        if not user:
            self._post("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Unauthorized chat."})
            return

        if ":" not in data:
            return
        action, raw_id = data.split(":", 1)
        if action not in ("approve", "reject") or not raw_id.isdigit():
            return
        aid = int(raw_id)
        new_decision = "approved" if action == "approve" else "rejected"

        with self._db.connection() as conn:
            row = conn.execute(
                """
                UPDATE trade_approvals
                SET decision = %s, decided_via = %s, decided_at = now()
                WHERE id = %s AND user_id = %s AND decision = 'pending'
                RETURNING id
                """,
                (new_decision, f"telegram:{chat_id}", aid, user["id"]),
            ).fetchone()
            conn.commit()

        outcome = f"Approval #{aid} -> {new_decision.upper()}" if row else f"Approval #{aid} already decided."
        self._post("answerCallbackQuery", {"callback_query_id": cb_id, "text": outcome})
        if msg.get("message_id"):
            self._post(
                "editMessageReplyMarkup",
                {"chat_id": chat_id, "message_id": msg["message_id"], "reply_markup": {"inline_keyboard": []}},
            )
            self._post("sendMessage", {"chat_id": chat_id, "text": outcome})

    def _handle_message(self, msg: dict[str, Any]) -> None:
        chat_id = str((msg.get("chat") or {}).get("id", ""))
        text = str(msg.get("text") or "").strip()
        if not chat_id or not text:
            return

        if text.startswith("/whoami"):
            self._post("sendMessage", {"chat_id": chat_id, "text": f"Your Telegram chat_id is: {chat_id}"})
            return

        user = self._lookup_user_by_chat(chat_id)
        if not user:
            self._post(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": f"Chat not registered. Add telegram_chat_id={chat_id} to your user_profiles row.",
                },
            )
            return

        if text.startswith("/signals"):
            with self._db.connection() as conn:
                rows = conn.execute(
                    """
                    SELECT ticker, sector, bullish_desks, bearish_desks, desks_reporting, consensus_score
                    FROM v_user_consensus_signals
                    WHERE user_id = %s
                    ORDER BY ABS(consensus_score) DESC
                    LIMIT 10
                    """,
                    (user["id"],),
                ).fetchall()
            if not rows:
                reply = "No fresh consensus signals matching your profile right now."
            else:
                lines = [
                    f"{r['ticker']} ({r['sector']}): score={r['consensus_score']} "
                    f"({r['bullish_desks']}B/{r['bearish_desks']}S of {r['desks_reporting']})"
                    for r in rows
                ]
                reply = "Top Personalized Signals:\n" + "\n".join(lines)
            self._post("sendMessage", {"chat_id": chat_id, "text": reply})

        elif text.startswith("/circle"):
            with self._db.user_rls_transaction(user["id"]) as conn:
                rows = conn.execute(
                    """
                    SELECT trader_handle, ticker, structure_kind, direction, pct_portfolio_wt, realized_r, status
                    FROM v_shared_peer_trades
                    ORDER BY opened_at DESC
                    LIMIT 10
                    """
                ).fetchall()
            if not rows:
                reply = "No shared Trusted Circle / Club trades yet."
            else:
                lines = [
                    f"@{r['trader_handle']} · {r['ticker']} {r['structure_kind']} ({r['direction']}) "
                    f"wt={r['pct_portfolio_wt']}% [{r['status']}]"
                    for r in rows
                ]
                reply = "Shared Peer Trades:\n" + "\n".join(lines)
            self._post("sendMessage", {"chat_id": chat_id, "text": reply})
        else:
            self._post(
                "sendMessage",
                {"chat_id": chat_id, "text": "Commands: /signals, /circle, /whoami"},
            )

    def poll_forever(self, interval_sec: int = 5) -> None:
        log.info("Starting Bud Fox Capital Telegram Approval Bot")
        while True:
            try:
                self.push_pending_approvals()
                updates = self._post("getUpdates", {"offset": self._offset, "timeout": 10}).get("result", [])
                for upd in updates:
                    self._offset = max(self._offset, int(upd["update_id"]) + 1)
                    if "callback_query" in upd:
                        self._handle_callback(upd["callback_query"])
                    elif "message" in upd:
                        self._handle_message(upd["message"])
            except KeyboardInterrupt:
                break
            except Exception:
                log.exception("Telegram bot loop error")
            time.sleep(interval_sec)
