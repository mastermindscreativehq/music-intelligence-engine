/* Industry-target helpers shared by the list and the profile page.
 *
 * Contact status is read from the stored channels only: an email channel with
 * a verified_at date is "verified", one without is "found, not verified", a
 * submission/contact page is a "submission route", and no channel says so.
 * Nothing is inferred. */

import { el } from "../dom.js";
import { contactBadge } from "../ui.js";

const EMAIL = new Set(["email", "submission_email"]);
const PAGE = new Set(["submission_page", "contact_page"]);

export function contactKind(target) {
  if (target.teaser) return "locked";
  const channels = target.channels || [];
  const emails = channels.filter((c) => EMAIL.has(c.channel));
  if (emails.some((c) => c.verified_at)) return "verified";
  if (emails.length) return "unverified";
  if (channels.some((c) => PAGE.has(c.channel))) return "route";
  return "none";
}

export function targetContactBadge(target) {
  return contactBadge(contactKind(target));
}

export function outreachRecipient(target) {
  const channels = target.channels || [];
  const email = channels.find((row) => EMAIL.has(row.channel));
  const web = channels.find((row) => PAGE.has(row.channel));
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

export function hasOutreachRoute(target) {
  const recipient = outreachRecipient(target);
  return Boolean(recipient.email || recipient.submission_url);
}

export function targetLocation(target) {
  return [target.city, target.state_or_region, target.country].filter(Boolean).join(", ");
}

export function verificationChip(target) {
  const classification = target.verification && target.verification.classification;
  if (!classification || !classification.verdict) return null;
  return el("span", { class: "chip", title: classification.reason || "" },
    `classification: ${classification.verdict}`);
}

export function externalLink(url, text = url) {
  if (!/^https?:\/\//i.test(String(url || ""))) return el("span", {}, text);
  return el("a", { class: "linkish", href: url, target: "_blank", rel: "noreferrer noopener" }, text);
}
