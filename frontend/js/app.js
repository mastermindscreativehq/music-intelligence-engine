/* Music Intelligence Engine bootstrap.
 *
 * Wires the hash router and the staged-recipient counter. No configuration,
 * no secrets, no mock data: every station shown comes from the backend. */

import { Basket } from "./basket.js";
import { api } from "./api.js";
import { startRouter, dashboardHref } from "./router.js";
import { renderAccountArea } from "./views/account.js";
import { renderDashboardView } from "./views/dashboard.js";
import { renderDJProfileView } from "./views/djProfile.js";
import { renderDJsView } from "./views/djs.js";
import { renderIndustryTargetsView } from "./views/industryTargets.js";
import { renderListView } from "./views/list.js";
import { renderOpportunitiesView } from "./views/opportunities.js";
import { renderOutreachView } from "./views/outreach.js";
import { renderOutreachHistoryView } from "./views/outreachHistory.js";
import { renderProfileView } from "./views/profile.js";
import { requiresAuth } from "./views/gate.js";
import { renderStationView, teardownStationView } from "./views/station.js";
import { renderTracksView } from "./views/tracks.js";
import { renderAdminView } from "./views/admin.js";
import { renderDiscoverView } from "./views/discover.js";
import { renderPlansView } from "./views/plans.js";
import { renderRequestsView } from "./views/requests.js";
import { renderTargetProfileView } from "./views/targetProfile.js";
import { currentPlan, currentUser, PLAN_NAMES } from "./session.js";
import { playViewEnter, startAmbient } from "./motion.js";

const viewRoot = document.getElementById("view");
const basketCount = document.getElementById("basket-count");
const accountArea = document.getElementById("account-area");

// Personal-workspace chrome (My music / Opportunities / Outreach / Profile and
// the selected-recipient badge) is hidden for signed-out visitors and revealed
// once a session exists. The class is applied in index.html so anonymous
// visitors never see a flash of personal links before JS runs. This is
// presentation only — the backend authorises every personal request.
const authOnlyNodes = Array.from(document.querySelectorAll("[data-auth]"));

function syncChrome() {
  const authed = api.isLoggedIn();
  for (const node of authOnlyNodes) {
    node.classList.toggle("nav-hidden", !authed);
  }
  const adminNodes = Array.from(document.querySelectorAll("[data-admin]"));
  for (const node of adminNodes) node.classList.add("nav-hidden");
  const planBadge = document.getElementById("plan-badge");
  if (!authed) return;
  currentUser().then((user) => {
    for (const node of adminNodes) node.classList.toggle("nav-hidden", !user?.is_admin);
  });
  if (planBadge) {
    currentPlan().then((report) => {
      const plan = report && report.plan;
      planBadge.textContent = plan && plan.id ? `${PLAN_NAMES[plan.id] || plan.name} plan` : "";
      planBadge.classList.toggle("nav-hidden", !(plan && plan.id));
    }).catch(() => planBadge.classList.add("nav-hidden"));
  }
}

// Highlight the current destination in the sidebar and close the mobile
// drawer after navigating.
const nav = document.getElementById("app-nav");
const navToggle = document.getElementById("nav-toggle");
function markActiveLink() {
  const hash = location.hash || "#/";
  for (const link of nav ? nav.querySelectorAll("a.nav-link") : []) {
    const href = link.getAttribute("href");
    const active = href === hash
      || (href === "#/stations" && hash.startsWith("#/station/"))
      || (href === "#/djs" && hash.startsWith("#/dj/"))
      || (href === "#/opportunities" && hash.startsWith("#/opportunities/"));
    link.classList.toggle("active", active);
    if (active) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  document.body.classList.remove("nav-open");
  if (navToggle) navToggle.setAttribute("aria-expanded", "false");
}
if (navToggle) {
  navToggle.addEventListener("click", () => {
    const open = document.body.classList.toggle("nav-open");
    navToggle.setAttribute("aria-expanded", String(open));
  });
}
// Mobile drawer: a tap outside the drawer (on the dimmed page) or Escape
// closes it.
function closeNav() {
  if (!document.body.classList.contains("nav-open")) return;
  document.body.classList.remove("nav-open");
  if (navToggle) navToggle.setAttribute("aria-expanded", "false");
}
document.addEventListener("click", (event) => {
  if (nav && !nav.contains(event.target) && navToggle && !navToggle.contains(event.target)) closeNav();
});
document.addEventListener("keydown", (event) => { if (event.key === "Escape") closeNav(); });
window.addEventListener("hashchange", markActiveLink);
markActiveLink();

// Decorative ambient layer (sound waves + particles) and the view entrance
// animation. Both are presentation only and switch off under reduced motion.
startAmbient(document.getElementById("ambient-canvas"));
window.addEventListener("hashchange", () => playViewEnter(viewRoot));
playViewEnter(viewRoot);

const basket = new Basket(window.sessionStorage);

function renderHeader(items) {
  basketCount.textContent = `selected: ${items.length}`;
}

basket.subscribe(renderHeader);

// Finish a returning Google OAuth redirect. The callback lands on
// "/?oauth=connected&oauth_code=<code>" (success) or "/?oauth=error&reason=<code>"
// (cancelled/failed). The OAuth parameters are stripped from the address bar
// first; the one-time code is then exchanged for the session with a POST, so
// the session token never appears in a URL. A successful sign-in lands on the
// dashboard; a failure renders a clear message instead of a stuck screen.
const oauthResult = api.adoptAuthFromUrl();
const oauthNotice = oauthResult.oauth === "error"
  ? oauthErrorMessage(oauthResult.reason)
  : "";

// The header account area is always live: it reflects the session (or the
// absence of one) via /auth/me.
renderAccountArea(accountArea, { notice: oauthNotice });

if (oauthResult.handoffCode) {
  api.redeemAuthHandoff(oauthResult.handoffCode).then((adopted) => {
    if (adopted && !window.location.hash) {
      window.location.hash = dashboardHref;
    }
    renderAccountArea(accountArea, {
      notice: adopted ? "" : oauthErrorMessage("oauth_state_invalid"),
    });
    syncChrome();
  });
}

// Keep the personal-workspace chrome in step with the session. Account actions
// (sign out, disconnect) announce "mie:auth-changed"; a hashchange also
// re-syncs in case the token was cleared elsewhere.
syncChrome();
window.addEventListener("hashchange", syncChrome);
window.addEventListener("mie:auth-changed", () => {
  syncChrome();
  window.dispatchEvent(new HashChangeEvent("hashchange"));
});

function oauthErrorMessage(reason) {
  switch (reason) {
    case "oauth_denied":
      return "Google sign-in was cancelled or denied. Please try again.";
    case "oauth_state_invalid":
      return "That sign-in link expired or was already used. Please try again.";
    case "oauth_exchange_failed":
      return "Google could not complete the sign-in. Please try again.";
    case "oauth_not_configured":
      return "Google sign-in is not configured on the server. Please contact support.";
    case "oauth_email_missing":
      return "Google did not share an email address for this account.";
    default:
      return "Google sign-in could not be completed. Please try again.";
  }
}

startRouter(viewRoot, {
  dashboard(root) {
    teardownStationView();
    renderDashboardView(root);
  },
  list(root) {
    teardownStationView();
    renderListView(root);
  },
  station(root, identityKey) {
    renderStationView(root, identityKey, basket);
  },
  djs(root) {
    teardownStationView();
    renderDJsView(root);
  },
  industryTargets(root, category) {
    teardownStationView();
    renderIndustryTargetsView(root, category);
  },
  target(root, targetId) {
    teardownStationView();
    renderTargetProfileView(root, targetId);
  },
  discover(root) {
    teardownStationView();
    renderDiscoverView(root);
  },
  plans(root) {
    teardownStationView();
    renderPlansView(root);
  },
  requests(root) {
    teardownStationView();
    if (requiresAuth(root, "Discovery requests")) return;
    renderRequestsView(root);
  },
  dj(root, djId) {
    renderDJProfileView(root, djId, basket);
  },
  tracks(root) {
    teardownStationView();
    if (requiresAuth(root, "My music")) return;
    renderTracksView(root);
  },
  opportunities(root, trackId) {
    teardownStationView();
    if (requiresAuth(root, "Opportunities")) return;
    renderOpportunitiesView(root, trackId);
  },
  outreach(root) {
    teardownStationView();
    if (requiresAuth(root, "Outreach")) return;
    renderOutreachView(root);
  },
  outreachHistory(root) {
    teardownStationView();
    if (requiresAuth(root, "Outreach activity")) return;
    renderOutreachHistoryView(root);
  },
  profile(root) {
    teardownStationView();
    renderProfileView(root);
  },
  admin(root) {
    teardownStationView();
    renderAdminView(root);
  },
});
