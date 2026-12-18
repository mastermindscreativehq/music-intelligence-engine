/* Industry-target profile (#/target/<id>).
 *
 * One curator, creator, blog, label, festival or other target: identity,
 * every source-backed channel with its provenance and verification date,
 * classification evidence, the caller's own outreach to it, and the actions
 * that are actually available. The backend answers 401 signed out and 404
 * for a record outside the caller's plan pool (Phase 0 entitlements). */

import { api, ApiError } from "../api.js";
import { chips, el } from "../dom.js";
import { outreachHistoryHref, targetCategoryHref } from "../router.js";
import { emptyState, errorState, loadingState, pageHead } from "../ui.js";
import { requiresAuthForRecord } from "./gate.js";
import { openOutreachModal } from "./outreachModal.js";
import { statusChip } from "./outreachRecords.js";
import { categoryLabel } from "./categories.js";
import {
  externalLink, hasOutreachRoute, outreachRecipient, targetContactBadge,
  targetLocation, verificationChip,
} from "./targetShared.js";

function kv(rows) {
  return el("dl", { class: "kv" }, rows.filter(([, value]) => value)
    .map(([label, value]) => [el("dt", {}, label), el("dd", {}, value)]));
}

function channelList(channels) {
  if (!channels.length) {
    return el("p", { class: "dim" }, "No contact or submission channel is on record for this target.");
  }
  return el("div", { class: "route-list" }, channels.map((channel) =>
    el("div", { class: "route-row channel-row" },
      el("span", { class: "chip route-kind" }, String(channel.channel || "web").replace(/_/g, " ")),
      el("div", { class: "grow" },
        externalLink(/^https?:/i.test(channel.value) ? channel.value : "", channel.value),
        el("div", { class: "dim evidence-row" }, "Source: ",
          externalLink(channel.source_url, channel.source_url))),
      el("span", { class: channel.verified_at ? "badge badge-ok" : "badge badge-warn" },
        channel.verified_at ? `Verified ${String(channel.verified_at).slice(0, 10)}` : "Not verified"))));
}

export function renderTargetProfileView(root, targetId) {
  if (requiresAuthForRecord(root, "Industry target")) return;
  const body = el("div", {}, loadingState("Loading target…"));
  root.append(body);

  async function load() {
    body.replaceChildren(loadingState("Loading target…"));
    let target;
    try {
      target = await api.industryTarget(targetId);
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) {
        body.replaceChildren(pageHead("Discover", "Target not available"),
          emptyState({ title: "This target is not in your plan's pool, or it no longer exists.",
            action: el("a", { class: "buttonish subtle", href: targetCategoryHref(null) }, "Back to industry targets") }));
        return;
      }
      body.replaceChildren(errorState(error, load));
      return;
    }
    const channels = target.channels || [];
    const actions = [];
    if (hasOutreachRoute(target)) {
      actions.push(el("button", { class: "primary", type: "button", onClick: () =>
        openOutreachModal({ recipient: outreachRecipient(target), stationName: target.name || "" }) },
      "Prepare outreach"));
    }
    const sources = target.source_urls || [];
    const history = el("section", { class: "card" }, el("h2", {}, "Your outreach"), loadingState());
    body.replaceChildren(
      el("p", {}, el("a", { class: "linkish", href: targetCategoryHref(target.category) },
        `← ${categoryLabel(target.category)}`)),
      pageHead(categoryLabel(target.category), target.name || "(unnamed target)",
        [target.role, target.organization].filter(Boolean).join(" · ") || null, ...actions),
      el("div", { class: "overview-row" }, targetContactBadge(target), verificationChip(target),
        hasOutreachRoute(target) ? null : el("span", { class: "dim" }, "No submission route is available yet.")),
      el("div", { class: "two-col" },
        el("section", { class: "card" }, el("h2", {}, "Profile"),
          kv([
            ["Category", categoryLabel(target.category)],
            ["Organisation", target.organization],
            ["Role", target.role],
            ["Platform", target.platform],
            ["Location", targetLocation(target)],
            ["Genres", (target.genres || []).length ? chips(target.genres) : null],
            ["Formats", (target.formats || []).length ? chips(target.formats) : null],
            ["First observed", target.discovered_at ? String(target.discovered_at).slice(0, 10) : null],
            ["Last observed", target.last_observed_at ? String(target.last_observed_at).slice(0, 10) : null],
          ])),
        el("section", { class: "card" }, el("h2", {}, "Contact & submission"), channelList(channels))),
      el("section", { class: "card" }, el("h2", {}, "Evidence"),
        sources.length
          ? el("ul", { class: "provenance-list" }, sources.map((url) => el("li", {}, externalLink(url, url))))
          : el("p", { class: "dim" }, "No source pages are recorded for this target."),
        target.verification && target.verification.classification && target.verification.classification.reason
          ? el("p", { class: "dim" }, `Classification: ${target.verification.classification.reason}`) : null),
      history);

    try {
      const data = await api.listOutreach({ limit: 200 });
      const mine = (data.outreach || []).filter((r) => r.recipient
        && (r.recipient.target_id === target.target_id || r.recipient.identity_key === target.target_id));
      history.replaceChildren(el("h2", {}, "Your outreach"),
        mine.length
          ? el("div", { class: "recent-list" }, mine.map((r) => el("div", { class: "recent-row" },
            statusChip(r.status),
            el("span", {}, (r.track && (r.track.title || r.track.original_filename)) || "Outreach"),
            el("span", { class: "dim" }, new Date(r.updated_at || r.created_at).toLocaleDateString()))))
          : el("p", { class: "dim" }, "You have not contacted this target yet."),
        el("a", { class: "linkish", href: outreachHistoryHref() }, "Full outreach history →"));
    } catch (error) {
      history.replaceChildren(el("h2", {}, "Your outreach"), errorState(error));
    }
  }
  load();
}
