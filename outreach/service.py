"""Outreach orchestration shared by every API adapter (Phase 9).

Mirrors the submission-service pattern: pure, adapter-agnostic functions
over a repository (PersistenceService) and an injected :class:`EmailProvider`.
Nothing here sends anything by itself — delivery is delegated to the
provider, and status transitions are recorded exactly as reported.

Hard rules (from outreach/README.md):
- No message is EVER marked ``sent`` because a mail client opened. Only a
  provider-confirmed send moves a record to ``sent``.
- Every action is appended to an attempts ledger (traceable history).
- Missing information is stored as NULL/omitted; nothing is invented.

Outreach record lifecycle (canonical):
    ready -> sent -> responded -> follow_up -> closed   (plus failed)
Legacy values were mapped non-destructively in the v6 migration:
    draft -> ready ; opened_in_email -> ready (the mail-client handoff is
    preserved verbatim as an *attempt event*, never as a stored status).
"""

from __future__ import annotations

import uuid

from discovery.models import utc_now_iso

from outreach.providers import (
    DeliveryStatus,
    EmailProvider,
    LocalStubProvider,
)

# Stored record statuses (the canonical lifecycle plus the honest 'failed').
OUTREACH_STATUSES = (
    "ready", "sent", "responded", "follow_up", "failed", "closed",
)

# Append-only attempt events. 'opened_in_email' records a mail-client handoff
# and keeps the record 'ready'; every other event advances the status to the
# event's own name. 'ready' is never stored as an attempt (create-only).
OUTREACH_EVENTS = (
    "opened_in_email", "sent", "responded", "follow_up", "failed", "closed",
)

__all__ = [
    "DeliveryStatus", "OUTREACH_STATUSES", "OUTREACH_EVENTS",
    "create_outreach", "get_outreach", "list_outreach", "provider_for",
    "record_outreach_event",
]


def _oom_payload(row: dict, attempts: list[dict] | None = None) -> dict:
    """Normalize a single persisted record into the contract shape.

    Only fields actually present are kept; every value is copied verbatim
    (no fabrication). ``links`` are derived, never guessed.
    """
    return {
        "outreach_id": row["outreach_id"],
        "recipient": {
            "contact_uid": row["contact_uid"],
            "name": row.get("recipient_name"),
            "role": row.get("recipient_role"),
            "organization": row.get("organization"),
            "email": row["email"],
            "identity_key": row.get("identity_key"),
            "target_type": row.get("target_type") or "station",
            "source_url": row.get("source_url"),
            "outreach_class": row.get("outreach_class") or "email",
            "submission_url": row.get("submission_url"),
        },
        "track": row.get("track"),
        "context": row.get("context"),
        "subject": row.get("subject") or "",
        "message": row.get("message") or "",
        "from": row.get("from_email"),
        "sharing": row.get("sharing"),
        "status": row["status"],
        "provider": row.get("provider") or "local",
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "attempts": attempts or [],
        "links": {"self": f"/api/v1/outreach/{row['outreach_id']}"},
    }


def _resolve_industry_target_recipient(repository, recipient: dict) -> dict:
    """Resolve an industry target to one observed, provenance-backed route."""
    target_id = (recipient.get("target_id") or recipient.get("identity_key")
                 or "").strip()
    if not target_id:
        raise ValueError("industry_target_id_required")
    rows, _total = repository.list_industry_targets(limit=10000, offset=0)
    target = next((row for row in rows if row.get("target_id") == target_id), None)
    if target is None:
        raise ValueError("industry_target_not_found")
    channels = repository.get_industry_target_channels(target_id)
    email_channels = [row for row in channels
                      if row.get("channel") in ("email", "submission_email")]
    web_channels = [row for row in channels
                    if row.get("channel") in ("submission_page", "contact_page")]
    requested_email = (recipient.get("email") or "").strip()
    requested_url = (recipient.get("submission_url") or "").strip()
    if requested_email and requested_url:
        raise ValueError("outreach_ambiguous_recipient")
    selected = None
    if requested_email:
        selected = next((row for row in email_channels
                         if row.get("value") == requested_email), None)
    elif requested_url:
        selected = next((row for row in web_channels
                         if row.get("value") == requested_url), None)
    elif email_channels:
        selected = email_channels[0]
    elif web_channels:
        selected = web_channels[0]
    if selected is None:
        raise ValueError("industry_target_requires_observed_route")

    resolved = dict(recipient)
    resolved.update({
        "target_id": target_id,
        "identity_key": target_id,
        "contact_uid": f"industry_target:{target_id}",
        "target_type": "industry_target",
        "name": recipient.get("name") or target.get("name"),
        "role": recipient.get("role") or target.get("role"),
        "organization": recipient.get("organization") or target.get("organization"),
        "source_url": selected.get("source_url"),
        "email": selected.get("value") if selected in email_channels else "",
        "submission_url": selected.get("value") if selected in web_channels else None,
    })
    return resolved


def create_outreach(repository, *, payload: dict,
                    provider: EmailProvider = None, now: str = None,
                    owner_user_id: str | None = None) -> dict:
    """Create a fresh outreach message record (status ``ready``).

    ``payload`` is the operator-supplied outreach (recipient, optional
    track/context/sharing, subject, message). Nothing is sent here.

    ``owner_user_id`` stamps first-class ownership when the creating operator
    is authenticated; it stays NULL for anonymous creation so the historical
    shared behavior is preserved.

    Recipient route — a record targets EITHER a verified email
    (``outreach_class == "email"``) OR a verified submission/contact web-form
    URL (``outreach_class == "webform"``), never both, never neither:

    - ``recipient.email`` non-empty  -> email class (historical behavior).
    - ``recipient.submission_url`` a valid http(s) URL -> webform class, for
      URL-only stations (e.g. WFMU) that expose a VERIFIED submission route
      but no verified email decision-maker. The URL is supplied by caller
      evidence (a verified useful page / submission route); it is never
      invented here. ``recipient.email`` stays empty for a webform record so
      an unverified address is never fabricated or silently assumed.
    - otherwise -> ``ValueError`` (honest rejection, never a fake recipient).

    ``outreach_class`` is persisted verbatim and returned; consumers use it
    (not an empty email) to distinguish the route.
    """
    provider = provider or LocalStubProvider()
    recipient = dict(payload.get("recipient") or {})
    if recipient.get("target_type") == "industry_target":
        recipient = _resolve_industry_target_recipient(repository, recipient)
    email = (recipient.get("email") or "").strip()
    submission_url = (recipient.get("submission_url") or "").strip()
    if email and submission_url:
        raise ValueError("outreach_ambiguous_recipient")
    if email:
        outreach_class = "email"
        stored_email = email
    elif submission_url:
        if not (submission_url.startswith("http://")
                or submission_url.startswith("https://")):
            raise ValueError("outreach_requires_verified_url")
        outreach_class = "webform"
        stored_email = ""   # no verified email; empty => absent (never fabricated)
    else:
        raise ValueError("outreach_requires_recipient")

    outreach_id = "om_" + uuid.uuid4().hex[:16]
    ts = now or utc_now_iso()
    record = {
        "outreach_id": outreach_id,
        "contact_uid": str(recipient.get("contact_uid") or "").strip(),
        "identity_key": recipient.get("identity_key"),
        "target_type": recipient.get("target_type") or "station",
        "recipient_name": recipient.get("name"),
        "recipient_role": recipient.get("role"),
        "organization": recipient.get("organization"),
        "email": stored_email,
        "source_url": recipient.get("source_url"),
        "outreach_class": outreach_class,
        "submission_url": submission_url or None,
        "track_id": (payload.get("track") or {}).get("track_id"),
        "track": payload.get("track"),
        "context": payload.get("context"),
        "subject": str(payload.get("subject") or ""),
        "message": str(payload.get("message") or ""),
        "from_email": str(payload.get("from") or "").strip() or None,
        "sharing": payload.get("sharing"),
        "status": DeliveryStatus.READY.value,
        "provider": provider.name,
        "owner_user_id": owner_user_id,
        "created_at": ts,
        "updated_at": ts,
    }
    repository.save_outreach(record)
    return get_outreach(repository, outreach_id)


def get_outreach(repository, outreach_id: str,
                 owner_user_id: str | None = None) -> dict | None:
    row = repository.get_outreach(outreach_id, owner_user_id=owner_user_id)
    if row is None:
        return None
    attempts = repository.get_outreach_attempts(outreach_id)
    return _oom_payload(row, attempts)


def list_outreach(repository, *, limit=50, offset=0,
                  status: str | None = None,
                  exclude_dev: bool = False,
                  owner_user_id: str | None = None) -> tuple[list, int]:
    if status is not None and status not in OUTREACH_STATUSES:
        raise ValueError(
            "'status' must be one of: " + ", ".join(OUTREACH_STATUSES))
    rows = repository.list_outreach(limit=limit, offset=offset,
                                    status=status, exclude_dev=exclude_dev,
                                    owner_user_id=owner_user_id)
    if exclude_dev:
        rows, total, dev_excluded = rows
        rows = [get_outreach(repository, r["outreach_id"],
                             owner_user_id=owner_user_id) for r in rows]
        return rows, total, dev_excluded
    rows, total = rows
    return [get_outreach(repository, r["outreach_id"],
                         owner_user_id=owner_user_id)
            for r in rows], total


def record_outreach_event(repository, outreach_id: str, *, event: str,
                          provider: EmailProvider = None,
                          meta: dict = None, now: str = None) -> dict:
    """Append a traceable attempt and transition status (recorded only).

    ``event`` is one of: opened_in_email | sent | responded | follow_up |
    failed | closed. This function does not send; it records what the caller
    reports. ``opened_in_email`` records a mail-client handoff in the ledger
    while keeping the record's status ``ready``.
    """
    row = repository.get_outreach(outreach_id)
    if row is None:
        raise LookupError(f"unknown outreach {outreach_id!r}")
    if event not in OUTREACH_EVENTS:
        raise ValueError(f"invalid event {event!r}")

    provider = provider or provider_for(row["provider"])
    ts = now or utc_now_iso()
    attempt = {
        "outreach_id": outreach_id,
        "event": event,
        "provider": provider.name,
        "at": ts,
        "meta": meta or {},
    }
    destination = "ready" if event == "opened_in_email" else event
    repository.append_outreach_attempt(outreach_id, attempt)
    repository.set_outreach_status(outreach_id, destination, ts)
    return get_outreach(repository, outreach_id)


def provider_for(name: str):
    from outreach.providers import provider_for as _pf
    return _pf(name)
