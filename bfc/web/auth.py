"""Google OAuth 2.0 + HMAC-Signed Session Cookies + Strict Invite-Only Gate."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from typing import Any
from urllib.parse import urlencode

import httpx

from bfc.db import Database

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"

SESSION_COOKIE_NAME = "bfc_session"
STATE_COOKIE_NAME = "bfc_oauth_state"
SESSION_TTL_SECONDS = 14 * 24 * 3600  # 14 days
STATE_TTL_SECONDS = 600  # 10 minutes


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def sign_token(payload: dict[str, Any], secret: str, ttl_sec: int = SESSION_TTL_SECONDS) -> str:
    """Signs a JSON payload with HMAC-SHA256 and an expiry timestamp."""
    if not secret:
        raise RuntimeError("BFC_SESSION_SECRET must be set to sign session cookies.")
    body = dict(payload)
    body["exp"] = int(time.time()) + ttl_sec
    body_b64 = _b64url_encode(json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    sig = hmac.new(secret.encode("utf-8"), body_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{body_b64}.{_b64url_encode(sig)}"


def verify_token(token: str, secret: str) -> dict[str, Any] | None:
    """Verifies signature and expiry of a signed token; returns None on any failure."""
    if not token or not secret or "." not in token:
        return None
    try:
        body_b64, sig_b64 = token.split(".", 1)
        expected = hmac.new(secret.encode("utf-8"), body_b64.encode("ascii"), hashlib.sha256).digest()
        actual = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected, actual):
            return None
        payload = json.loads(_b64url_decode(body_b64).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def build_google_authorize_url(client_id: str, redirect_uri: str, state: str) -> str:
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "prompt": "select_account",
    }
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


def new_oauth_state() -> str:
    return secrets.token_urlsafe(24)


def exchange_google_code(
    *,
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str,
) -> dict[str, Any]:
    """Exchanges Google OAuth code for verified OpenID Connect user info."""
    with httpx.Client(timeout=20.0) as client:
        tok_resp = client.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        tok_resp.raise_for_status()
        tokens = tok_resp.json()
        access_token = tokens.get("access_token")
        if not access_token:
            raise RuntimeError("Google token exchange returned no access_token.")

        ui_resp = client.get(
            GOOGLE_USERINFO_URL,
            headers={"Authorization": f"Bearer {access_token}"},
        )
        ui_resp.raise_for_status()
        info = ui_resp.json()

    if not info.get("email") or not info.get("email_verified"):
        raise RuntimeError("Google account email is missing or not verified.")
    return info


def normalize_email(email: str) -> str:
    return email.strip().lower()


def _slugify_handle(email: str) -> str:
    local = email.split("@", 1)[0].lower()
    slug = re.sub(r"[^a-z0-9_]+", "_", local).strip("_")
    return (slug or "member")[:28]


def ensure_bootstrap_admin_invite(db: Database, admin_email: str) -> None:
    """Seeds BFC_ADMIN_EMAIL into invited_emails (role=admin, linked to founder) if provided."""
    email = normalize_email(admin_email)
    if not email or "@" not in email:
        return
    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO invited_emails (email, role, default_handle, default_packs, note)
            VALUES (%s, 'admin', 'bud', ARRAY['sp500','nasdaq100','dow30'], 'Bootstrap admin from BFC_ADMIN_EMAIL')
            ON CONFLICT (email) DO UPDATE SET role = 'admin'
            """,
            (email,),
        )
        conn.commit()


def resolve_or_provision_invited_user(
    db: Database,
    *,
    email: str,
    google_sub: str,
    display_name: str,
    avatar_url: str | None = None,
) -> dict[str, Any] | None:
    """Strict invite-only login resolver.

    Returns the user dict if the email is already an active user OR present in
    `invited_emails`; returns None otherwise (denying access).
    """
    norm_email = normalize_email(email)
    clean_name = (display_name or norm_email.split("@", 1)[0]).strip()[:80]

    with db.connection() as conn:
        # 1. Strictly match already-bound account by google_sub first; only fall back to email if unbound (google_sub IS NULL)
        existing = conn.execute(
            """
            SELECT id, handle, display_name, email, role, avatar_url, is_active, google_sub
            FROM users
            WHERE google_sub = %s
            LIMIT 1
            """,
            (google_sub,),
        ).fetchone()
        if not existing:
            by_email = conn.execute(
                """
                SELECT id, handle, display_name, email, role, avatar_url, is_active, google_sub
                FROM users
                WHERE lower(email) = %s
                LIMIT 1
                """,
                (norm_email,),
            ).fetchone()
            if by_email:
                if by_email["google_sub"] and by_email["google_sub"] != google_sub:
                    # Reject mismatched Google subject claiming an already-bound email
                    return None
                existing = by_email
        if existing:
            if not existing["is_active"]:
                return None
            conn.execute(
                """
                UPDATE users
                SET google_sub = COALESCE(google_sub, %s),
                    email = %s,
                    avatar_url = COALESCE(%s, avatar_url),
                    last_login_at = now()
                WHERE id = %s
                """,
                (google_sub, norm_email, avatar_url, existing["id"]),
            )
            conn.execute(
                "UPDATE invited_emails SET accepted_at = COALESCE(accepted_at, now()) WHERE email = %s",
                (norm_email,),
            )
            conn.commit()
            out = dict(existing)
            out["email"] = norm_email
            if avatar_url:
                out["avatar_url"] = avatar_url
            return out

        # 2. Check strict invite-only allowlist
        invite = conn.execute(
            """
            SELECT email, role, default_handle, default_packs
            FROM invited_emails
            WHERE email = %s
            """,
            (norm_email,),
        ).fetchone()
        if not invite:
            return None

        # 3. If invite links to an unclaimed seeded handle (e.g. 'founder' or 'biotech_partner'), bind it
        if invite["default_handle"]:
            seeded = conn.execute(
                """
                SELECT id, handle, display_name, role
                FROM users
                WHERE handle = %s AND google_sub IS NULL AND is_active = true
                """,
                (invite["default_handle"],),
            ).fetchone()
            if seeded:
                conn.execute(
                    """
                    UPDATE users
                    SET email = %s,
                        google_sub = %s,
                        role = %s,
                        avatar_url = %s,
                        last_login_at = now()
                    WHERE id = %s
                    """,
                    (norm_email, google_sub, invite["role"], avatar_url, seeded["id"]),
                )
                conn.execute(
                    "UPDATE invited_emails SET accepted_at = now() WHERE email = %s",
                    (norm_email,),
                )
                conn.commit()
                return {
                    "id": seeded["id"],
                    "handle": seeded["handle"],
                    "display_name": seeded["display_name"],
                    "email": norm_email,
                    "role": invite["role"],
                    "avatar_url": avatar_url,
                }

        # 4. Provision a brand-new user + default style profile
        base_handle = _slugify_handle(norm_email)
        handle = base_handle
        suffix = 2
        while conn.execute("SELECT 1 FROM users WHERE handle = %s", (handle,)).fetchone():
            handle = f"{base_handle}_{suffix}"
            suffix += 1

        new_u = conn.execute(
            """
            INSERT INTO users (handle, display_name, email, role, google_sub, avatar_url, last_login_at)
            VALUES (%s, %s, %s, %s, %s, %s, now())
            RETURNING id, handle, display_name, email, role, avatar_url
            """,
            (handle, clean_name, norm_email, invite["role"], google_sub, avatar_url),
        ).fetchone()
        assert new_u is not None

        packs = list(invite["default_packs"] or ["sp500", "nasdaq100", "dow30"])
        conn.execute(
            """
            INSERT INTO user_profiles (user_id, universe_packs)
            VALUES (%s, %s)
            ON CONFLICT (user_id) DO NOTHING
            """,
            (new_u["id"], packs),
        )
        conn.execute(
            "UPDATE invited_emails SET accepted_at = now() WHERE email = %s",
            (norm_email,),
        )
        conn.commit()
        return dict(new_u)
