/* SerpAPI budget panel text (Discovery Launcher + dashboard ops card).
 *
 * Pure formatting of the server's spend summary (GET /admin/discovery/jobs
 * -> data.spend). No DOM, so it is unit-tested under Node. The server
 * computes every number; this module never derives a "remaining" figure of
 * its own: `remaining` is the true count after the daily, rolling 168-hour,
 * billing-cycle and SerpAPI-remaining limits, and `blocked_by` names the
 * limit that stops further searches. */

const CATEGORY_NAMES = { dj: "DJ", industry: "Industry", radio: "Radio" };

function n(value) {
  return value === null || value === undefined || Number.isNaN(Number(value)) ? "—" : String(value);
}

function ofLimit(part) {
  if (!part) return "—";
  const limit = part.limit === null || part.limit === undefined ? "no ceiling" : n(part.limit);
  return `${n(part.used)} of ${limit} used · ${n(part.remaining)} left`;
}

function utc(iso) {
  if (!iso) return "—";
  const text = String(iso);
  // "2026-12-21T14:05:09.123+00:00" -> "2026-12-21 14:05 UTC" (server sends UTC)
  const m = /^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})/.exec(text);
  return m ? `${m[1]} ${m[2]} UTC` : text;
}

/** The rolling 168-hour window exactly as the server counts it: usage since
 * `window_start` (exclusive), and when room frees up. Never calendar days. */
export function rollingWindowText(w) {
  if (!w) return "—";
  let text = `${ofLimit(w)} since ${utc(w.window_start)}`;
  if (w.frees_at) text += ` · next search frees at ${utc(w.frees_at)}`;
  else if (w.blocked_until_settled) text += " · blocked until unsettled reservations are settled";
  else if (w.next_release_at) text += ` · oldest usage leaves at ${utc(w.next_release_at)}`;
  const held = Number(w.unsettled_reservations || 0);
  if (held > 0) {
    text += ` · ${n(held)} unsettled reservation${held === 1 ? "" : "s"} (${n(w.unsettled_requests)} searches) counted until settled`;
  }
  return text;
}

/* -- Stale reservation settlement (admin) ---------------------------------- */

/** "3d 4h" / "5h" / "<1h" from a fractional hour count; "unknown" if absent. */
export function ageText(hours) {
  if (hours === null || hours === undefined || !Number.isFinite(Number(hours))) return "unknown";
  const h = Math.floor(Number(hours));
  if (h < 1) return "<1h";
  const days = Math.floor(h / 24);
  return days ? `${days}d ${h % 24}h` : `${h}h`;
}

/** One line per unsettled reservation: what it holds and for how long. */
export function reservationText(r) {
  const held = `${n(r.reserved_requests)} search${Number(r.reserved_requests) === 1 ? "" : "es"} reserved`;
  return `${r.run_id} · ${CATEGORY_NAMES[r.category] || r.category} · ${r.status} · ${held} · started ${utc(r.started_at)} (${ageText(r.age_hours)} ago)`;
}

/** Client-side check of a settlement form; the server re-validates.
 * Returns { ok, error, payload }. The actual count is never defaulted:
 * an empty field is an error, not zero. */
export function validateSettlement(reserved, rawCount, rawReason, minReason = 10) {
  const count = String(rawCount ?? "").trim();
  if (!/^\d+$/.test(count)) {
    return { ok: false, error: "Enter the verified number of searches this run actually issued (a whole number)." };
  }
  const actual = Number(count);
  if (actual > Number(reserved)) {
    return { ok: false, error: `The verified count cannot exceed the reservation of ${n(reserved)}.` };
  }
  const reason = String(rawReason ?? "").split(/\s+/).filter(Boolean).join(" ");
  if (reason.length < minReason) {
    return { ok: false, error: `A reason of at least ${minReason} characters is required.` };
  }
  return { ok: true, error: null, payload: { actual_requests: actual, reason } };
}

/** One-line status: what can still run today, or what blocks it. */
export function budgetHeadline(s) {
  const spend = s || {};
  if (spend.blocked_by) {
    return `No searches can start: ${spend.blocked_message || spend.blocked_label || spend.blocked_by}`;
  }
  const left = Number(spend.remaining ?? 0);
  const limit = spend.limiting_label ? ` (today's ceiling set by: ${spend.limiting_label})` : "";
  let text = `${left} search${left === 1 ? "" : "es"} can still start today${limit}.`;
  const held = (spend.category_blocked || []).map((c) => CATEGORY_NAMES[c] || c);
  if (held.length) {
    text += ` ${held.join(", ")} share${held.length === 1 ? " is" : "s are"} used until ${n(spend.release_hour_utc)}:00 UTC.`;
  }
  return text;
}

/** [label, value] rows for the panel. */
export function budgetRows(s) {
  const spend = s || {};
  if (!spend.allowance_known) {
    const rows = [["Status", spend.blocked_message || "Allowance unknown: live searches are blocked."]];
    if (spend.daily) rows.push(["Today (UTC)", `${n(spend.daily.used)} of ${n(spend.daily.limit)} used`]);
    rows.push(["Can still start today", "0"]);
    return rows;
  }
  const cycle = spend.cycle || {};
  const renews = cycle.end ? ` · renews ${cycle.end}` : " · renewal date unknown (trailing 31 days counted)";
  const rows = [
    ["Can still start today", n(spend.remaining)],
    ["Today (UTC)", ofLimit(spend.daily)],
    ["Rolling 168 hours", rollingWindowText(spend.weekly)],
    ["Billing cycle", `${ofLimit(cycle)} (since ${n(cycle.start)}${renews})`],
  ];
  if (spend.serpapi) {
    rows.push(["SerpAPI reports", `${n(spend.serpapi.searches_left)} of ${n(spend.serpapi.plan_allowance)} left (checked ${n(spend.serpapi.checked_at)}; ${n(spend.serpapi.reserve)} held in reserve)`]);
  } else {
    rows.push(["SerpAPI reports", "not checked yet (MIE's own ledger shown)"]);
  }
  rows.push(["Limiting today", spend.blocked_label || spend.limiting_label || "—"]);
  return rows;
}

/** Gauge input: today's use against the daily limit. */
export function budgetGauge(s) {
  const spend = s || {};
  const used = Number((spend.daily && spend.daily.used) ?? spend.used ?? 0);
  const max = Number((spend.daily && spend.daily.limit) ?? spend.daily_budget ?? 0);
  return { used, max, label: `${used} of ${max} SerpAPI searches used today (UTC)` };
}
