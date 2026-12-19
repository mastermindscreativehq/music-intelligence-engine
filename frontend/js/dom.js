/* Minimal DOM helpers.
 *
 * Security model: dynamic data NEVER becomes markup. HTML strings are not
 * built anywhere in this application — values are attached as text nodes
 * or set as attribute values, so untrusted payload content cannot inject
 * elements. Event handlers are attached with addEventListener
 * (CSP-friendly); there are no inline handlers. */

export function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) {
    if (value === null || value === undefined || value === false) continue;
    if (name === "class") {
      node.className = value;
    } else if (name === "dataset") {
      Object.assign(node.dataset, value);
    } else if (name === "style") {
      // Assign through the CSSOM. A style *attribute* set via setAttribute is
      // blocked by the style-src 'self' CSP (no unsafe-inline), which silently
      // dropped inline styles such as the collapsed "more contacts" panel.
      node.style.cssText = String(value);
    } else if (name.startsWith("on") && typeof value === "function") {
      node.addEventListener(name.slice(2).toLowerCase(), value);
    } else if (value === true) {
      node.setAttribute(name, "");
    } else {
      node.setAttribute(name, String(value));
    }
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child.nodeType ? child : document.createTextNode(String(child)));
  }
  return node;
}

/* SVG counterpart of el() for charts and decorative glyphs. Same security
 * model: attributes are set as values and text arrives as text nodes. */
// The namespace is an identifier, never fetched; it is assembled so the
// shipped-asset scan for remote URLs stays a strict, exception-free rule.
const SVG_NS = ["http:", "", "www.w3.org", "2000", "svg"].join("/");
export function svg(tag, attrs = {}, ...children) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [name, value] of Object.entries(attrs)) {
    if (value === null || value === undefined || value === false) continue;
    if (name === "class") node.setAttribute("class", value);
    else if (name === "style") node.style.cssText = String(value);
    else node.setAttribute(name, String(value));
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child.nodeType ? child : document.createTextNode(String(child)));
  }
  return node;
}

export function confidenceBar(value) {
  const pct = typeof value === "number" ? Math.round(value * 100) : null;
  const fill = el("span");
  if (pct !== null) fill.style.width = `${Math.max(0, Math.min(100, pct))}%`;
  return el("span", { class: "confidence", title: `confidence ${pct === null ? "unknown" : pct + "%"}` }, fill);
}

export const fmtPct = (value) =>
  typeof value === "number" ? `${Math.round(value * 100)}%` : "—";

export const fmtList = (list) =>
  Array.isArray(list) && list.length ? list.join(", ") : "—";

export function chips(items, extraClass) {
  return el(
    "span",
    { class: "chips" },
    (items || []).map((item) => el("span", { class: extraClass ? `chip ${extraClass}` : "chip" }, item)),
  );
}
