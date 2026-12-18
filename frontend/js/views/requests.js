/* My discovery requests (#/requests).
 *
 * The caller's own custom discovery requests with the team's decision and
 * note (GET /discovery-requests returns only the caller's rows unless they
 * are an admin). Filing a request goes through the shared modal, which
 * explains the plan rule before the backend enforces it. */

import { api } from "../api.js";
import { el } from "../dom.js";
import { discoverHref } from "../router.js";
import { emptyState, errorState, loadingState, pageHead } from "../ui.js";
import { requestCategoryLabel } from "./categories.js";
import { openRequestModal } from "./discoveryRequest.js";

const STATUS_COPY = {
  pending: ["Pending review", "badge-muted"],
  approved: ["In research", "badge-accent"],
  fulfilled: ["Fulfilled", "badge-ok"],
  declined: ["Declined", "badge-warn"],
};

export function statusBadge(status) {
  const [label, cls] = STATUS_COPY[status] || [status, "badge-muted"];
  return el("span", { class: `badge ${cls}` }, label);
}

export function renderRequestsView(root) {
  const list = el("section", { class: "card" }, loadingState());
  root.append(pageHead("Workspace", "Discovery requests",
    "Ask the MIE team to research and verify new contacts for a release. Fulfilled requests appear in your discovery lists, assigned only to you.",
    el("button", { class: "primary", type: "button", onClick: () => openRequestModal() }, "New request")),
  list);

  async function load() {
    list.replaceChildren(loadingState());
    try {
      const data = await api.discoveryRequests();
      const rows = data.requests || [];
      if (!rows.length) {
        list.replaceChildren(emptyState({ title: "You have not made a request yet.",
          body: "Tell the team what you are looking for: a genre, a market and the kind of outlet.",
          action: el("a", { class: "buttonish subtle", href: discoverHref }, "Browse the directory first") }));
        return;
      }
      list.replaceChildren(el("div", { class: "request-list" }, rows.map((r) =>
        el("article", { class: "request-item" },
          el("div", { class: "record-head" },
            el("strong", {}, requestCategoryLabel(r.category)), statusBadge(r.status)),
          el("p", { class: "dim" }, [r.genre || "Any genre", r.region || "Any region"].join(" · "),
            ` · requested ${new Date(r.created_at).toLocaleDateString()}`),
          r.notes ? el("p", {}, r.notes) : null,
          r.admin_notes ? el("p", { class: "team-note" }, el("strong", {}, "MIE team: "), r.admin_notes) : null))));
    } catch (error) {
      list.replaceChildren(errorState(error, load));
    }
  }
  window.addEventListener("mie:requests-changed", load);
  window.addEventListener("hashchange", () => window.removeEventListener("mie:requests-changed", load), { once: true });
  load();
}
