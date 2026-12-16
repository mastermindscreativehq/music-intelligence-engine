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
  const admin = document.querySelector("[data-admin]");
  if (admin) admin.classList.add("nav-hidden");
  if (authed) api.me().then((data) => {
    if (admin) admin.classList.toggle("nav-hidden", !data.user?.is_admin);
  }).catch(() => {});
}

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
  industryTargets(root) {
    teardownStationView();
    renderIndustryTargetsView(root);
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
