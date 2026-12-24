/* Admin record inspector: a read-only detail view of one vault record, opened
 * from the Admin Chamber's Vault release manager.
 *
 * It reuses the directory's own per-record endpoints instead of adding admin
 * copies of them:
 *   stations          GET /api/v1/stations/{key}/intelligence  (record, contacts,
 *                     emails, phones, submission path, research level)
 *                     GET /api/v1/stations/{key}/verification   (optional, 404 = none)
 *   djs               GET /api/v1/djs/{dj_id}                   (record + channels)
 *   industry_targets  GET /api/v1/industry-targets/{target_id}  (record + channels)
 * Each of those gates on auth.entitlements.can_view on the server: an admin's
 * scope is unrestricted, so unreleased (vault-only) and assigned records open
 * here, while any other caller gets 404 for a record outside their pool. This
 * view adds no access of its own. It has no release, assign, delete or
 * outreach actions; for stations it embeds the evidence assessment panel
 * (adminAssessment.js), whose reassess / approve / reject actions call
 * admin-only, audited endpoints and never change evidence statuses by hand.
 *
 * Closing the dialog leaves the vault list exactly as it was (same filters,
 * page and selection), because the list is never re-rendered by it. */

import { api, ApiError } from "../api.js";
import { chips, el, fmtPct } from "../dom.js";
import { djHref, stationHref, targetHref } from "../router.js";
import { emptyState, errorState, loadingState, modal } from "../ui.js";
import { assessmentSection } from "./adminAssessment.js";
import { stationLocation } from "./stationLocation.js";
import { djStatusChip, stationResearchChip, submissionStatusChip } from "./status.js";

const CATEGORY_LABELS = { stations: "Radio station", djs: "DJ", industry_targets: "Industry target" };
const TARGET_CATEGORY_LABELS = {
  playlist_curator: "Playlist curator", music_blog: "Music blog", label_ar: "Label / A&R",
  festival_event: "Festival / event", influencer_creator: "Influencer / creator", other_target: "Other industry target",
};
const TIER_LABELS = { vault_only: "Vault only", free_pool: "Starter pool", pro_pool: "Pro pool" };
const TIER_AUDIENCE = {
  vault_only: "Administrators only (not released)",
  free_pool: "Starter, Pro and Label users",
  pro_pool: "Pro and Label users",
};

function present(value) {
  if (value === null || value === undefined || value === "") return false;
  if (Array.isArray(value)) return value.length > 0;
  if (value && typeof value === "object" && !value.nodeType) return Object.keys(value).length > 0;
  return true;
}

/* Only http(s) URLs become links: scraped data must never yield a
 * javascript: or data: href. Anything else is shown as plain text. */
function link(url, text) {
  const value = String(url ?? "").trim();
  if (!value) return null;
  if (!/^https?:\/\//i.test(value)) return el("span", {}, text ?? value);
  return el("a", { href: value, target: "_blank", rel: "noopener noreferrer" }, text ?? value);
}

function mailto(email) {
  const value = String(email ?? "").trim();
  return value ? el("a", { href: `mailto:${value}` }, value) : null;
}

const urlOf = (item) => (typeof item === "string" ? item
  : item && (item.value || item.url || item.source_url)) || "";
const factValue = (item) => (typeof item === "string" ? item : item && item.value) || "";

function fmtDate(value) {
  if (!value) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString();
}

function locationOf(record) {
  return stationLocation(record) || null;
}

function tierBadge(tier) {
  const cls = { free_pool: "badge-ok", pro_pool: "badge-accent", vault_only: "badge-muted" }[tier] || "badge-muted";
  return el("span", { class: `badge ${cls}` }, TIER_LABELS[tier] || tier || "Vault only");
}

function jsonBlock(summary, value) {
  if (!present(value)) return null;
  return el("details", { class: "inspector-json" }, el("summary", {}, summary),
    el("pre", {}, JSON.stringify(value, null, 2)));
}

/* One titled section of key/value rows. Empty values are dropped; a section
 * with nothing left says so instead of disappearing, so an admin can tell
 * "not on record" from "not shown". */
function section(title, pairs, ...extra) {
  const rows = pairs.filter(([, value]) => present(value))
    .map(([key, value]) => [el("dt", {}, key), el("dd", {}, value)]);
  const more = extra.flat().filter(Boolean);
  return el("section", { class: "inspector-section" },
    el("h3", {}, title),
    rows.length ? el("dl", { class: "kv" }, rows.flat()) : null,
    ...more,
    !rows.length && !more.length ? el("p", { class: "dim small" }, "Nothing on record.") : null);
}

function linkList(items) {
  const urls = (items || []).map(urlOf).filter(Boolean);
  if (!urls.length) return null;
  return el("ul", { class: "inspector-list" }, urls.map((url) => el("li", {}, link(url))));
}

function sourceNote(url, verifiedAt) {
  const parts = [];
  if (url) parts.push(" · ", link(url, "source"));
  if (verifiedAt) parts.push(` · verified ${fmtDate(verifiedAt)}`);
  return parts.length ? el("span", { class: "dim small" }, parts) : null;
}

/* Vault state comes from the detail payload (every stored column is in it)
 * and falls back to the row the list already showed. */
function vaultSection(record, row) {
  const tier = record.visibility_tier || row.visibility_tier || "vault_only";
  const assignedId = record.assigned_user_id || row.assigned_user_id || null;
  const assignedLabel = assignedId
    ? (row.assigned_user_id === assignedId && row.assigned_user_email) || assignedId
    : "Unassigned";
  return section("Vault status", [
    ["Tier", tierBadge(tier)],
    ["Assigned to", assignedLabel],
    ["Visible to", assignedId ? "Only the assigned user (and administrators)" : TIER_AUDIENCE[tier] || "—"],
  ]);
}

function channelList(channels) {
  if (!channels || !channels.length) return null;
  return el("ul", { class: "inspector-list" }, channels.map((c) => {
    const label = c.route_label || String(c.channel || "").replace(/_/g, " ");
    const isEmail = /email/.test(String(c.channel || ""));
    return el("li", {}, el("strong", {}, `${label}: `),
      isEmail ? mailto(c.value) : link(c.value), sourceNote(c.source_url, c.verified_at));
  }));
}

/* -- stations ------------------------------------------------------------- */

function stationSections(intel, verification, row) {
  const s = intel.station || {};
  const submission = intel.submission || {};
  const socials = Object.entries(s.social_urls || {});
  const emails = intel.emails || [];
  const phones = intel.phone_numbers || [];
  const contacts = intel.contacts || [];
  const raw = s.raw_metadata && typeof s.raw_metadata === "object" ? s.raw_metadata : {};
  const runs = (verification && verification.runs) || [];
  const results = (verification && verification.results) || [];

  const contactItems = contacts.map((c) => el("li", {},
    el("strong", {}, c.name || "(no name)"),
    c.role ? el("span", { class: "dim" }, ` · ${String(c.role).replace(/_/g, " ")}`) : null,
    c.email ? [" · ", mailto(c.email)] : null,
    c.phone ? ` · ${c.phone}` : null,
    c.preferred_for_submissions ? el("span", { class: "badge badge-accent" }, "preferred for submissions") : null,
    sourceNote(c.source_url, c.verified_at)));

  return [
    section("Overview", [
      ["Record ID", el("code", {}, s.identity_key || row.record_id)],
      ["Category", CATEGORY_LABELS.stations],
      ["Station type", s.station_type],
      ["Organization type", s.organization_type],
      ["Website", link(s.website)],
      ["Domain", s.domain],
      ["Description", s.description],
      ["Location", locationOf(s)],
      ["Market area", s.market_area],
      ["Language", s.language],
      ["Genres", present(s.genres) ? chips(s.genres) : null],
      ["Formats", present(s.formats) ? chips(s.formats) : null],
      ["Socials", socials.length
        ? el("span", {}, socials.map(([platform, url], i) => [i ? " · " : null, link(url, platform)]))
        : null],
    ]),
    vaultSection(s, row),
    assessmentSection(s.identity_key || row.record_id),
    section("Contact information", [
      ["Emails", emails.length ? el("ul", { class: "inspector-list" }, emails.map((f) =>
        el("li", {}, mailto(factValue(f)), sourceNote(f.source_url)))) : null],
      ["Phone numbers", phones.length ? el("ul", { class: "inspector-list" }, phones.map((f) =>
        el("li", {}, factValue(f), sourceNote(f.source_url)))) : null],
      ["People", contactItems.length ? el("ul", { class: "inspector-list" }, contactItems) : null],
    ]),
    section("Submission / pitching", [
      ["Route status", submissionStatusChip(intel.submission_status)],
      ["Why", intel.submission_status_reason],
      ["Submission URL", submission.submission_url ? link(urlOf(submission.submission_url)) : null],
      ["Submission email", mailto(submission.submission_email)],
      ["Programming contact", submission.programming_contact_role
        ? String(submission.programming_contact_role).replace(/_/g, " ") : null],
      ["Instructions", factValue(submission.instructions) || null],
      ["Restrictions", present(submission.restrictions)
        ? el("ul", { class: "inspector-list" }, submission.restrictions.map((r) => el("li", {}, factValue(r) || JSON.stringify(r))))
        : null],
    ]),
    section("Verification & research", [
      ["Research status", stationResearchChip(s.research_status)],
      ["Record status", s.status],
      ["Intelligence level", intel.intelligence_level
        ? `${String(intel.intelligence_level).replace(/_/g, " ")}${intel.intelligence_level_reason ? ` — ${intel.intelligence_level_reason}` : ""}`
        : null],
      ["Confidence", typeof s.confidence_score === "number" ? fmtPct(s.confidence_score) : null],
      ["Classification confidence", typeof s.classification_confidence === "number" ? fmtPct(s.classification_confidence) : null],
      ["Location status", s.location_status],
      ["Last verified", fmtDate(s.last_verified_at)],
      ["Verification runs", runs.length ? String(runs.length) : null],
      ["Latest checks", results.length ? el("ul", { class: "inspector-list" }, results.slice(0, 8).map((r) =>
        el("li", {}, el("strong", {}, `${r.claim}: `), String(r.status || "").replace(/_/g, " "),
          r.checked_at ? el("span", { class: "dim small" }, ` · ${fmtDate(r.checked_at)}`) : null))) : null],
    ]),
    section("Discovery & metadata", [
      ["Discovered", fmtDate(s.discovered_at)],
      ["First stored", fmtDate(s.first_stored_at)],
      ["Last observed", fmtDate(s.last_observed_at)],
      ["Last stored", fmtDate(s.last_stored_at)],
      ["Source URLs", linkList(s.source_urls)],
      ["Search snippet", raw.candidate_snippet],
    ], jsonBlock("Raw discovery metadata", s.raw_metadata)),
  ];
}

/* -- DJs and industry targets (same channel model) ------------------------ */

function djSections(d, row) {
  const channels = d.channels || [];
  const routes = d.submission_routes || [];
  const routeKeys = new Set(routes.map((c) => `${c.channel}|${c.value}`));
  const contactChannels = channels.filter((c) => !routeKeys.has(`${c.channel}|${c.value}`));
  return [
    section("Overview", [
      ["Record ID", el("code", {}, d.dj_id || row.record_id)],
      ["Category", CATEGORY_LABELS.djs],
      ["Name", d.name],
      ["Stage name", d.stage_name],
      ["Role", d.role],
      ["Program", d.program],
      ["Station", d.station_name || d.station_key],
      ["Platform", d.platform],
      ["Location", locationOf(d)],
      ["Genres", present(d.genres) ? chips(d.genres) : null],
      ["Formats", present(d.formats) ? chips(d.formats) : null],
    ]),
    vaultSection(d, row),
    section("Contact information", [["Channels", channelList(contactChannels)]]),
    section("Submission / pitching", [["Submission routes", channelList(routes)]]),
    section("Verification & research", [
      ["Classification", djStatusChip(d)],
      ["Classified as", d.classification],
      ["Location status", d.location_status],
    ], jsonBlock("Verification details", d.verification)),
    section("Discovery & metadata", [
      ["Discovered", fmtDate(d.discovered_at)],
      ["First stored", fmtDate(d.first_stored_at)],
      ["Last observed", fmtDate(d.last_observed_at)],
      ["Last stored", fmtDate(d.last_stored_at)],
      ["Source URLs", linkList(d.source_urls)],
    ]),
  ];
}

const TARGET_ROUTES = new Set(["submission_email", "submission_page", "contact_page"]);

function targetSections(t, row) {
  const channels = t.channels || [];
  const verification = t.verification && typeof t.verification === "object" ? t.verification : null;
  return [
    section("Overview", [
      ["Record ID", el("code", {}, t.target_id || row.record_id)],
      ["Category", TARGET_CATEGORY_LABELS[t.category] || t.category || CATEGORY_LABELS.industry_targets],
      ["Role", t.role],
      ["Organization", t.organization],
      ["Platform", t.platform],
      ["Location", locationOf(t)],
      ["Genres", present(t.genres) ? chips(t.genres) : null],
      ["Formats", present(t.formats) ? chips(t.formats) : null],
    ]),
    vaultSection(t, row),
    section("Contact information", [["Channels", channelList(channels.filter((c) => !TARGET_ROUTES.has(c.channel)))]]),
    section("Submission / pitching", [["Submission routes", channelList(channels.filter((c) => TARGET_ROUTES.has(c.channel)))]]),
    section("Verification & research", [
      ["Status", verification && (verification.status || verification.classification)],
    ], jsonBlock("Verification details", t.verification)),
    section("Discovery & metadata", [
      ["Discovered", fmtDate(t.discovered_at)],
      ["First stored", fmtDate(t.first_stored_at)],
      ["Last observed", fmtDate(t.last_observed_at)],
      ["Last stored", fmtDate(t.last_stored_at)],
      ["Source URLs", linkList(t.source_urls)],
    ]),
  ];
}

/* -- loading -------------------------------------------------------------- */

const notFoundTo = (error, fallback) =>
  (error instanceof ApiError && error.status === 404 ? fallback : Promise.reject(error));

const LOADERS = {
  async stations(id, row) {
    const [intel, verification] = await Promise.all([
      api.intelligence(id),
      api.verification(id).then((v) => v && v.verification, (e) => notFoundTo(e, null)),
    ]);
    return { name: intel.station && intel.station.name, sections: stationSections(intel, verification, row) };
  },
  async djs(id, row) {
    const d = await api.dj(id);
    return { name: d.stage_name || d.name, sections: djSections(d, row) };
  },
  async industry_targets(id, row) {
    const t = await api.industryTarget(id);
    return { name: t.name, sections: targetSections(t, row) };
  },
};

const FULL_PAGE = { stations: stationHref, djs: djHref, industry_targets: targetHref };

/* Open the inspector for one vault-list row. Returns the dialog handle. */
export function openRecordDetail(category, row) {
  const id = row.record_id;
  const loader = LOADERS[category];
  const heading = el("p", { class: "dim small inspector-kicker" },
    CATEGORY_LABELS[category] || category, " · ", el("code", {}, id));
  const body = el("div", { class: "inspector-body", "aria-live": "polite" });
  const fullPage = FULL_PAGE[category]
    ? el("a", { class: "buttonish subtle", href: FULL_PAGE[category](id), target: "_blank", rel: "noopener" },
      "Open full page ↗")
    : null;
  const closeBtn = el("button", { class: "subtle", type: "button" }, "Close");
  const closeX = el("button", { class: "inspector-close", type: "button", "aria-label": "Close details" }, "×");
  const { dialog, close } = modal(row.name || "(unnamed)", closeX, heading, body,
    el("div", { class: "button-row inspector-foot" }, fullPage, closeBtn));
  dialog.classList.add("record-inspector");
  closeBtn.addEventListener("click", () => close());
  closeX.addEventListener("click", () => close());
  // A click on the backdrop lands on the <dialog> element itself.
  dialog.addEventListener("click", (event) => { if (event.target === dialog) close(); });

  // Leaving the Admin Chamber (e.g. the browser Back button) closes the
  // inspector, so a vault record never stays on top of another page.
  const closeOnRoute = () => close();
  window.addEventListener("hashchange", closeOnRoute);

  let open = true;
  dialog.addEventListener("close", () => {
    open = false;
    window.removeEventListener("hashchange", closeOnRoute);
  });

  async function load() {
    body.replaceChildren(loadingState("Loading record details…"));
    if (!loader) {
      body.replaceChildren(errorState(new Error(`unknown category ${category}`)));
      return;
    }
    try {
      const view = await loader(id, row);
      if (!open) return;
      if (view.name) dialog.querySelector("h2").textContent = view.name;
      body.replaceChildren(...view.sections);
    } catch (error) {
      if (!open) return;
      if (error instanceof ApiError && error.status === 404) {
        body.replaceChildren(emptyState({ title: "Record not found.",
          body: "It may have been deleted or merged since the list loaded. Refresh the vault list to update it." }));
      } else {
        body.replaceChildren(errorState(error, load));
      }
    }
  }
  load();
  return { dialog, close };
}
