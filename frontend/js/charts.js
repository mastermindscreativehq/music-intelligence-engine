/* Tiny chart helpers (SVG + CSS), no library.
 *
 * Each chart draws only the numbers it is given, carries a text alternative
 * (role="img" + aria-label, plus a visible legend or labels), and animates
 * through CSS classes that the reduced-motion query switches off. */

import { el, svg } from "./dom.js";

const fmt = (n) => Number(n || 0).toLocaleString();

/* Donut of parts of a whole. segments: [{ label, value, tone }] where tone is
 * one of the CSS series names (cyan, violet, magenta, amber, green, slate). */
export function donut(segments, { centerValue, centerLabel, title } = {}) {
  const total = segments.reduce((sum, s) => sum + Math.max(0, Number(s.value) || 0), 0);
  const radius = 42;
  const circumference = 2 * Math.PI * radius;
  const label = title
    ? `${title}: ${segments.map((s) => `${s.label} ${fmt(s.value)}`).join(", ")}`
    : segments.map((s) => `${s.label} ${fmt(s.value)}`).join(", ");
  const rings = [];
  let offset = 0;
  // A visible gap between arcs only when there is more than one arc.
  const nonZero = segments.filter((s) => Number(s.value) > 0).length;
  const gap = nonZero > 1 ? 2 : 0;
  for (const s of segments) {
    const value = Math.max(0, Number(s.value) || 0);
    if (!total || !value) continue;
    const length = Math.max(0, (value / total) * circumference - gap);
    rings.push(svg("circle", {
      class: `donut-arc tone-${s.tone || "cyan"}`,
      cx: 60, cy: 60, r: radius, fill: "none",
      "stroke-dasharray": `${length} ${circumference - length}`,
      "stroke-dashoffset": String(-offset),
      transform: "rotate(-90 60 60)",
    }));
    offset += (value / total) * circumference;
  }
  const chart = svg("svg", { class: "donut", viewBox: "0 0 120 120", role: "img", "aria-label": label },
    svg("circle", { class: "donut-track", cx: 60, cy: 60, r: radius, fill: "none" }),
    rings);
  return el("div", { class: "donut-wrap" },
    el("div", { class: "donut-figure" }, chart,
      el("div", { class: "donut-center", "aria-hidden": "true" },
        el("strong", {}, centerValue ?? fmt(total)),
        centerLabel ? el("span", {}, centerLabel) : null)),
    el("ul", { class: "chart-legend" }, segments.map((s) =>
      el("li", {}, el("span", { class: `legend-dot tone-${s.tone || "cyan"}`, "aria-hidden": "true" }),
        el("span", { class: "legend-label" }, s.label),
        el("strong", { class: "legend-value" }, fmt(s.value))))));
}

/* Horizontal bars, one per row: [{ label, value, href, note, tone }]. Bars
 * are scaled to the largest value (or `max` when given). */
export function barList(rows, { max, title } = {}) {
  const top = max || Math.max(1, ...rows.map((r) => Number(r.value) || 0));
  return el("div", { class: "bar-list", role: "list", "aria-label": title || null },
    rows.map((r) => {
      const pct = Math.max(0, Math.min(100, ((Number(r.value) || 0) / top) * 100));
      const fill = el("span", { class: `bar-fill tone-${r.tone || "cyan"}` });
      fill.style.setProperty("--pct", String(pct / 100));
      const body = [
        el("div", { class: "bar-head" },
          el("span", { class: "bar-label" }, r.label),
          el("strong", { class: "bar-value" }, fmt(r.value))),
        el("span", { class: "bar-track", "aria-hidden": "true" }, fill),
        r.note ? el("small", { class: "dim" }, r.note) : null,
      ];
      return r.href
        ? el("a", { class: "bar-row", role: "listitem", href: r.href }, body)
        : el("div", { class: "bar-row", role: "listitem" }, body);
    }));
}

/* Column chart for a short daily series: [{ label, value }]. */
export function columns(series, { title } = {}) {
  const top = Math.max(1, ...series.map((d) => d.value));
  const label = `${title || "Series"}: ${series.map((d) => `${d.label} ${d.value}`).join(", ")}`;
  return el("div", { class: "columns", role: "img", "aria-label": label },
    series.map((d, i) => {
      const bar = el("span", { class: "column-bar" });
      bar.style.setProperty("--h", String(d.value / top));
      bar.style.setProperty("--i", String(i));
      return el("span", { class: "column", title: `${d.label}: ${d.value}` },
        bar, el("span", { class: "column-label", "aria-hidden": "true" }, d.short ?? ""));
    }));
}

/* Semicircular gauge for a used/limit pair. */
export function gauge(used, limit, { label } = {}) {
  const pct = limit ? Math.max(0, Math.min(1, used / limit)) : 0;
  const length = Math.PI * 50;
  const tone = pct >= 0.9 ? "magenta" : pct >= 0.7 ? "amber" : "cyan";
  const arc = svg("path", { class: `gauge-arc tone-${tone}`, d: "M10 60 A50 50 0 0 1 110 60", fill: "none",
    "stroke-dasharray": `${length}` });
  arc.style.setProperty("--gauge-len", String(length));
  arc.style.setProperty("--gauge-to", String(length * (1 - pct)));
  return el("div", { class: "gauge" },
    svg("svg", { viewBox: "0 0 120 68", role: "img",
      "aria-label": label || `${fmt(used)} of ${fmt(limit)} used` },
    svg("path", { class: "gauge-track", d: "M10 60 A50 50 0 0 1 110 60", fill: "none" }), arc),
    el("div", { class: "gauge-readout", "aria-hidden": "true" },
      el("strong", {}, `${Math.round(pct * 100)}%`), el("span", {}, "used")));
}
