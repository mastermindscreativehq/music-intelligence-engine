/* Plans & billing (#/plans).
 *
 * Renders the plan catalog and, when signed in, the caller's plan and pool
 * usage, all from GET /plan. Prices are shown only when the deployment
 * publishes them; online checkout is shown only when a billing provider is
 * configured (it is not yet), so no button pretends to take payment. */

import { api } from "../api.js";
import { el } from "../dom.js";
import { requestsHref } from "../router.js";
import { currentPlan, PLAN_NAMES } from "../session.js";
import { errorState, loadingState, pageHead } from "../ui.js";
import { openRequestModal } from "./discoveryRequest.js";

const CATEGORY_LABELS = { stations: "Radio stations", djs: "DJs", industry_targets: "Industry targets" };

function usageMeter(label, row) {
  const limit = row.limit;
  const available = Number(row.available || 0);
  const pct = limit ? Math.min(100, Math.round((available / limit) * 100)) : 100;
  const bar = el("span", { class: "meter-fill" });
  bar.style.width = `${pct}%`;
  return el("div", { class: "usage-row" },
    el("div", { class: "usage-head" }, el("strong", {}, label),
      el("span", { class: "dim" }, limit === null || limit === undefined
        ? `${available.toLocaleString()} available · no cap (admin)`
        : `${available.toLocaleString()} of ${Number(limit).toLocaleString()}`)),
    el("span", { class: "meter", role: "img", "aria-label": `${label}: ${available} of ${limit ?? "unlimited"}` }, bar),
    row.assigned_to_you ? el("small", { class: "dim" }, `${row.assigned_to_you} assigned exclusively to you`) : null);
}

function planColumn(plan, currentId, billingConfigured) {
  const current = plan.id === currentId;
  let cta;
  if (current) {
    cta = el("span", { class: "badge badge-ok" }, "Your current plan");
  } else if (billingConfigured) {
    // Checkout is added together with the payment provider (billing/README.md).
    cta = el("span", { class: "dim small" }, "Upgrade from the billing section below.");
  } else {
    cta = el("span", { class: "dim small" }, plan.id === "free"
      ? "Included with every account"
      : "Online checkout is not available yet. The MIE team changes plans on request.");
  }
  return el("article", { class: current ? "plan-column current" : "plan-column" },
    el("h3", {}, plan.name),
    el("p", { class: "plan-price" }, plan.price || "Pricing to be announced"),
    el("ul", { class: "plan-features" }, plan.features.map((f) => el("li", {}, f))),
    el("p", { class: "dim small" }, plan.custom_discovery
      ? "Includes custom discovery requests researched by the MIE team."
      : "Custom discovery requests: not included."),
    cta);
}

export function renderPlansView(root) {
  const body = el("div", {}, loadingState("Loading plans…"));
  root.append(pageHead("Account", "Plans & billing",
    "What each plan includes. Every limit shown here is enforced on the server."), body);

  async function load() {
    body.replaceChildren(loadingState("Loading plans…"));
    let report;
    try {
      report = await currentPlan({ fresh: true });
    } catch (error) {
      body.replaceChildren(errorState(error, load));
      return;
    }
    const plan = report.plan || {};
    const sections = [];
    if (report.signed_in) {
      const usage = report.usage || {};
      const requests = report.discovery_requests || {};
      sections.push(el("section", { class: "card" },
        el("h2", {}, "Your plan"),
        el("p", { class: "plan-name" }, PLAN_NAMES[plan.id] || plan.name),
        Object.entries(CATEGORY_LABELS).map(([key, label]) => usage[key] ? usageMeter(label, usage[key]) : null),
        el("div", { class: "usage-row" },
          el("div", { class: "usage-head" }, el("strong", {}, "Custom discovery requests"),
            el("span", { class: "dim" }, requests.monthly_quota === null || requests.monthly_quota === undefined
              ? "available"
              : requests.monthly_quota
                ? `${requests.used_this_month} of ${requests.monthly_quota} used this month`
                : "not included"))),
        el("div", { class: "button-row" },
          requests.allowed
            ? el("button", { class: "subtle", type: "button", onClick: () => openRequestModal() }, "Request custom discovery")
            : null,
          el("a", { class: "buttonish subtle", href: requestsHref }, "My requests"))));
    }
    sections.push(el("section", { class: "card" },
      el("h2", {}, "Compare plans"),
      el("div", { class: "plan-grid" },
        (report.catalog || []).map((p) => planColumn(p, plan.id, plan.billing_configured)))));
    sections.push(el("section", { class: "card" },
      el("h2", {}, "Billing"),
      el("p", {}, plan.billing_configured
        ? "Billing is managed by our payment provider."
        : (plan.note || "Online billing is not configured yet.")),
      el("p", { class: "dim small" },
        "Payments are never confirmed by the browser: when online billing launches, only the payment provider's verified notification will change a plan.")));
    if (!api.isLoggedIn()) {
      sections.unshift(el("div", { class: "notice notice-info" },
        "Every account starts on Starter. Sign in with Google to see your pool and usage."));
    }
    body.replaceChildren(...sections);
  }
  load();
}
