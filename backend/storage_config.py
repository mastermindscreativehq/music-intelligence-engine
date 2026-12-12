"""Single source of truth for choosing the storage backend.

Rules:

- A configured PostgreSQL DSN (``MIE_PG_DSN``, else ``DATABASE_URL``) always
  wins. A local SQLite path given alongside it is ignored, with a warning.
- SQLite (``MIE_DATABASE_PATH`` or ``--db``) is for intentional local operation
  only.
- On a hosted deployment (Railway runtime markers present, or
  ``MIE_ENVIRONMENT=production``) SQLite is never used. A missing DSN is an
  explicit failure, never a silent fallback.
"""

from __future__ import annotations

import logging
import os
from typing import Mapping

HOSTED_MARKERS = (
    "RAILWAY_ENVIRONMENT_NAME",
    "RAILWAY_ENVIRONMENT_ID",
    "RAILWAY_PROJECT_ID",
    "RAILWAY_SERVICE_ID",
)

_log = logging.getLogger("mie.storage")


class StorageConfigError(RuntimeError):
    """The database configuration is missing or forbidden for this environment."""


def is_hosted_production(env: Mapping[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    if (env.get("MIE_ENVIRONMENT") or "").strip().lower() == "production":
        return True
    return any((env.get(name) or "").strip() for name in HOSTED_MARKERS)


def resolve_storage(db_path: str | None = None, pg_dsn: str | None = None,
                    env: Mapping[str, str] | None = None):
    env = os.environ if env is None else env
    dsn = (pg_dsn or "").strip() or None
    path = (db_path or "").strip() or None

    if dsn:
        if path:
            _log.warning("a local SQLite path was supplied but ignored: "
                         "a PostgreSQL DSN is configured")
        from database.pg_store import PostgresStorage
        return PostgresStorage(dsn=dsn)

    if is_hosted_production(env):
        raise StorageConfigError(
            "production database is not configured: set MIE_PG_DSN or "
            "DATABASE_URL. SQLite is never used on a hosted deployment.")

    if path:
        from database.service import PersistenceService
        return PersistenceService(path)

    raise StorageConfigError(
        "no database configured: set MIE_PG_DSN or DATABASE_URL (PostgreSQL), "
        "or MIE_DATABASE_PATH for intentional local SQLite.")


def env_dsn(env: Mapping[str, str] | None = None) -> str | None:
    env = os.environ if env is None else env
    return (env.get("MIE_PG_DSN") or env.get("DATABASE_URL") or "").strip() or None


def env_db_path(env: Mapping[str, str] | None = None) -> str | None:
    env = os.environ if env is None else env
    return (env.get("MIE_DATABASE_PATH") or "").strip() or None
