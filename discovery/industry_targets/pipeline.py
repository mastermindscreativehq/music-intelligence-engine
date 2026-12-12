"""Deterministic US discovery & qualification for music-industry target categories."""

from __future__ import annotations

import hashlib
import re
from typing import Any
from urllib.parse import urlsplit

from crawler.http import FetchResult, StdlibHttpFetcher
from crawler.pages import parse_html
from discovery.djs.serpapi_provider import SerpApiSearchDjsProvider
from discovery.models import (
    Candidate,
    DiscoveryRequest,
    DiscoveryResult,
    Failure,
    utc_now_iso,
)
from enrichment.emails import extract_emails_from_text, extract_mailto_addresses
from enrichment.stations import detect_social_urls

INDUSTRY_TARGET_CATEGORIES: tuple[str, ...] = (
    "playlist_curator",
    "music_blog",
    "label_ar",
    "festival_event",
    "influencer_creator",
    "other_target",
)

_CATEGORY_ALIASES: dict[str, str] = {
    "playlist_curator": "playlist_curator",
    "playlist_curators": "playlist_curator",
    "curator": "playlist_curator",
    "curators": "playlist_curator",
    "music_blog": "music_blog",
    "music_blogs": "music_blog",
    "blog": "music_blog",
    "blogs": "music_blog",
    "publication": "music_blog",
    "publications": "music_blog",
    "label_ar": "label_ar",
    "label": "label_ar",
    "labels": "label_ar",
    "a&r": "label_ar",
    "ar": "label_ar",
    "festival_event": "festival_event",
    "festival": "festival_event",
    "festivals": "festival_event",
    "event": "festival_event",
    "events": "festival_event",
    "influencer_creator": "influencer_creator",
    "influencer": "influencer_creator",
    "influencers": "influencer_creator",
    "creator": "influencer_creator",
    "creators": "influencer_creator",
    "other_target": "other_target",
    "other": "other_target",
    "other_music_industry": "other_target",
}

_CATEGORY_HINTS: dict[str, tuple[str, ...]] = {
    "playlist_curator": (
        "independent Spotify playlist curator music submissions",
        "Spotify playlist submission new music independent artists",
    ),
    "music_blog": ("independent music blog music submissions", "music magazine review submissions"),
    "label_ar": ("independent record label demo submissions A&R", "record label artist submissions"),
    "festival_event": ("music festival artist submissions lineup", "music showcase festival applications"),
    "influencer_creator": ("music creator TikTok YouTube music discovery", "music reviewer creator contact"),
    "other_target": ("music industry contact submissions", "music PR management submissions"),
}

_US_ALIASES = {"us", "usa", "united states", "united states of america"}

_SPAM_HOST_FRAGMENTS = (
    "pinterest.", "tiktok.com/discover", "login", "signin", "accounts.google",
)

_ALLOWED_CHANNELS = {
    "email", "website", "instagram", "x", "facebook",
    "youtube", "spotify", "submission_email",
    "submission_page", "contact_page",
}

def normalize_category(raw: str) -> str:
    key = (raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if key not in _CATEGORY_ALIASES:
        raise ValueError(
            f"unsupported industry target category {raw!r}; supported: "
            + ", ".join(INDUSTRY_TARGET_CATEGORIES)
        )
    return _CATEGORY_ALIASES[key]

def is_us_country(country: str | None) -> bool:
    if not country:
        return True
    return country.strip().lower() in _US_ALIASES

def build_target_queries(category: str, request: DiscoveryRequest) -> list[str]:
    cat = normalize_category(category)
    base_q = request.query.strip()
    geo_parts = [p for p in (request.city, request.state_or_region, "US") if p]
    geo = " ".join(geo_parts)
    genre_part = f" {request.genre}" if request.genre else ""
    hints = _CATEGORY_HINTS[cat]
    queries = [
        f"{base_q}{genre_part} {hints[0]} {geo}".strip(),
        f"{base_q}{genre_part} {hints[1]} {geo}".strip(),
    ]
    seen: set[str] = set()
    out: list[str] = []
    for q in queries:
        norm = " ".join(q.split())
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out

def _target_id_for(category: str, url: str, name: str) -> str:
    seed = f"{category}|{(url or '').strip().lower()}|{(name or '').strip().lower()}"
    return "tgt_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]

def _clean_name(title: str, url: str) -> str:
    cleaned = re.sub(r"\s+[-|??]\s+.*$", "", (title or "").strip()).strip()
    if cleaned:
        return cleaned[:160]
    host = (urlsplit(url or "").hostname or "").removeprefix("www.")
    return host or "Unnamed Target"

def _qualify_target(
    category: str, candidate: Candidate, page_title: str | None
) -> tuple[str, str]:
    host = (urlsplit(candidate.url).hostname or "").lower()
    if any(frag in host for frag in _SPAM_HOST_FRAGMENTS):
        return "rejected", f"non-target or login/aggregator host: {host}"
    text = f"{candidate.title} {candidate.snippet} {page_title or ''}".lower()
    positive_markers: dict[str, tuple[str, ...]] = {
        "playlist_curator": (
            "playlist", "playlists", "curator", "curated", "submit",
            "submission", "spotify", "apple music", "music discovery",
            "new music", "track", "tracks", "artists",
        ),
        "music_blog": ("blog", "magazine", "review", "premiere", "editorial", "submit", "press"),
        "label_ar": ("label", "records", "a&r", "demo", "roster", "release", "submit"),
        "festival_event": ("festival", "lineup", "showcase", "stage", "apply", "submissions", "event"),
        "influencer_creator": ("creator", "youtube", "tiktok", "instagram", "review", "channel", "react"),
        "other_target": ("music", "artist", "booking", "management", "press", "submit", "contact"),
    }
    if any(tok in text for tok in positive_markers[category]):
        return "qualified", f"matched {category} relevance markers"
    return "needs_review", "no explicit category marker found; needs human review"

def _extract_observed_channels(
    page_text: str,
    page_url: str,
    page_links: list[str] | None = None,
    mailto_links: list[str] | None = None,
) -> list[dict[str, Any]]:
    channels: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def _add(ch_type: str, val: str, src: str) -> None:
        c_type = (ch_type or "").strip()
        c_val = (val or "").strip()
        c_src = (src or "").strip()
        if c_type in _ALLOWED_CHANNELS and c_val and c_src and (c_type, c_val) not in seen:
            seen.add((c_type, c_val))
            channels.append({
                "channel": c_type,
                "value": c_val,
                "source_url": c_src,
                "verified_at": None,
            })

    for addr in extract_emails_from_text(page_text or ""):
        _add("email", addr, page_url)
    for addr in extract_mailto_addresses(mailto_links or []):
        _add("email", addr, page_url)

    socials = detect_social_urls(page_links or []) or {}
    for net, s_url in socials.items():
        if not s_url:
            continue
        mapped = {
            "instagram": "instagram",
            "x": "x",
            "twitter": "x",
            "facebook": "facebook",
            "youtube": "youtube",
            "spotify": "spotify",
        }.get((net or "").lower())
        if mapped:
            _add(mapped, str(s_url), page_url)

    for link in page_links or []:
        lowered = link.lower()
        if "/submit" in lowered or "/submission" in lowered:
            _add("submission_page", link, link)
        elif "/contact" in lowered:
            _add("contact_page", link, link)

    return channels

class IndustryTargetsDiscoveryEngine:
    """Discovers and normalizes US music-industry targets with source provenance."""

    def __init__(
        self,
        provider: Any,
        *,
        fetcher: Any = None,
        provider_name: str = "serpapi_google",
    ) -> None:
        self._provider = provider
        self._fetcher = fetcher or StdlibHttpFetcher()
        self._provider_name = provider_name

    def _fetch_page(
        self, url: str
    ) -> tuple[str | None, list[str], str, list[str], str]:
        raw = self._fetcher(url) if callable(self._fetcher) else self._fetcher.fetch(url)
        if raw is None:
            return None, [], "", [], url
        if isinstance(raw, FetchResult):
            html = raw.body if raw.ok and isinstance(raw.body, str) else None
            page_url = raw.final_url or url
        elif isinstance(raw, dict):
            html = raw.get("html") or raw.get("body")
            page_url = raw.get("final_url") or url
        else:
            html = getattr(raw, "html", None) or getattr(raw, "body", None)
            page_url = getattr(raw, "final_url", None) or url
        if not html or not isinstance(html, str):
            return None, [], "", [], page_url
        parsed = parse_html(page_url, html)
        link_urls = [link.href_absolute for link in parsed.links if link.href_absolute]
        return (
            parsed.title.strip() if parsed.title and parsed.title.strip() else None,
            link_urls,
            parsed.text,
            list(parsed.mailtos),
            parsed.url,
        )

    def run(
        self,
        request: DiscoveryRequest,
        *,
        category: str = "other_target",
        us_only: bool = True,
    ) -> DiscoveryResult:
        started = utc_now_iso()
        cat = normalize_category(category)
        if us_only and request.country and not is_us_country(request.country):
            raise ValueError(
                f"US-only discovery enabled; got non-US country {request.country!r}"
            )
        effective_req = DiscoveryRequest(
            query=request.query,
            country="US" if us_only else request.country,
            state_or_region=request.state_or_region,
            city=request.city,
            station_type=request.station_type,
            genre=request.genre,
            language=request.language or ("en" if us_only else None),
            limit=request.limit,
        )
        queries = build_target_queries(cat, effective_req)
        result = DiscoveryResult(
            request={**effective_req.to_dict(), "category": cat, "us_only": us_only},
            queries=queries,
            started_at=started,
        )

        raw_candidates: list[Candidate] = self._provider.search(effective_req, queries)
        for p_fail in getattr(self._provider, "failures", []) or []:
            result.failures.append(p_fail)

        seen_urls: set[str] = set()
        for cand in raw_candidates[: max(effective_req.limit * 2, effective_req.limit)]:
            norm_url = (cand.url or "").strip()
            if not norm_url or norm_url in seen_urls:
                continue
            seen_urls.add(norm_url)

            page_title: str | None = None
            channels: list[dict[str, Any]] = []
            try:
                page_title, link_urls, page_text, mailto_links, fetched_url = self._fetch_page(norm_url)
                if page_title or link_urls or page_text or mailto_links:
                    channels = _extract_observed_channels(
                        page_text, fetched_url, link_urls, mailto_links
                    )
                if fetched_url != norm_url:
                    source_url = fetched_url
                else:
                    source_url = norm_url
            except Exception as exc:
                source_url = norm_url
                result.failures.append(
                    Failure(
                        stage="target_fetch",
                        error_kind="fetch_error",
                        message=f"{type(exc).__name__}: {exc}",
                        url=norm_url,
                    )
                )

            verdict, reason = _qualify_target(cat, cand, page_title)
            if verdict == "rejected":
                result.failures.append(
                    Failure(
                        stage="target_qualification",
                        error_kind="rejected_target",
                        message=reason,
                        url=norm_url,
                    )
                )
                continue

            name = _clean_name(page_title or cand.title, norm_url)
            now = utc_now_iso()
            record = {
                "target_id": _target_id_for(cat, norm_url, name),
                "category": cat,
                "name": name,
                "role": None,
                "organization": None,
                "platform": None,
                "country": "US" if us_only else (cand.country or effective_req.country or "US"),
                "state_or_region": cand.state_or_region or effective_req.state_or_region,
                "city": cand.city or effective_req.city,
                "genres": [effective_req.genre] if effective_req.genre else [],
                "formats": [],
                "source_urls": list(dict.fromkeys([norm_url, source_url])),
                "channels": channels,
                "verification": {
                    "discovered": True,
                    "discovered_from": self._provider_name,
                    "candidate_snippet": cand.snippet,
                    "classification": {
                        "verdict": verdict,
                        "reason": reason,
                        "evidence_url": norm_url,
                        "evaluated_at": now,
                    },
                },
                "discovered_at": now,
                "last_observed_at": now,
            }
            result.records.append(record)
            if len(result.records) >= effective_req.limit:
                break

        result.completed_at = utc_now_iso()
        return result

def create_default_target_engine(
    fetcher: Any = None, request_budget: int | None = None
) -> tuple[IndustryTargetsDiscoveryEngine, SerpApiSearchDjsProvider]:
    provider = SerpApiSearchDjsProvider()
    if request_budget is not None:
        provider.request_budget = int(request_budget)
    return IndustryTargetsDiscoveryEngine(provider, fetcher=fetcher), provider
