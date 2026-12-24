/* Dashboard (#/) — lightweight overview, never operational.
 *
 * Two audiences, one route:
 *   signed-out  -> the public landing page (what the app does + sign in)
 *   signed-in   -> a read-only overview of the operator's own workspace
 *
 * Every signed-in number comes from the real backend endpoints; nothing here
 * stages or changes anything. Operations happen on their dedicated pages
 * (Stations / My music / Outreach). */

import { api, ApiError } from "../api.js";
import { barList, columns, donut, gauge } from "../charts.js";
import { el, svg } from "../dom.js";
import { countUp } from "../motion.js";
import {
  discoverHref,
  djsHref,
  opportunitiesHref,
  outreachHistoryHref,
  outreachHref,
  plansHref,
  profileHref,
  requestsHref,
  stationsHref,
  targetCategoryHref,
  tracksHref,
} from "../router.js";
import { currentPlan, currentUser, PLAN_NAMES } from "../session.js";
import { emptyState, errorState, errorText, skeleton } from "../ui.js";
import { statusChip } from "./outreachRecords.js";
import { budgetGauge, budgetHeadline, budgetRows } from "./budgetSummary.js";

// Line icons for the KPI cards (decorative; the label carries the meaning).
const ICONS = {
  stack: "M4 7l8-4 8 4-8 4-8-4zm0 5l8 4 8-4M4 17l8 4 8-4",
  draft: "M5 19h4L19 9l-4-4L5 15v4zM13 7l4 4",
  send: "M4 12l16-8-6 16-3-7-7-1z",
  reply: "M10 8L4 13l6 5M4 13h10a6 6 0 016 6",
  clock: "M12 7v5l3 2M12 21a9 9 0 110-18 9 9 0 010 18z",
  pulse: "M3 12h4l3-7 4 14 3-7h4",
};

function icon(name) {
  return el("span", { class: "kpi-icon", "aria-hidden": "true" },
    svg("svg", { viewBox: "0 0 24 24" }, svg("path", { d: ICONS[name] })));
}

/* One KPI card. `value` is a real number from the API (or null for "—");
 * it counts up from zero once, then stays put. */
function kpi({ label, value, note, href, tone = "cyan", iconName = "stack", format }) {
  const number = el("span", { class: "kpi-value" }, "—");
  countUp(number, value, { format });
  const body = [
    el("div", { class: "kpi-head" }, el("span", { class: "kpi-label" }, label), icon(iconName)),
    number,
    note ? el("span", { class: "kpi-note" }, note) : null,
  ];
  return href
    ? el("a", { class: `card kpi tone-${tone}`, href }, body)
    : el("div", { class: `card kpi tone-${tone}` }, body);
}

function attentionItem(text, href, actionLabel) {
  return el("div", { class: "attention-item" },
    el("span", {}, text),
    el("a", { class: "linkish", href }, actionLabel || "Go →"));
}

function cardHead(title, ...extra) {
  return el("div", { class: "card-head" }, el("h2", {}, title), ...extra);
}

const STATUS_TONES = {
  ready: "slate", sent: "cyan", responded: "green", follow_up: "amber",
  failed: "magenta", closed: "slate", opened_in_email: "violet",
};

function relativeTime(value) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  const minutes = Math.round((Date.now() - date.getTime()) / 60000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours} h ago`;
  const days = Math.round(hours / 24);
  if (days < 14) return `${days} d ago`;
  return date.toLocaleDateString();
}

/* Records created per day over the last `days` days, from the newest records
 * the list endpoint returned (it orders by created_at, newest first). The
 * series is exact unless the page was full AND its oldest record is still
 * inside the window; that case is reported so the chart never overstates. */
function dailySeries(records, total, days = 14) {
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const series = [];
  for (let i = days - 1; i >= 0; i -= 1) {
    const day = new Date(today);
    day.setDate(today.getDate() - i);
    series.push({ day, value: 0,
      label: day.toLocaleDateString(undefined, { month: "short", day: "numeric" }),
      short: i % 2 === 0 ? String(day.getDate()) : "" });
  }
  const first = series[0].day.getTime();
  for (const r of records) {
    const created = new Date(r.created_at);
    if (Number.isNaN(created.getTime()) || created.getTime() < first) continue;
    const index = Math.floor((created.getTime() - first) / 86400000);
    if (series[index]) series[index].value += 1;
  }
  const oldest = records.length ? new Date(records[records.length - 1].created_at).getTime() : Infinity;
  const partial = records.length < total && oldest >= first;
  return { series, partial };
}

// Public landing page (signed out). Plain, honest description of what this
// deployment does, the two open directories, and the single real next step
// (sign in with Google). No marketing claims that aren't true of the product.
function signInButton(label) {
  const status = el("span", { class: "account-status" });
  const signIn = el("button", {
    class: "primary",
    onClick: async () => {
      signIn.disabled = true;
      status.replaceChildren("Opening Google…");
      try {
        const res = await api.googleStart();
        if (res && res.auth_url) {
          window.location.assign(res.auth_url);
          return;
        }
        throw new Error("no authorization URL returned");
      } catch (error) {
        const detail = error instanceof ApiError ? error.message : String(error);
        status.replaceChildren(
          el("span", { class: "banner-error", role: "alert" }, detail));
        signIn.disabled = false;
      }
    },
  }, label);
  return { signIn, status };
}

function featureCard(title, body) {
  return el("article", { class: "feature-card" },
    el("h3", {}, title),
    el("p", {}, body));
}

function landingPage() {
  const { signIn, status } = signInButton("Sign in with Google");
  return el("div", { class: "landing" },
    el("section", { class: "landing-hero" },
      el("p", { class: "landing-kicker" }, "Music promotion workspace"),
      el("h1", { class: "landing-title" },
        "Discover the right people for your music."),
      el("p", { class: "landing-lead" },
        "Music Intelligence Engine finds radio stations, DJs, playlist curators, "
        + "creators, blogs, labels and festivals from public sources, shows the "
        + "contact and submission routes it can verify, and helps you prepare "
        + "and track outreach that references your own releases."),
      el("div", { class: "landing-cta" },
        signIn,
        el("a", { class: "buttonish", href: discoverHref }, "Explore the directory"),
        el("a", { class: "buttonish", href: plansHref }, "See plans")),
      status,
      el("p", { class: "landing-fine" },
        "A public preview of the directory is open to everyone. Signing in with "
        + "Google unlocks your releases, your outreach records, and sending "
        + "from your own connected mailbox.")),
    el("section", { class: "landing-features" },
      featureCard("Discover",
        "Search radio stations and independent DJs, with the contact and "
        + "submission routes each one actually publishes."),
      featureCard("Prepare",
        "Write outreach that references your release, its listening link and "
        + "its story. Nothing about your music is invented."),
      featureCard("Send & track", 
        "Send from your own connected mailbox and keep a record of every "
        + "attempt, response and follow-up.")),
    el("section", { class: "card landing-start" },
      el("h2", {}, "How it works"),
      el("ol", { class: "landing-steps" },
        el("li", {}, "Browse the public directories to find a fit."),
        el("li", {}, "Sign in and add your releases in My music."),
        el("li", {}, "Prepare outreach, then connect your mailbox to send.")),
      el("div", { class: "actions-row" },
        el("a", { class: "buttonish subtle", href: stationsHref },
          "Browse stations"),
        el("a", { class: "buttonish subtle", href: djsHref },
          "Browse DJs"))));
}

export function renderDashboardView(root) {
  if (!api.isLoggedIn()) {
    root.append(landingPage());
    return;
  }

  const greeting = el("h1", {}, "Command centre");
  const heroMeta = el("div", { class: "hero-meta" },
    el("span", { class: "live-dot" }, "Live workspace data"));
  const kpis = el("div", { class: "kpi-grid" }, skeleton({ kind: "tiles", count: 6, label: "Loading outreach metrics…" }));
  const pipeline = el("section", { class: "card" }, cardHead("Outreach pipeline"), skeleton());
  const activity = el("section", { class: "card" }, cardHead("Outreach activity · last 14 days"), skeleton());
  const pool = el("section", { class: "card" }, cardHead("Discovery pool"), skeleton());
  const planCard = el("section", { class: "card plan-card" }, cardHead("Plan & usage"), skeleton());
  const recent = el("section", { class: "card" }, cardHead("Recent activity"), skeleton({ count: 4 }));
  const alerts = el("section", { class: "card" }, cardHead("Needs attention"), skeleton({ count: 2 }));
  const ops = el("div");

  root.append(
    el("section", { class: "hero-strip" },
      el("div", {},
        el("p", { class: "section-label" }, "Workspace"),
        greeting,
        el("p", { class: "lead" },
          "Your promotion activity at a glance. Every number comes from your own records.")),
      heroMeta),
    kpis,
    el("div", { class: "panel-grid" }, pipeline, activity),
    el("div", { class: "panel-grid" }, pool, planCard),
    ops,
    el("div", { class: "panel-grid" }, recent,
      el("div", {}, alerts,
        el("section", { class: "card" },
          cardHead("Quick navigation"),
          el("div", { class: "quick-grid" },
            [["Discovery hub", "Every category", discoverHref],
              ["Opportunities", "Ranked for a release", opportunitiesHref],
              ["My music", "Releases & links", tracksHref],
              ["Outreach", "Active pitches", outreachHref],
              ["History", "Full ledger", outreachHistoryHref()],
              ["Requests", "Custom discovery", requestsHref]]
              .map(([title, sub, href]) => el("a", { class: "quick-tile", href },
                el("strong", {}, title), el("span", {}, sub))))))));

  currentUser().then((user) => {
    if (!user) return;
    const first = String(user.name || "").trim().split(/\s+/)[0];
    if (first) greeting.textContent = `Welcome back, ${first}`;
    if (user.is_admin) renderOpsCard(ops);
  });

  // Plan + pool: GET /plan reports the caller's real limits and how many
  // records each category's pool holds for them.
  currentPlan().then((report) => {
    const plan = report.plan || {};
    const usage = report.usage || {};
    const requests = report.discovery_requests || {};
    heroMeta.append(el("span", { class: "badge badge-accent" }, `${PLAN_NAMES[plan.id] || plan.name || "—"} plan`));
    const quota = requests.monthly_quota;
    planCard.replaceChildren(
      cardHead("Plan & usage", el("a", { class: "linkish", href: plansHref }, "Plan details →")),
      el("div", { class: "plan-usage" },
        el("p", { class: "plan-name" }, PLAN_NAMES[plan.id] || plan.name || "—",
          plan.is_admin ? el("span", { class: "badge badge-accent" }, "admin") : null),
        requests.allowed && quota
          ? gauge(requests.used_this_month || 0, quota,
            { label: `${requests.used_this_month} of ${quota} custom discovery requests used this month` })
          : null,
        el("p", { class: "dim" }, requests.allowed
          ? (quota
            ? `${requests.used_this_month} of ${quota} custom discovery requests used this month.`
            : "Custom discovery requests available.")
          : "Custom discovery requests are part of Pro and Label."),
        plan.note ? el("p", { class: "dim small" }, plan.note) : null));
    const rows = [["stations", "Radio stations", stationsHref, "cyan"], ["djs", "DJs", djsHref, "violet"],
      ["industry_targets", "Industry targets", targetCategoryHref(null), "magenta"]].map(([key, label, href, tone]) => {
      const row = usage[key] || {};
      const capNote = row.limit !== null && row.limit !== undefined
        ? `in your pool, of up to ${Number(row.limit).toLocaleString()}` : "in your pool · unlimited (admin)";
      return { label, value: row.available ?? 0, href, tone,
        note: row.assigned_to_you ? `${capNote} · ${row.assigned_to_you} assigned to you` : capNote };
    });
    pool.replaceChildren(cardHead("Discovery pool", el("a", { class: "linkish", href: discoverHref }, "Discovery hub →")),
      barList(rows, { title: "Records available in your pool by category" }));
  }).catch((error) => {
    planCard.replaceChildren(cardHead("Plan & usage"), errorState(error));
    pool.replaceChildren(cardHead("Discovery pool"), errorState(error));
  });

  // Outreach: one exact total per status from the list endpoint, plus the
  // newest records (for the timeline and the 14-day activity chart).
  const statuses = ["ready", "sent", "responded", "follow_up"];
  Promise.all([
    api.listOutreach({ limit: 200 }),
    ...statuses.map((status) => api.listOutreach({ status, limit: 1 })),
    api.tracks({ limit: 1 }).catch(() => null),
  ]).then(([latest, ready, sent, responded, followUp, tracksData]) => {
    const records = latest.outreach || [];
    const total = Number(latest.total ?? records.length);
    const count = (data) => Number(data.total || 0);
    const contacted = count(sent) + count(responded) + count(followUp);
    const replyRate = contacted ? Math.round((count(responded) / contacted) * 100) : null;
    kpis.replaceChildren(
      kpi({ label: "Outreach records", value: total, href: outreachHistoryHref(), iconName: "stack", tone: "violet" }),
      kpi({ label: "Prepared", value: count(ready), note: "not sent yet", href: outreachHref, iconName: "draft", tone: "cyan" }),
      kpi({ label: "Sent", value: count(sent), note: "awaiting reply", href: outreachHref, iconName: "send", tone: "cyan" }),
      kpi({ label: "Responses", value: count(responded), href: outreachHref, iconName: "reply", tone: "green" }),
      kpi({ label: "Follow-ups due", value: count(followUp), href: outreachHref, iconName: "clock", tone: "amber" }),
      kpi({ label: "Reply rate", value: replyRate, note: "of records contacted", href: outreachHistoryHref(),
        iconName: "pulse", tone: "magenta", format: (n) => `${Math.round(n)}%` }));

    const known = count(ready) + count(sent) + count(responded) + count(followUp);
    const segments = [
      { label: "Prepared", value: count(ready), tone: "slate" },
      { label: "Sent", value: count(sent), tone: "cyan" },
      { label: "Responded", value: count(responded), tone: "green" },
      { label: "Follow-up", value: count(followUp), tone: "amber" },
    ];
    if (total > known) segments.push({ label: "Closed / other", value: total - known, tone: "violet" });
    pipeline.replaceChildren(cardHead("Outreach pipeline"),
      total
        ? donut(segments, { centerLabel: "records", title: "Outreach records by status" })
        : emptyState({ title: "No outreach yet.", body: "Prepared, sent and answered pitches will chart here." }));

    const { series, partial } = dailySeries(records, total);
    const inWindow = series.reduce((sum, d) => sum + d.value, 0);
    activity.replaceChildren(cardHead("Outreach activity · last 14 days",
      el("span", { class: "dim small" }, `${inWindow} record${inWindow === 1 ? "" : "s"} created`)),
    columns(series, { title: "Outreach records created per day" }),
    el("p", { class: "chart-note" }, partial
      ? `Based on your newest ${records.length} records; older days in this window may be undercounted.`
      : "Records created per day, from your outreach ledger."));

    recent.replaceChildren(cardHead("Recent activity", el("a", { class: "linkish", href: outreachHistoryHref() }, "Full history →")),
      records.length
        ? el("ol", { class: "timeline" }, records.slice(0, 8).map((r) => {
          const dot = el("span", { class: `timeline-dot tone-${STATUS_TONES[r.status] || "cyan"}`, "aria-hidden": "true" });
          const when = r.updated_at || r.created_at;
          return el("li", { class: "timeline-item" }, dot,
            el("div", { class: "timeline-body" },
              el("div", { class: "timeline-title" },
                el("strong", {}, (r.recipient && (r.recipient.organization || r.recipient.name)) || r.outreach_id),
                statusChip(r.status)),
              r.track && (r.track.title || r.track.original_filename)
                ? el("span", { class: "dim small" }, r.track.title || r.track.original_filename) : null,
              el("time", { class: "timeline-when", datetime: when, title: new Date(when).toLocaleString() }, relativeTime(when))));
        }))
        : emptyState({ title: "No outreach yet.", body: "Pick a target in the Discovery hub and prepare your first pitch.",
          action: el("a", { class: "buttonish primary", href: discoverHref }, "Start discovering") }));

    const trackTotal = tracksData ? (tracksData.total ?? (tracksData.tracks || []).length) : null;
    const items = [];
    if (count(followUp)) items.push(attentionItem(`${count(followUp)} outreach record${count(followUp) === 1 ? "" : "s"} marked for follow-up.`, outreachHref, "Follow up →"));
    if (count(ready)) items.push(attentionItem(`${count(ready)} prepared record${count(ready) === 1 ? "" : "s"} not sent yet.`, outreachHref, "Review →"));
    if (trackTotal === 0) items.push(attentionItem("Add a release in My music so outreach can reference it.", tracksHref, "My music →"));
    alerts.replaceChildren(cardHead("Needs attention"),
      items.length ? el("div", { class: "attention-list" }, items)
        : el("p", { class: "dim" }, "Nothing needs attention right now."),
      el("p", { class: "dim small" }, el("a", { class: "linkish", href: profileHref }, "Profile & mailbox settings →")));
  }).catch((error) => {
    kpis.replaceChildren(errorState(error));
    pipeline.replaceChildren(cardHead("Outreach pipeline"), errorState(error));
    activity.replaceChildren(cardHead("Outreach activity · last 14 days"), errorState(error));
    recent.replaceChildren(cardHead("Recent activity"), errorState(error));
    alerts.replaceChildren(cardHead("Needs attention"), el("p", { class: "dim" }, "Unavailable."));
  });
}

const JOB_LABELS = {
  radio: "Radio stations", dj: "DJs", playlist_curator: "Playlist curators",
  influencer_creator: "Influencers & creators", music_blog: "Music blogs",
  label_ar: "Labels & A&R", festival_event: "Festivals & events", other_target: "Other industry targets",
};

/* Admin-only summary of the discovery console: today's shared search budget
 * and the newest jobs (GET /admin/discovery/jobs; the server refuses anyone
 * else, this card is only drawn for admins). */
function renderOpsCard(host) {
  const card = el("section", { class: "card" },
    cardHead("Discovery operations", el("a", { class: "linkish", href: "#/admin" }, "Admin Chamber →")),
    skeleton({ count: 2 }));
  host.replaceChildren(card);
  api.discoveryJobs({ limit: 3 }).then((data) => {
    const s = data.spend || {};
    const jobs = data.jobs || [];
    card.replaceChildren(
      cardHead("Discovery operations", el("a", { class: "linkish", href: "#/admin" }, "Admin Chamber →")),
      el("div", { class: "console-grid" },
        el("div", { class: "job-list" }, jobs.length
          ? jobs.map((job) => el("div", { class: "job-card" },
            el("div", { class: "job-head" },
              el("div", { class: "job-title" }, el("strong", {}, JOB_LABELS[job.organization_type] || String(job.organization_type || "").replace(/_/g, " ")),
                el("span", { class: "dim small" }, new Date(job.started_at).toLocaleString())),
              el("span", { class: "dim" }, `${job.records_ingested ?? 0} saved · ${String(job.status || "").replace(/_/g, " ")}`))))
          : el("p", { class: "dim" }, "No discovery jobs yet.")),
        el("div", { class: "budget-panel" },
          gauge(budgetGauge(s).used, budgetGauge(s).max, { label: budgetGauge(s).label }),
          el("p", { class: s.blocked_by ? "danger-text small" : "dim small" }, budgetHeadline(s)),
          el("dl", { class: "kv" }, budgetRows(s).map(([k, v]) => [el("dt", {}, k), el("dd", {}, v)]).flat()))));
  }).catch((error) => {
    card.replaceChildren(
      cardHead("Discovery operations", el("a", { class: "linkish", href: "#/admin" }, "Admin Chamber →")),
      el("p", { class: "dim" }, errorText(error)));
  });
}
