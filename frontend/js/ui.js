/* Shared UI states and controls (Phase 1).
 *
 * One implementation of the states every page needs: loading, error, empty,
 * no-match, pagination, toasts and a confirm dialog that replaces
 * window.alert / window.confirm. Like the rest of the app, dynamic values
 * become text nodes via el(); no HTML strings are built here. */

import { ApiError } from "./api.js";
import { el } from "./dom.js";

export function pageHead(kicker, title, lead, ...actions) {
  return el("section", { class: "page-head" },
    el("div", { class: "page-head-text" },
      kicker ? el("p", { class: "section-label" }, kicker) : null,
      el("h1", {}, title),
      lead ? el("p", { class: "dim lead" }, lead) : null),
    actions.length ? el("div", { class: "page-head-actions" }, actions) : null);
}

export function loadingState(label = "Loading…") {
  return el("div", { class: "state state-loading", role: "status", "aria-live": "polite" },
    eqLoader(), el("span", {}, label));
}

/* Animated equalizer glyph used as the loading indicator. */
export function eqLoader() {
  return el("span", { class: "eq-loader", "aria-hidden": "true" },
    el("span"), el("span"), el("span"), el("span"));
}

/* Placeholder blocks shaped like the content that is loading. `kind` is
 * "lines" (text rows), "tiles" (KPI cards) or "rows" (table rows). */
export function skeleton({ kind = "lines", count = 3, label = "Loading…" } = {}) {
  return el("div", { class: `skeleton skeleton-${kind}`, role: "status", "aria-live": "polite" },
    el("span", { class: "sr-only" }, label),
    Array.from({ length: count }, () => el("span", { class: "skeleton-block", "aria-hidden": "true" })));
}

export function errorText(error) {
  if (error instanceof ApiError) {
    // The API answered, but this build of the backend has no such route: the
    // console is newer than the deployed server (seen when a frontend deploy
    // lands before the matching backend deploy). Say so instead of the raw
    // "no route for this path".
    if (error.status === 404 && error.code === "route_not_found") {
      return "This feature is not available on the connected API server yet: it is running an older backend version than this console. It will work once the backend is updated.";
    }
    if (error.status === 401) return "Your session has expired. Sign in again to continue.";
    if (error.status === 403) return error.message || "You do not have access to this.";
    return error.message || error.code;
  }
  return String(error && error.message ? error.message : error);
}

export function errorState(error, retry) {
  return el("div", { class: "state state-error", role: "alert" },
    el("strong", {}, "Something went wrong"),
    el("p", {}, errorText(error)),
    retry ? el("button", { class: "subtle", type: "button", onClick: retry }, "Try again") : null);
}

/* "No records at all" and "nothing matches these filters" are different
 * situations and say different things; pass filtered=true for the latter. */
export function emptyState({ title, body, filtered = false, onReset, action } = {}) {
  return el("div", { class: "state state-empty" },
    el("strong", {}, title || (filtered ? "No matches" : "Nothing here yet")),
    body ? el("p", { class: "dim" }, body) : null,
    filtered && onReset
      ? el("button", { class: "subtle", type: "button", onClick: onReset }, "Clear filters")
      : null,
    action || null);
}

export function resultSummary({ total, offset, count, noun, nounPlural }) {
  if (!total) return el("p", { class: "dim result-summary" }, `0 ${nounPlural || noun + "s"}`);
  const from = offset + 1;
  const to = offset + count;
  const word = total === 1 ? noun : (nounPlural || noun + "s");
  return el("p", { class: "dim result-summary" },
    count === total ? `${total} ${word}` : `${from}–${to} of ${total} ${word}`);
}

export function pagination({ total, limit, offset, onPage }) {
  // An empty fragment, not null: callers pass this straight to
  // replaceChildren(), which would render a null as the text "null".
  if (!total || total <= limit) return new DocumentFragment();
  const page = Math.floor(offset / limit) + 1;
  const pages = Math.max(1, Math.ceil(total / limit));
  return el("nav", { class: "pager", "aria-label": "Pagination" },
    el("button", { type: "button", class: "subtle", disabled: offset === 0,
      onClick: () => onPage(Math.max(0, offset - limit)) }, "← Previous"),
    el("span", { class: "dim" }, `Page ${page} of ${pages}`),
    el("button", { type: "button", class: "subtle", disabled: offset + limit >= total,
      onClick: () => onPage(offset + limit) }, "Next →"));
}

let toastHost = null;
export function toast(message, kind = "ok") {
  if (!toastHost) {
    toastHost = el("div", { class: "toast-host", role: "status", "aria-live": "polite" });
    document.body.append(toastHost);
  }
  const node = el("div", { class: `toast toast-${kind}` }, message);
  toastHost.append(node);
  setTimeout(() => node.remove(), kind === "error" ? 7000 : 4000);
}

/* Modal confirm. Resolves true only when the person confirms. */
export function confirmDialog({ title, body, confirmLabel = "Confirm", danger = false, details }) {
  return new Promise((resolve) => {
    let answered = false;
    const finish = (value) => { if (!answered) { answered = true; resolve(value); } dialog.close(); };
    const ok = el("button", { class: danger ? "danger" : "primary", type: "button",
      onClick: () => finish(true) }, confirmLabel);
    const dialog = el("dialog", { class: "mie-dialog", "aria-labelledby": "mie-dialog-title" },
      el("h2", { id: "mie-dialog-title" }, title),
      body ? el("p", {}, body) : null,
      details || null,
      el("div", { class: "button-row" },
        ok, el("button", { class: "subtle", type: "button", onClick: () => finish(false) }, "Cancel")));
    dialog.addEventListener("close", () => { if (!answered) { answered = true; resolve(false); } dialog.remove(); });
    document.body.append(dialog);
    dialog.showModal();
    ok.focus();
  });
}

/* Generic modal shell for forms. Returns { dialog, close }. */
export function modal(title, ...content) {
  const dialog = el("dialog", { class: "mie-dialog", "aria-label": title },
    el("h2", {}, title), ...content);
  dialog.addEventListener("close", () => dialog.remove());
  document.body.append(dialog);
  dialog.showModal();
  return { dialog, close: () => dialog.close() };
}

export function field(label, input, hint) {
  return el("label", { class: "field" }, el("span", {}, label), input,
    hint ? el("small", { class: "hint dim" }, hint) : null);
}

export function select(name, options, value) {
  return el("select", { name },
    options.map(([v, label]) => el("option", { value: v, selected: String(value ?? "") === v }, label)));
}

/* Contact availability, stated plainly: verified, found but unverified, or none. */
export function contactBadge(kind) {
  const labels = {
    verified: ["Verified contact", "badge-ok"],
    unverified: ["Contact found, not verified", "badge-warn"],
    route: ["Submission route", "badge-accent"],
    available: ["Contact on record", "badge-ok"],
    none: ["No contact on record", "badge-muted"],
    locked: ["Sign in to see contacts", "badge-muted"],
  };
  const [label, cls] = labels[kind] || labels.none;
  return el("span", { class: `badge ${cls}` }, label);
}

/* Session-scoped filter memory: returning to a list restores the search. */
export function rememberedState(key, defaults) {
  let saved = {};
  try { saved = JSON.parse(sessionStorage.getItem(`mie:${key}`) || "{}"); } catch (e) { saved = {}; }
  return { ...defaults, ...saved };
}

export function rememberState(key, state) {
  try { sessionStorage.setItem(`mie:${key}`, JSON.stringify(state)); } catch (e) { /* ignore */ }
}
