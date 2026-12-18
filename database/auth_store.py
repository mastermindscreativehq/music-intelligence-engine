"""Auth/user/session/OAuth persistence shared by both storage backends.

The Phase 9 auth vertical (operator sign-in, sessions, the Google/Gmail
connect flow) was originally written as ad-hoc SQLite SQL executed directly
against ``storage._conn``. That SQL only ran on SQLite: PostgreSQL (the
production backend) rejects ``?`` placeholders and ``INSERT OR IGNORE``, so
every sign-in / session / Gmail lookup raised. This module is the single
source of truth for those statements, expressed dialect-neutrally:

- the ONLY per-dialect difference is the parameter placeholder (``?`` for
  SQLite, ``%s`` for PostgreSQL), supplied by the host class via
  ``_AUTH_PLACEHOLDER``;
- every statement uses portable ``ON CONFLICT`` upserts and ``RETURNING``
  (supported by SQLite >= 3.35 and PostgreSQL), so ``users``,
  ``user_sessions``, ``oauth_state`` and ``user_google_accounts`` behave
  identically in development (SQLite) and production (PostgreSQL).

Rows are returned as plain dicts on both backends (SQLite via
``dict(sqlite3.Row)``, PostgreSQL already uses ``dict_row``).
"""

from __future__ import annotations

import hashlib
import threading
from contextlib import contextmanager

#: Prefix of a stored session-token digest. Bearer tokens are 64 hex
#: characters (auth.service.AuthService.create_session) and never contain
#: ``:``, so a stored value is always distinguishable from a token.
SESSION_DIGEST_PREFIX = "sha256:"


def session_token_digest(token: str) -> str:
    """What ``user_sessions.session_token`` stores for a bearer *token*.

    A token is 256 bits of randomness, so an unsalted SHA-256 is enough: a
    leaked table yields digests that cannot be turned back into usable
    tokens, and a digest presented as a token is refused (see
    :meth:`AuthStoreMixin.auth_get_active_session`).
    """
    return SESSION_DIGEST_PREFIX + hashlib.sha256(token.encode("utf-8")).hexdigest()


def _is_bearer_shaped(token) -> bool:
    """A value that may be a real bearer token: non-empty and never a digest."""
    return (isinstance(token, str) and bool(token)
            and not token.startswith(SESSION_DIGEST_PREFIX))


class AuthStoreMixin:
    """Backend-agnostic auth persistence; mixed into both storage backends.

    Subclasses provide ``_lock``, ``_conn`` and ``_AUTH_PLACEHOLDER``. The
    four ``_auth_*`` execution hooks default to the direct SQLite style;
    :class:`database.pg_store.PostgresStorage` overrides them to go through
    its recovering :meth:`~database.pg_store.PostgresStorage._guard`.
    """

    #: ``?`` for SQLite (qmark), ``%s`` for PostgreSQL (format).
    _AUTH_PLACEHOLDER = "?"

    # -- execution hooks (overridden by the PostgreSQL backend) --------------

    def _auth_read_one(self, sql, params=()):
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
        return dict(row) if row is not None else None

    def _auth_read_all(self, sql, params=()):
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def _auth_write(self, sql, params=()) -> int:
        with self._lock:
            if self._in_privileged_transaction():
                return self._conn.execute(sql, params).rowcount
            with self._conn:
                return self._conn.execute(sql, params).rowcount

    def _auth_write_returning(self, sql, params=()):
        with self._lock:
            if self._in_privileged_transaction():
                row = self._conn.execute(sql, params).fetchone()
            else:
                with self._conn:
                    row = self._conn.execute(sql, params).fetchone()
        return dict(row) if row is not None else None

    # -- privileged transactions ---------------------------------------------
    #
    # A privileged (admin) operation and its admin_audit_log row must commit
    # together or not at all. Inside ``privileged_transaction()`` every
    # ``_auth_*`` write runs on the shared connection WITHOUT committing; the
    # block commits once at the end and rolls everything back on any error,
    # including a failed audit insert. The coarse lock is held for the whole
    # block, so no other thread's statement can interleave with it.
    #
    # Only ``_auth_*``-based storage methods may run inside the block: methods
    # that commit on their own (``with self._conn`` in SQLite) would end the
    # transaction early. The admin operations in ``backend.admin_ops`` use only
    # those methods, and tests/test_phase1_risk_fixes.py proves the rollback.

    def _in_privileged_transaction(self) -> bool:
        return getattr(self, "_privileged_tx_owner", None) == threading.get_ident()

    @contextmanager
    def privileged_transaction(self):
        """Run a block as ONE database transaction (nested calls join it)."""
        with self._lock:
            if self._in_privileged_transaction():
                yield self
                return
            self._privileged_tx_begin()
            self._privileged_tx_owner = threading.get_ident()
            try:
                yield self
            except BaseException:
                self._privileged_tx_owner = None
                self._privileged_tx_rollback()
                raise
            self._privileged_tx_owner = None
            self._privileged_tx_commit()

    # SQLite implementation (PostgreSQL overrides these three hooks).
    def _privileged_tx_begin(self) -> None:
        if self._conn.in_transaction:
            # Work another code path left uncommitted is not part of this
            # operation: settle it first so the rollback below cannot undo it.
            self._conn.commit()
        self._conn.execute("BEGIN")

    def _privileged_tx_commit(self) -> None:
        self._conn.commit()

    def _privileged_tx_rollback(self) -> None:
        self._conn.rollback()

    # -- users ---------------------------------------------------------------

    def auth_save_user(self, user: dict) -> None:
        """Insert the operator row, ignoring an existing email (idempotent).

        Bootstrap admins (``auth.admins``, from ``MIE_ADMIN_EMAILS``) start as
        admins on the Label plan; everyone else starts on Starter (``free``)."""
        from auth.admins import is_bootstrap_admin
        ph = self._AUTH_PLACEHOLDER
        admin = is_bootstrap_admin(user["email"])
        self._auth_write(
            "INSERT INTO users "
            "(user_id, email, name, created_at, updated_at, is_admin, plan) "
            f"VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}) "
            "ON CONFLICT DO NOTHING",
            (user["user_id"], user["email"], user.get("name"),
             user["created_at"], user["updated_at"],
             bool(admin), "label" if admin else "free"),
        )

    def auth_get_user_by_email(self, email: str):
        ph = self._AUTH_PLACEHOLDER
        return self._auth_read_one(
            f"SELECT * FROM users WHERE email={ph}", (email,))

    def auth_get_user_by_id(self, user_id: str):
        ph = self._AUTH_PLACEHOLDER
        return self._auth_read_one(
            f"SELECT * FROM users WHERE user_id={ph}", (user_id,))

    def auth_update_user_name(self, user_id: str, name, updated_at: str) -> None:
        """Update only the operator-owned display name (never the email)."""
        ph = self._AUTH_PLACEHOLDER
        self._auth_write(
            f"UPDATE users SET name={ph}, updated_at={ph} WHERE user_id={ph}",
            (name, updated_at, user_id))

    # -- sessions ------------------------------------------------------------

    def auth_create_session(self, session: dict) -> None:
        """Store a new session under the DIGEST of its token, never the token."""
        ph = self._AUTH_PLACEHOLDER
        self._auth_write(
            "INSERT INTO user_sessions "
            "(session_token, user_id, created_at, expires_at) "
            f"VALUES ({ph}, {ph}, {ph}, {ph})",
            (session_token_digest(session["session_token"]), session["user_id"],
             session["created_at"], session["expires_at"]),
        )

    def auth_get_active_session(self, token: str, now: str):
        """Return the session only while unrevoked and unexpired.

        Sessions are stored by token digest. Rows written before digests were
        introduced still hold the raw token: such a row is accepted (so no
        signed-in user is logged out by the upgrade) and is converted to its
        digest on that first use. A value that looks like a digest is never
        accepted as a token, so a leaked digest cannot be replayed.
        """
        if not _is_bearer_shaped(token):
            return None
        ph = self._AUTH_PLACEHOLDER
        active = f"AND revoked_at IS NULL AND expires_at > {ph}"
        digest = session_token_digest(token)
        row = self._auth_read_one(
            f"SELECT * FROM user_sessions WHERE session_token={ph} {active}",
            (digest, now))
        if row is not None:
            return row
        legacy = self._auth_read_one(
            f"SELECT * FROM user_sessions WHERE session_token={ph} {active}",
            (token, now))
        if legacy is None:
            return None
        # Upgrade in place. Another request may already have done it; then
        # this matches no row, which is fine.
        self._auth_write(
            f"UPDATE user_sessions SET session_token={ph} WHERE session_token={ph}",
            (digest, token))
        legacy["session_token"] = digest
        return legacy

    def auth_revoke_session(self, token: str, revoked_at: str) -> int:
        """Revoke the session for *token* (stored by digest, or legacy raw)."""
        if not _is_bearer_shaped(token):
            return 0
        ph = self._AUTH_PLACEHOLDER
        return self._auth_write(
            f"UPDATE user_sessions SET revoked_at={ph} "
            f"WHERE session_token IN ({ph}, {ph})",
            (revoked_at, session_token_digest(token), token),
        )

    def auth_count_legacy_sessions(self) -> int:
        """How many rows still hold a raw token (no values are returned)."""
        ph = self._AUTH_PLACEHOLDER
        row = self._auth_read_one(
            f"SELECT COUNT(*) AS n FROM user_sessions WHERE session_token NOT LIKE {ph}",
            (SESSION_DIGEST_PREFIX + "%",))
        return int(row["n"]) if row else 0

    def auth_hash_legacy_sessions(self) -> int:
        """Replace every raw stored token with its digest, in one transaction.

        Existing sessions keep working (a token is looked up by its digest).
        Returns the number of rows converted; no token is returned or logged.
        Operator-run only (scripts/hash_legacy_sessions.py), never automatic.
        """
        ph = self._AUTH_PLACEHOLDER
        converted = 0
        with self.privileged_transaction():
            rows = self._auth_read_all(
                f"SELECT session_token FROM user_sessions WHERE session_token NOT LIKE {ph}",
                (SESSION_DIGEST_PREFIX + "%",))
            for row in rows:
                raw = row["session_token"]
                converted += self._auth_write(
                    f"UPDATE user_sessions SET session_token={ph} WHERE session_token={ph}",
                    (session_token_digest(raw), raw))
        return converted

    # -- OAuth CSRF state ----------------------------------------------------

    def auth_create_oauth_state(self, state: dict) -> None:
        ph = self._AUTH_PLACEHOLDER
        self._auth_write(
            "INSERT INTO oauth_state "
            "(state, user_id, code_verifier, created_at, expires_at) "
            f"VALUES ({ph}, {ph}, {ph}, {ph}, {ph})",
            (state["state"], state.get("user_id"), state.get("code_verifier"),
             state["created_at"], state["expires_at"]),
        )

    def auth_get_oauth_state(self, state: str):
        ph = self._AUTH_PLACEHOLDER
        return self._auth_read_one(
            f"SELECT * FROM oauth_state WHERE state={ph}", (state,))

    def auth_consume_oauth_state(self, state: str, now: str):
        """Atomically consume a still-valid state row, else return ``None``.

        A single ``UPDATE ... RETURNING`` marks the row consumed and returns
        it only when it was unexpired and not already used, so a replayed
        ``state`` can never win a second time (no read-then-write race).
        """
        ph = self._AUTH_PLACEHOLDER
        return self._auth_write_returning(
            "UPDATE oauth_state SET consumed_at=" + ph +
            " WHERE state=" + ph +
            " AND consumed_at IS NULL AND expires_at > " + ph +
            " RETURNING *",
            (now, state, now),
        )

    # -- one-time OAuth sign-in handoff (see schema v17 / postgres 0016) ------

    def auth_create_handoff(self, handoff: dict) -> None:
        """Store a handoff by the SHA-256 hash of its code (never the code)."""
        ph = self._AUTH_PLACEHOLDER
        self._auth_write(
            "INSERT INTO oauth_handoff "
            "(code_hash, user_id, created_at, expires_at) "
            f"VALUES ({ph}, {ph}, {ph}, {ph})",
            (handoff["code_hash"], handoff["user_id"],
             handoff["created_at"], handoff["expires_at"]),
        )

    def auth_consume_handoff(self, code_hash: str, now: str):
        """Atomically redeem a still-valid handoff, else return ``None``.

        ``DELETE ... RETURNING`` reads and removes the row in one statement, so
        at most one redemption can ever succeed, even when two processes or
        replicas race on the same code. An expired row is not returned (it is
        purged by :meth:`auth_purge_expired_handoffs`).
        """
        ph = self._AUTH_PLACEHOLDER
        return self._auth_write_returning(
            "DELETE FROM oauth_handoff "
            f"WHERE code_hash={ph} AND expires_at > {ph} "
            "RETURNING user_id",
            (code_hash, now),
        )

    def auth_purge_expired_handoffs(self, now: str) -> int:
        ph = self._AUTH_PLACEHOLDER
        return self._auth_write(
            f"DELETE FROM oauth_handoff WHERE expires_at <= {ph}", (now,))

    # -- connected Google / Gmail accounts -----------------------------------

    def auth_get_google_account(self, user_id: str):
        ph = self._AUTH_PLACEHOLDER
        return self._auth_read_one(
            "SELECT * FROM user_google_accounts "
            f"WHERE user_id={ph} ORDER BY id DESC LIMIT 1",
            (user_id,),
        )

    def auth_find_google_account(self, google_id, user_id: str, email: str):
        """Find the account row by stable Google id, else by user + email."""
        ph = self._AUTH_PLACEHOLDER
        if google_id:
            row = self._auth_read_one(
                "SELECT * FROM user_google_accounts "
                f"WHERE google_id={ph} OR (user_id={ph} AND email={ph}) "
                "ORDER BY id DESC LIMIT 1",
                (google_id, user_id, email),
            )
            if row is not None:
                return row
        return self._auth_read_one(
            "SELECT * FROM user_google_accounts "
            f"WHERE user_id={ph} AND email={ph} ORDER BY id DESC LIMIT 1",
            (user_id, email),
        )

    def auth_save_google_account(self, account: dict) -> None:
        """Upsert the operator's connected Google account.

        On update, a fresh ``refresh_token``/``picture``/``google_id`` is
        written only when present (``COALESCE``), so a re-connect that omits
        the refresh token (Google only returns it on first consent) never
        erases the stored one.
        """
        ph = self._AUTH_PLACEHOLDER
        existing = self.auth_find_google_account(
            account.get("google_id"), account["user_id"], account["email"])
        if existing is None:
            self._auth_write(
                "INSERT INTO user_google_accounts "
                "(user_id, google_id, email, picture, access_token, "
                " refresh_token, token_expiry, scopes, created_at, updated_at) "
                f"VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, "
                f"{ph}, {ph})",
                (account["user_id"], account.get("google_id"),
                 account["email"], account.get("picture"),
                 account.get("access_token"), account.get("refresh_token"),
                 account.get("token_expiry"), account.get("scopes"),
                 account["created_at"], account["updated_at"]),
            )
            return
        self._auth_write(
            "UPDATE user_google_accounts SET "
            f"access_token={ph}, "
            f"refresh_token=COALESCE({ph}, refresh_token), "
            f"token_expiry={ph}, scopes={ph}, "
            f"picture=COALESCE({ph}, picture), "
            f"google_id=COALESCE({ph}, google_id), updated_at={ph} "
            f"WHERE id={ph}",
            (account.get("access_token"), account.get("refresh_token"),
             account.get("token_expiry"), account.get("scopes"),
             account.get("picture"), account.get("google_id"),
             account["updated_at"], existing["id"]),
        )

    def auth_delete_google_account(self, user_id: str) -> int:
        ph = self._AUTH_PLACEHOLDER
        return self._auth_write(
            f"DELETE FROM user_google_accounts WHERE user_id={ph}",
            (user_id,),
        )
