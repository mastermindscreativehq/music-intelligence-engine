"""Industry-target list filters shared by the SQLite and PostgreSQL stores.

One builder, two placeholders: both backends produce the same WHERE clause,
so a filter can never work on one database and be ignored on the other.
"""
from __future__ import annotations

# Channels that are an actual way to reach a target (not just a profile link).
CONTACT_CHANNELS = ("email", "submission_email", "submission_page", "contact_page")


def _like(value) -> str:
    return "%" + str(value).strip().lower() + "%"


def industry_target_clauses(ph: str, *, q=None, genre=None, platform=None,
                            state_or_region=None, has_contact=None):
    """``(clauses, params)`` for the optional industry-target filters."""
    clauses: list[str] = []
    params: list[object] = []
    if q and str(q).strip():
        clauses.append(
            f"(LOWER(COALESCE(name, '')) LIKE {ph} "
            f"OR LOWER(COALESCE(organization, '')) LIKE {ph} "
            f"OR LOWER(COALESCE(role, '')) LIKE {ph})")
        params += [_like(q)] * 3
    if genre and str(genre).strip():
        clauses.append(f"LOWER(COALESCE(CAST(genres AS TEXT), '')) LIKE {ph}")
        params.append(_like(genre))
    if platform and str(platform).strip():
        clauses.append(f"LOWER(COALESCE(platform, '')) LIKE {ph}")
        params.append(_like(platform))
    if state_or_region and str(state_or_region).strip():
        clauses.append(
            f"(LOWER(COALESCE(state_or_region, '')) LIKE {ph} "
            f"OR LOWER(COALESCE(city, '')) LIKE {ph})")
        params += [_like(state_or_region)] * 2
    if has_contact is not None:
        marks = ", ".join([ph] * len(CONTACT_CHANNELS))
        exists = (
            "EXISTS (SELECT 1 FROM industry_target_channels c "
            "WHERE c.target_id = industry_targets.target_id "
            f"AND c.channel IN ({marks}))")
        clauses.append(exists if has_contact else f"NOT {exists}")
        params += list(CONTACT_CHANNELS)
    return clauses, params
