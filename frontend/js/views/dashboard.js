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
import { el } from "../dom.js";
import {
  discoverHref,
  djsHref,
  outreachHistoryHref,
  outreachHref,
  plansHref,
  stationsHref,
  targetCategoryHref,
  tracksHref,
} from "../router.js";
import { currentPlan, PLAN_NAMES } from "../session.js";
import { emptyState, errorState, loadingState, pageHead } from "../ui.js";
import { statusChip } from "./outreachRecords.js";

function statTile(label, value, href) {
  const body = el("div", { class: "stat-body" },
    el("div", { class: "stat-value" }, String(value ?? "—")),
    el("div", { class: "dim" }, label));
  return href
    ? el("a", { class: "card stat-tile", href }, body)
    : el("div", { class: "card stat-tile" }, body);
}

function alertLine(text, href, actionLabel) {
  return el("div", { class: "alert-row" },
    el("span", {}, text),
    el("a", { class: "linkish", href }, actionLabel || "Go →"));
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

  const planCard = el("section", { class: "card plan-card" },
    el("h2", {}, "Your plan"), loadingState());
  const directory = el("div", { class: "stat-grid" }, loadingState("Loading your pool…"));
  const outreach = el("div", { class: "stat-grid" }, loadingState("Loading outreach…"));
  const recent = el("section", { class: "card" }, el("h2", {}, "Recent activity"), loadingState());
  const alerts = el("section", { class: "card" }, el("h2", {}, "Needs attention"), loadingState());

  root.append(
    pageHead("Workspace", "Dashboard",
      "Your promotion activity at a glance. Every number comes from your own records."),
    el("div", { class: "dash-grid" },
      el("div", { class: "dash-main" },
        el("h2", { class: "section-title" }, "Outreach"), outreach,
        el("h2", { class: "section-title" }, "Discovery pool"), directory,
        recent),
      el("div", { class: "dash-side" }, planCard, alerts,
        el("section", { class: "card" },
          el("h2", {}, "Quick paths"),
          el("div", { class: "stack-links" },
            el("a", { class: "linkish", href: discoverHref }, "Discovery hub →"),
            el("a", { class: "linkish", href: tracksHref }, "My music →"),
            el("a", { class: "linkish", href: outreachHref }, "Active outreach →"),
            el("a", { class: "linkish", href: outreachHistoryHref() }, "Outreach history →"))))));

  // Plan + pool: GET /plan reports the caller's real limits and how many
  // records each category's pool holds for them.
  currentPlan().then((report) => {
    const plan = report.plan || {};
    const usage = report.usage || {};
    const requests = report.discovery_requests || {};
    planCard.replaceChildren(
      el("h2", {}, "Your plan"),
      el("p", { class: "plan-name" }, PLAN_NAMES[plan.id] || plan.name || "—",
        plan.is_admin ? el("span", { class: "badge badge-accent" }, "admin") : null),
      el("p", { class: "dim" }, requests.allowed
        ? (requests.monthly_quota
          ? `${requests.used_this_month} of ${requests.monthly_quota} custom discovery requests used this month.`
          : "Custom discovery requests available.")
        : "Custom discovery requests are part of Pro and Label."),
      el("a", { class: "linkish", href: plansHref }, "Plan details →"));
    directory.replaceChildren(
      ...[["stations", "radio stations", stationsHref], ["djs", "DJs", djsHref],
       ["industry_targets", "industry targets", targetCategoryHref(null)]].map(([key, label, href]) => {
        const row = usage[key] || {};
        const capNote = row.limit !== null && row.limit !== undefined
          ? `of up to ${Number(row.limit).toLocaleString()}` : "unlimited (admin)";
        return statTile(`${label} in your pool · ${capNote}`, row.available ?? "—", href);
      }));
  }).catch((error) => {
    planCard.replaceChildren(el("h2", {}, "Your plan"), errorState(error));
    directory.replaceChildren(errorState(error));
  });

  // Outreach: one total per status from the list endpoint (exact, not a
  // sample), plus the newest records for the activity feed.
  const statuses = ["ready", "sent", "responded", "follow_up"];
  Promise.all([
    api.listOutreach({ limit: 8 }),
    ...statuses.map((status) => api.listOutreach({ status, limit: 1 })),
    api.tracks({ limit: 1 }).catch(() => null),
  ]).then(([latest, ready, sent, responded, followUp, tracksData]) => {
    const total = latest.total ?? (latest.outreach || []).length;
    const count = (data) => Number(data.total || 0);
    const replyRate = count(sent) + count(responded) + count(followUp)
      ? Math.round((count(responded) / (count(sent) + count(responded) + count(followUp))) * 100) : null;
    outreach.replaceChildren(
      statTile("outreach records", total, outreachHistoryHref()),
      statTile("prepared, not sent", count(ready), outreachHref),
      statTile("sent, awaiting reply", count(sent), outreachHref),
      statTile("responses received", count(responded), outreachHref),
      statTile("follow-ups due", count(followUp), outreachHref),
      statTile("replied, of records sent", replyRate === null ? "—" : `${replyRate}%`, outreachHistoryHref()));
    const records = latest.outreach || [];
    recent.replaceChildren(el("h2", {}, "Recent activity"),
      records.length
        ? el("div", { class: "recent-list" }, records.map((r) =>
          el("div", { class: "recent-row" },
            statusChip(r.status),
            el("span", {}, (r.recipient && (r.recipient.organization || r.recipient.name)) || r.outreach_id),
            r.track && (r.track.title || r.track.original_filename)
              ? el("span", { class: "dim" }, `· ${r.track.title || r.track.original_filename}`) : null,
            el("span", { class: "dim recent-when" },
              new Date(r.updated_at || r.created_at).toLocaleString()))))
        : emptyState({ title: "No outreach yet.", body: "Pick a target in the Discovery hub and prepare your first pitch.",
          action: el("a", { class: "buttonish primary", href: discoverHref }, "Start discovering") }));
    const trackTotal = tracksData ? (tracksData.total ?? (tracksData.tracks || []).length) : null;
    const items = [];
    if (count(followUp)) items.push(alertLine(`${count(followUp)} outreach record${count(followUp) === 1 ? "" : "s"} marked for follow-up.`, outreachHref, "Follow up →"));
    if (count(ready)) items.push(alertLine(`${count(ready)} prepared record${count(ready) === 1 ? "" : "s"} not sent yet.`, outreachHref, "Review →"));
    if (trackTotal === 0) items.push(alertLine("Add a release in My music so outreach can reference it.", tracksHref, "My music →"));
    alerts.replaceChildren(el("h2", {}, "Needs attention"),
      items.length ? el("div", { class: "alert-list" }, items)
        : el("p", { class: "dim" }, "Nothing needs attention right now."));
  }).catch((error) => {
    outreach.replaceChildren(errorState(error));
    recent.replaceChildren(el("h2", {}, "Recent activity"), errorState(error));
    alerts.replaceChildren(el("h2", {}, "Needs attention"), el("p", { class: "dim" }, "Unavailable."));
  });
}
