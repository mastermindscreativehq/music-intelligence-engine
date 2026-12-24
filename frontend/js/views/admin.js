/* Admin Chamber (#/admin): the private operational control center.
 *
 * Five tools, each backed by an admin-only endpoint (401 signed out, 403 for
 * every non-admin, checked on the server; hiding this page is never the
 * security boundary). Every change is written to the admin audit log by the
 * backend, and the Audit log tab reads it back.
 *
 *   Discovery     launch a discovery job under the shared SerpAPI budget and
 *                 watch it run (GET /admin/discovery/jobs, polled while active)
 *   Vault         search records, inspect one (read-only detail dialog), select
 *                 them, and move them between tiers or assign them, with
 *                 confirmation and the Starter-pool cap
 *   Station review  evidence-assessment queues (needs review, stale,
 *                 released-but-ineligible, exceptional releases) and the
 *                 SerpAPI usage panel; review opens the record inspector
 *   Users         search users and change plans and admin roles
 *   Requests      review, approve, decline, annotate and fulfil requests
 *   Audit log     who did what, with before/after state */

import { api, ApiError } from "../api.js";
import { gauge } from "../charts.js";
import { chips, el } from "../dom.js";
import { currentUser } from "../session.js";
import { playViewEnter } from "../motion.js";
import {
  confirmDialog, emptyState, errorState, errorText, field, loadingState,
  modal, pageHead, pagination, resultSummary, select, skeleton, toast,
} from "../ui.js";
import { REQUEST_CATEGORIES, requestCategoryLabel } from "./categories.js";
import { statusBadge } from "./requests.js";
import { openRecordDetail } from "./adminRecordDetail.js";
import { claimStatusChip } from "./status.js";
import {
  ageText, budgetGauge, budgetHeadline, budgetRows, reservationText, rollingWindowText,
  validateSettlement,
} from "./budgetSummary.js";

const TABS = [
  ["discovery", "Discovery launcher"],
  ["vault", "Vault release manager"],
  ["queue", "Station review"],
  ["users", "Users & plans"],
  ["requests", "Discovery requests"],
  ["audit", "Audit log"],
];
const ORG_TYPES = [
  ["radio", "Radio stations"], ["dj", "DJs"],
  ["playlist_curator", "Playlist curators"], ["influencer_creator", "Influencers & creators"],
  ["music_blog", "Music blogs"], ["label_ar", "Labels & A&R"],
  ["festival_event", "Festivals & events"], ["other_target", "Other industry targets"],
];
const TIER_LABELS = { vault_only: "Vault only", free_pool: "Starter pool", pro_pool: "Pro pool" };
const CATEGORY_OPTIONS = [["stations", "Radio stations"], ["djs", "DJs"], ["industry_targets", "Industry targets"]];
// Request category -> directory category holding its records.
const REQUEST_DIRECTORY = { station: "stations", dj: "djs" };
const ACTIVE_JOB = new Set(["queued", "running"]);

let pollTimer = null;
function stopPolling() { if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; } }
window.addEventListener("hashchange", stopPolling);

function tierBadge(tier) {
  const cls = { free_pool: "badge-ok", pro_pool: "badge-accent", vault_only: "badge-muted" }[tier] || "badge-muted";
  return el("span", { class: `badge ${cls}` }, TIER_LABELS[tier] || tier);
}

function fmtDate(value) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString();
}

const JOB_TONES = {
  queued: "violet", running: "cyan", completed: "green",
  completed_with_failures: "amber", not_configured: "slate", failed: "magenta", settled: "slate",
};

function jobStatusPill(status) {
  const active = ACTIVE_JOB.has(status);
  return el("span", { class: `status-pill tone-${JOB_TONES[status] || "slate"}${active ? " is-active" : ""}` },
    String(status || "unknown").replace(/_/g, " "));
}

function jobCard(job) {
  const active = ACTIVE_JOB.has(job.status);
  const failed = job.status === "failed";
  const stat = (value, label) => el("div", { class: "job-stat" }, el("strong", {}, String(value ?? 0)), el("span", {}, label));
  return el("article", { class: `job-card${active ? " is-active" : ""}${failed ? " is-failed" : ""}` },
    el("div", { class: "job-head" },
      el("div", { class: "job-title" },
        el("strong", {}, ORG_TYPES.find(([v]) => v === job.organization_type)?.[1] || job.organization_type),
        el("code", { class: "dim small" }, job.run_id)),
      el("div", { class: "job-title" }, jobStatusPill(job.status),
        el("span", { class: "dim small" }, fmtDate(job.started_at)))),
    // The job row has no planned-total field, so an active job shows an
    // indeterminate bar (work in progress) rather than an invented percentage.
    active ? el("span", { class: "progress-indeterminate", role: "progressbar", "aria-label": `${job.run_id} in progress` }) : null,
    el("div", { class: "job-stats" },
      stat(job.queries_run, "Requests"), stat(job.candidates_found, "Found"),
      stat(job.records_ingested, "Saved"), stat(job.duplicates, "Duplicates"), stat(job.failures, "Failures")),
    job.error ? el("p", { class: "danger-text small" }, job.error) : null);
}

function budgetPanel(s) {
  const g = budgetGauge(s);
  const stat = (value, label) => el("div", { class: "budget-stat" }, el("strong", {}, String(value ?? "—")), el("span", {}, label));
  return [
    el("div", { class: "card-head" }, el("h2", {}, "SerpAPI budget"), el("span", { class: "dim small" }, `${s.day} (UTC)`)),
    el("div", { class: "budget-panel" },
      gauge(g.used, g.max, { label: g.label }),
      el("div", { class: "budget-stats" },
        stat(g.used, "Used today"), stat(s.remaining ?? 0, "Can start today"), stat(s.per_run_max, "Max / run")),
      el("p", { class: s.blocked_by ? "danger-text small" : "dim small" }, budgetHeadline(s)),
      el("dl", { class: "kv" }, budgetRows(s).map(([k, v]) => [el("dt", {}, k), el("dd", {}, v)]).flat())),
  ];
}

function compact(payload) {
  const out = {};
  for (const [k, v] of Object.entries(payload)) {
    if (v === "" || v === null || v === undefined) continue;
    out[k] = v;
  }
  return out;
}

/* -- Unsettled SerpAPI reservations ---------------------------------------- */

// A reservation with no finish time (e.g. a job stranded by a restart) stays
// counted in full in the rolling 168-hour budget until an administrator
// settles it with a VERIFIED actual search count. Nothing here settles
// anything automatically, and the count is never pre-filled.
function reservationsCard(onSettled) {
  const body = el("div", {}, skeleton({ kind: "rows", count: 2, label: "Loading reservations…" }));

  function settleForm(r, minAge) {
    const count = el("input", { name: "actual_requests", type: "number", min: "0", max: String(r.reserved_requests),
      step: "1", placeholder: "verified count", autocomplete: "off" });
    const reason = el("input", { name: "reason", placeholder: "How the count was verified (min 10 chars)", autocomplete: "off" });
    const status = el("p", { class: "form-status", role: "status" });
    const submit = el("button", { class: "primary", type: "submit" }, "Settle");
    if (!r.settleable) {
      submit.disabled = true;
      status.textContent = `Can be settled after ${minAge}h (the job may still be running).`;
    }
    const form = el("form", { class: "filter-bar", onSubmit: async (event) => {
      event.preventDefault();
      const check = validateSettlement(r.reserved_requests, count.value, reason.value);
      if (!check.ok) { status.textContent = check.error; return; }
      const ok = await confirmDialog({ title: "Settle this reservation?",
        body: `${r.run_id} reserved ${r.reserved_requests} searches. It will count ${check.payload.actual_requests} verified searches from now on (for the next 168 hours). This is permanent and recorded in the audit log under your name.`,
        confirmLabel: "Settle" });
      if (!ok) return;
      submit.disabled = true;
      status.textContent = "Settling…";
      try {
        await api.settleReservation(r.run_id, check.payload);
        toast("Reservation settled.");
        load();
        if (onSettled) onSettled();
      } catch (error) {
        status.textContent = errorText(error);
        toast(errorText(error), "error");
        submit.disabled = false;
      }
    } },
    field("Verified actual searches", count, `0–${r.reserved_requests}; check the SerpAPI dashboard search history`),
    field("Reason", reason),
    el("div", { class: "filter-actions" }, submit, status));
    return form;
  }

  async function load() {
    try {
      const data = await api.discoveryReservations();
      const rows = data.unsettled || [];
      const settled = data.settlements || [];
      body.replaceChildren(
        rows.length
          ? el("div", {},
            el("p", { class: "danger-text" },
              `${rows.length} unsettled reservation${rows.length === 1 ? "" : "s"} holding ${data.unsettled_requests} searches. They stay counted in the rolling 168-hour budget until settled.`),
            el("div", { class: "job-list" }, rows.map((r) => el("article", { class: "job-card" },
              el("p", {}, reservationText(r)),
              el("p", { class: "dim" }, `Age ${ageText(r.age_hours)} · ${r.counted_in_budget ? "counted in the SerpAPI budget" : "not a SerpAPI run"}`),
              settleForm(r, data.settle_min_age_hours)))))
          : emptyState({ title: "No unsettled reservations.", body: "Every discovery job has finished." }),
        settled.length
          ? el("details", {}, el("summary", {}, `Recent settlements (${settled.length})`),
            el("ul", {}, settled.map((s) => el("li", {},
              `${s.settled_at} · ${s.run_id} · reserved ${s.reserved_requests} → verified ${s.actual_requests} · ${s.actor_email} · ${s.reason}`))))
          : "");
    } catch (error) {
      body.replaceChildren(errorState(error, load));
    }
  }

  load();
  return el("section", { class: "card" },
    el("div", { class: "card-head" }, el("h2", {}, "Unsettled reservations"),
      el("button", { class: "subtle", type: "button", onClick: load }, "Refresh")),
    body);
}

/* -- Discovery launcher --------------------------------------------------- */

function discoveryTab(host, preset = {}) {
  stopPolling();
  const orgType = select("organization_type", ORG_TYPES, preset.organization_type || "radio");
  const input = (name, placeholder, value = "") => el("input", { name, placeholder, value, autocomplete: "off" });
  const query = input("query", "e.g. indie rock college radio stations", preset.query || "");
  query.required = true;
  const stationType = field("Station type", input("station_type", "college, community…"));
  const spend = el("div", { class: "spend-panel" },
    el("div", { class: "card-head" }, el("h2", {}, "SerpAPI budget")), skeleton({ count: 3, label: "Loading budget…" }));
  const jobs = el("div", {}, skeleton({ kind: "rows", count: 3, label: "Loading jobs…" }));
  const status = el("p", { class: "form-status", role: "status" });
  const submit = el("button", { class: "primary", type: "submit" }, "Launch discovery");
  const syncType = () => { stationType.hidden = orgType.value !== "radio"; };
  orgType.addEventListener("change", syncType);
  syncType();

  const form = el("form", { class: "filter-bar launch-form", onSubmit: async (event) => {
    event.preventDefault();
    const data = Object.fromEntries(new FormData(form).entries());
    const payload = compact({ ...data, limit: data.limit ? Number(data.limit) : undefined });
    if (payload.organization_type !== "radio") delete payload.station_type;
    const ok = await confirmDialog({ title: "Launch paid discovery?",
      body: `This runs a ${ORG_TYPES.find(([v]) => v === payload.organization_type)?.[1] || payload.organization_type} search for “${payload.query}”. It uses SerpAPI requests from today's shared budget, and the launch is recorded in the audit log.`,
      confirmLabel: "Launch" });
    if (!ok) return;
    submit.disabled = true;
    status.textContent = "Queuing…";
    try {
      const run = await api.launchDiscovery(payload);
      status.textContent = `Queued ${run.run_id}.`;
      toast("Discovery job queued.");
      refresh();
    } catch (error) {
      status.textContent = errorText(error);
      toast(errorText(error), "error");
    } finally {
      submit.disabled = false;
    }
  } },
  field("Category", orgType),
  field("Search query", query, "What to search the web for. Required."),
  field("Genre", input("genre", "e.g. hip hop", preset.genre || "")),
  field("Country", input("country", "e.g. US")),
  field("Region / state", input("state_or_region", "e.g. California", preset.region || "")),
  field("City", input("city", "e.g. Atlanta")),
  field("Language", input("language", "e.g. en")),
  stationType,
  field("Max results", el("input", { name: "limit", type: "number", min: "1", max: "500", value: "50" }), "1–500 candidates"),
  el("div", { class: "filter-actions" }, submit, status));

  async function refresh() {
    stopPolling();
    try {
      const data = await api.discoveryJobs({ limit: 20 });
      spend.replaceChildren(...budgetPanel(data.spend || {}));
      const rows = data.jobs || [];
      jobs.replaceChildren(rows.length
        ? el("div", { class: "job-list" }, rows.map(jobCard))
        : emptyState({ title: "No discovery jobs yet.", body: "Launched jobs appear here with live status while they run." }));
      if (rows.some((job) => ACTIVE_JOB.has(job.status))) pollTimer = setTimeout(refresh, 5000);
    } catch (error) {
      // The budget arrives in the same response as the jobs: when the request
      // fails, both panels must leave their loading state (the budget panel
      // used to stay on "Loading budget…" forever).
      spend.replaceChildren(el("div", { class: "card-head" }, el("h2", {}, "SerpAPI budget")),
        errorState(error, refresh));
      jobs.replaceChildren(errorState(error, refresh));
    }
  }

  host.replaceChildren(
    el("div", { class: "console-grid" },
      el("section", { class: "card" }, el("h2", {}, "Launch discovery"),
        el("p", { class: "dim" }, "New records land in the vault (vault only) for review. Release them to a pool from the Vault release manager."),
        form),
      el("section", { class: "card" }, spend)),
    el("section", { class: "card" }, el("div", { class: "card-head" }, el("h2", {}, "Recent jobs"),
      el("button", { class: "subtle", type: "button", onClick: refresh }, "Refresh")), jobs),
    reservationsCard(() => refresh()));
  refresh();
}

/* -- Vault release manager ------------------------------------------------ */

async function pickUser(title) {
  return new Promise((resolve) => {
    const search = el("input", { type: "search", placeholder: "Search by email or name", autocomplete: "off" });
    const list = el("div", { class: "pick-list" });
    let chosen = null;
    const done = (value) => { chosen = value; close(); };
    const run = async () => {
      list.replaceChildren(loadingState());
      try {
        const data = await api.adminUsers({ q: search.value, limit: 20 });
        list.replaceChildren(...(data.users || []).map((u) => el("button", { class: "pick-row", type: "button",
          onClick: () => done(u) }, el("strong", {}, u.email), el("span", { class: "dim" }, ` · ${u.plan}`))));
        if (!(data.users || []).length) list.replaceChildren(el("p", { class: "dim" }, "No users match."));
      } catch (error) { list.replaceChildren(errorState(error)); }
    };
    search.addEventListener("input", () => { clearTimeout(search._t); search._t = setTimeout(run, 250); });
    const { dialog, close } = modal(title, search, list,
      el("div", { class: "button-row" }, el("button", { class: "subtle", type: "button", onClick: () => close() }, "Cancel")));
    dialog.addEventListener("close", () => resolve(chosen));
    run();
  });
}

/* Release gate refusal: list the failing stations and offer an EXCEPTIONAL
 * release that needs a written reason. The records are marked as exceptional
 * releases and audited separately; their evidence statuses do not change. */
function overrideDialog(error) {
  return new Promise((resolve) => {
    const failing = Array.isArray(error.details) ? error.details : [];
    const input = el("textarea", { rows: "3", maxlength: "1000", "aria-label": "Override reason",
      placeholder: "Why must these stations be released despite missing evidence? (10+ characters)" });
    const confirm = el("button", { class: "danger", type: "button" }, "Release by exception");
    const cancel = el("button", { class: "subtle", type: "button" }, "Cancel");
    let settled = false;
    const finish = (value) => { if (!settled) { settled = true; resolve(value); } close(); };
    const { dialog, close } = modal("Release gate: evidence requirements not met",
      el("p", {}, error.message),
      failing.length ? el("ul", { class: "inspector-list small" }, failing.slice(0, 20).map((f) =>
        el("li", {}, el("code", {}, f.record_id), ": ", (f.failed || []).join("; ")))) : null,
      el("p", { class: "dim small" }, "An exceptional release is labelled as such, recorded in the audit log, and never marks evidence as verified."),
      field("Reason", input),
      el("div", { class: "button-row" }, cancel, confirm));
    dialog.addEventListener("close", () => { if (!settled) { settled = true; resolve(null); } });
    cancel.addEventListener("click", () => finish(null));
    confirm.addEventListener("click", () => {
      const reason = input.value.trim();
      if (reason.length < 10) { input.setCustomValidity("At least 10 characters"); input.reportValidity(); return; }
      finish(reason);
    });
  });
}

/* -- Station review queue (evidence assessment) --------------------------- */

const QUEUE_STATES = [
  ["needs_review", "Needs review"], ["incomplete", "Incomplete evidence"], ["stale", "Stale evidence"],
  ["released_ineligible", "Released but ineligible"], ["exceptional", "Exceptional releases"],
  ["unassessed", "Not yet assessed"], ["eligible", "Eligible"], ["rejected", "Rejected"], ["all", "All"],
];

function queueTab(host) {
  stopPolling();
  let state = { state: "needs_review", limit: 50, offset: 0 };
  const list = el("div", {}, loadingState());
  const usage = el("section", { class: "card" }, loadingState());
  const stateSelect = select("state", QUEUE_STATES, state.state);
  stateSelect.addEventListener("change", () => { state = { ...state, state: stateSelect.value, offset: 0 }; load(); });

  async function loadUsage() {
    try {
      const data = await api.serpapiUsage();
      const b = data.budget;
      // The attempt summary (key kept as month_to_date) covers the current
      // billing cycle and is per category; sum each outcome across categories.
      const attempts = {};
      for (const bucket of Object.values((data.attempts && data.attempts.month_to_date) || {})) {
        for (const [k, v] of Object.entries(bucket)) attempts[k] = (attempts[k] || 0) + Number(v || 0);
      }
      const SOURCES = { env_cycle: "Configured cycle budget", account_api: "SerpAPI Account API", "env+account": "Configured budget and SerpAPI Account API (smaller wins)" };
      const CYCLES = { account_renewal_date: "SerpAPI renewal date", env_cycle_day: "Configured cycle day", trailing_31_days: "Renewal date unknown: trailing 31 days" };
      const cycleEnd = (bb) => (bb.cycle_end ? ` → renews ${bb.cycle_end}` : "");
      usage.replaceChildren(
        el("h2", {}, "SerpAPI usage (this billing cycle)"),
        data.allowance_known && b
          ? el("dl", { class: "kv" },
            [["Allowance source", SOURCES[b.source] || b.source],
              ["Billing cycle", `${b.cycle_start}${cycleEnd(b)} (${CYCLES[b.cycle_source] || b.cycle_source})`],
              ["Used this cycle (MIE ledger)", `${b.used_cycle}${b.cycle_allowance != null ? ` / ${b.cycle_allowance}` : ""}`],
              ["Rolling 168 hours", rollingWindowText({
                used: b.used_rolling_168h, limit: b.weekly_allowance, remaining: b.weekly_room_now,
                window_start: b.window_start, next_release_at: b.window_next_release_at,
                frees_at: b.weekly_frees_at, unsettled_reservations: b.unsettled_reservations,
                unsettled_requests: b.unsettled_requests, blocked_until_settled: b.blocked_until_settled })],
              ["Today's pool", `${b.daily_total} (daily limit ${b.daily_cap}; limited by ${b.limiting_factor})`],
              ["Allocation", `DJ ${b.allocation.dj} · Industry ${b.allocation.industry} · Radio ${b.allocation.radio}`],
              ["Used today", `DJ ${b.used_today.dj} · Industry ${b.used_today.industry} · Radio ${b.used_today.radio}`],
              ["Pooling", b.pooled ? "Unused shares are pooled (after release hour)" : `Shares are pooled from ${b.release_hour}:00 UTC`],
              ["Live attempts / retries / cache hits", `${attempts.live_attempts ?? 0} / ${attempts.retry ?? 0} / ${attempts.cache_hit ?? 0}`],
            ].map(([k, v]) => [el("dt", {}, k), el("dd", {}, v)]).flat())
          : el("p", { class: "danger-text" }, `Allowance unknown: live searches are blocked. ${data.error || ""}`));
    } catch (error) {
      usage.replaceChildren(errorState(error, loadUsage));
    }
  }

  async function load() {
    list.replaceChildren(loadingState());
    try {
      const data = await api.stationQueue(compact(state));
      const rows = data.items || [];
      if (!rows.length) { list.replaceChildren(emptyState({ title: "Nothing in this queue." })); return; }
      list.replaceChildren(
        resultSummary({ total: data.total, offset: data.offset, count: rows.length, noun: "station" }),
        el("div", { class: "table-wrap" }, el("table", { class: "results" },
          el("thead", {}, el("tr", {}, ["Station", "Identity", "Score", "Tier", "Missing / stale", ""].map((h) => el("th", { scope: "col" }, h)))),
          el("tbody", {}, rows.map((r) => el("tr", {},
            el("td", {}, el("strong", {}, r.name || "(unnamed)"), el("div", { class: "dim small" }, el("code", {}, r.identity_key))),
            el("td", {}, claimStatusChip(r.assessment_status || "NOT_ASSESSED"),
              r.exceptional_release ? el("span", { class: "badge badge-accent" }, " exceptional") : null),
            el("td", {}, r.score == null ? "—" : String(r.score)),
            el("td", {}, tierBadge(r.visibility_tier)),
            el("td", { class: "small dim" }, [...(r.missing || []), ...(r.stale || []).map((s) => `stale: ${s}`)].join(", ") || "—"),
            el("td", {}, el("button", { class: "subtle", type: "button",
              onClick: () => openRecordDetail("stations", { record_id: r.identity_key, name: r.name, visibility_tier: r.visibility_tier }) }, "Review"))))))),
        pagination({ total: data.total, limit: data.limit, offset: data.offset,
          onPage: (offset) => { state.offset = offset; load(); } }));
    } catch (error) {
      list.replaceChildren(errorState(error, load));
    }
  }

  host.replaceChildren(usage, el("section", { class: "card" },
    el("h2", {}, "Station review queue"),
    el("p", { class: "dim" }, "Stations grouped by their evidence assessment. Approving records a reviewer note only; VERIFIED comes from evidence alone."),
    el("div", { class: "filter-bar" }, field("Queue", stateSelect)), list));
  loadUsage();
  load();
}

function vaultTab(host) {
  stopPolling();
  let state = { category: "stations", tier: "", assignment: "", q: "", limit: 50, offset: 0 };
  const selected = new Set();
  const counts = el("div", { class: "tier-counts" });
  const table = el("div", {}, loadingState());
  const bar = el("div", { class: "bulk-bar", hidden: true });

  const form = el("form", { class: "filter-bar", onSubmit: (event) => {
    event.preventDefault();
    const data = Object.fromEntries(new FormData(form).entries());
    state = { ...state, ...data, offset: 0 };
    selected.clear();
    load();
  } },
  field("Category", select("category", CATEGORY_OPTIONS, state.category)),
  field("Tier", select("tier", [["", "All tiers"], ["vault_only", "Vault only"], ["free_pool", "Starter pool"], ["pro_pool", "Pro pool"]], "")),
  field("Assignment", select("assignment", [["", "Any"], ["unassigned", "Unassigned"], ["assigned", "Assigned"]], "")),
  field("Search", el("input", { type: "search", name: "q", placeholder: "Name or record id" })),
  el("div", { class: "filter-actions" }, el("button", { class: "primary", type: "submit" }, "Search")));

  async function apply(payload, label) {
    const ids = Array.from(selected);
    const ok = await confirmDialog({ title: `${label}?`,
      body: `${ids.length} record${ids.length === 1 ? "" : "s"} (${CATEGORY_OPTIONS.find(([v]) => v === state.category)[1].toLowerCase()}) will change. Customers see the change immediately; it is recorded in the audit log.`,
      confirmLabel: label });
    if (!ok) return;
    const body = { category: state.category, target_ids: ids, ...payload };
    try {
      const result = await api.releaseVault(body);
      const gate = result && result.release_gate;
      if (gate && !gate.enforced && (gate.ineligible || []).length) {
        toast(`Shadow mode: ${gate.ineligible.length} released station(s) do not yet meet the ${TIER_LABELS[gate.tier]} evidence rules.`, "error");
      }
    } catch (error) {
      if (error instanceof ApiError && error.code === "release_gate_failed") {
        const reason = await overrideDialog(error);
        if (!reason) return;
        try { await api.releaseVault({ ...body, override_reason: reason }); } catch (e) { toast(errorText(e), "error"); return; }
      } else if (error instanceof ApiError && error.code === "starter_cap_exceeded") {
        const force = await confirmDialog({ title: "Starter pool cap", body: `${error.message}. Release anyway?`,
          confirmLabel: "Release anyway", danger: true });
        if (!force) return;
        try { await api.releaseVault({ ...body, force: true }); } catch (e) { toast(errorText(e), "error"); return; }
      } else {
        toast(errorText(error), "error");
        return;
      }
    }
    toast(`${label}: ${ids.length} record${ids.length === 1 ? "" : "s"} updated.`);
    selected.clear();
    load();
  }

  function renderBar() {
    bar.hidden = selected.size === 0;
    bar.replaceChildren(
      el("strong", {}, `${selected.size} selected`),
      el("button", { class: "subtle", type: "button", onClick: () => apply({ visibility_tier: "free_pool" }, "Release to Starter pool") }, "→ Starter pool"),
      el("button", { class: "subtle", type: "button", onClick: () => apply({ visibility_tier: "pro_pool" }, "Release to Pro pool") }, "→ Pro pool"),
      el("button", { class: "subtle", type: "button", onClick: () => apply({ visibility_tier: "vault_only" }, "Return to vault") }, "→ Vault only"),
      el("button", { class: "subtle", type: "button", onClick: async () => {
        const user = await pickUser("Assign exclusively to…");
        if (user) apply({ assigned_user_id: user.user_id }, `Assign to ${user.email}`);
      } }, "Assign to user…"),
      el("button", { class: "subtle", type: "button", onClick: () => apply({ assigned_user_id: "" }, "Clear assignment") }, "Clear assignment"),
      el("button", { class: "linkish", type: "button", onClick: () => { selected.clear(); load(); } }, "Clear selection"));
  }

  async function load() {
    table.replaceChildren(loadingState());
    renderBar();
    try {
      const data = await api.adminVault(compact(state));
      const c = data.tier_counts || {};
      const tierStat = (badge, value, note) => el("div", { class: "tier-stat" }, badge,
        el("strong", {}, Number(value ?? 0).toLocaleString()), note ? el("span", { class: "dim small" }, note) : null);
      counts.replaceChildren(
        tierStat(tierBadge("free_pool"), c.free_pool, `cap ${Number(data.starter_pool_cap).toLocaleString()}`),
        tierStat(tierBadge("pro_pool"), c.pro_pool),
        tierStat(tierBadge("vault_only"), c.vault_only, "awaiting release"),
        tierStat(el("span", { class: "badge badge-warn" }, "Assigned"), c.assigned, "exclusive to one user"));
      const rows = data.records || [];
      if (!rows.length) {
        table.replaceChildren(emptyState({ title: "No records match.", filtered: true }));
        return;
      }
      const all = el("input", { type: "checkbox", "aria-label": "Select all on this page",
        checked: rows.every((r) => selected.has(r.record_id)) });
      all.addEventListener("change", () => {
        for (const r of rows) all.checked ? selected.add(r.record_id) : selected.delete(r.record_id);
        for (const box of table.querySelectorAll("input[data-id]")) box.checked = all.checked;
        renderBar();
      });
      table.replaceChildren(
        resultSummary({ total: data.total, offset: data.offset, count: rows.length, noun: "record" }),
        el("div", { class: "table-wrap" }, el("table", { class: "results" },
          el("thead", {}, el("tr", {}, el("th", {}, all),
            ["Record", "Type / detail", "Location", "Genres", "Tier", "Assigned to"].map((h) => el("th", { scope: "col" }, h)),
            el("th", { scope: "col" }, el("span", { class: "sr-only" }, "Details")))),
          el("tbody", {}, rows.map((r) => {
            const box = el("input", { type: "checkbox", "data-id": r.record_id, "aria-label": `Select ${r.name}`,
              checked: selected.has(r.record_id) });
            box.addEventListener("change", () => { box.checked ? selected.add(r.record_id) : selected.delete(r.record_id); renderBar(); });
            // Inspecting is read-only and separate from selection: only the
            // title and the View details button open the dialog (the row and
            // the checkbox cell have no click handler), and the list behind
            // the dialog keeps its filters, page and selection.
            const inspect = () => openRecordDetail(data.category || state.category, r);
            return el("tr", {},
              el("td", {}, box),
              el("td", {}, el("button", { class: "linkish record-open", type: "button", onClick: inspect,
                "aria-label": `View details for ${r.name || r.record_id}` }, r.name || "(unnamed)"),
                el("div", { class: "dim small" }, el("code", {}, r.record_id))),
              el("td", { class: "dim" }, [r.subtype, r.detail].filter(Boolean).join(" · ") || "—"),
              el("td", { class: "dim" }, [r.city, r.state_or_region, r.country].filter(Boolean).join(", ") || "—"),
              el("td", {}, chips((r.genres || []).slice(0, 4))),
              el("td", {}, tierBadge(r.visibility_tier)),
              el("td", { class: "dim" }, r.assigned_user_email || (r.assigned_user_id ? r.assigned_user_id : "—")),
              el("td", { class: "actions-cell" }, el("button", { class: "subtle", type: "button", onClick: inspect }, "View details")));
          })))),
        pagination({ total: data.total, limit: data.limit, offset: data.offset,
          onPage: (offset) => { state.offset = offset; load(); } }));
    } catch (error) {
      table.replaceChildren(errorState(error, load));
    }
  }

  host.replaceChildren(el("section", { class: "card" },
    el("h2", {}, "Vault release manager"),
    el("p", { class: "dim" }, "Starter users see the Starter pool; Pro and Label users see the Starter and Pro pools. An assigned record is visible only to its assignee, whatever its tier."),
    form, counts, bar, table));
  load();
}

/* -- Users & plans -------------------------------------------------------- */

function usersTab(host) {
  stopPolling();
  let state = { q: "", limit: 25, offset: 0 };
  const table = el("div", {}, loadingState());
  const form = el("form", { class: "filter-bar", onSubmit: (event) => {
    event.preventDefault();
    state = { ...state, q: new FormData(form).get("q") || "", offset: 0 };
    load();
  } },
  field("Search", el("input", { type: "search", name: "q", placeholder: "Email or name" })),
  el("div", { class: "filter-actions" }, el("button", { class: "primary", type: "submit" }, "Search")));

  async function save(user, plan, admin, button) {
    const changes = {};
    if (plan !== user.plan) changes.plan = plan;
    if (admin !== Boolean(user.is_admin)) changes.is_admin = admin;
    if (!Object.keys(changes).length) { toast("Nothing changed."); return; }
    const lines = [];
    if (changes.plan) lines.push(`Plan: ${user.plan} → ${changes.plan} (pool limits reset to the plan default)`);
    if ("is_admin" in changes) lines.push(changes.is_admin ? "Grant administrator access" : "Remove administrator access");
    const ok = await confirmDialog({ title: `Update ${user.email}?`, body: lines.join(". ") + ".",
      confirmLabel: "Save", danger: "is_admin" in changes });
    if (!ok) return;
    button.disabled = true;
    try {
      await api.updateAdminUser(user.user_id, changes);
      toast(`${user.email} updated.`);
      load();
    } catch (error) {
      button.disabled = false;
      toast(errorText(error), "error");
    }
  }

  async function load() {
    table.replaceChildren(loadingState());
    try {
      const data = await api.adminUsers(compact(state));
      const rows = data.users || [];
      if (!rows.length) { table.replaceChildren(emptyState({ title: "No users match.", filtered: Boolean(state.q) })); return; }
      table.replaceChildren(
        resultSummary({ total: data.total, offset: data.offset, count: rows.length, noun: "user" }),
        el("p", { class: "dim small" }, `${data.admin_count} administrator${data.admin_count === 1 ? "" : "s"}. The last administrator cannot lose the role.`),
        el("div", { class: "table-wrap" }, el("table", { class: "results" },
          el("thead", {}, el("tr", {}, ["User", "Plan", "Admin", "Pool limits", "Joined / last sign-in", ""]
            .map((h) => el("th", { scope: "col" }, h)))),
          el("tbody", {}, rows.map((user) => {
            const plan = select("plan", [["free", "Starter"], ["pro", "Pro"], ["label", "Label"]], user.plan);
            plan.setAttribute("aria-label", `Plan for ${user.email}`);
            const admin = el("input", { type: "checkbox", checked: Boolean(user.is_admin), "aria-label": `Administrator: ${user.email}` });
            const button = el("button", { class: "subtle", type: "button" }, "Save");
            button.addEventListener("click", () => save(user, plan.value, admin.checked, button));
            return el("tr", {},
              el("td", {}, el("strong", {}, user.email), user.name ? el("div", { class: "dim small" }, user.name) : null),
              el("td", {}, plan), el("td", {}, admin),
              el("td", { class: "dim small" }, `${user.station_limit} stations · ${user.dj_limit} DJs · ${user.industry_target_limit} targets`),
              el("td", { class: "dim small" }, `${fmtDate(user.created_at)} / ${fmtDate(user.last_login_at)}`),
              el("td", { class: "actions-cell" }, button));
          })))),
        pagination({ total: data.total, limit: data.limit, offset: data.offset,
          onPage: (offset) => { state.offset = offset; load(); } }));
    } catch (error) {
      table.replaceChildren(errorState(error, load));
    }
  }

  host.replaceChildren(el("section", { class: "card" }, el("h2", {}, "Users & plans"),
    el("p", { class: "dim" }, "Subscription billing is not configured, so plans are set here. Every change is audited."),
    form, table));
  load();
}

/* -- Discovery requests --------------------------------------------------- */

async function fulfilDialog(request, onDone) {
  const category = REQUEST_DIRECTORY[request.category] || "industry_targets";
  const chosen = new Set();
  const search = el("input", { type: "search", placeholder: "Search the vault by name or id", autocomplete: "off" });
  const list = el("div", { class: "pick-list" });
  const notes = el("textarea", { rows: "3", placeholder: "Note for the requester (optional)" });
  const status = el("p", { class: "form-status", role: "status" });
  const run = async () => {
    list.replaceChildren(loadingState());
    try {
      const data = await api.adminVault({ category, q: search.value, assignment: "unassigned", limit: 50 });
      const rows = (data.records || []).filter((r) => category !== "industry_targets" || r.subtype === request.category || !search.value);
      list.replaceChildren(...(rows.length ? rows : []).map((r) => {
        const box = el("input", { type: "checkbox", checked: chosen.has(r.record_id) });
        box.addEventListener("change", () => { box.checked ? chosen.add(r.record_id) : chosen.delete(r.record_id); });
        return el("label", { class: "pick-row" }, box, el("strong", {}, r.name || r.record_id),
          el("span", { class: "dim" }, ` · ${[r.subtype, r.state_or_region, r.country].filter(Boolean).join(", ")}`), tierBadge(r.visibility_tier));
      }));
      if (!rows.length) list.replaceChildren(el("p", { class: "dim" }, "No unassigned records match. Launch discovery for this request first."));
    } catch (error) { list.replaceChildren(errorState(error)); }
  };
  search.addEventListener("input", () => { clearTimeout(search._t); search._t = setTimeout(run, 250); });
  const submit = el("button", { class: "primary", type: "button", onClick: async () => {
    if (!chosen.size) { status.textContent = "Select at least one record."; return; }
    submit.disabled = true;
    try {
      const result = await api.fulfilDiscoveryRequest(request.request_id, { category,
        target_ids: Array.from(chosen), admin_notes: notes.value || undefined });
      close();
      toast(`Request fulfilled: ${result.assigned} record${result.assigned === 1 ? "" : "s"} assigned to ${request.user_email}.`);
      onDone();
    } catch (error) {
      submit.disabled = false;
      status.textContent = errorText(error);
    }
  } }, "Assign & fulfil");
  const { close } = modal(`Fulfil: ${requestCategoryLabel(request.category)} for ${request.user_email}`,
    el("p", { class: "dim" }, "Selected records are assigned exclusively to the requester (they keep their tier) and the request is marked fulfilled."),
    search, list, field("Note to requester", notes), status,
    el("div", { class: "button-row" }, submit, el("button", { class: "subtle", type: "button", onClick: () => close() }, "Cancel")));
  run();
}

function requestsTab(host, openLauncher) {
  stopPolling();
  let filter = "pending";
  const list = el("div", {}, loadingState());
  const filters = el("div", { class: "segmented" });

  async function update(request, changes, label) {
    try {
      await api.updateDiscoveryRequest(request.request_id, changes);
      toast(label);
      load();
    } catch (error) { toast(errorText(error), "error"); }
  }

  function noteDialog(request, status) {
    const notes = el("textarea", { rows: "4" });
    notes.value = request.admin_notes || "";
    const { close } = modal(status ? `${status === "declined" ? "Decline" : "Approve"} request` : "Note for the requester",
      el("p", { class: "dim" }, "The requester sees this note on their Discovery requests page."),
      field("Note", notes),
      el("div", { class: "button-row" },
        el("button", { class: "primary", type: "button", onClick: () => {
          close();
          update(request, compact({ status, admin_notes: notes.value }), status ? `Request ${status}.` : "Note saved.");
        } }, "Save"),
        el("button", { class: "subtle", type: "button", onClick: () => close() }, "Cancel")));
  }

  async function load() {
    filters.replaceChildren(...[["pending", "Pending"], ["approved", "In research"], ["fulfilled", "Fulfilled"], ["declined", "Declined"], ["", "All"]]
      .map(([value, label]) => el("button", { type: "button", class: value === filter ? "seg active" : "seg",
        onClick: () => { filter = value; load(); } }, label)));
    list.replaceChildren(loadingState());
    try {
      const data = await api.discoveryRequests(compact({ status: filter }));
      const rows = data.requests || [];
      if (!rows.length) {
        const label = { pending: "pending", approved: "in-research", fulfilled: "fulfilled", declined: "declined" }[filter];
        list.replaceChildren(emptyState(label
          ? { title: `No ${label} requests.`, filtered: true, onReset: () => { filter = ""; load(); },
            body: "Pro and Label users file requests from their Discovery requests page. Clear the filter to see every status." }
          : { title: "No discovery requests have been filed yet.",
            body: "Requests from Pro and Label users appear here as soon as they are filed." }));
        return;
      }
      list.replaceChildren(el("div", { class: "request-list" }, rows.map((r) => {
        const open = r.status === "pending" || r.status === "approved";
        return el("article", { class: "request-item" },
          el("div", { class: "record-head" },
            el("div", {}, el("strong", {}, requestCategoryLabel(r.category)), el("span", { class: "dim" }, ` · ${r.user_email}`)),
            statusBadge(r.status)),
          el("p", { class: "dim" }, [r.genre || "Any genre", r.region || "Any region", `filed ${fmtDate(r.created_at)}`].join(" · ")),
          r.notes ? el("p", {}, r.notes) : null,
          r.admin_notes ? el("p", { class: "team-note" }, el("strong", {}, "Team note: "), r.admin_notes) : null,
          el("div", { class: "button-row" },
            open && r.status === "pending" ? el("button", { class: "subtle", type: "button", onClick: () => noteDialog(r, "approved") }, "Approve") : null,
            open ? el("button", { class: "subtle", type: "button", onClick: () => openLauncher({
              organization_type: r.category === "station" ? "radio" : r.category,
              query: [r.genre, requestCategoryLabel(r.category).toLowerCase(), r.region].filter(Boolean).join(" "),
              genre: r.genre || "", region: r.region || "" }) }, "Launch discovery") : null,
            open ? el("button", { class: "primary", type: "button", onClick: () => fulfilDialog(r, load) }, "Fulfil…") : null,
            open ? el("button", { class: "subtle danger-text", type: "button", onClick: () => noteDialog(r, "declined") }, "Decline") : null,
            el("button", { class: "linkish", type: "button", onClick: () => noteDialog(r, null) }, "Add note")));
      })));
    } catch (error) {
      list.replaceChildren(errorState(error, load));
    }
  }

  host.replaceChildren(el("section", { class: "card" }, el("h2", {}, "Discovery requests"),
    el("p", { class: "dim" }, `Requests from Pro and Label users. Categories: ${REQUEST_CATEGORIES.map(([, l]) => l).join(", ")}.`),
    filters, list));
  load();
}

/* -- Audit log ------------------------------------------------------------ */

const AUDIT_TONES = { user: "violet", vault: "cyan", request: "amber", discovery: "green", record: "magenta" };

function auditTab(host) {
  stopPolling();
  let state = { action: "", limit: 50, offset: 0 };
  const list = el("div", {}, loadingState());
  const actionSelect = select("action", [["", "All actions"], ["user.update", "User changes"], ["vault.release", "Vault releases"],
    ["request.update", "Request decisions"], ["request.fulfil", "Request fulfilment"], ["discovery.launch", "Discovery launches"],
    ["discovery.refused", "Refused launches"], ["record.delete", "Deletes"]], "");
  actionSelect.addEventListener("change", () => { state = { ...state, action: actionSelect.value, offset: 0 }; load(); });

  async function load() {
    list.replaceChildren(loadingState());
    try {
      const data = await api.adminAudit(compact(state));
      const rows = data.entries || [];
      if (!rows.length) { list.replaceChildren(emptyState({ title: "No audit entries yet." })); return; }
      list.replaceChildren(
        resultSummary({ total: data.total, offset: data.offset, count: rows.length, noun: "entry", nounPlural: "entries" }),
        el("div", { class: "audit-list audit-timeline" }, rows.map((row) => el("details", { class: "audit-row" },
          el("summary", {},
            el("span", { class: `status-pill tone-${AUDIT_TONES[String(row.action).split(".")[0]] || "slate"} audit-action` }, row.action),
            el("span", { class: "audit-main" },
              el("span", {}, `${row.target_type || ""} ${row.target_id ? "· " + String(row.target_id).slice(0, 80) : ""}`),
              el("span", { class: "dim small" }, `by ${row.actor_email || "system"}`)),
            el("time", { class: "dim small", datetime: row.created_at }, fmtDate(row.created_at))),
          el("div", { class: "two-col" },
            el("div", {}, el("h3", {}, "Before"), el("pre", { class: "json" }, row.before_state == null ? "—" : JSON.stringify(row.before_state, null, 2))),
            el("div", {}, el("h3", {}, "After"), el("pre", { class: "json" }, row.after_state == null ? "—" : JSON.stringify(row.after_state, null, 2))))))),
        pagination({ total: data.total, limit: data.limit, offset: data.offset,
          onPage: (offset) => { state.offset = offset; load(); } }));
    } catch (error) {
      list.replaceChildren(errorState(error, load));
    }
  }
  host.replaceChildren(el("section", { class: "card" }, el("h2", {}, "Audit log"),
    el("p", { class: "dim" }, "Every privileged action, newest first. Entries are never edited or deleted."),
    el("div", { class: "filter-bar" }, field("Action", actionSelect)), list));
  load();
}

/* -- Shell ---------------------------------------------------------------- */

export function renderAdminView(root) {
  const panel = el("div", { class: "admin-panel" }, loadingState("Checking access…"));
  const tabBar = el("div", { class: "segmented console-tabs", role: "tablist", "aria-label": "Admin tools" });
  root.append(pageHead("Admin · operations console", "Admin Chamber", "Discovery, vault releases, plans, requests and the audit trail."), tabBar, panel);

  function show(tab, preset) {
    for (const button of tabBar.querySelectorAll("button")) {
      const active = button.dataset.tab === tab;
      button.className = active ? "seg active" : "seg";
      button.setAttribute("aria-selected", String(active));
    }
    if (tab === "discovery") discoveryTab(panel, preset);
    else if (tab === "vault") vaultTab(panel);
    else if (tab === "queue") queueTab(panel);
    else if (tab === "users") usersTab(panel);
    else if (tab === "requests") requestsTab(panel, (p) => show("discovery", p));
    else auditTab(panel);
    playViewEnter(panel);
  }

  // On narrow screens the tab bar scrolls sideways: fade whichever edge has
  // more tabs beyond it, so it is clear the row continues.
  const syncScrollHint = () => {
    const overflow = tabBar.scrollWidth - tabBar.clientWidth;
    tabBar.classList.toggle("can-scroll-left", overflow > 1 && tabBar.scrollLeft > 1);
    tabBar.classList.toggle("can-scroll-right", overflow > 1 && tabBar.scrollLeft < overflow - 1);
  };
  tabBar.addEventListener("scroll", syncScrollHint, { passive: true });
  if (typeof ResizeObserver === "function") new ResizeObserver(syncScrollHint).observe(tabBar);

  currentUser().then((user) => {
    if (!user || !user.is_admin) {
      panel.replaceChildren(emptyState({ title: "Admin access required",
        body: "This area is only available to MIE administrators." }));
      return;
    }
    tabBar.replaceChildren(...TABS.map(([id, label]) => el("button", { type: "button", role: "tab",
      class: "seg", dataset: { tab: id }, onClick: (event) => {
        show(id);
        event.currentTarget.scrollIntoView({ block: "nearest", inline: "nearest" });
      } }, label)));
    show("discovery");
    syncScrollHint();
  });
}
