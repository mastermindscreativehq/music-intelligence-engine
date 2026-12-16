/* Station list view (#/stations) — find and open a radio station.
 *
 * Provides search + optional filters and an action-first list of the
 * stations the engine has discovered. Filters map onto the real backend
 * listing endpoint; the backend owns interpretation. Each row opens the
 * station page (the primary outreach intake) — there is no in-line
 * "send music" shortcut here, so a single intended action governs. */

import { api, ApiError } from "../api.js";
import { chips, el } from "../dom.js";
import { stationHref } from "../router.js";
import { stationLocation } from "./stationLocation.js";
import { requestBanner } from "./discoveryRequest.js";

const LIMIT_CHOICES = [25, 50, 100, 200];

function errorBanner(error) {
  const detail = error instanceof ApiError
    ? `${error.code}: ${error.message}`
    : String(error);
  return el("div", { class: "banner-error", role: "alert" },
    "Could not reach station data. ", el("strong", {}, detail),
    " — check that the engine server is running.");
}

function emptyState() {
  return el("div", { class: "banner-info" },
    "No stations match the current search. Try clearing the search box.");
}

function filterForm(current, onApply) {
  const field = (labelText, input) =>
    el("label", { class: "field" }, el("span", {}, labelText), input);

  const text = (name, placeholder, value) => {
    const node = el("input", {
      type: "text", name, placeholder, value: value ?? "",
      autocomplete: "off",
    });
    return node;
  };

  const select = (name, choices, value) => {
    const node = el(
      "select",
      { name },
      el("option", { value: "", selected: !value }, "All"),
      choices.map((choice) =>
        el("option", {
          value: choice.value,
          selected: value === choice.value,
        }, choice.label)),
    );
    return node;
  };

  const limitSelect = el(
    "select", { name: "limit" },
    LIMIT_CHOICES.map((value) =>
      el("option", { value, selected: Number(current.limit || 50) === value },
        `${value} / page`)),
  );

  const form = el(
    "form",
    { class: "filter-form", onSubmit: (event) => {
      event.preventDefault();
      const data = new FormData(form);
      onApply(Object.fromEntries(data.entries()));
    } },
    field("search station", text("q", "e.g. KEXP", current.q)),
    field("category/type", text("station_type", "e.g. college, community, commercial", current.station_type || current.category)),
    field("qualification", select("qualification_status", [
      { value: "qualified", label: "Qualified" },
      { value: "needs_review", label: "Needs review" },
      { value: "rejected", label: "Rejected" },
    ], current.qualification_status)),
    field("review status", select("review_status", [
      { value: "needs_review", label: "Needs review" },
      { value: "reviewed", label: "Reviewed/other" },
      { value: "excluded", label: "Excluded" },
    ], current.review_status)),
    field("genre", text("genre", "e.g. rock", current.genre)),
    field("format", text("format", "e.g. news, jazz", current.format)),
    field("country", text("country", "e.g. US", current.country)),
    field("min confidence", text("min_confidence", "e.g. 0.5", current.min_confidence)),
    field("page size", limitSelect),
    el("button", { class: "primary", type: "submit" }, "Search"),
    el("button", {
      class: "subtle", type: "button",
      onClick: () => {
        for (const input of form.querySelectorAll("input")) input.value = "";
        for (const select of form.querySelectorAll("select")) {
          select.value = select.name === "limit" ? "50" : "";
        }
        onApply({});
      },
    }, "Reset"),
  );
  return form;
}

function summaryLine(total) {
  return `${total} station${total === 1 ? "" : "s"} found`;
}

function resultRow(station) {
  return el(
    "tr",
    { class: "station-row" },
    el("td", {},
      el("a", { class: "station-name", href: stationHref(station.identity_key) },
        station.name || "(unnamed station)"),
      el("div", { class: "dim" }, station.domain ?? "—")),
    el("td", {}, chips(station.genres)),
    el("td", {}, chips(station.formats)),
    el("td", { class: "dim" }, stationLocation(station) || "—"),
    el("td", { class: "actions-cell" },
      el("a", { class: "buttonish subtle", href: stationHref(station.identity_key) },
        "Open station")),
  );
}

export function renderListView(root) {
  let state = { limit: 50, offset: 0 };
  const resultsCard = el("section", { class: "card" });

  async function load() {
    resultsCard.replaceChildren(el("p", { class: "dim" }, "Loading…"));
    try {
      const data = await api.stations(state);
      if ((data.stations || []).length === 0) {
        resultsCard.replaceChildren(
          el("h2", {}, "Stations"), emptyState());
        return;
      }
      resultsCard.replaceChildren(
        el("h2", {}, "Stations"),
        el("p", { class: "dim" }, summaryLine(data.total)),
        el("table", { class: "results" },
          el("thead", {}, el("tr", {},
            el("th", {}, "station"), el("th", {}, "genres"),
            el("th", {}, "formats"), el("th", {}, "location"),
            el("th", {}, "open"))),
          el("tbody", {},
            (data.stations || []).map((station) => resultRow(station)))),
         pagination(data));
      if (!root.querySelector(".vault-banner") && api.isLoggedIn()) root.prepend(requestBanner(data));
    } catch (error) {
      resultsCard.replaceChildren(el("h2", {}, "Stations"), errorBanner(error));
    }
  }

  function pagination(data) {
    const back = el("button", {
      disabled: data.offset === 0,
      onClick: () => { state.offset = Math.max(0, state.offset - data.limit); load(); },
    }, "← previous");
    const next = el("button", {
      disabled: data.offset + data.limit >= data.total,
      onClick: () => { state.offset += data.limit; load(); },
    }, "next →");
    return el("div", { class: "actions-row" }, back, next);
  }

  const card = el("section", { class: "card" },
    el("h2", {}, "Find a radio station"),
    el("p", { class: "dim" },
      "Search the stations we know about, open one, and prepare outreach ",
      "for the people who decide about music."),
    filterForm(state, (applied) => {
      state = { ...state, offset: 0 };
      for (const key of ["q", "genre", "country", "format", "station_type", "category", "qualification_status", "review_status", "min_confidence", "status"]) {
        if (applied[key] && applied[key] !== "") state[key] = applied[key];
        else delete state[key];
      }
      if (applied.limit) state.limit = Number(applied.limit);
      load();
    }));

  root.append(card, resultsCard);
  load();
}
