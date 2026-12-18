"""Convert stored session tokens to digests (operator-run, dry-run by default).

New sessions are stored as ``sha256:<hex>`` digests of their bearer token
(database.auth_store.session_token_digest). Rows created before that change
still hold the raw token. Each is converted automatically the first time it
is used. This script converts the rest at once, so the table holds no usable
token at all. Signed-in users stay signed in: their token is looked up by its
digest.

Usage:
    python -m scripts.hash_legacy_sessions --dsn "$MIE_PG_DSN"           # count only
    python -m scripts.hash_legacy_sessions --dsn "$MIE_PG_DSN" --apply   # convert
    python -m scripts.hash_legacy_sessions --db data/music-intelligence.db [--apply]

Safety:
  * Without ``--apply`` nothing is written; only a count is printed.
  * No token or digest is ever printed or logged.
  * On PostgreSQL the script refuses to run if any migration is pending:
    opening the application's storage would otherwise apply migrations as a
    side effect. Deploy the release first, then run this.
  * The conversion runs in one transaction; a second run converts 0 rows.
"""
from __future__ import annotations

import argparse
import sys


def _pending_pg_migrations(dsn: str) -> list[str]:
    import psycopg

    from database.schema_migrations import load_pg_migrations
    with psycopg.connect(dsn) as conn:
        conn.read_only = True
        try:
            rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
        finally:
            conn.rollback()
    applied = {int(r[0]) for r in rows}
    return [name for version, name, _ in load_pg_migrations() if version not in applied]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.hash_legacy_sessions",
                                     description=__doc__.split("\n\n")[0])
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--dsn", help="PostgreSQL DSN")
    target.add_argument("--db", help="SQLite database path")
    parser.add_argument("--apply", action="store_true",
                        help="convert the rows (default: count only)")
    args = parser.parse_args(argv)

    if args.dsn:
        pending = _pending_pg_migrations(args.dsn)
        if pending:
            print(f"refusing: {len(pending)} migration(s) pending "
                  f"({', '.join(pending)}); deploy the release first.")
            return 2
        from database.pg_store import PostgresStorage
        storage = PostgresStorage(dsn=args.dsn)
    else:
        from database.service import PersistenceService
        storage = PersistenceService(args.db)
    try:
        before = storage.auth_count_legacy_sessions()
        print(f"sessions still holding a raw token: {before}")
        if not args.apply:
            print("dry run: nothing written (pass --apply to convert)")
            return 0
        converted = storage.auth_hash_legacy_sessions()
        after = storage.auth_count_legacy_sessions()
        print(f"converted: {converted}; still raw: {after}")
        return 0 if after == 0 else 1
    finally:
        storage.close()


if __name__ == "__main__":
    sys.exit(main())
