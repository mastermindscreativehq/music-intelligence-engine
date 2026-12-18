/* DJ list view (#/djs): find and open a DJ profile.
 *
 * Search plus filters mapped onto the real listing endpoint, including the
 * backend's sort (name / station / discovered). Each row opens the DJ profile
 * (the DJ outreach intake). Values come verbatim from the backend.
 *
 * Discovering new DJs from the web is an admin operation (Admin Chamber,
 * shared SerpAPI budget). This page no longer shows a discovery box that
 * could not run for customers. */

import { api } from "../api.js";
import { chips, el } from "../dom.js";
import { djHref } from "../router.js";
import {
  contactBadge, emptyState, errorState, field, loadingState, pageHead,
  pagination, rememberState, rememberedState, resultSummary, select,
} from "../ui.js";
import { stationLocation } from "./stationLocation.js";
import { djStatusChip } from "./status.js";
import { planNotice } from "./discoveryRequest.js";

const FILTER_KEYS = ["q", "genre", "country", "location", "dj_type", "platform",
  "station", "has_contact", "sort", "order"];
const DEFAULTS = { limit: 50, offset: 0 };
const MEMORY = "djs";

function resultRow(dj) {
  const subtitle = [dj.station_name, dj.program].filter(Boolean).join(" · ") || dj.platform || "";
  return el("tr", { class: "dj-row" },
    el("td", {},
      el("a", { class: "station-name", href: djHref(dj.dj_id) }, dj.stage_name || dj.name || "(unnamed DJ)"),
      subtitle ? el("div", { class: "dim" }, subtitle) : null,
      el("div", { class: "overview-row" }, djStatusChip(dj))),
    el("td", {}, chips(dj.genres)),
    el("td", { class: "dim" }, stationLocation(dj) || "—"),
    el("td", {}, dj.teaser ? contactBadge("locked") : contactBadge(dj.has_contact ? "available" : "none")),
    el("td", { class: "actions-cell" },
      el("a", { class: "buttonish subtle", href: djHref(dj.dj_id) }, "Open")));
}

function summaryExtras(data) {
  const parts = [];
  if (data.dev_fixtures_excluded) parts.push(`${data.dev_fixtures_excluded} test fixture${data.dev_fixtures_excluded === 1 ? "" : "s"} hidden`);
  if (data.rejected_excluded) parts.push(`${data.rejected_excluded} non-DJ record${data.rejected_excluded === 1 ? "" : "s"} hidden`);
  return parts.length ? el("p", { class: "dim small" }, parts.join(" · ")) : null;
}

export function renderDJsView(root) {
  let state = rememberedState(MEMORY, DEFAULTS);
  const notice = el("div");
  const results = el("section", { class: "card results-card", "aria-live": "polite" });
  const isFiltered = () => FILTER_KEYS.filter((k) => k !== "sort" && k !== "order").some((key) => state[key]);
  const text = (name, placeholder) => el("input", { type: "search", name, placeholder,
    value: state[name] ?? "", autocomplete: "off" });

  const form = el("form", { class: "filter-bar", role: "search", onSubmit: (event) => {
    event.preventDefault();
    const data = Object.fromEntries(new FormData(form).entries());
    state = { limit: Number(data.limit) || 50, offset: 0 };
    for (const key of FILTER_KEYS) if (data[key] && data[key].trim()) state[key] = data[key].trim();
    load();
  } },
  field("Search", text("q", "DJ or programme name")),
  field("Genre", text("genre", "e.g. hip hop")),
  field("Location", text("location", "City or region")),
  field("Country", text("country", "e.g. US")),
  field("Contact", select("has_contact", [["", "Any"], ["true", "Has a contact"], ["false", "No contact yet"]], state.has_contact)),
  field("Sort", select("sort", [["", "Default"], ["name", "Name"], ["station", "Station"], ["discovered", "Recently discovered"]], state.sort)),
  field("Per page", select("limit", [["25", "25"], ["50", "50"], ["100", "100"], ["200", "200"]], String(state.limit))),
  el("details", { class: "more-filters", open: Boolean(state.dj_type || state.platform || state.station || state.order) },
    el("summary", {}, "More filters"),
    el("div", { class: "filter-bar" },
      field("DJ type", text("dj_type", "e.g. radio host, club DJ")),
      field("Platform", text("platform", "e.g. Mixcloud")),
      field("Station affiliation", text("station", "e.g. KEXP")),
      field("Order", select("order", [["", "Default"], ["asc", "Ascending"], ["desc", "Descending"]], state.order)))),
  el("div", { class: "filter-actions" },
    el("button", { class: "primary", type: "submit" }, "Search"),
    el("button", { class: "subtle", type: "button", onClick: () => reset() }, "Reset")));

  function reset() {
    state = { ...DEFAULTS };
    for (const node of form.querySelectorAll("input")) node.value = "";
    for (const node of form.querySelectorAll("select")) node.value = node.name === "limit" ? "50" : "";
    load();
  }

  async function load() {
    rememberState(MEMORY, state);
    results.replaceChildren(loadingState("Loading DJs…"));
    try {
      const data = await api.djs(state);
      const rows = data.djs || [];
      notice.replaceChildren(planNotice(data, "DJs") || "");
      if (!rows.length) {
        results.replaceChildren(emptyState(isFiltered()
          ? { filtered: true, title: "No DJs match these filters.", body: "Try a broader search or clear the filters.", onReset: reset }
          : { title: "No DJs in your pool yet.", body: "DJs appear here as the MIE team verifies and releases them." }));
        return;
      }
      results.replaceChildren(
        resultSummary({ total: data.total, offset: data.offset, count: rows.length, noun: "DJ" }),
        summaryExtras(data),
        el("div", { class: "table-wrap" },
          el("table", { class: "results" },
            el("thead", {}, el("tr", {},
              el("th", { scope: "col" }, "DJ"), el("th", { scope: "col" }, "Genres"),
              el("th", { scope: "col" }, "Location"), el("th", { scope: "col" }, "Contact"),
              el("th", { scope: "col" }, el("span", { class: "sr-only" }, "Open")))),
            el("tbody", {}, rows.map(resultRow)))),
        pagination({ total: data.total, limit: data.limit, offset: data.offset,
          onPage: (offset) => { state.offset = offset; load(); window.scrollTo(0, 0); } }));
    } catch (error) {
      results.replaceChildren(errorState(error, load));
    }
  }

  root.append(
    pageHead("Discover", "DJs",
      "Radio hosts and independent DJs in your pool. Open a profile to see channels and prepare outreach with a release from My music."),
    el("section", { class: "card filter-card" }, form), notice, results);
  load();
}
