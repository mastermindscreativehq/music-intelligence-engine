import { api, ApiError } from "../api.js";
import { el } from "../dom.js";

export function requestBanner(data) {
  const plan = data?.plan || "free";
  const limit = data?.visible_limit || 100;
  const box = el("div", { class: "banner-info vault-banner" },
    `${plan === "free" ? "Starter Pool (Free Plan)" : `${plan} plan`}: Up to ${limit} curated leads per category. Need fresh, genre-specific research verified for your release? `);
  box.append(el("button", { class: "subtle", onClick: () => openRequestModal() }, "Request Custom Discovery"));
  return box;
}

function openRequestModal() {
  const category = el("input", { required: true, placeholder: "e.g. playlist_curator" });
  const genre = el("input", { placeholder: "genre" });
  const region = el("input", { placeholder: "region or market" });
  const notes = el("textarea", { placeholder: "What should the team verify?" });
  const dialog = el("dialog", { class: "request-dialog" },
    el("form", { method: "dialog", onSubmit: async (event) => {
      event.preventDefault();
      try { await api.createDiscoveryRequest({ category: category.value, genre: genre.value, region: region.value, notes: notes.value }); dialog.close(); window.alert("Request submitted. The team will research and verify it before release."); }
      catch (error) { window.alert(error instanceof ApiError ? error.message : String(error)); }
    } },
    el("h2", {}, "Request Custom Discovery"),
    el("p", { class: "dim" }, "Fresh contacts are manually researched and verified by the team before they are released to your workspace."),
    el("label", { class: "field" }, "Category", category), el("label", { class: "field" }, "Genre", genre), el("label", { class: "field" }, "Region", region), el("label", { class: "field" }, "Notes", notes),
    el("div", { class: "button-row" }, el("button", { class: "primary", type: "submit" }, "Submit request"), el("button", { type: "button", class: "subtle", onClick: () => dialog.close() }, "Cancel"))));
  document.body.append(dialog); dialog.showModal(); dialog.addEventListener("close", () => dialog.remove(), { once: true });
}
