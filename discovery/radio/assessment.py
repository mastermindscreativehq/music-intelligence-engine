"""Radio station intelligence assessment (verification, scoring, eligibility).

Stage separation
----------------
discovery -> enrichment -> **assessment** -> release eligibility.

This module is the assessment stage. It is a PURE function of a stored
station record (plus its emails, contacts, submission payload and fetch log)
and the current time: no IO, no network, no writes. Callers persist the
result into the assessment columns only; no fact is ever rewritten here.

Claim statuses (per claim, never per record)
--------------------------------------------
- ``VERIFIED``          evidence supports this specific claim
- ``FOUND_UNVERIFIED``  a value was observed but the evidence is insufficient
- ``NEEDS_REVIEW``      evidence is incomplete, conflicting or outdated
- ``REJECTED``          the value is invalid, irrelevant or not a station
- ``NOT_FOUND``         no candidate value was observed at all (absence is
                        reported, never filled in)

Admin decisions never change a claim status: an approval is recorded next to
the assessment, and only evidence can make a claim VERIFIED.

Every claim carries ``value``, ``sources`` (URLs), ``method``,
``observed_at``, ``status``, ``stale`` and ``reasons``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from crawler.urls import canonical_domain

ASSESSMENT_VERSION = 1

VERIFIED = "VERIFIED"
FOUND_UNVERIFIED = "FOUND_UNVERIFIED"
NEEDS_REVIEW = "NEEDS_REVIEW"
REJECTED = "REJECTED"
NOT_FOUND = "NOT_FOUND"
STATUSES = (VERIFIED, FOUND_UNVERIFIED, NEEDS_REVIEW, REJECTED, NOT_FOUND)

# Freshness thresholds (days). Older evidence turns the claim NEEDS_REVIEW
# (stale); it is never deleted.
FRESHNESS_DAYS = {
    "station_identity": 180,
    "official_website": 90,
    "broadcast_activity": 90,
    "location": 365,
    "genres_formats": 365,
    "contacts": 180,
    "submission_route": 90,
}

# Score weights (sum 100) and the identity cap.
WEIGHTS = {
    "identity": 25,
    "broadcast_activity": 15,
    "official_website": 10,
    "location": 10,
    "genres_formats": 10,
    "contact": 10,
    "submission_route": 15,
    "freshness": 5,
}
CAP_IDENTITY_FOUND_UNVERIFIED = 55
CAP_IDENTITY_OTHER = 35

_STATUS_POINTS = {VERIFIED: 100, FOUND_UNVERIFIED: 50, NEEDS_REVIEW: 20,
                  REJECTED: 0, NOT_FOUND: 0}

# Roles that make a named contact a music decision-maker for pro_pool.
MUSIC_ROLES = frozenset({"music_director", "program_director", "programming",
                         "music_programmer", "music_submission"})
# Roles whose label (next to an address) identifies what the address is for.
LABELED_ROLES = MUSIC_ROLES | frozenset({"station_manager", "host", "dj",
                                         "producer", "general", "media",
                                         "booking"})

ROUTE_VERIFIED = "verified_music_route"
ROUTE_UNVERIFIED = "music_route_unverified"
ROUTE_GENERAL = "general_contact_only"
ROUTE_NONE = "none"

_SEND_MUSIC_CATEGORIES = frozenset({"send_music", "submission_guidelines"})
_ACTIVITY_PAGE_CATEGORIES = frozenset({"programming", "dj_directory"})
_ACTIVITY_EVIDENCE = frozenset({"listen_air", "schedule",
                                "subpage:listen_air", "subpage:schedule"})
_CORROBORATION_EVIDENCE = frozenset({
    "subpage:callsign", "subpage:frequency", "subpage:broadcast_self",
    "subpage:listen_air", "subpage:schedule"})
_TEXT_LOCATION_METHODS = frozenset({"region_rule", "title_rule",
                                    "region_token_rule", "country_token_rule"})
_FREE_MAIL = frozenset({"gmail.com", "yahoo.com", "hotmail.com",
                        "outlook.com", "aol.com", "icloud.com", "live.com",
                        "protonmail.com", "proton.me", "mail.com",
                        "gmx.com", "yandex.com", "msn.com", "me.com"})


# -- small helpers -------------------------------------------------------------

def _parse_ts(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        try:
            moment = datetime.fromisoformat(text[:10])
        except ValueError:
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _latest(*values) -> str | None:
    best: tuple[datetime, str] | None = None
    for value in values:
        moment = _parse_ts(value)
        if moment is not None and (best is None or moment > best[0]):
            best = (moment, value)
    return best[1] if best else None


def _is_stale(observed_at: str | None, claim: str, now: datetime) -> bool:
    moment = _parse_ts(observed_at)
    if moment is None:
        return True
    return now - moment > timedelta(days=FRESHNESS_DAYS[claim])


def _domain(url: str | None) -> str | None:
    if not url or not isinstance(url, str):
        return None
    try:
        return canonical_domain(url)
    except (ValueError, TypeError):
        return None


def _email_domain(email: str | None) -> str | None:
    if not email or "@" not in str(email):
        return None
    host = str(email).rsplit("@", 1)[1].strip().lower()
    return _domain("https://" + host) if host else None


def _claim(status: str, *, value=None, sources=None, method: str = "",
           observed_at: str | None = None, reasons=None, stale: bool = False,
           **extra) -> dict:
    out = {
        "status": status,
        "value": value,
        "sources": [s for s in dict.fromkeys(sources or []) if s],
        "method": method,
        "observed_at": observed_at,
        "stale": bool(stale),
        "reasons": list(reasons or []),
    }
    out.update(extra)
    return out


def _apply_freshness(claim: dict, name: str, now: datetime) -> dict:
    """VERIFIED / FOUND_UNVERIFIED evidence past its threshold -> NEEDS_REVIEW."""
    if claim["status"] in (VERIFIED, FOUND_UNVERIFIED) and \
            _is_stale(claim.get("observed_at"), name, now):
        claim["stale"] = True
        claim["previous_status"] = claim["status"]
        claim["status"] = NEEDS_REVIEW
        claim["reasons"].append(
            f"evidence older than {FRESHNESS_DAYS[name]} days (or undated); "
            "re-verify")
    return claim


# -- claims --------------------------------------------------------------------

def _qualification(station: dict) -> dict:
    meta = station.get("raw_metadata") or {}
    qual = meta.get("qualification") if isinstance(meta, dict) else None
    return qual if isinstance(qual, dict) else {}


def _useful_pages(station: dict) -> list[dict]:
    meta = station.get("raw_metadata") or {}
    pages = meta.get("useful_pages") if isinstance(meta, dict) else None
    return [p for p in pages or [] if isinstance(p, dict)]


def _site_fetch_state(station: dict, fetches: list[dict]) -> dict:
    """Latest OK fetch and whether every fetch since then failed."""
    domain = _domain(station.get("website"))
    ok_at = None
    ok_urls: list[str] = []
    fail_after_ok = False
    rows = [f for f in fetches or [] if isinstance(f, dict)
            and _domain(f.get("url")) == domain]
    rows.sort(key=lambda f: str(f.get("fetched_at") or ""))
    for fetch in rows:
        if fetch.get("ok") is True:
            ok_at = fetch.get("fetched_at") or ok_at
            ok_urls.append(str(fetch.get("url")))
            fail_after_ok = False
        elif ok_at is not None or not ok_urls:
            fail_after_ok = True
    return {"ok_at": ok_at, "ok_urls": ok_urls,
            "all_recent_failed": bool(rows) and fail_after_ok,
            "fetched": bool(rows)}


def assess_official_website(station: dict, fetches: list[dict],
                            now: datetime) -> dict:
    from discovery.radio.qualify import _host_denied, _platform_host
    website = station.get("website")
    if not website:
        return _claim(NOT_FOUND, reasons=["no website recorded"])
    host = (urlsplit(website).hostname or "").lower()
    if _platform_host(host) or _host_denied(host):
        return _claim(REJECTED, value=website, sources=[website],
                      method="host_rule",
                      reasons=["host is a platform/directory/news/government "
                               "site, not an official station website"])
    qual = _qualification(station)
    state = _site_fetch_state(station, fetches)
    observed = _latest(state["ok_at"],
                       qual.get("evaluated_at") if qual.get("verdict")
                       in ("qualified", "needs_review") else None)
    if state["all_recent_failed"]:
        return _claim(NEEDS_REVIEW, value=website, sources=[website],
                      method="fetch_log", observed_at=observed,
                      reasons=["every fetch since the last success failed; "
                               "site may be down or moved"])
    if observed is None:
        return _claim(FOUND_UNVERIFIED, value=website, sources=[website],
                      method="recorded_url",
                      reasons=["website recorded but never fetched "
                               "successfully by MIE"])
    claim = _claim(VERIFIED, value=website,
                   sources=[website, *state["ok_urls"][:3]],
                   method="fetched_own_domain", observed_at=observed,
                   reasons=["site fetched successfully on its own domain"])
    return _apply_freshness(claim, "official_website", now)


def assess_identity(station: dict, website_claim: dict,
                    now: datetime) -> dict:
    from discovery.radio.readiness import _exclusion, _is_excluded
    if _is_excluded(station):
        exclusion = _exclusion(station)
        return _claim(REJECTED, value=station.get("name"),
                      method="operator_exclusion",
                      observed_at=exclusion.get("applied_at"),
                      reasons=["excluded by an operator after review: "
                               + str(exclusion.get("reason") or "")])
    qual = _qualification(station)
    verdict = qual.get("verdict")
    evidence = [str(e) for e in qual.get("evidence") or []]
    observed = qual.get("evaluated_at")
    sources = [station.get("website")]
    base = dict(value=station.get("name"), sources=sources,
                method="station_site_gate", observed_at=observed,
                evidence=evidence, gate_kind=qual.get("kind"),
                gate_reason=qual.get("reason"))
    if verdict == "rejected":
        return _claim(REJECTED, reasons=[
            "qualification gate rejected the site: "
            + str(qual.get("reason") or qual.get("kind") or "")], **base)
    if verdict != "qualified":
        why = ("site only references a station"
               if qual.get("kind") == "mentions_station"
               else "no verifiable station self-identification"
               if verdict == "needs_review" else "never qualified")
        return _claim(NEEDS_REVIEW, reasons=[why], **base)
    if website_claim["status"] == REJECTED:
        return _claim(REJECTED, reasons=["website is not an official "
                                         "station site"], **base)

    reasons = ["site identifies itself as a station on its own entry page"]
    corroborators: list[str] = []
    corroborators += [e for e in evidence if e in _CORROBORATION_EVIDENCE]
    domain = _domain(station.get("website"))
    for page in _useful_pages(station):
        if page.get("reachable") is True and \
                _domain(page.get("url")) == domain and \
                page.get("category") in ("programming", "about",
                                         "dj_directory", "contact"):
            corroborators.append(f"reachable_page:{page.get('category')}")
            sources.append(page.get("url"))
            break
    same_domain_sources = {u for u in station.get("source_urls") or []
                           if _domain(u) == domain}
    if len(same_domain_sources) >= 2:
        corroborators.append("multiple_own_domain_sources")
    if station.get("social_urls"):
        reasons.append("official social profiles linked from the site "
                       "(supporting only)")
    base["corroboration"] = corroborators
    if not corroborators:
        return _claim(FOUND_UNVERIFIED, reasons=reasons + [
            "self-identification seen on one page only; needs a second "
            "own-domain page to corroborate"], **base)
    if website_claim["status"] != VERIFIED:
        return _claim(FOUND_UNVERIFIED, reasons=reasons + [
            "official website not currently verified"], **base)
    claim = _claim(VERIFIED, reasons=reasons + [
        "corroborated by: " + ", ".join(sorted(set(corroborators)))], **base)
    return _apply_freshness(claim, "station_identity", now)


def assess_activity(station: dict, now: datetime) -> dict:
    qual = _qualification(station)
    evidence = [str(e) for e in qual.get("evidence") or []]
    hits = [e for e in evidence if e in _ACTIVITY_EVIDENCE]
    sources = [station.get("website")] if hits else []
    observed = qual.get("evaluated_at") if hits else None
    domain = _domain(station.get("website"))
    for page in _useful_pages(station):
        if page.get("category") in _ACTIVITY_PAGE_CATEGORIES and \
                page.get("reachable") is True and \
                _domain(page.get("url")) == domain:
            hits.append(f"reachable_page:{page.get('category')}")
            sources.append(page.get("url"))
            observed = _latest(observed, page.get("rechecked_at"),
                               page.get("discovered_at"))
    if hits:
        claim = _claim(VERIFIED, value=sorted(set(hits)), sources=sources,
                       method="on_site_activity_signals",
                       observed_at=observed,
                       reasons=["live stream / now playing / schedule "
                                "evidence on the station's own site"])
        return _apply_freshness(claim, "broadcast_activity", now)
    if "broadcast_self" in evidence or "self_reference" in evidence:
        return _claim(FOUND_UNVERIFIED, value=["broadcast_self"],
                      sources=[station.get("website")],
                      method="self_description",
                      observed_at=qual.get("evaluated_at"),
                      reasons=["the site says it broadcasts, but no stream, "
                               "now-playing or schedule evidence was seen"])
    return _claim(NOT_FOUND, reasons=["no broadcasting-activity evidence"])


def assess_location(station: dict, now: datetime) -> dict:
    meta = station.get("raw_metadata") or {}
    evidence = [e for e in (meta.get("location_evidence") or [])
                if isinstance(e, dict)] if isinstance(meta, dict) else []
    value = {k: station.get(k) for k in ("city", "state_or_region",
                                         "country", "market_area")
             if station.get(k)}
    if not value:
        return _claim(NOT_FOUND, reasons=["no location recorded"])
    usable = [e for e in evidence if e.get("source_type") != "seed_data"
              and e.get("method") != "carry_through"]
    if not usable:
        return _claim(NEEDS_REVIEW, value=value, method="unsupported",
                      reasons=["location recorded without site evidence "
                               "(seed or request data only)"])
    text_ev = [e for e in usable if e.get("method") in _TEXT_LOCATION_METHODS]
    methods = {e.get("method") for e in usable}
    pages = {e.get("source_url") for e in usable if e.get("source_url")}
    observed = _latest(*[e.get("discovered_at") for e in usable],
                       station.get("last_observed_at"))
    sources = sorted(pages)
    # Conflict: the same field asserted with different values.
    by_field: dict[str, set] = {}
    for e in usable:
        by_field.setdefault(e.get("field"), set()).add(
            str(e.get("value")).lower())
    conflicts = [f for f, vals in by_field.items() if len(vals) > 1]
    if conflicts:
        return _claim(NEEDS_REVIEW, value=value, sources=sources,
                      method="conflicting_evidence", observed_at=observed,
                      reasons=["conflicting values for: "
                               + ", ".join(sorted(conflicts))])
    second_signal = len(methods) >= 2 or len(pages) >= 2 or \
        bool(station.get("market_area"))
    if text_ev and second_signal:
        claim = _claim(VERIFIED, value=value, sources=sources,
                       method="+".join(sorted(m for m in methods if m)),
                       observed_at=observed,
                       reasons=["on-site location text agrees with a "
                                "second signal"])
        return _apply_freshness(claim, "location", now)
    claim = _claim(FOUND_UNVERIFIED, value=value, sources=sources,
                   method="+".join(sorted(m for m in methods if m)),
                   observed_at=observed,
                   reasons=["single location signal; needs a second "
                            "agreeing signal"])
    return _apply_freshness(claim, "location", now)


def assess_genres_formats(station: dict, now: datetime) -> dict:
    meta = station.get("raw_metadata") or {}
    genre_sources = meta.get("genre_sources") if isinstance(meta, dict) else None
    format_sources = meta.get("format_sources") if isinstance(meta, dict) else None
    genre_sources = genre_sources if isinstance(genre_sources, dict) else {}
    format_sources = format_sources if isinstance(format_sources, dict) else {}
    genres = list(station.get("genres") or [])
    formats = list(station.get("formats") or [])
    if not genres and not formats:
        return _claim(NOT_FOUND, reasons=["no genres or formats recorded"])
    programming_urls = {p.get("url") for p in _useful_pages(station)
                        if p.get("category") in _ACTIVITY_PAGE_CATEGORIES}
    per_value: dict[str, dict] = {}
    observed_all: list[str] = []
    for kind, values, sources in (("genre", genres, genre_sources),
                                  ("format", formats, format_sources)):
        for value in values:
            pages = [e for e in sources.get(value) or [] if isinstance(e, dict)]
            urls = [e.get("source_url") for e in pages if e.get("source_url")]
            observed = _latest(*[e.get("observed_at") for e in pages])
            if observed:
                observed_all.append(observed)
            on_programming = any(u in programming_urls for u in urls)
            if len(set(urls)) >= 2 or on_programming:
                status = VERIFIED
                why = ("seen on the station's programming page"
                       if on_programming else
                       f"seen on {len(set(urls))} station pages")
            elif urls:
                status = FOUND_UNVERIFIED
                why = "seen on one station page only"
            elif (station.get("genre_evidence") or {}).get(value):
                status = FOUND_UNVERIFIED
                why = "keyword evidence without page provenance (legacy)"
            else:
                status = NEEDS_REVIEW
                why = "recorded without page evidence"
            per_value[f"{kind}:{value}"] = {
                "status": status, "sources": urls, "observed_at": observed,
                "reason": why}
    statuses = [v["status"] for v in per_value.values()]
    if VERIFIED in statuses:
        status = VERIFIED
    elif FOUND_UNVERIFIED in statuses:
        status = FOUND_UNVERIFIED
    else:
        status = NEEDS_REVIEW
    sources = sorted({u for v in per_value.values() for u in v["sources"]})
    claim = _claim(status, value={"genres": genres, "formats": formats},
                   sources=sources, method="per_page_keyword_detection",
                   observed_at=_latest(*observed_all),
                   reasons=[f"{sum(s == VERIFIED for s in statuses)} of "
                            f"{len(statuses)} values verified on station "
                            "pages"],
                   values=per_value)
    if status == NEEDS_REVIEW:
        return claim
    return _apply_freshness(claim, "genres_formats", now)


def _contact_observed(contact: dict, station: dict) -> str | None:
    stamps = []
    for entry in contact.get("provenance") or []:
        if isinstance(entry, dict):
            stamps += [entry.get("discovered_at"), entry.get("observed_at"),
                       entry.get("fetched_at")]
    return _latest(contact.get("verified_at"), *stamps,
                   station.get("last_observed_at"))


def assess_contacts(station: dict, emails: list[dict], contacts: list[dict],
                    now: datetime) -> list[dict]:
    domain = _domain(station.get("website"))
    out: list[dict] = []
    seen_emails: set[str] = set()
    for contact in contacts or []:
        if not isinstance(contact, dict):
            continue
        email = (contact.get("email") or "").strip().lower() or None
        phone = contact.get("phone")
        if not email and not phone:
            continue
        role = contact.get("role") or "unknown"
        source = contact.get("source_url")
        observed = _contact_observed(contact, station)
        reasons: list[str] = []
        status = FOUND_UNVERIFIED
        if email:
            seen_emails.add(email)
            edomain = _email_domain(email)
            if "@" not in email or not edomain:
                status = REJECTED
                reasons.append("malformed email address")
            elif contact.get("verified_at"):
                status = VERIFIED
                reasons.append("corroborated by two independent sources")
            elif edomain == domain and _domain(source) == domain \
                    and role in LABELED_ROLES:
                status = VERIFIED
                reasons.append("own-domain address published on a station "
                               "page next to its role label")
            else:
                if edomain in _FREE_MAIL:
                    reasons.append("free-mail address")
                elif edomain != domain:
                    reasons.append("address is not on the station's domain")
                if _domain(source) != domain:
                    reasons.append("not found on the station's own site")
                if role not in LABELED_ROLES:
                    reasons.append("no role label next to the address")
        else:
            reasons.append("phone only; no email")
        claim = _claim(status, value=email or phone,
                       sources=[source] if source else [],
                       method="page_extraction", observed_at=observed,
                       reasons=reasons, name=contact.get("name"), role=role,
                       contact_uid=contact.get("contact_uid"))
        if status != REJECTED:
            _apply_freshness(claim, "contacts", now)
        out.append(claim)
    # Station-level emails not attached to a contact row.
    for fact in emails or []:
        if not isinstance(fact, dict):
            continue
        email = str(fact.get("value") or "").strip().lower()
        if not email or email in seen_emails:
            continue
        seen_emails.add(email)
        edomain = _email_domain(email)
        source = fact.get("source_url")
        quality = fact.get("quality") if isinstance(fact.get("quality"), dict) else {}
        if quality.get("kind") == "invalid" or not edomain:
            status, reasons = REJECTED, ["invalid email address"]
        elif edomain == domain and _domain(source) == domain:
            status, reasons = FOUND_UNVERIFIED, [
                "own-domain general inbox on a station page; no role label"]
        else:
            status, reasons = FOUND_UNVERIFIED, [
                "address off the station's domain or page"]
        claim = _claim(status, value=email, sources=[source] if source else [],
                       method=str(fact.get("method") or "page_extraction"),
                       observed_at=_latest(fact.get("discovered_at"),
                                           station.get("last_observed_at")),
                       reasons=reasons, name=None, role="general")
        if status != REJECTED:
            _apply_freshness(claim, "contacts", now)
        out.append(claim)
    return out


def assess_submission_route(station: dict, submission: dict | None,
                            contact_claims: list[dict],
                            now: datetime) -> dict:
    domain = _domain(station.get("website"))
    submission = submission or {}
    url_fact = submission.get("submission_url") \
        if isinstance(submission.get("submission_url"), dict) else None
    sub_email = submission.get("submission_email")
    methods = (submission.get("methods") or {}).get("methods") or [] \
        if isinstance(submission.get("methods"), dict) else []
    instructions = submission.get("instructions") \
        if isinstance(submission.get("instructions"), dict) else None
    restrictions = [r for r in submission.get("restrictions") or []
                    if isinstance(r, dict)]
    route_pages = [p for p in _useful_pages(station)
                   if p.get("category") in _SEND_MUSIC_CATEGORIES]
    reachable_own = [p for p in route_pages if p.get("reachable") is True
                     and _domain(p.get("url")) == domain]
    has_channel = bool(sub_email) or "web_form" in methods or "email" in methods
    extra = {
        "submission_email": sub_email,
        "form_detected": "web_form" in methods,
        "instructions": (instructions or {}).get("value"),
        "instructions_source": (instructions or {}).get("source_url"),
        "genre_restrictions": [r for r in restrictions
                               if r.get("restriction") == "genre_restriction"],
        "eligibility": [r for r in restrictions
                        if r.get("restriction") == "eligibility"],
        "restrictions": restrictions,
    }
    if reachable_own and has_channel:
        page = reachable_own[0]
        observed = _latest(page.get("rechecked_at"), page.get("discovered_at"),
                           (url_fact or {}).get("discovered_at"))
        claim = _claim(VERIFIED, value=page.get("url"),
                       sources=[page.get("url"), page.get("source_url"),
                                (instructions or {}).get("source_url")],
                       method="reachable_station_submission_page",
                       observed_at=observed,
                       reasons=["station-domain music-submission page "
                                "fetched successfully, with an email or "
                                "form route"],
                       route_type=ROUTE_VERIFIED, **extra)
        _apply_freshness(claim, "submission_route", now)
        if claim["status"] != VERIFIED:
            claim["route_type"] = ROUTE_UNVERIFIED
        return claim
    if route_pages or url_fact or sub_email:
        value = (url_fact or {}).get("value") or \
            (route_pages[0].get("url") if route_pages else None) or sub_email
        reasons = []
        if not reachable_own:
            reasons.append("submission page not fetched successfully on the "
                           "station's own domain")
        if not has_channel:
            reasons.append("no submission email or form evidenced")
        claim = _claim(FOUND_UNVERIFIED, value=value,
                       sources=[(url_fact or {}).get("source_url")] +
                       [p.get("source_url") for p in route_pages],
                       method="submission_signals",
                       observed_at=_latest(
                           (url_fact or {}).get("discovered_at"),
                           *[p.get("discovered_at") for p in route_pages]),
                       reasons=reasons, route_type=ROUTE_UNVERIFIED, **extra)
        return _apply_freshness(claim, "submission_route", now)
    general = [c for c in contact_claims
               if c["status"] in (VERIFIED, FOUND_UNVERIFIED)]
    contact_page = any(p.get("category") == "contact"
                       for p in _useful_pages(station))
    if general or contact_page:
        return _claim(NOT_FOUND, route_type=ROUTE_GENERAL,
                      reasons=["no music-submission route; general station "
                               "contact only"], **extra)
    return _claim(NOT_FOUND, route_type=ROUTE_NONE,
                  reasons=["no music-submission route found"], **extra)


# -- scoring -------------------------------------------------------------------

def _best_status(claims: list[dict]) -> str:
    for status in (VERIFIED, FOUND_UNVERIFIED, NEEDS_REVIEW, REJECTED):
        if any(c["status"] == status for c in claims):
            return status
    return NOT_FOUND


def score(claims: dict) -> dict:
    """Transparent 0-100 score with per-component reasons and the identity cap."""
    contact_status = _best_status(claims["contacts"])
    route = claims["submission_route"]
    route_points = (100 if route["status"] == VERIFIED else
                    50 if route["status"] == FOUND_UNVERIFIED else
                    25 if route.get("route_type") == ROUTE_GENERAL else 0)
    stale = [n for n, c in claims.items()
             if isinstance(c, dict) and c.get("stale")]
    stale += [f"contact:{c.get('value')}" for c in claims["contacts"]
              if c.get("stale")]
    components = {
        "identity": (_STATUS_POINTS[claims["station_identity"]["status"]],
                     claims["station_identity"]["status"]),
        "broadcast_activity": (
            _STATUS_POINTS[claims["broadcast_activity"]["status"]],
            claims["broadcast_activity"]["status"]),
        "official_website": (
            _STATUS_POINTS[claims["official_website"]["status"]],
            claims["official_website"]["status"]),
        "location": (_STATUS_POINTS[claims["location"]["status"]],
                     claims["location"]["status"]),
        "genres_formats": (_STATUS_POINTS[claims["genres_formats"]["status"]],
                           claims["genres_formats"]["status"]),
        "contact": (_STATUS_POINTS[contact_status],
                    f"best contact {contact_status}"),
        "submission_route": (route_points,
                             f"{route['status']} ({route.get('route_type')})"),
        "freshness": (max(0, 100 - 25 * len(stale)),
                      f"{len(stale)} stale claim(s)"),
    }
    detail = {}
    weighted_sum = 0
    for name, (points, why) in components.items():
        weight = WEIGHTS[name]
        weighted_sum += points * weight
        detail[name] = {"score": points, "weight": weight,
                        "weighted": round(points * weight / 100, 1),
                        "reason": why}
    raw_total = (weighted_sum + 50) // 100   # integer, round half up
    identity = claims["station_identity"]["status"]
    if identity == VERIFIED:
        cap, cap_reason = 100, None
    elif identity == FOUND_UNVERIFIED:
        cap = CAP_IDENTITY_FOUND_UNVERIFIED
        cap_reason = "identity FOUND_UNVERIFIED caps the score at 55"
    else:
        cap = CAP_IDENTITY_OTHER
        cap_reason = f"identity {identity} caps the score at 35"
    return {"components": detail, "raw_total": raw_total, "cap": cap,
            "cap_reason": cap_reason, "total": min(raw_total, cap),
            "stale_claims": stale}


# -- eligibility ---------------------------------------------------------------

def eligibility(claims: dict, station: dict) -> dict:
    failed: list[str] = []
    for name in ("station_identity", "official_website", "broadcast_activity"):
        claim = claims[name]
        if claim["status"] != VERIFIED:
            failed.append(f"{name} is {claim['status']}"
                          + (" (stale)" if claim.get("stale") else ""))
    verified_contacts = [c for c in claims["contacts"]
                         if c["status"] == VERIFIED]
    route_verified = claims["submission_route"]["status"] == VERIFIED
    if not verified_contacts and not route_verified:
        failed.append("no VERIFIED contact or submission route")
    from discovery.radio.readiness import _is_excluded
    if _is_excluded(station):
        failed.append("operator excluded")
    free_ok = not failed
    pro_failed = list(failed)
    named_music = [c for c in verified_contacts
                   if c.get("name") and c.get("role") in MUSIC_ROLES]
    if not route_verified and not named_music:
        pro_failed.append("pro_pool needs a VERIFIED submission route or a "
                          "VERIFIED named music/programme contact")
    return {"free_pool": {"eligible": free_ok, "failed": failed},
            "pro_pool": {"eligible": not pro_failed, "failed": pro_failed}}


def eligible_for(assessment: dict | None, tier: str) -> tuple[bool, list[str]]:
    """Release check against a STORED assessment (vault_only always passes)."""
    if tier not in ("free_pool", "pro_pool"):
        return True, []
    if not isinstance(assessment, dict) or "eligibility" not in assessment:
        return False, ["not yet assessed"]
    entry = assessment["eligibility"].get(tier) or {}
    return bool(entry.get("eligible")), list(entry.get("failed") or [])


# -- entry point ---------------------------------------------------------------

def _missing(claims: dict) -> list[str]:
    missing = []
    labels = {"official_website": "official website",
              "broadcast_activity": "broadcasting-activity evidence",
              "location": "location", "genres_formats": "genres/formats"}
    for name, label in labels.items():
        if claims[name]["status"] == NOT_FOUND:
            missing.append(label)
    if not claims["contacts"]:
        missing.append("public contact")
    if not any(c.get("name") for c in claims["contacts"]):
        missing.append("named music/programme director or host")
    route_type = claims["submission_route"].get("route_type")
    if route_type in (ROUTE_GENERAL, ROUTE_NONE):
        missing.append("music submission route")
    if not claims["submission_route"].get("instructions"):
        missing.append("submission instructions")
    return missing


def assess_station(station: dict, *, emails: list[dict] | None = None,
                   contacts: list[dict] | None = None,
                   submission: dict | None = None,
                   fetches: list[dict] | None = None,
                   now: datetime | None = None) -> dict:
    """Full assessment for one stored station. Pure; never raises on gaps."""
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    website = assess_official_website(station, fetches or [], moment)
    identity = assess_identity(station, website, moment)
    contact_claims = assess_contacts(station, emails or [], contacts or [],
                                     moment)
    claims = {
        "station_identity": identity,
        "official_website": website,
        "broadcast_activity": assess_activity(station, moment),
        "location": assess_location(station, moment),
        "genres_formats": assess_genres_formats(station, moment),
        "contacts": contact_claims,
        "submission_route": assess_submission_route(
            station, submission, contact_claims, moment),
    }
    claims["people"] = [
        {"name": c["name"], "role": c.get("role"), "status": c["status"],
         "sources": c["sources"], "observed_at": c.get("observed_at")}
        for c in contact_claims if c.get("name")]
    scored = score(claims)
    return {
        "version": ASSESSMENT_VERSION,
        "assessed_at": moment.isoformat(),
        "status": identity["status"],
        "claims": claims,
        "score": scored,
        "eligibility": eligibility(claims, station),
        "missing": _missing(claims),
        "stale": scored["stale_claims"],
        "freshness_days": dict(FRESHNESS_DAYS),
    }


def assess_stored(storage, identity_key: str, *,
                  now: datetime | None = None) -> dict | None:
    """Load one station's evidence from storage and assess it (read-only)."""
    station = storage.get_station(identity_key)
    if station is None:
        return None
    fetches = []
    if hasattr(storage, "get_fetches"):
        fetches = storage.get_fetches(identity_key)
    return assess_station(
        station,
        emails=storage.get_station_emails(identity_key),
        contacts=storage.get_station_contacts(identity_key),
        submission=storage.get_submission(identity_key),
        fetches=fetches, now=now)
