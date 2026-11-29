"""SQLite-backed token store. Tokens are field-core DelegationToken records."""

from __future__ import annotations

import math
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from field_core.delegation import DelegationToken
from field_core.holder_proof import NO_HOLDER

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tokens (
    token_id      TEXT PRIMARY KEY,
    agent_id      TEXT NOT NULL,
    granted_by    TEXT NOT NULL,
    scope         TEXT NOT NULL,           -- JSON array
    issued_at     TEXT NOT NULL,
    expires_at    TEXT NOT NULL,
    revoked       INTEGER NOT NULL DEFAULT 0,
    revocation_id TEXT,
    revoked_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_tokens_agent ON tokens (agent_id);
-- v1.2 D1e: a token's spend ceiling, stamped once at mint. A side table, not
-- a tokens column: a pre-D1e image writes tokens with a positional 9-value
-- INSERT, which a 10-column table refuses, so a column would break its mints
-- AND revokes after an image rollback. This table is created at open (under
-- the init lock) and a pre-D1e image simply never reads it.
CREATE TABLE IF NOT EXISTS token_spend_ceilings (
    token_id      TEXT PRIMARY KEY,
    max_spend_usd REAL NOT NULL
);
-- The key a token was bound to at mint (a public-key thumbprint, or the word
-- that ends a binding), written once with the token. A side table for the
-- reason above. ``seq`` is the order the rows were written in: it decides what
-- a later mint inherits, and unlike a bare rowid it survives a VACUUM.
CREATE TABLE IF NOT EXISTS token_holders (
    seq      INTEGER PRIMARY KEY AUTOINCREMENT,
    token_id TEXT NOT NULL UNIQUE,
    holder   TEXT NOT NULL
);
"""

_SELECT = (
    "SELECT t.*, c.max_spend_usd AS max_spend_usd FROM tokens t "
    "LEFT JOIN token_spend_ceilings c ON c.token_id = t.token_id"
)


class TokenNotFoundError(Exception):
    pass


class HolderChangedError(Exception):
    """The binding a mint would take is no longer the one it recorded; nothing was stored."""


@dataclass(frozen=True)
class MintHolder:
    """What a mint says about the holder: what its request named (None: nothing, so inherit) and the binding it has
    already recorded on the ledger, which is the only one it may store."""

    requested: str | None
    recorded: str | None


def _finite_ceiling(value: float | None) -> float | None:
    """A stored spend ceiling as the token model accepts it. DelegationToken refuses an infinite ceiling (S-A4), but a row
    written before that (a roster row ``max_spend_usd: .inf``, "no cap") may still hold +inf; an infinite cap never trips, so it
    reads as no ceiling instead of making every read of that token (and /health, which lists all tokens) fail. ONLY +inf: a
    negative infinity means nothing may be spent, so reading it as unlimited would turn a damaged row into the opposite of its
    meaning; it passes through and the token model refuses it loudly, like a finite negative (R-PR502 C2)."""
    return None if value == math.inf else value


class TokenStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # ONE connection shared by every request thread
        # (check_same_thread=False), so ``_lock`` guards EVERY use of it —
        # reads included, execute through fetch. Unlocked concurrent reads
        # returned spurious not-found, another token's row, and decode
        # errors (tests/test_token_store_concurrency.py). Rows are fetched
        # (materialised) inside the lock and converted after release.
        # Plain Lock, not RLock: no method calls another while holding it.
        # The only unlocked mention of ``_conn`` is the binding below;
        # tests/test_token_store_lock_coverage.py checks all of this
        # structurally.
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        with self._lock, self._conn:
            self._conn.row_factory = sqlite3.Row
            self._conn.executescript(_SCHEMA)

    @staticmethod
    def _row_to_token(row: sqlite3.Row) -> DelegationToken:
        import json

        return DelegationToken(
            token_id=row["token_id"],
            agent_id=row["agent_id"],
            granted_by=row["granted_by"],
            scope=json.loads(row["scope"]),
            issued_at=datetime.fromisoformat(row["issued_at"]),
            expires_at=datetime.fromisoformat(row["expires_at"]),
            revoked=bool(row["revoked"]),
            revocation_id=row["revocation_id"],
            revoked_at=(
                datetime.fromisoformat(row["revoked_at"]) if row["revoked_at"] else None
            ),
            max_spend_usd=_finite_ceiling(row["max_spend_usd"]),
        )

    def _binding_for(self, agent_id: str, requested: str | None) -> str | None:
        """The holder a mint for ``agent_id`` takes, to be called with the lock held. A request that names one (the
        word that ends a binding included) takes it. A request that names none inherits the one written last for any
        token of this agent, revoked and expired ones included; after the ending word there is nothing to inherit."""
        if requested is not None:
            return requested
        row = self._conn.execute(
            "SELECT h.holder FROM token_holders h JOIN tokens t ON t.token_id = h.token_id "
            "WHERE t.agent_id = ? ORDER BY h.seq DESC LIMIT 1",
            (agent_id,),
        ).fetchone()
        if row is None or row[0] == NO_HOLDER:
            return None
        return row[0]

    def next_holder(self, agent_id: str, requested: str | None = None) -> str | None:
        """What ``save`` would bind a mint to now: for the mint's ledger event, which comes before the write."""
        with self._lock:
            return self._binding_for(agent_id, requested)

    def holder_of(self, token_id: str) -> str | None:
        """The thumbprint ``token_id`` is bound to, or None (no row, or the word that ends a binding)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT holder FROM token_holders WHERE token_id = ?", (token_id,)
            ).fetchone()
        if row is None or row[0] == NO_HOLDER:
            return None
        return row[0]

    def save(self, token: DelegationToken, mint: MintHolder | None = None) -> DelegationToken:
        """Store ``token``. With ``mint``, the holder is read and written in the same transaction as the token, under
        the lock, so no other mint can come between; a holder other than the recorded one raises
        ``HolderChangedError`` and stores nothing. Without it (a re-save) no binding is read or changed."""
        import json

        with self._lock, self._conn:
            holder = None
            if mint is not None:
                holder = self._binding_for(token.agent_id, mint.requested)
                if holder != mint.recorded:
                    raise HolderChangedError(token.agent_id)
            self._conn.execute(
                "INSERT INTO tokens VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(token_id) DO UPDATE SET agent_id=excluded.agent_id, granted_by=excluded.granted_by, scope=excluded.scope, issued_at=excluded.issued_at, expires_at=excluded.expires_at, revoked=MAX(tokens.revoked, excluded.revoked), revocation_id=COALESCE(tokens.revocation_id, excluded.revocation_id), revoked_at=COALESCE(tokens.revoked_at, excluded.revoked_at)",  # revocation is monotonic: a stale copy never un-revokes
                (
                    token.token_id,
                    token.agent_id,
                    token.granted_by,
                    json.dumps(token.scope),
                    token.issued_at.isoformat(),
                    token.expires_at.isoformat(),
                    int(token.revoked),
                    token.revocation_id,
                    token.revoked_at.isoformat() if token.revoked_at else None,
                ),
            )
            if token.max_spend_usd is not None:
                # Stamped once: a later save (revoke) never changes or removes it.
                self._conn.execute(
                    "INSERT OR IGNORE INTO token_spend_ceilings VALUES (?,?)",
                    (token.token_id, token.max_spend_usd),
                )
            if holder is not None:
                # Written once, like the ceiling: nothing later changes or removes it.
                self._conn.execute(
                    "INSERT OR IGNORE INTO token_holders (token_id, holder) VALUES (?,?)",
                    (token.token_id, holder),
                )
            ceiling = self._conn.execute(
                "SELECT max_spend_usd FROM token_spend_ceilings WHERE token_id = ?",
                (token.token_id,),
            ).fetchone()
        stored = _finite_ceiling(ceiling[0]) if ceiling is not None else None
        if stored == token.max_spend_usd:
            return token
        return token.model_copy(update={"max_spend_usd": stored})

    def save_revoked(self, token: DelegationToken) -> DelegationToken:
        """Record ``token`` (already revoked, carrying its revocation id) ONLY if the stored row is not revoked yet, in
        one statement. Returns the STORED token: a caller that lost the race gets the winner's row (its revocation id and
        its ``revoked_at``), never a second one (C-625, reviewer C-527 F-C527-4). C-821 (reviewer C-692 F-C692-4): the
        "did this call win" flag had no consumer and is gone."""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE tokens SET revoked=1, revocation_id=?, revoked_at=? WHERE token_id=? AND revoked=0",
                (token.revocation_id, token.revoked_at.isoformat() if token.revoked_at else None, token.token_id),
            )
            row = self._conn.execute(f"{_SELECT} WHERE t.token_id = ?", (token.token_id,)).fetchone()
        if row is None:
            raise TokenNotFoundError(token.token_id)
        return self._row_to_token(row)

    def get(self, token_id: str) -> DelegationToken:
        with self._lock:
            row = self._conn.execute(
                f"{_SELECT} WHERE t.token_id = ?", (token_id,)
            ).fetchone()
        if row is None:
            raise TokenNotFoundError(token_id)
        return self._row_to_token(row)

    def count(self) -> int:
        """How many tokens are stored, revoked ones included: one COUNT, no row decoded."""
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM tokens").fetchone()[0])

    def list(self, agent_id: str | None = None) -> list[DelegationToken]:
        with self._lock:
            if agent_id is not None:  # "" is a filter that matches nothing, not "no filter" (scout P-9)
                rows = self._conn.execute(
                    f"{_SELECT} WHERE t.agent_id = ? ORDER BY t.issued_at",
                    (agent_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    f"{_SELECT} ORDER BY t.issued_at"
                ).fetchall()
        # The SQL order is on the ISO text, which is wrong across UTC offsets; sort by instant (stable, so ties keep SQL order).
        # A naive issued_at (an old or directly written row) is read as UTC, as incident_replay does, so a table that holds
        # naive and aware rows still lists instead of raising TypeError (R-PR496 C3).
        return sorted((self._row_to_token(r) for r in rows),
                      key=lambda t: t.issued_at if t.issued_at.tzinfo else t.issued_at.replace(tzinfo=timezone.utc))

    def active_tokens_for(
        self, agent_id: str, now: datetime | None = None
    ) -> list[DelegationToken]:
        now = now or datetime.now(timezone.utc)
        return [t for t in self.list(agent_id) if t.is_active(now)]

    def close(self) -> None:
        with self._lock:
            self._conn.close()
