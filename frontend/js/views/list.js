/* Station list view (#/stations): find and open a radio station.
 *
 * Search plus filters mapped onto the real listing endpoint (the backend owns
 * interpretation and the plan scope). Each row opens the station page, the
 * primary outreach intake, so one intended action governs. The search is
 * remembered for the session; "no matches" and "nothing in your pool" are
 * reported differently. */

import { api } from "../api.js";
import { chips, el } from "../dom.js";
import { stationHref } from "../router.js";
import {
  emptyState, errorState, field, loadingState, pageHead, pagination,
  rememberState, rememberedState, resultSummary, select,
} from "../ui.js";
import { stationLocation } from "./stationLocation.js";
import { stationResearchChip } from "./status.js";
import { planNotice } from "./discoveryRequest.js";

const FILTER_KEYS = ["q", "genre", "country", "format", "station_type",
  "qualification_status", "review_status", "min_confidence"];
const DEFAULTS = { limit: 50, offset: 0 };
const MEMORY = "stations";

function resultRow(station) {
  return el("tr", { class: "station-row" },
    el("td", {},
      el("a", { class: "station-name", href: stationHref(station.identity_key) },
        station.name || "(unnamed station)"),
      el("div", { class: "dim" }, station.station_type || station.domain || "")),
    el("td", {}, chips(station.genres)),
    el("td", {}, chips(station.formats)),
    el("td", { class: "dim" }, stationLocation(station) || "—"),
    el("td", {}, station.research_status ? stationResearchChip(station.research_status) : "—"),
    el("td", { class: "actions-cell" },
      el("a", { class: "buttonish subtle", href: stationHref(station.identity_key) }, "Open")));
}

export function renderListView(root) {
  let state = rememberedState(MEMORY, DEFAULTS);
  const notice = el("div");
  const results = el("section", { class: "card results-card", "aria-live": "polite" });
  const isFiltered = () => FILTER_KEYS.some((key) => state[key]);
  const text = (name, placeholder) => el("input", { type: "search", name, placeholder,
    value: state[name] ?? "", autocomplete: "off" });

  const form = el("form", { class: "filter-bar", role: "search", onSubmit: (event) => {
    event.preventDefault();
    const data = Object.fromEntries(new FormData(form).entries());
    state = { limit: Number(data.limit) || 50, offset: 0 };
    for (const key of FILTER_KEYS) if (data[key] && data[key].trim()) state[key] = data[key].trim();
    load();
  } },
  field("Search", text("q", "Station name, e.g. KEXP")),
  field("Genre", text("genre", "e.g. rock")),
  field("Format", text("format", "e.g. jazz, news")),
  field("Station type", text("station_type", "college, community…")),
  field("Country", text("country", "e.g. US")),
  field("Per page", select("limit", [["25", "25"], ["50", "50"], ["100", "100"], ["200", "200"]], String(state.limit))),
  el("details", { class: "more-filters", open: Boolean(state.qualification_status || state.review_status || state.min_confidence) },
    el("summary", {}, "More filters"),
    el("div", { class: "filter-bar" },
      field("Qualification", select("qualification_status", [["", "Any"], ["qualified", "Qualified"],
        ["needs_review", "Needs review"], ["rejected", "Rejected"]], state.qualification_status)),
      field("Review status", select("review_status", [["", "Any"], ["needs_review", "Needs review"],
        ["reviewed", "Reviewed/other"], ["excluded", "Excluded"]], state.review_status)),
      field("Minimum confidence", el("input", { type: "number", name: "min_confidence", min: "0", max: "1",
        step: "0.05", placeholder: "0–1", value: state.min_confidence ?? "" })))),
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
    results.replaceChildren(loadingState("Loading stations…"));
    try {
      const data = await api.stations(state);
      const rows = data.stations || [];
      notice.replaceChildren(planNotice(data, "radio stations") || "");
      if (!rows.length) {
        results.replaceChildren(emptyState(isFiltered()
          ? { filtered: true, title: "No stations match these filters.", body: "Try a broader search or clear the filters.", onReset: reset }
          : { title: "No stations in your pool yet.", body: "Stations appear here as the MIE team verifies and releases them." }));
        return;
      }
      results.replaceChildren(
        resultSummary({ total: data.total, offset: data.offset, count: rows.length, noun: "station" }),
        el("div", { class: "table-wrap" },
          el("table", { class: "results" },
            el("thead", {}, el("tr", {},
              el("th", { scope: "col" }, "Station"), el("th", { scope: "col" }, "Genres"),
              el("th", { scope: "col" }, "Formats"), el("th", { scope: "col" }, "Location"),
              el("th", { scope: "col" }, "Research"), el("th", { scope: "col" }, el("span", { class: "sr-only" }, "Open")))),
            el("tbody", {}, rows.map(resultRow)))),
        pagination({ total: data.total, limit: data.limit, offset: data.offset,
          onPage: (offset) => { state.offset = offset; load(); window.scrollTo(0, 0); } }));
    } catch (error) {
      results.replaceChildren(errorState(error, load));
    }
  }

  root.append(
    pageHead("Discover", "Radio stations",
      "Search the stations in your pool, open one, and prepare outreach for the people who decide about music."),
    el("section", { class: "card filter-card" }, form), notice, results);
  load();
}
