/* Cached reads of who is signed in and what their plan allows.
 *
 * /auth/me and /plan are read by the shell, the dashboard and several views;
 * this keeps one in-flight request per page load and drops the cache when the
 * session changes. Presentation only: the backend enforces every rule. */

import { api } from "./api.js";

let mePromise = null;
let planPromise = null;

window.addEventListener("mie:auth-changed", () => { mePromise = null; planPromise = null; });

export function currentUser() {
  if (!api.isLoggedIn()) return Promise.resolve(null);
  if (!mePromise) {
    mePromise = api.me().then((data) => (data && data.user) || null)
      .catch(() => { mePromise = null; return null; });
  }
  return mePromise;
}

export function currentPlan({ fresh = false } = {}) {
  if (fresh) planPromise = null;
  if (!planPromise) {
    planPromise = api.plan().catch((error) => { planPromise = null; throw error; });
  }
  return planPromise;
}

export function invalidatePlan() { planPromise = null; }

export const PLAN_NAMES = { free: "Starter", pro: "Pro", label: "Label" };
