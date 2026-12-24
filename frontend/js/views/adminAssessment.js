/* Radio Station Intelligence: evidence assessment panel (Admin Chamber).
 *
 * Shows the stored, evidence-only assessment of one station: each claim's
 * status, sources, method, observation date and staleness; the transparent
 * score breakdown (including the identity cap); what is missing; and the
 * Starter / Pro pool eligibility with the rules that failed.
 *
 * Actions (all admin-only and audited on the server):
 *   Reassess        recompute from stored evidence (no network)
 *   Re-verify       bounded refetch of the station's own pages, then reassess
 *                   (never a SerpAPI search)
 *   Approve         records a reviewer note next to the assessment; it NEVER
 *                   changes a claim status and does not release anything
 *   Reject          reversible operator exclusion with a reason
 * Approve and Reject require a written reason (10+ characters). No browser
 * dialogs are used: the reason is typed into an inline field. */

import { api } from "../api.js";
import { el } from "../dom.js";
import { errorState, loadingState } from "../ui.js";
import { claimStatusChip } from "./status.js";

const CLAIM_LABELS = {
  station_identity: "Station identity",
  official_website: "Official website",
  broadcast_activity: "Broadcast activity",
  location: "Location",
  genres_formats: "Genres / formats",
  contacts: "Contacts",
  submission_route: "Submission route",
  freshness: "Freshness",
};

function fmtDate(value) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleDateString();
}

function sourceLinks(sources) {
  const urls = (sources || []).filter((u) => /^https?:\/\//i.test(String(u || "")));
  if (!urls.length) return el("span", { class: "dim small" }, "no source on record");
  return el("span", { class: "small" }, urls.slice(0, 3).map((url, i) => [
    i ? " · " : null,
    el("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, `source ${i + 1}`),
  ]));
}

function claimRow(key, claim) {
  if (!claim || typeof claim !== "object") return null;
  const value = Array.isArray(claim.value) ? claim.value.join(", ")
    : (claim.value && typeof claim.value === "object" ? JSON.stringify(claim.value) : claim.value);
  return el("tr", {},
    el("th", { scope: "row" }, CLAIM_LABELS[key] || key),
    el("td", {}, claimStatusChip(claim.status, claim.stale)),
    el("td", {}, value ? String(value) : el("span", { class: "dim" }, "—")),
    el("td", {}, sourceLinks(claim.sources)),
    el("td", { class: "small" }, claim.method || "—", el("br"), fmtDate(claim.observed_at)),
    el("td", { class: "small dim" }, (claim.reasons || []).join("; ")));
}

function claimsTable(claims) {
  const keys = ["station_identity", "official_website", "broadcast_activity",
    "location", "genres_formats", "submission_route"];
  const rows = keys.map((k) => claimRow(k, claims[k]));
  (claims.contacts || []).forEach((c) => rows.push(claimRow("contacts", {
    ...c, value: [c.name, c.role && String(c.role).replace(/_/g, " "), c.value].filter(Boolean).join(" · "),
  })));
  return el("table", { class: "table assessment-claims" },
    el("thead", {}, el("tr", {}, ["Claim", "Status", "Value", "Evidence", "Method / observed", "Why"]
      .map((h) => el("th", { scope: "col" }, h)))),
    el("tbody", {}, rows.filter(Boolean)));
}

function scoreBlock(score) {
  if (!score) return null;
  const list = Object.entries(score.components || {}).map(([name, v]) => ({ name, ...v }));
  const labels = { ...CLAIM_LABELS, identity: "Station identity", contact: "Best contact" };
  return el("div", { class: "assessment-score" },
    el("p", {}, el("strong", {}, `Score ${score.total ?? "—"} / 100`),
      score.cap_reason ? el("span", { class: "badge badge-muted" },
        ` raw ${score.raw_total}; ${score.cap_reason}`) : null),
    list.length ? el("ul", { class: "inspector-list small" }, list.map((c) =>
      el("li", {}, `${labels[c.name] || c.name}: ${c.weighted} of ${c.weight} `,
        el("span", { class: "dim" }, `(${c.score}% · ${c.reason})`)))) : null,
    el("p", { class: "dim small" },
      "Weighted points from evidence status; an unverified identity caps the total."));
}

function eligibilityBlock(elig) {
  if (!elig) return null;
  const tier = (label, entry) => el("li", {},
    el("strong", {}, `${label}: `),
    entry && entry.eligible ? el("span", { class: "chip status-verified" }, "eligible")
      : el("span", { class: "chip status-stale" }, "not eligible"),
    entry && entry.failed && entry.failed.length
      ? el("ul", { class: "small dim" }, entry.failed.map((f) => el("li", {}, f))) : null);
  return el("ul", { class: "inspector-list" },
    tier("Starter pool", elig.free_pool), tier("Pro pool", elig.pro_pool));
}

function reasonForm(label, onSubmit) {
  const input = el("input", { type: "text", minlength: "10", maxlength: "1000",
    placeholder: "Reason (at least 10 characters, kept in the audit log)", "aria-label": `${label} reason` });
  const button = el("button", { type: "button", class: "subtle" }, label);
  button.addEventListener("click", () => {
    const reason = input.value.trim();
    if (reason.length < 10) { input.focus(); input.setCustomValidity("At least 10 characters"); input.reportValidity(); return; }
    input.setCustomValidity("");
    onSubmit(reason);
  });
  return el("span", { class: "assessment-reason" }, input, button);
}

export function assessmentSection(identityKey) {
  const body = el("div", { class: "assessment-body", "aria-live": "polite" });
  const status = el("p", { class: "dim small", role: "status" });

  const ACTIONS = { reassess: api.reassessStation, reject: api.rejectStation, approve: api.approveStation };

  async function run(action, payload, note) {
    status.textContent = `${note}…`;
    try {
      await ACTIONS[action](identityKey, payload);
      status.textContent = `${note}: done.`;
      await load();
    } catch (error) {
      status.textContent = `${note} failed: ${error.message || error}`;
    }
  }

  async function load() {
    body.replaceChildren(loadingState("Loading evidence assessment…"));
    try {
      const data = await api.stationAssessment(identityKey);
      const a = data.assessment;
      const exceptional = data.exceptional_release && data.exceptional_release.active;
      body.replaceChildren(
        el("p", {},
          claimStatusChip(data.assessment_status || "NOT_ASSESSED"),
          " ", el("span", { class: "dim small" }, `assessed ${fmtDate(data.assessed_at)}`),
          exceptional ? el("span", { class: "badge badge-accent" },
            ` exceptional release (${data.exceptional_release.tier})`) : null,
          data.exclusion && data.exclusion.active ? el("span", { class: "badge badge-muted" }, " rejected / excluded") : null),
        data.review ? el("p", { class: "small" },
          `Reviewer approval recorded ${fmtDate(data.review.at)}: "${data.review.reason}". `,
          el("span", { class: "dim" }, "Approval does not change any evidence status.")) : null,
        a ? claimsTable(a.claims || {}) : el("p", { class: "dim" }, "This station has not been assessed yet."),
        a ? scoreBlock(a.score) : null,
        a && (a.missing || []).length ? el("p", { class: "small" }, el("strong", {}, "Missing: "),
          a.missing.join(", ")) : null,
        a && (a.stale || []).length ? el("p", { class: "small" }, el("strong", {}, "Stale: "),
          a.stale.join(", ")) : null,
        a ? eligibilityBlock(a.eligibility) : null,
        el("div", { class: "button-row assessment-actions" },
          el("button", { type: "button", class: "subtle", onclick: () => run("reassess", { mode: "stored" }, "Reassessing") }, "Reassess"),
          el("button", { type: "button", class: "subtle", onclick: () => run("reassess", { mode: "reverify" }, "Re-verifying station pages") }, "Re-verify pages")),
        el("div", { class: "button-row assessment-actions" },
          reasonForm("Approve", (reason) => run("approve", { reason }, "Recording approval")),
          reasonForm("Reject", (reason) => run("reject", { reason, active: true }, "Rejecting"))),
        status);
    } catch (error) {
      body.replaceChildren(errorState(error, load));
    }
  }
  load();
  return el("section", { class: "inspector-section" },
    el("h3", {}, "Evidence assessment"), body);
}
