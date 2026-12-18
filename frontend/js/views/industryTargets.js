/* Industry-target directory (#/industry-targets[/<category>]).
 *
 * Playlist curators, influencers, blogs, labels/A&R, festivals and other
 * targets. Every filter maps to a real backend parameter (q, genre,
 * state_or_region, country, platform, has_contact); the platform filter only
 * appears for categories where it means something. The search is remembered
 * per category for the session. Records, counts and contact states come
 * verbatim from the API. */

import { api, ApiError } from "../api.js";
import { chips, el } from "../dom.js";
import { targetCategoryHref, targetHref } from "../router.js";
import {
  confirmDialog, emptyState, errorState, field, loadingState, pageHead,
  pagination, rememberState, rememberedState, resultSummary, select, toast,
} from "../ui.js";
import { openOutreachModal } from "./outreachModal.js";
import { planNotice } from "./discoveryRequest.js";
import { revealForAdmins } from "./gate.js";
import { categoryLabel, TARGET_CATEGORIES, targetCategory } from "./categories.js";
import {
  hasOutreachRoute, outreachRecipient, targetContactBadge, targetLocation,
  verificationChip,
} from "./targetShared.js";

const DEFAULTS = { q: "", genre: "", state_or_region: "", country: "",
  platform: "", has_contact: "", limit: 25, offset: 0 };
const FILTER_KEYS = ["q", "genre", "state_or_region", "country", "platform", "has_contact"];

function targetCard(target, onChanged) {
  const signedIn = api.isLoggedIn();
  const actions = [];
  if (signedIn && !target.teaser) {
    actions.push(el("a", { class: "buttonish subtle", href: targetHref(target.target_id) }, "Open profile"));
    if (hasOutreachRoute(target)) {
      actions.push(el("button", { class: "primary", type: "button", onClick: () =>
        openOutreachModal({ recipient: outreachRecipient(target), stationName: target.name || "" }) },
      "Prepare outreach"));
    }
  }
  // Deleting a shared record is admin-only (server-enforced; audited).
  actions.push(revealForAdmins(el("button", { class: "subtle danger-text", type: "button",
    onClick: async (event) => {
      const button = event.currentTarget;
      const ok = await confirmDialog({ title: "Delete this record?",
        body: `${target.name || "This target"} will be removed for every user. This is recorded in the audit log.`,
        confirmLabel: "Delete", danger: true });
      if (!ok) return;
      button.disabled = true;
      try {
        await api.deleteIndustryTarget(target.target_id);
        toast("Record deleted.");
        onChanged();
      } catch (error) {
        button.disabled = false;
        toast(error instanceof ApiError ? error.message : String(error), "error");
      }
    } }, "Delete")));
  const meta = [target.role, target.organization, target.platform].filter(Boolean).join(" · ");
  return el("article", { class: "record-card" },
    el("div", { class: "record-head" },
      el("div", { class: "record-title" },
        signedIn && !target.teaser
          ? el("a", { class: "record-name", href: targetHref(target.target_id) }, target.name || "(unnamed target)")
          : el("span", { class: "record-name" }, target.name || "(unnamed target)"),
        el("span", { class: "chip chip-category" }, categoryLabel(target.category))),
      targetContactBadge(target)),
    meta ? el("p", { class: "dim record-meta" }, meta) : null,
    el("p", { class: "dim record-meta" }, targetLocation(target) || "Location not on record"),
    (target.genres || []).length ? chips(target.genres) : null,
    el("div", { class: "record-foot" },
      verificationChip(target),
      target.teaser ? null : el("span", { class: "dim" },
        `${target.channel_count || 0} channel${target.channel_count === 1 ? "" : "s"} · `
        + `${(target.source_urls || []).length} source${(target.source_urls || []).length === 1 ? "" : "s"}`)),
    actions.length ? el("div", { class: "button-row" }, actions) : null);
}

export function renderIndustryTargetsView(root, categoryId) {
  const category = targetCategory(categoryId);
  if (categoryId && !category) {
    root.append(pageHead("Discover", "Unknown category"),
      emptyState({ title: "This category does not exist.",
        action: el("a", { class: "buttonish subtle", href: targetCategoryHref(null) }, "All industry targets") }));
    return;
  }
  const memoryKey = `targets:${categoryId || "all"}`;
  let state = rememberedState(memoryKey, DEFAULTS);
  const notice = el("div");
  const results = el("section", { class: "results-block", "aria-live": "polite" });
  const isFiltered = () => FILTER_KEYS.some((key) => state[key]);

  const tabs = el("div", { class: "segmented", role: "tablist", "aria-label": "Target category" },
    el("a", { class: !categoryId ? "seg active" : "seg", href: targetCategoryHref(null) }, "All"),
    TARGET_CATEGORIES.map((c) => el("a", { class: c.id === categoryId ? "seg active" : "seg",
      href: targetCategoryHref(c.id) }, c.label)));

  const input = (name, placeholder) => el("input", { type: "search", name, placeholder,
    value: state[name] || "", autocomplete: "off" });
  const form = el("form", { class: "filter-bar", role: "search", onSubmit: (event) => {
    event.preventDefault();
    const data = Object.fromEntries(new FormData(form).entries());
    state = { ...state, offset: 0 };
    for (const key of FILTER_KEYS) state[key] = (data[key] || "").trim();
    state.limit = Number(data.limit) || 25;
    load();
  } },
  field("Search", input("q", "Name, organisation or role")),
  field("Genre", input("genre", "e.g. hip hop")),
  field("Region or city", input("state_or_region", "e.g. California")),
  field("Country", input("country", "e.g. US")),
  category && category.platform ? field("Platform", input("platform", "e.g. Spotify, TikTok")) : null,
  field("Contact", select("has_contact", [["", "Any"], ["true", "Has a contact route"], ["false", "No contact yet"]], state.has_contact)),
  field("Per page", select("limit", [["25", "25"], ["50", "50"], ["100", "100"]], String(state.limit))),
  el("div", { class: "filter-actions" },
    el("button", { class: "primary", type: "submit" }, "Search"),
    el("button", { class: "subtle", type: "button", onClick: () => reset() }, "Reset")));

  function reset() {
    state = { ...DEFAULTS };
    form.reset();
    for (const node of form.querySelectorAll("input")) node.value = "";
    for (const node of form.querySelectorAll("select")) node.value = node.name === "limit" ? "25" : "";
    load();
  }

  async function load() {
    rememberState(memoryKey, state);
    results.replaceChildren(loadingState("Loading targets…"));
    const params = { limit: state.limit, offset: state.offset, category: categoryId || undefined };
    for (const key of FILTER_KEYS) if (state[key]) params[key] = state[key];
    try {
      const data = await api.industryTargets(params);
      const targets = data.industry_targets || [];
      notice.replaceChildren(planNotice(data, "industry targets") || "");
      if (!targets.length) {
        results.replaceChildren(emptyState(isFiltered()
          ? { filtered: true, title: "No targets match these filters.", body: "Try a broader search or clear the filters.", onReset: reset }
          : { title: `No ${category ? category.label.toLowerCase() : "industry targets"} in your pool yet.`,
            body: "New records appear here as the MIE team verifies and releases them." }));
        return;
      }
      results.replaceChildren(
        resultSummary({ total: data.total, offset: data.offset, count: targets.length,
          noun: category ? category.singular : "industry target" }),
        el("div", { class: "record-grid" }, targets.map((t) => targetCard(t, load))),
        pagination({ total: data.total, limit: data.limit, offset: data.offset,
          onPage: (offset) => { state.offset = offset; load(); window.scrollTo(0, 0); } }));
    } catch (error) {
      results.replaceChildren(errorState(error, load));
    }
  }

  root.append(
    pageHead("Discover", category ? category.label : "Industry targets",
      category ? category.lead
        : "Playlist curators, creators, blogs, labels, festivals and other music-industry targets, each with the sources it came from."),
    tabs, el("section", { class: "card filter-card" }, form), notice, results);
  load();
}
