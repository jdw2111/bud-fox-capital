"""PostgreSQL connection pool, RLS session helper, and immutable evidence store."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Iterator
from uuid import UUID

from bfc.config import Settings

if TYPE_CHECKING:
    import psycopg


class Database:
    """Thin wrapper over psycopg3 ConnectionPool with RLS and snapshot helpers."""

    def __init__(self, dsn: str, min_size: int = 2, max_size: int = 20) -> None:
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        self._dsn = dsn
        self._pool = ConnectionPool(
            conninfo=dsn,
            min_size=min_size,
            max_size=max_size,
            kwargs={"row_factory": dict_row},
            open=True,
        )

    @classmethod
    def from_settings(cls, settings: Settings, *, use_app_role: bool = False, max_size: int = 20) -> Database:
        dsn = settings.app_dsn if use_app_role else settings.admin_dsn
        return cls(dsn, max_size=max_size)

    def close(self) -> None:
        self._pool.close()

    @contextmanager
    def connection(self) -> Iterator[psycopg.Connection[dict[str, Any]]]:
        with self._pool.connection() as conn:
            yield conn

    @contextmanager
    def user_rls_transaction(self, user_id: UUID | str) -> Iterator[psycopg.Connection[dict[str, Any]]]:
        """Opens a transaction scoped to a specific user via PostgreSQL RLS."""
        with self._pool.connection() as conn:
            with conn.transaction():
                conn.execute("SELECT set_config('app.current_user_id', %s, true)", (str(user_id),))
                yield conn

    def save_evidence_snapshot(
        self,
        *,
        company_id: int | None,
        source_vendor: str,
        snapshot_kind: str,
        payload: dict[str, Any] | list[Any],
        r2_uri: str | None = None,
    ) -> UUID:
        """Persists an immutable SHA-256-hashed point-in-time market/filing snapshot."""
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        with self.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO evidence_snapshots (company_id, source_vendor, snapshot_kind, sha256, payload, r2_uri)
                VALUES (%s, %s, %s, %s, %s::jsonb, %s)
                RETURNING id
                """,
                (company_id, source_vendor, snapshot_kind, digest, canonical, r2_uri),
            ).fetchone()
            conn.commit()
            assert row is not None
            return row["id"]
