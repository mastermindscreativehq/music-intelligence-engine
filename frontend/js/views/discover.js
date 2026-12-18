/* Discovery hub (#/discover): every category in one place.
 *
 * Each tile shows the real number of records the caller can browse in that
 * category (the list endpoint's own total, scoped by plan), then opens the
 * category page that owns its filters. Signed out, the totals are the public
 * preview pool. Nothing is estimated. */

import { api } from "../api.js";
import { el } from "../dom.js";
import { djsHref, stationsHref, targetCategoryHref } from "../router.js";
import { currentPlan, PLAN_NAMES } from "../session.js";
import { pageHead } from "../ui.js";
import { TARGET_CATEGORIES } from "./categories.js";
import { openRequestModal } from "./discoveryRequest.js";

const CORE = [
  { key: "stations", label: "Radio stations", href: stationsHref,
    lead: "College, community and commercial stations with the submission routes they publish.",
    fetch: () => api.stations({ limit: 1 }) },
  { key: "djs", label: "DJs", href: djsHref,
    lead: "Radio hosts and independent DJs, with their programmes and channels.",
    fetch: () => api.djs({ limit: 1 }) },
];

function tile({ label, lead, href }, countNode) {
  return el("a", { class: "category-tile", href },
    el("div", { class: "category-tile-head" }, el("strong", {}, label), countNode),
    el("p", { class: "dim" }, lead),
    el("span", { class: "linkish" }, "Browse →"));
}

export function renderDiscoverView(root) {
  const signedIn = api.isLoggedIn();
  const planLine = el("p", { class: "dim" });
  const grid = el("div", { class: "category-grid" });
  const entries = [
    ...CORE,
    ...TARGET_CATEGORIES.map((c) => ({ key: c.id, label: c.label, lead: c.lead,
      href: targetCategoryHref(c.id),
      fetch: () => api.industryTargets({ category: c.id, limit: 1 }) })),
  ];
  for (const entry of entries) {
    const count = el("span", { class: "count-pill", "aria-label": `${entry.label}: loading` }, "…");
    grid.append(tile(entry, count));
    entry.fetch().then((data) => {
      const total = Number(data.total || 0);
      count.textContent = total.toLocaleString();
      count.setAttribute("aria-label", `${total} ${entry.label} available`);
    }).catch(() => {
      count.textContent = "—";
      count.title = "Could not load this count";
    });
  }
  root.append(
    pageHead("Discover", "Find the right people for your music",
      signedIn
        ? "Counts show the records available in your plan's pool. Open a category to search, filter and prepare outreach."
        : "Counts show the public preview. Sign in to see contact details, submission routes and your plan's full pool."),
    planLine, grid);
  if (signedIn) {
    currentPlan().then((report) => {
      const plan = report.plan || {};
      const allowance = report.discovery_requests || {};
      planLine.replaceChildren(
        el("span", {}, `You are on the ${PLAN_NAMES[plan.id] || plan.name} plan. `),
        allowance.allowed
          ? el("button", { class: "linkish", type: "button", onClick: () => openRequestModal() },
            "Need something specific? Request custom discovery.")
          : el("a", { class: "linkish", href: "#/plans" }, "Compare plans for more discovery access."));
    }).catch(() => {});
  }
}
