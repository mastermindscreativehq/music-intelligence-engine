/* Plan notices on directory lists and the custom discovery request form.
 *
 * Every number shown comes from the list response or GET /plan. Whether a
 * request may be filed is decided by the backend (Pro/Label only, monthly
 * quota); the form reads the same allowance so it can explain a refusal
 * before the person types anything. */

import { api, ApiError } from "../api.js";
import { el } from "../dom.js";
import { plansHref, requestsHref } from "../router.js";
import { currentPlan, invalidatePlan, PLAN_NAMES } from "../session.js";
import { field, modal, select, toast } from "../ui.js";
import { REQUEST_CATEGORIES } from "./categories.js";

/* Notice above a directory list. Signed out: what signing in unlocks.
 * Signed in: the plan pool, the cap when reached, and the next step. */
export function planNotice(data, noun = "records") {
  if (!data) return null;
  if (data.teaser) {
    return el("div", { class: "notice notice-info vault-banner" },
      el("span", {}, data.note || "Public preview: sign in to see contact details and your full plan pool."));
  }
  if (!data.plan) return null;
  const planName = PLAN_NAMES[data.plan] || data.plan;
  const parts = [el("span", {}, el("strong", {}, `${planName} plan`),
    ` · up to ${Number(data.visible_limit || 0).toLocaleString()} ${noun} in your pool.`)];
  if (data.plan_cap_reached) {
    parts.push(el("span", {}, " You have reached your plan's limit for this list."));
  } else if (data.has_more_in_vault) {
    parts.push(el("span", { class: "dim" }, " More verified records exist in the MIE vault."));
  }
  const actions = el("span", { class: "notice-actions" });
  if (data.plan === "free") {
    actions.append(el("a", { class: "buttonish subtle", href: plansHref }, "Compare plans"));
  } else {
    actions.append(el("button", { class: "subtle", type: "button",
      onClick: () => openRequestModal() }, "Request custom discovery"));
  }
  return el("div", { class: "notice notice-info vault-banner" }, parts, actions);
}

// Kept for existing callers (station / DJ lists).
export const requestBanner = (data) => planNotice(data);

export async function openRequestModal(preset = {}) {
  let report = null;
  try { report = await currentPlan({ fresh: true }); } catch (error) { report = null; }
  const allowance = report && report.discovery_requests;
  if (allowance && !allowance.allowed) {
    const message = allowance.reason === "upgrade_required"
      ? "Custom discovery requests are part of the Pro and Label plans. Our team researches and verifies new contacts for your release, then releases them to your workspace."
      : `You have used all ${allowance.monthly_quota} custom discovery requests for this month.`;
    const { close } = modal("Request custom discovery",
      el("p", {}, message),
      el("div", { class: "button-row" },
        allowance.reason === "upgrade_required"
          ? el("a", { class: "buttonish primary", href: plansHref, onClick: () => close() }, "See plans")
          : el("a", { class: "buttonish primary", href: requestsHref, onClick: () => close() }, "View my requests"),
        el("button", { class: "subtle", type: "button", onClick: () => close() }, "Close")));
    return;
  }
  const category = select("category", [["", "Choose a category…"], ...REQUEST_CATEGORIES], preset.category || "");
  category.required = true;
  const genre = el("input", { name: "genre", maxlength: "120", placeholder: "e.g. Afrobeats, indie rock" });
  const region = el("input", { name: "region", maxlength: "120", placeholder: "e.g. Lagos, UK, US West Coast" });
  const notes = el("textarea", { name: "notes", maxlength: "2000", rows: "4",
    placeholder: "What should the team look for? Release, audience, the kind of outlet…" });
  const status = el("p", { class: "form-status", role: "status" });
  const submit = el("button", { class: "primary", type: "submit" }, "Submit request");
  const quota = allowance && allowance.monthly_quota
    ? el("p", { class: "dim" }, `${allowance.used_this_month} of ${allowance.monthly_quota} requests used this month.`)
    : null;
  const form = el("form", { class: "stack", onSubmit: async (event) => {
    event.preventDefault();
    if (!category.value) { status.textContent = "Choose a category."; return; }
    submit.disabled = true;
    status.textContent = "Submitting…";
    try {
      await api.createDiscoveryRequest({ category: category.value, genre: genre.value,
        region: region.value, notes: notes.value });
      invalidatePlan();
      close();
      toast("Request submitted. The team will research and verify it before release.");
      window.dispatchEvent(new CustomEvent("mie:requests-changed"));
    } catch (error) {
      submit.disabled = false;
      status.textContent = error instanceof ApiError ? error.message : String(error);
    }
  } },
  el("p", { class: "dim" }, "New contacts are researched and verified by the MIE team before they are released to your workspace."),
  quota,
  field("Category", category), field("Genre", genre), field("Region or market", region), field("Notes", notes),
  status,
  el("div", { class: "button-row" }, submit,
    el("button", { class: "subtle", type: "button", onClick: () => close() }, "Cancel")));
  const { close } = modal("Request custom discovery", form);
}
