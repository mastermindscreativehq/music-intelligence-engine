/* US music-industry target directory and source-backed outreach intake. */

import { api, ApiError } from "../api.js";
import { el } from "../dom.js";
import { openOutreachModal } from "./outreachModal.js";
import { requestBanner } from "./discoveryRequest.js";
import { revealForAdmins } from "./gate.js";

const CATEGORIES = [
  ["", "all"],
  ["playlist_curator", "playlist curators"],
  ["music_blog", "music blogs"],
  ["label_ar", "labels / A&R"],
  ["festival_event", "festivals / events"],
  ["influencer_creator", "creators"],
  ["other_target", "other targets"],
];

function externalLink(url, text = url) {
  return el("a", {
    class: "linkish", href: url, target: "_blank", rel: "noreferrer",
  }, text);
}

function errorBanner(error) {
  const detail = error instanceof ApiError
    ? `${error.code}: ${error.message}` : String(error);
  return el("div", { class: "banner-error", role: "alert" }, detail);
}

function outreachRecipient(target) {
  const channels = target.channels || [];
  const email = channels.find((row) =>
    row.channel === "email" || row.channel === "submission_email");
  const web = channels.find((row) =>
    row.channel === "submission_page" || row.channel === "contact_page");
  const route = email || web;
  return {
    target_id: target.target_id,
    contact_uid: `industry_target:${target.target_id}`,
    identity_key: target.target_id,
    target_type: "industry_target",
    name: target.name || null,
    role: target.role || null,
    organization: target.organization || target.name || null,
    email: email ? email.value : "",
    submission_url: !email && web ? web.value : null,
    source_url: route ? route.source_url : null,
    outreach_class: email ? "email" : "webform",
  };
}

function channelRows(target) {
  return (target.channels || []).map((channel) => {
    const source = channel.source_url
      ? el("span", {}, " · source: ",
        externalLink(channel.source_url, channel.source_url))
      : null;
    const value = channel.value
      ? externalLink(channel.value, channel.value)
      : el("span", {}, "—");
    return el("div", { class: "dim evidence-row" },
      el("strong", {}, String(channel.channel || "web").replace(/_/g, " ")), ": ",
      value, source);
  });
}

function qualification(target) {
  const classification = target.verification
    && target.verification.classification;
  if (!classification) return null;
  const verdict = classification.verdict || "unverified";
  return el("div", { class: "dim" },
    el("span", { class: "chip" }, verdict),
    classification.reason ? ` ${classification.reason}` : null);
}

function targetCard(target, onChanged) {
  const recipient = outreachRecipient(target);
  const hasRoute = Boolean(recipient.email || recipient.submission_url);
  const actions = [];
  if (hasRoute) {
    actions.push(el("button", { class: "primary", onClick: () =>
      openOutreachModal({ recipient, stationName: target.name || "" }) },
    "Compose outreach"));
  }
  // Deleting a shared record is admin-only (server-enforced): admins only.
  actions.push(revealForAdmins(el("button", { class: "subtle", onClick: async (event) => {
    if (!window.confirm(`Delete ${target.name || "this target"}?`)) return;
    event.currentTarget.disabled = true;
    try {
      await api.deleteIndustryTarget(target.target_id);
      onChanged();
    } catch (error) {
      event.currentTarget.disabled = false;
      window.alert(error instanceof ApiError ? error.message : String(error));
    }
  } }, "Delete")));
  return el("article", { class: "table-card card" },
    el("div", { class: "head" },
      el("div", {}, el("h3", {}, target.name || "(unnamed target)"),
        el("span", { class: "chip" }, target.category || "other_target")),
      el("span", { class: "dim" }, `${target.channel_count || 0} channels`)),
    target.role ? el("p", { class: "dim" }, target.role) : null,
    target.organization ? el("p", { class: "dim" }, target.organization) : null,
    qualification(target),
    el("p", { class: "dim" }, `Evidence: ${(target.source_urls || []).length}`),
    channelRows(target),
    el("div", { class: "button-row" }, actions));
}

export function renderIndustryTargetsView(root) {
  let category = "";
  const content = el("div", {}, el("p", { class: "dim" }, "Loading targets…"));
  const reload = async () => {
    content.replaceChildren(el("p", { class: "dim" }, "Loading targets…"));
    try {
      const data = await api.industryTargets({ category, country: "US", limit: 200 });
      const targets = data.industry_targets || [];
      if (!root.querySelector(".vault-banner") && api.isLoggedIn()) root.prepend(requestBanner(data));
      content.replaceChildren(
        el("p", { class: "dim" }, `${data.total || 0} US targets found`),
        ...(targets.length
          ? targets.map((target) => targetCard(target, reload))
          : [el("div", { class: "banner-info" },
            "No US targets match this category.")]),
      );
    } catch (error) {
      content.replaceChildren(errorBanner(error));
    }
  };
  const filters = el("div", { class: "filter-form" },
    CATEGORIES.map(([value, label]) => el("button", {
      class: value === category ? "primary" : "subtle",
      onClick: () => {
        category = value;
        for (const button of filters.querySelectorAll("button")) {
          button.className = button.textContent === label ? "primary" : "subtle";
        }
        reload();
      },
    }, label)));
  root.append(
    el("section", { class: "page-head" },
      el("p", { class: "dim section-label" }, "US music industry"),
      el("h1", {}, "Industry targets"),
      el("p", { class: "dim" },
        "Source-backed playlist curators, blogs, labels, festivals, creators, and music services.")),
    filters, content);
  reload();
}
