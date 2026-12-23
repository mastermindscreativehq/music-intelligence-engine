"""API response contracts (Phase 4).

Explicit, stable response shapes for the radio-intelligence API. The
contract's job is to expose stored intelligence honestly:

- FACTS stay fact-shaped: values that carry provenance in storage keep it
  in responses (email/phone Fact dicts, submission URL/instructions facts).
- INFERENCES stay labeled: the submission methods bundle keeps
  ``"kind": "inference"`` and its reasons; nothing is re-labeled.
- UNKNOWN stays unknown: absent evidence is null, and each intelligence
  response includes an explicit ``epistemology`` section listing which
  documented fields are currently unknown.

No internal implementation details (SQL, file paths, env config) and no
credentials are ever included.
"""

from __future__ import annotations

from backend import outreach_intel
from database.service import OVERRIDABLE_FIELDS, _OPERATOR_OVERRIDES_KEY
from discovery.radio.contract import derive_location_status

from djs.service import DJ_CHANNEL_ROUTE_CLASS, DJ_CHANNEL_ROUTE_LABEL

# Fields documented as meaningful-but-maybe-absent on a station. When the
# stored value is None they are reported in epistemology.unknown_fields —
# except country/state_or_region once locality (city/market) is established.
STATION_OPTIONAL_FIELDS = (
    "website", "domain", "country", "state_or_region", "city",
    "market_area", "language", "description", "last_verified_at",
)
CONTACT_OPTIONAL_FIELDS = ("name", "email", "phone", "source_url",
                           "verified_at")

STATION_SUMMARY_FIELDS = (
    "identity_key", "identity_kind", "name", "organization_type", "website",
    "domain", "country", "state_or_region", "city", "market_area",
    "station_type", "confidence_score", "status", "genres", "formats",
    "discovered_at", "last_observed_at",
)

# Fields an operator edit endpoint must refuse outright, even though a caller
# would never plausibly send them as an override. Listed so the 400 message can
# name them, and so a future field addition cannot quietly become editable.
OVERRIDE_FORBIDDEN_FIELDS = frozenset((
    "identity_key", "identity_kind", "raw_metadata", "exclusion",
    "qualification", "confidence_score", "confidence_reasons",
    "classification_evidence", "discovered_at", "last_observed_at",
    "last_verified_at", "first_stored_at", "last_stored_at", "status",
    "source_urls", "social_urls", "domain", "language", "description",
    "location_status", "research_status", "organization_type",
))


def validate_override_payload(payload: object) -> tuple[dict, str | None]:
    """Validate a station override edit body.

    Returns ``(overrides, None)`` when every key is an overridable station
    field, otherwise ``({}, message)`` describing the rejection. The allowed
    set is imported from ``database.service.OVERRIDABLE_FIELDS`` so this
    endpoint can never drift from what the storage layer will actually accept.

    Semantics of the accepted body:

    * key absent  -> leave that field's existing override untouched
    * key = value -> create or update the override
    * key = null  -> clear the override and restore the previous value

    ``mode`` is deliberately NOT client-settable: list overrides always use
    the storage layer's replace semantics, and a union mode has no caller.

    Unknown or forbidden keys are REJECTED rather than ignored. The storage
    layer drops them silently, so without this check a typo would return 200
    having changed nothing.
    """
    if not isinstance(payload, dict):
        return {}, "body must be a JSON object"
    if not payload:
        return {}, "body must contain at least one field to change"
    unknown = sorted(key for key in payload
                     if key not in OVERRIDABLE_FIELDS)
    if unknown:
        forbidden = [key for key in unknown
                     if key in OVERRIDE_FORBIDDEN_FIELDS]
        detail = ""
        if forbidden:
            detail = (f" {', '.join(forbidden)} may never be edited by an "
                      f"operator.")
        return {}, (f"unknown or non-editable field(s): "
                   f"{', '.join(unknown)}.{detail} editable fields are: "
                   f"{', '.join(sorted(OVERRIDABLE_FIELDS))}.")
    overrides = {}
    for field, value in payload.items():
        if value is None:
            overrides[field] = None
        elif field in ("genres", "formats"):
            if not isinstance(value, list) or not all(
                    isinstance(item, str) for item in value):
                return {}, f"'{field}' must be a list of strings"
            overrides[field] = list(value)
        elif isinstance(value, dict):
            # set_station_overrides also accepts a per-field dict carrying
            # 'mode'/'actor'; 'mode' is not client-settable here.
            return {}, (f"'{field}' must be a plain value, not an object; "
                        f"override metadata is set by the server")
        elif not isinstance(value, str):
            return {}, f"'{field}' must be a string or null"
        else:
            stripped = value.strip()
            if not stripped:
                return {}, f"'{field}' must not be empty; use null to clear it"
            overrides[field] = stripped
    return overrides, None


def station_summary(row: dict) -> dict:
    """Compact projection for list responses."""
    summary = {key: row.get(key) for key in STATION_SUMMARY_FIELDS}
    summary["location_status"] = derive_location_status(
        row.get("country"), row.get("state_or_region"),
        row.get("city"), row.get("market_area"),
        row.get("last_verified_at"))
    summary["research_status"] = derive_station_research_status(row)
    summary["verification_status"] = derive_verification_status(row)
    summary["exceptional_release"] = _exceptional_release_active(row)
    summary["links"] = {
        "self": f"/api/v1/stations/{row['identity_key']}",
        "intelligence": f"/api/v1/stations/{row['identity_key']}/intelligence",
        "contacts": f"/api/v1/stations/{row['identity_key']}/contacts",
    }
    return summary


def _exceptional_release_active(row: dict) -> bool:
    meta = row.get("raw_metadata")
    marker = meta.get("exceptional_release") if isinstance(meta, dict) else None
    return bool(isinstance(marker, dict) and marker.get("active"))


def derive_verification_status(row: dict) -> str:
    """Station identity claim status from the stored assessment.

    ``VERIFIED`` / ``FOUND_UNVERIFIED`` / ``NEEDS_REVIEW`` / ``REJECTED``, or
    ``NOT_ASSESSED`` before the assessment stage has run for this record.
    """
    status = row.get("assessment_status")
    return status if isinstance(status, str) and status else "NOT_ASSESSED"


def derive_station_research_status(row: dict) -> str:
    """Plain-language research status for a station row.

    - ``verified`` — the station passed verification.
    - ``partially_researched`` — some source-backed facts exist, but the
      picture is incomplete (enrichment never erases previously stored facts).
    - ``needs_research`` — public evidence is still to be gathered.

    With ``MIE_RADIO_ASSESSMENT_ENFORCE`` on, ``verified`` requires the
    stored assessment's station-identity claim to be VERIFIED; a confidence
    score can never produce it. In shadow mode (the default until the
    reassessment report has been reviewed) the legacy rule below applies
    unchanged, so no existing badge changes silently.
    """
    has_grounding = bool(row.get("source_urls") or row.get("genres")
                         or row.get("formats") or row.get("description")
                         or row.get("raw_metadata"))
    from discovery.radio.reassess import enforcement_enabled
    if enforcement_enabled():
        if row.get("assessment_status") == "VERIFIED":
            return "verified"
        return "partially_researched" if has_grounding else "needs_research"
    if row.get("status") == "verified" or (
            (row.get("confidence_score") or 0) >= 0.7 and has_grounding):
        return "verified"
    if has_grounding:
        return "partially_researched"
    return "needs_research"


def overridden_fields(row: dict) -> list[str]:
    """Names of the station fields an operator override currently pins.

    Derived from the STORED ``raw_metadata.operator_overrides`` map — never
    from anything a client sent — and only for entries that are still active
    (``cleared_at`` unset with a ``value`` present), matching
    ``database.service._active_override``. Sorted for a stable response.
    """
    meta = row.get("raw_metadata")
    stored = meta.get(_OPERATOR_OVERRIDES_KEY) if isinstance(meta, dict) else None
    if not isinstance(stored, dict):
        return []
    return sorted(
        field for field, entry in stored.items()
        if isinstance(entry, dict)
        and entry.get("cleared_at") is None
        and "value" in entry)


def _public_raw_metadata(meta: object) -> dict:
    """``raw_metadata`` with the operator override map removed.

    The override map is OPERATOR-INTERNAL: it carries the ``actor`` who made
    the correction, the ``previous`` automated value it displaced, and the
    ``set_at``/``cleared_at`` audit timestamps. ``station_detail`` is served
    from an UNAUTHENTICATED endpoint, so publishing that map would leak
    operator identity and an audit trail to anyone.

    Only the field NAMES are published, via the derived ``overridden_fields``
    list, so a consumer can still see that a value is operator-corrected
    without seeing who, from what, or when. Every OTHER stored key -
    ``exclusion``, ``qualification``, ``location_evidence``, and any
    provenance the engine has accumulated - is preserved verbatim.
    """
    if not isinstance(meta, dict):
        return meta
    public = {key: value for key, value in meta.items()
              if key != _OPERATOR_OVERRIDES_KEY}
    # Admin review / exceptional-release markers: publish the fact, never
    # the reviewer's identity or free-text reason (audit log keeps those).
    review = public.get("review")
    if isinstance(review, dict):
        public["review"] = {k: review.get(k) for k in ("decision", "at")}
    marker = public.get("exceptional_release")
    if isinstance(marker, dict):
        public["exceptional_release"] = {
            k: marker.get(k) for k in ("active", "tier", "released_at",
                                       "failed_rules")}
    return public


def station_detail(row: dict) -> dict:
    """Full stored station fields (JSON columns already decoded).

    One exception to "every stored column is part of the contract":
    ``raw_metadata.operator_overrides`` is stripped, because this endpoint is
    unauthenticated and the map holds operator identity and audit history.
    Its effect is reported as the derived ``overridden_fields`` list instead.
    """
    detail = dict(row)   # every stored column is part of the contract
    if "raw_metadata" in detail:
        detail["raw_metadata"] = _public_raw_metadata(detail["raw_metadata"])
    detail["overridden_fields"] = overridden_fields(row)
    detail["location_status"] = derive_location_status(
        row.get("country"), row.get("state_or_region"),
        row.get("city"), row.get("market_area"),
        row.get("last_verified_at"))
    detail["research_status"] = derive_station_research_status(row)
    detail["verification_status"] = derive_verification_status(row)
    detail["exceptional_release"] = _exceptional_release_active(row)
    detail["links"] = {
        "self": f"/api/v1/stations/{row['identity_key']}",
        "intelligence": f"/api/v1/stations/{row['identity_key']}/intelligence",
        "contacts": f"/api/v1/stations/{row['identity_key']}/contacts",
    }
    return detail


# -- Phase 4: DJ projections --------------------------------------------------
#
# Read-path derivation only: storage rows and channel facts are echoed
# verbatim; route labels are derived from the stored channel name so nothing
# is ever guessed. Location is reported honestly (`location_status`) and
# stays "unavailable" when no source-backed location was provided.

DJ_SUMMARY_FIELDS = (
    "dj_id", "name", "stage_name", "role", "program", "station_key",
    "station_name", "platform", "country", "state_or_region", "city",
    "genres", "formats", "discovered_at", "last_observed_at",
)

_SOCIAL_CHANNELS = frozenset(("instagram", "x", "facebook", "youtube"))
_EMAIL_CHANNELS = frozenset(("email", "submission_email"))
_WEBFORM_CHANNELS = frozenset(("submission_page", "contact_page"))


def dj_channel_view(channel: dict) -> dict:
    kind = "email" if channel["channel"] in _EMAIL_CHANNELS \
        else "webform" if channel["channel"] in _WEBFORM_CHANNELS \
        else "social" if channel["channel"] in _SOCIAL_CHANNELS \
        else "website"
    return {
        "channel": channel["channel"],
        "value": channel["value"],
        "source_url": channel["source_url"],
        "verified_at": channel.get("verified_at"),
        "kind": kind,
        "route_class": DJ_CHANNEL_ROUTE_CLASS.get(
            channel["channel"], "other"),
        "route_label": DJ_CHANNEL_ROUTE_LABEL.get(
            channel["channel"], channel["channel"]),
    }


def derive_dj_classification_status(row: dict) -> str:
    """Plain-language DJ status derived from stored classification evidence.

    - ``verified`` — the discovery gate classified this profile with positive
      DJ evidence (personal/agency/radio/profile page).
    - ``needs_verification`` — no verified classification evidence yet
      (operator-entered or legacy record).
    - ``not_qualified`` — evidence shows this is NOT a DJ profile (reserved
      for reviewed outliers; ingest-time rejects are never stored).
    """
    verification = row.get("verification")
    classification = (verification or {}).get("classification") \
        if isinstance(verification, dict) else None
    if isinstance(classification, dict):
        verdict = classification.get("verdict")
        if verdict == "qualified":
            return "verified"
        if verdict == "rejected":
            return "not_qualified"
    return "needs_verification"


def dj_summary(row: dict) -> dict:
    """Compact projection for list responses."""
    summary = {key: row.get(key) for key in DJ_SUMMARY_FIELDS}
    summary["location_status"] = derive_location_status(
        row.get("country"), row.get("state_or_region"),
        row.get("city"), None, None)
    summary["has_contact"] = bool(row.get("has_contact"))
    summary["classification_status"] = derive_dj_classification_status(row)
    summary["links"] = {"self": f"/api/v1/djs/{row['dj_id']}"}
    return summary


def dj_detail(row: dict, channels: list[dict] | None = None,
              outreach: list[dict] | None = None) -> dict:
    """Full DJ view: identity, source-backed channels, outreach history."""
    detail = dict(row)   # every stored column is part of the contract
    detail["location_status"] = derive_location_status(
        row.get("country"), row.get("state_or_region"),
        row.get("city"), None, None)
    verification = row.get("verification") if isinstance(
        row.get("verification"), dict) else {}
    detail["classification"] = verification.get("classification")
    detail["classification_status"] = derive_dj_classification_status(row)
    detail["location_status"] = derive_location_status(
        row.get("country"), row.get("state_or_region"),
        row.get("city"), None, None)
    channel_views = [dj_channel_view(c) for c in (channels or [])]
    detail["channels"] = channel_views
    detail["submission_routes"] = [
        c for c in channel_views
        if c["channel"] in ("submission_email", "submission_page",
                            "contact_page")]
    detail["has_email"] = any(
        c["channel"] in _EMAIL_CHANNELS for c in channel_views)
    detail["has_submission_route"] = bool(detail["submission_routes"])
    detail["social_channels"] = [
        c for c in channel_views if c["kind"] == "social"]
    detail["outreach"] = outreach or []
    detail["links"] = {"self": f"/api/v1/djs/{row['dj_id']}"}
    return detail


def _unknown_fields(station: dict, emails: list[dict],
                    contacts: list[dict],
                    submission: dict | None) -> list[str]:
    unknown = []
    # Locality evidence (city/market) establishes geography; a merely
    # coarser-grained null (country/region) is then not "unknown".
    locality_known = bool(station.get("city") or station.get("market_area"))
    for field in STATION_OPTIONAL_FIELDS:
        if station.get(field) is not None:
            continue
        if field in ("country", "state_or_region") and locality_known:
            continue
        unknown.append(field)
    if not station.get("station_type") or \
            station.get("station_type") == "unknown":
        unknown.append("station_type")
    if not emails:
        unknown.append("emails")
    if not contacts:
        unknown.append("contacts")
    if submission is None:
        unknown.append("submission")
    elif submission.get("submission_email") is None:
        unknown.append("submission.submission_email")
    return sorted(unknown)


def _fact_count(station: dict, emails: list[dict], phones: list[dict],
                contacts: list[dict]) -> int:
    count = len(emails) + len(phones) + len(contacts)
    if station.get("source_urls"):
        count += 1   # source-url set is provenance-backed
    return count


def _raw_useful_pages(station: dict) -> list[dict]:
    return [
        p for p in (station.get("raw_metadata") or {}).get("useful_pages") or []
        if isinstance(p, dict)
    ]


def intelligence_payload(station: dict, emails: list[dict],
                         phones: list[dict], contacts: list[dict],
                         submission: dict | None,
                         fetches: list[dict] | None = None) -> dict:
    """Full intelligence view with an explicit FACT/INFERENCE/UNKNOWN map."""
    contacts = with_contact_claims(station, contacts)
    inferred: list[str] = []
    if submission and isinstance(submission.get("methods"), dict) \
            and submission["methods"].get("methods"):
        inferred.append("submission.methods")
    useful_pages = [_useful_page_view(p) for p in _raw_useful_pages(station)]
    submission_status, submission_status_reason, best_action = \
        submission_status_and_best_action(
            useful_pages, submission, contacts,
            investigated=bool(fetches or useful_pages))
    level, level_reason = outreach_intel.station_intelligence_level(
        station, _raw_useful_pages(station), submission, contacts)
    recommendation = outreach_intel.primary_recommendation(
        station, _raw_useful_pages(station), submission, contacts)
    routes = outreach_intel.build_outreach_routes(
        _raw_useful_pages(station), submission, contacts)
    contact_views = [dict(c) for c in contacts]
    _annotate_contact_routes(contact_views, routes)
    payload = {
        "station": station_detail(station),
        "intelligence_level": level,
        "intelligence_level_reason": level_reason,
        "emails": [dict(fact) for fact in emails],      # Fact dicts verbatim
        "phone_numbers": [dict(fact) for fact in phones],
        "contacts": contact_views,
        "submission": dict(submission) if submission else None,
        "submission_status": submission_status,
        "submission_status_reason": submission_status_reason,
        "best_action": best_action,
        "outreach_routes": routes,
        "outreach_recommendation": recommendation,
        "fetches": [dict(f) for f in (fetches or [])],
        "useful_pages": useful_pages,
        "epistemology": {
            "facts_count": _fact_count(station, emails, phones, contacts),
            "inferred_fields": inferred,
            "unknown_fields": _unknown_fields(station, emails, contacts,
                                              submission),
            "notes": [
                "Facts carry source/method/timestamp provenance.",
                "Inferences keep their 'kind': 'inference' label and "
                "reasons; storage never promotes them to facts.",
                "Unknown means no evidence was observed — never a guess.",
            ],
        },
    }
    return payload


def contacts_payload(station: dict, contacts: list[dict],
                     submission: dict | None) -> dict:
    contacts = with_contact_claims(station, contacts)
    raw_pages = _raw_useful_pages(station)
    useful_pages = [_useful_page_view(p) for p in raw_pages]
    submission_status, submission_status_reason, best_action = \
        submission_status_and_best_action(
            useful_pages, submission, contacts, investigated=bool(useful_pages))
    level, level_reason = outreach_intel.station_intelligence_level(
        station, raw_pages, submission, contacts)
    recommendation = outreach_intel.primary_recommendation(
        station, raw_pages, submission, contacts)
    routes = outreach_intel.build_outreach_routes(
        raw_pages, submission, contacts)
    contact_views = _contact_views(contacts)
    _annotate_contact_routes(contact_views, routes)
    payload = {
        "station_identity_key": station["identity_key"],
        "station_name": station["name"],
        "intelligence_level": level,
        "intelligence_level_reason": level_reason,
        "contacts": contact_views,
        "submission": dict(submission) if submission else None,
        "submission_status": submission_status,
        "submission_status_reason": submission_status_reason,
        "best_action": best_action,
        "outreach_routes": routes,
        "outreach_recommendation": recommendation,
        "preferred_submission_contacts": [
            {"contact_uid": c["contact_uid"], "role": c.get("role"),
             "email": c.get("email")}
            for c in contacts if c.get("preferred_for_submissions")
        ],
    }
    return payload


# -- Contact observation views (Contact Intelligence, Phase 9) ----------------
#
# Read-path derivation only: storage rows are never rewritten. Each contact
# is annotated with the method it was observed through, its raw and
# normalized value, and a strictly presence-derived identity state so the
# console can distinguish an anonymous observed value (e.g. a bare station
# phone number) from an attributed person or role-based contact without
# ever inventing names or roles.

_UNATTRIBUTED = "unattributed_observation"


def _normalized_phone(raw: str) -> str:
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return f"+1{digits}" if len(digits) == 10 else raw


def _contact_method(contact: dict) -> str | None:
    if contact.get("email"):
        return "email"
    if contact.get("phone"):
        return "phone"
    return None


def _identity_state(contact: dict) -> str:
    """Presence-derived only: no inference about who the contact is."""
    if str(contact.get("name") or "").strip():
        return "named"
    role = str(contact.get("role") or "").strip().lower()
    if role and role != "unknown":
        return "role_based"
    return _UNATTRIBUTED


def _annotate_contact(contact: dict) -> dict:
    view = dict(contact)
    method = _contact_method(contact)
    view["method"] = method
    if method == "email":
        raw = str(contact["email"])
        view["value_raw"] = raw
        view["value_normalized"] = raw.strip().lower()
    elif method == "phone":
        raw = str(contact["phone"])
        view["value_raw"] = raw
        view["value_normalized"] = _normalized_phone(raw)
    else:
        view["value_raw"] = None
        view["value_normalized"] = None
    view["identity_state"] = _identity_state(contact)
    view["observations"] = 1
    view["evidence_state"] = _contact_evidence_state(contact)
    view["role_reason"] = _contact_role_reason(contact)
    view["sources"] = _distinct_sources(contact)
    view["route_class"] = outreach_intel.contact_route_class(contact.get("role"))
    return view


def _merge_unattributed(views: list[dict]) -> list[dict]:
    """Collapse repeat observations of the same anonymous value.

    Applies ONLY to identity_state == unattributed_observation entries that
    share method + normalized value. Evidence is never dropped: provenance
    lists are unioned in first-seen order and ``observations`` records how
    many stored rows agree.
    """
    merged_by_key: dict[tuple[str, str], dict] = {}
    seen_by_key: dict[tuple[str, str], set] = {}
    output: list[dict] = []
    for view in views:
        if view.get("identity_state") != _UNATTRIBUTED \
                or view.get("method") is None:
            output.append(view)
            continue
        key = (view["method"], view["value_normalized"])
        existing = merged_by_key.get(key)
        if existing is None:
            merged_view = dict(view)
            merged_view["observations"] = 1
            seen = {
                _prov_token(prov)
                for prov in merged_view.get("provenance") or []}
            merged_by_key[key] = merged_view
            seen_by_key[key] = seen
            output.append(merged_view)
            continue
        existing["observations"] = existing.get("observations", 1) + 1
        for prov in view.get("provenance") or []:
            token = _prov_token(prov)
            if token not in seen_by_key[key]:
                seen_by_key[key].add(token)
                existing.setdefault("provenance", []).append(prov)
        if not existing.get("source_url") and view.get("source_url"):
            existing["source_url"] = view["source_url"]
    return output


def _prov_token(prov: object) -> str:
    if not isinstance(prov, dict):
        return repr(prov)
    return "\x1f".join((
        str(prov.get("value") or ""),
        str(prov.get("source_url") or ""),
        str(prov.get("method") or ""),
    ))


def _contact_views(contacts: list[dict]) -> list[dict]:
    return _merge_unattributed(
        [_annotate_contact(c) for c in contacts])


def _annotate_contact_routes(views: list[dict],
                             station_routes: list[dict]) -> None:
    """Attach per-contact reachability (read-path only, in place on copies).

    A contact and its routes stay separate concepts: ``relevance`` is the
    person's role weight, ``outreach_routes`` is every way to actually reach
    them (their own channel first, then verified station routes), and
    ``best_outreach_route`` is the single recommended one. ``can_add_to_campaign``
    is true exactly when a sendable route (verified email or http(s) station
    route) exists — a route-less person stays honest and markable, never
    falsely "reachable".
    """
    for view in views:
        view["relevance"] = outreach_intel.contact_relevance(view)
        view["outreach_routes"] = outreach_intel.contact_outreach_routes(
            view, station_routes)
        best = outreach_intel.best_contact_outreach_route(
            view, station_routes)
        view["best_outreach_route"] = best
        view["can_add_to_campaign"] = bool(
            best and best.get("value")
            and best.get("verification_state") in (outreach_intel.VERIFIED,
                                                   outreach_intel.ACTIONABLE))


# -- Evidence-state model (Phase 10 repairs) -------------------------------
#
# Read-path derivation ONLY: storage rows are never rewritten. Every artifact
# the console shows carries an explicit evidence state so it can be presented
# honestly instead of "verified or empty":
#
#   VERIFIED         a concrete observable was recorded (page reachable,
#                    email observed on an official page)
#   EVIDENCE-BACKED  a concrete channel is on record (phone), but not the
#                    strongest channel; or discovery combined with a
#                    submission-relevant page
#   DISCOVERED       the artifact exists in evidence but is unconfirmed
#                    (page found, reachability not verified; contact with no
#                    outreach channel)
#   UNKNOWN          nothing was observed (dedicated field absent)

def _useful_page_view(page: dict) -> dict:
    view = dict(page)
    reachable = page.get("reachable")
    view["evidence_state"] = "VERIFIED" if reachable is True else "DISCOVERED"
    if reachable is True:
        view["evidence_note"] = "verified reachable"
    elif reachable is None:
        view["evidence_note"] = "discovered link; reachability not yet confirmed"
    else:
        view["evidence_note"] = "discovered link; currently unreachable"
    semantics = outreach_intel.PAGE_ROUTE_SEMANTICS.get(
        page.get("category"), outreach_intel.PAGE_ROUTE_SEMANTICS["other"])
    view["kind"] = semantics["kind"]
    view["route_class"] = semantics["class"]
    view["why"] = semantics["why"]
    view["actionability"] = semantics["actionability"]
    view["next_step"] = semantics["next_step"]
    return view


def with_contact_claims(station: dict, contacts: list[dict]) -> list[dict]:
    """Copies of ``contacts`` carrying their stored assessment claim status.

    Adds ``verification_status`` / ``verification_stale`` /
    ``verification_reasons`` (or ``NOT_ASSESSED``). Evidence-only: nothing
    here changes a status, it only reports what the assessment recorded.
    """
    assessment = station.get("intelligence_assessment")
    claims = []
    if isinstance(assessment, dict):
        claims = (assessment.get("claims") or {}).get("contacts") or []
    by_uid = {c.get("contact_uid"): c for c in claims
              if isinstance(c, dict) and c.get("contact_uid")}
    by_value = {str(c.get("value") or "").lower(): c for c in claims
                if isinstance(c, dict) and c.get("value")}
    out = []
    for contact in contacts or []:
        view = dict(contact)
        claim = by_uid.get(contact.get("contact_uid")) or by_value.get(
            str(contact.get("email") or contact.get("phone") or "").lower())
        if claim is None:
            view["verification_status"] = "NOT_ASSESSED"
            view["verification_stale"] = False
            view["verification_reasons"] = []
        else:
            view["verification_status"] = claim.get("status")
            view["verification_stale"] = bool(claim.get("stale"))
            view["verification_reasons"] = list(claim.get("reasons") or [])
        out.append(view)
    return out


def _contact_evidence_state(contact: dict) -> str:
    from discovery.radio.reassess import enforcement_enabled
    if enforcement_enabled():
        if contact.get("verification_status") == "VERIFIED" \
                and not contact.get("verification_stale"):
            return "VERIFIED"
        return "EVIDENCE-BACKED" if (contact.get("email")
                                     or contact.get("phone")) else "DISCOVERED"
    if contact.get("email"):
        return "VERIFIED"
    if contact.get("phone"):
        return "EVIDENCE-BACKED"
    return "DISCOVERED"


def _contact_role_reason(contact: dict) -> str:
    role = str(contact.get("role") or "").strip()
    if role and role != "unknown":
        return f"{role.replace('_', ' ')} - role label on station website"
    if str(contact.get("name") or "").strip():
        return "named contact from station website"
    return "observed contact from station website"


def _distinct_sources(contact: dict) -> list[str]:
    urls: list[str] = []
    for candidate in [contact.get("source_url")] + [
            p.get("source_url") for p in (contact.get("provenance") or [])
            if isinstance(p, dict)]:
        if isinstance(candidate, str) and candidate and candidate not in urls:
            urls.append(candidate)
    return urls


_SUBMISSION_STATUS_DIRECT = "DIRECT_SUBMISSION"
_SUBMISSION_STATUS_CONTACT = "CONTACT_FOR_SUBMISSION"
_SUBMISSION_STATUS_SHOW = "SHOW_SPECIFIC_OPPORTUNITY"
_SUBMISSION_STATUS_NONE = "NO_PUBLIC_SUBMISSION_ROUTE_FOUND"
_SUBMISSION_STATUS_UNKNOWN = "UNKNOWN"

_DECISION_ROLE_ORDER = {
    "music_director": 0,
    "program_director": 1,
    "music_programmer": 2,
    "music_submission": 3,
    "programming": 4,
    "music_scheduler": 5,
    "music_coordinator": 6,
}
_DECISION_ROLE_SET = frozenset(_DECISION_ROLE_ORDER)


def _submission_page_from(useful_pages: list[dict]) -> dict | None:
    candidates = [
        p for p in useful_pages or []
        if p.get("category") in ("send_music", "submission_guidelines")]
    if not candidates:
        return None
    candidates.sort(key=lambda p: (0 if p.get("reachable") is True else 1,
                                   p.get("url") or ""))
    return candidates[0]


def _best_contact_action(contacts: list[dict]) -> dict | None:
    decision = [
        c for c in contacts or []
        if c.get("role") in _DECISION_ROLE_SET
        and (c.get("email") or c.get("phone"))]
    if not decision:
        return None
    decision.sort(key=lambda c: (_DECISION_ROLE_ORDER.get(c.get("role"), 99),
                                 c.get("role") or ""))
    top = decision[0]
    role = str(top.get("role") or "").strip()
    if top.get("email"):
        label = ("Contact music director" if role == "music_director"
                 else "Contact program director"
                 if role == "program_director"
                 else "Contact music department")
        return {"url": f"mailto:{top['email']}",
                "label": label, "detail": top["email"]}
    if top.get("phone"):
        label = ("Call music director"
                 if role == "music_director"
                 else "Call music department")
        return {"url": None, "label": label, "detail": top["phone"]}
    return None


def submission_status_and_best_action(
    useful_pages: list[dict],
    submission: dict | None,
    contacts: list[dict],
    investigated: bool,
) -> tuple[str, str, dict]:
    """Derive the station's submission intelligence state and one best action.

    Returns ``(status, reason, best_action)``. ``best_action`` is a single
    clear next step; ``kind`` is one of submit|contact|browse|none. Nothing is
    ever fabricated: URLs come from stored facts / exact discovered pages.
    """
    submission_url = None
    if submission and isinstance(submission.get("submission_url"), dict):
        value = (submission["submission_url"] or {}).get("value")
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            submission_url = value
    submission_email = submission.get("submission_email") if submission else None
    sub_page = _submission_page_from(useful_pages)

    if submission_url or sub_page or submission_email:
        if submission_url:
            url, label, detail = submission_url, "official submission page", ""
            reason = "dedicated submission URL recorded on the station site"
        elif sub_page:
            url, label, detail = sub_page["url"], \
                sub_page.get("label") or "submission page", ""
            # The dedicated submission page is stronger evidence than an
            # inferred generic email: its anchor text was explicitly about
            # music submissions.
            reason = "station submission page discovered on the station site"
        else:
            url, label, detail = f"mailto:{submission_email}", \
                "submission email", submission_email
            reason = f"submission email on the station site ({submission_email})"
        action = {"kind": "submit", "label": "Send music",
                  "url": url, "detail": detail}
        return _SUBMISSION_STATUS_DIRECT, reason, action

    contact_action = _best_contact_action(contacts)
    contact_page = next(
        (p for p in useful_pages or [] if p.get("category") == "contact"), None)
    if contact_action or contact_page:
        if contact_action:
            action = {"kind": "contact", "url": contact_action["url"],
                      "label": contact_action["label"],
                      "detail": contact_action["detail"],
                      "reason": "music decision-maker contact on the station site"}
            reason = (f"{contact_action['label']} "
                      f"({contact_action['detail']}) on the station site")
        else:
            action = {"kind": "browse", "label": "Contact station",
                      "url": contact_page["url"],
                      "detail": contact_page.get("label") or "",
                      "reason": "station contact page discovered on the station site"}
            reason = "station contact page found - reach out for music submissions"
        return _SUBMISSION_STATUS_CONTACT, reason, action

    opportunity_page = next(
        (p for p in useful_pages or []
         if p.get("category") in ("dj_directory", "programming")), None)
    if opportunity_page:
        action = {"kind": "browse", "label": "Browse station DJs & programming",
                  "url": opportunity_page["url"],
                  "detail": opportunity_page.get("label") or "",
                  "reason": "station DJ/programming pages found — show-specific outreach"}
        return _SUBMISSION_STATUS_SHOW, \
            "station DJ/programming pages found (show-specific opportunity)", \
            action

    if investigated:
        action = {"kind": "none", "label": "No public submission route found",
                  "url": None, "detail": "",
                  "reason": "station site investigated; no public submission "
                            "or music-contact route surfaced"}
        return _SUBMISSION_STATUS_NONE, \
            "investigated the station site and found no public route", action

    action = {"kind": "none", "label": "Submission route not yet investigated",
              "url": None, "detail": "",
              "reason": "no pages or facts recorded for this station yet"}
    return _SUBMISSION_STATUS_UNKNOWN, \
        "station has not been investigated yet", action


# -- Phase 8: submission assets + link accessibility --------------------------
#
# Contract rule (approved boundary correction): asset responses carry the
# opaque track_id and business metadata ONLY — never storage locations.

TRACK_FIELDS = (
    "track_id", "sha256", "original_filename", "size_bytes", "content_type",
    "status", "reject_reason", "notes", "title", "artist_name", "genre",
    "listen_url", "song_story", "created_at", "updated_at",
    # NOTE: owner_user_id is deliberately NOT part of the public projection —
    # it is an internal authorization field (see database.*_store save_track).
)


def track_projection(row: dict) -> dict:
    projection = {key: row.get(key) for key in TRACK_FIELDS}
    projection["links"] = {"self": f"/api/v1/tracks/{row['track_id']}"}
    return projection


def tracks_payload(rows: list[dict], total: int, limit: int,
                   offset: int) -> dict:
    return {
        "tracks": [track_projection(r) for r in rows],
        "total": total, "limit": limit, "offset": offset,
    }


def submission_view(identity_key: str, submission: dict | None,
                    last_checks: list[dict] | None = None) -> dict:
    return {
        "identity_key": identity_key,
        "submission": dict(submission) if submission else None,
        "last_checks": [dict(c) for c in (last_checks or [])],
    }


def error_body(code: str, message: str) -> dict:
    return {"ok": False, "data": None,
            "error": {"code": code, "message": message}}


def success_body(data) -> dict:
    return {"ok": True, "data": data, "error": None}
