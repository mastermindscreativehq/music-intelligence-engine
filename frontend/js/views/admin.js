import { api, ApiError } from "../api.js";
import { el } from "../dom.js";

const field = (label, input) => el("label", { class: "field" }, el("span", {}, label), input);
function error(error) { return el("div", { class: "banner-error" }, error instanceof ApiError ? error.message : String(error)); }

export function renderAdminView(root) {
  const content = el("div", {}, el("p", { class: "dim" }, "Loading admin chamber…")); root.append(el("section", { class: "page-head" }, el("h1", {}, "Admin Chamber"), el("p", { class: "dim" }, "Control discovery, vault release, plans, and incoming research requests.")), content);
  async function load() {
    try {
      const me = await api.me();
      if (!me.user?.is_admin) { content.replaceChildren(error(new ApiError("forbidden", "Admin access required", 403))); return; }
      const [users, requests] = await Promise.all([api.adminUsers(), api.discoveryRequests()]);
      const launcher = el("section", { class: "card" }, el("h2", {}, "Discovery Launcher (Into Vault)"));
      const type = el("select", {}, ["station","dj","playlist_curator","music_blog","label_ar","festival_event","influencer_creator","other_target"].map(value => el("option", { value }, value)));
      const query = el("input", { placeholder: "targeted search query" });
      launcher.append(field("type", type), field("query", query), el("button", { class: "primary", onClick: async () => { try { await api.launchDiscovery({ organization_type: type.value, patterns: query.value ? [query.value] : [] }); window.alert("Discovery job queued."); } catch (e) { launcher.append(error(e)); } } }, "Run search"));
      const release = el("section", { class: "card" }, el("h2", {}, "Vault Release Manager"), el("p", { class: "dim" }, "Use target IDs from list responses to promote records."));
      const ids = el("input", { placeholder: "comma-separated target IDs" }); const category = el("select", {}, ["stations","djs","industry_targets"].map(value => el("option", { value }, value))); const releaseTier = el("select", {}, ["free_pool","pro_pool","vault_only"].map(value => el("option", { value }, value)));
      release.append(field("category", category), field("target IDs", ids), field("tier", releaseTier), el("button", { class: "primary", onClick: async () => { try { await api.releaseVault({ category: category.value, target_ids: ids.value.split(",").map(x => x.trim()).filter(Boolean), visibility_tier: releaseTier.value }); window.alert("Vault updated."); } catch (e) { release.append(error(e)); } } }, "Release selected"));
      const usersCard = el("section", { class: "card" }, el("h2", {}, "User Plans & Roles"));
      for (const user of users.users || []) { const plan = el("select", {}, ["free","pro","label"].map(value => el("option", { value, selected: user.plan === value }, value))); const admin = el("input", { type: "checkbox", checked: Boolean(user.is_admin) }); usersCard.append(el("div", { class: "admin-row" }, el("strong", {}, user.email), plan, el("label", {}, admin, " admin"), el("button", { class: "subtle", onClick: async () => { await api.updateAdminUser(user.user_id, { plan: plan.value, is_admin: admin.checked }); } }, "Save"))); }
      const queue = el("section", { class: "card" }, el("h2", {}, "Discovery Requests Queue"));
      for (const request of requests.requests || []) { const status = el("select", {}, ["approved","fulfilled","declined"].map(value => el("option", { value, selected: request.status === value }, value))); queue.append(el("article", { class: "admin-row" }, el("strong", {}, request.category), el("span", { class: "dim" }, `${request.genre || "any genre"} · ${request.region || "any region"}`), el("p", {}, request.notes || "No notes"), status, el("button", { class: "subtle", onClick: async () => { await api.updateDiscoveryRequest(request.request_id, { status: status.value }); } }, "Update"), el("button", { class: "subtle", onClick: () => { query.value = `${request.genre || ""} ${request.region || ""}`.trim(); type.value = request.category; window.scrollTo(0, 0); } }, "Run Search for Request"))); }
      content.replaceChildren(launcher, release, usersCard, queue);
    } catch (e) { content.replaceChildren(error(e)); }
  }
  load();
}
