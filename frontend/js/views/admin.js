/* Admin Chamber (#/admin): the private operational control center.
 *
 * Five tools, each backed by an admin-only endpoint (401 signed out, 403 for
 * every non-admin, checked on the server; hiding this page is never the
 * security boundary). Every change is written to the admin audit log by the
 * backend, and the Audit log tab reads it back.
 *
 *   Discovery     launch a discovery job under the shared SerpAPI budget and
 *                 watch it run (GET /admin/discovery/jobs, polled while active)
 *   Vault         search records, select them, and move them between tiers or
 *                 assign them, with confirmation and the Starter-pool cap
 *   Users         search users and change plans and admin roles
 *   Requests      review, approve, decline, annotate and fulfil requests
 *   Audit log     who did what, with before/after state */

import { api, ApiError } from "../api.js";
import { chips, el } from "../dom.js";
import { currentUser } from "../session.js";
import {
  confirmDialog, emptyState, errorState, errorText, field, loadingState,
  modal, pageHead, pagination, resultSummary, select, toast,
} from "../ui.js";
import { REQUEST_CATEGORIES, requestCategoryLabel } from "./categories.js";
import { statusBadge } from "./requests.js";

const TABS = [
  ["discovery", "Discovery launcher"],
  ["vault", "Vault release manager"],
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

function compact(payload) {
  const out = {};
  for (const [k, v] of Object.entries(payload)) {
    if (v === "" || v === null || v === undefined) continue;
    out[k] = v;
  }
  return out;
}

/* -- Discovery launcher --------------------------------------------------- */

function discoveryTab(host, preset = {}) {
  stopPolling();
  const orgType = select("organization_type", ORG_TYPES, preset.organization_type || "radio");
  const input = (name, placeholder, value = "") => el("input", { name, placeholder, value, autocomplete: "off" });
  const query = input("query", "e.g. indie rock college radio stations", preset.query || "");
  query.required = true;
  const stationType = field("Station type", input("station_type", "college, community…"));
  const spend = el("div", { class: "spend-panel" }, loadingState("Loading budget…"));
  const jobs = el("div", {}, loadingState("Loading jobs…"));
  const status = el("p", { class: "form-status", role: "status" });
  const submit = el("button", { class: "primary", type: "submit" }, "Launch discovery");
  const syncType = () => { stationType.hidden = orgType.value !== "radio"; };
  orgType.addEventListener("change", syncType);
  syncType();

  const form = el("form", { class: "filter-bar", onSubmit: async (event) => {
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
      const s = data.spend || {};
      const pct = s.daily_budget ? Math.min(100, Math.round((s.used / s.daily_budget) * 100)) : 0;
      const bar = el("span", { class: "meter-fill" });
      bar.style.width = `${pct}%`;
      spend.replaceChildren(
        el("div", { class: "usage-head" }, el("strong", {}, `SerpAPI budget · ${s.day} (UTC)`),
          el("span", { class: "dim" }, `${s.used} of ${s.daily_budget} requests used · ${s.remaining} left · max ${s.per_run_max} per run`)),
        el("span", { class: "meter", role: "img", "aria-label": `${s.used} of ${s.daily_budget} requests used` }, bar));
      const rows = data.jobs || [];
      jobs.replaceChildren(rows.length
        ? el("div", { class: "table-wrap" }, el("table", { class: "results" },
          el("thead", {}, el("tr", {}, ["Job", "Status", "Requests", "Found", "Saved", "Duplicates", "Failures", "Started"]
            .map((h) => el("th", { scope: "col" }, h)))),
          el("tbody", {}, rows.map((job) => el("tr", {},
            el("td", {}, el("div", {}, job.organization_type), el("code", { class: "dim small" }, job.run_id)),
            el("td", {}, el("span", { class: `badge ${job.status === "completed" ? "badge-ok" : ACTIVE_JOB.has(job.status) ? "badge-accent" : "badge-warn"}` }, job.status),
              job.error ? el("div", { class: "danger-text small" }, job.error) : null),
            el("td", {}, String(job.queries_run ?? 0)), el("td", {}, String(job.candidates_found ?? 0)),
            el("td", {}, String(job.records_ingested ?? 0)), el("td", {}, String(job.duplicates ?? 0)),
            el("td", {}, String(job.failures ?? 0)), el("td", { class: "dim" }, fmtDate(job.started_at)))))))
        : emptyState({ title: "No discovery jobs yet." }));
      if (rows.some((job) => ACTIVE_JOB.has(job.status))) pollTimer = setTimeout(refresh, 5000);
    } catch (error) {
      jobs.replaceChildren(errorState(error, refresh));
    }
  }

  host.replaceChildren(
    el("section", { class: "card" }, el("h2", {}, "Launch discovery"),
      el("p", { class: "dim" }, "New records land in the vault (vault only) for review. Release them to a pool from the Vault release manager."),
      form),
    el("section", { class: "card" }, spend),
    el("section", { class: "card" }, el("div", { class: "record-head" }, el("h2", {}, "Recent jobs"),
      el("button", { class: "subtle", type: "button", onClick: refresh }, "Refresh")), jobs));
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
      await api.releaseVault(body);
    } catch (error) {
      if (error instanceof ApiError && error.code === "starter_cap_exceeded") {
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
      counts.replaceChildren(
        el("span", {}, tierBadge("free_pool"), ` ${c.free_pool ?? 0} / cap ${data.starter_pool_cap}`),
        el("span", {}, tierBadge("pro_pool"), ` ${c.pro_pool ?? 0}`),
        el("span", {}, tierBadge("vault_only"), ` ${c.vault_only ?? 0}`),
        el("span", {}, el("span", { class: "badge badge-warn" }, "Assigned"), ` ${c.assigned ?? 0}`));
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
            ["Record", "Type / detail", "Location", "Genres", "Tier", "Assigned to"].map((h) => el("th", { scope: "col" }, h)))),
          el("tbody", {}, rows.map((r) => {
            const box = el("input", { type: "checkbox", "data-id": r.record_id, "aria-label": `Select ${r.name}`,
              checked: selected.has(r.record_id) });
            box.addEventListener("change", () => { box.checked ? selected.add(r.record_id) : selected.delete(r.record_id); renderBar(); });
            return el("tr", {},
              el("td", {}, box),
              el("td", {}, el("strong", {}, r.name || "(unnamed)"), el("div", { class: "dim small" }, el("code", {}, r.record_id))),
              el("td", { class: "dim" }, [r.subtype, r.detail].filter(Boolean).join(" · ") || "—"),
              el("td", { class: "dim" }, [r.city, r.state_or_region, r.country].filter(Boolean).join(", ") || "—"),
              el("td", {}, chips((r.genres || []).slice(0, 4))),
              el("td", {}, tierBadge(r.visibility_tier)),
              el("td", { class: "dim" }, r.assigned_user_email || (r.assigned_user_id ? r.assigned_user_id : "—")));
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
      if (!rows.length) { list.replaceChildren(emptyState({ title: "No requests in this view." })); return; }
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
        el("div", { class: "audit-list" }, rows.map((row) => el("details", { class: "audit-row" },
          el("summary", {},
            el("span", { class: "dim" }, fmtDate(row.created_at)), " ",
            el("strong", {}, row.action), " ",
            el("span", {}, `${row.target_type || ""} ${row.target_id ? "· " + String(row.target_id).slice(0, 80) : ""}`), " ",
            el("span", { class: "dim" }, `by ${row.actor_email || "system"}`)),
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
  const tabBar = el("div", { class: "segmented", role: "tablist", "aria-label": "Admin tools" });
  root.append(pageHead("Admin", "Admin Chamber", "Discovery, vault releases, plans, requests and the audit trail."), tabBar, panel);

  function show(tab, preset) {
    for (const button of tabBar.querySelectorAll("button")) {
      const active = button.dataset.tab === tab;
      button.className = active ? "seg active" : "seg";
      button.setAttribute("aria-selected", String(active));
    }
    if (tab === "discovery") discoveryTab(panel, preset);
    else if (tab === "vault") vaultTab(panel);
    else if (tab === "users") usersTab(panel);
    else if (tab === "requests") requestsTab(panel, (p) => show("discovery", p));
    else auditTab(panel);
  }

  currentUser().then((user) => {
    if (!user || !user.is_admin) {
      panel.replaceChildren(emptyState({ title: "Admin access required",
        body: "This area is only available to MIE administrators." }));
      return;
    }
    tabBar.replaceChildren(...TABS.map(([id, label]) => el("button", { type: "button", role: "tab",
      class: "seg", dataset: { tab: id }, onClick: () => show(id) }, label)));
    show("discovery");
  });
}
