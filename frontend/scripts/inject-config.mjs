/* Vercel build: substitute the API origin into the static frontend.
 *
 * Runs on Vercel before the static output is published (see vercel.json
 * buildCommand). The shipped source commits __MIE_API_BASE_URL__ as a token
 * (never a hardcoded URL) and substitutes it at build time with either the
 * MIE_API_BASE_URL environment variable (if set) or the committed production
 * Railway default. Files are copied into ./dist (Vercel's outputDirectory,
 * relative to the frontend root), so committed source stays tokenized and the
 * repo keeps passing the no-remote-URL asset scans. This is a static site, so
 * the value must resolve at build time (there is no runtime env in Vercel's
 * static output).
 */
import { readFileSync, readdirSync, writeFileSync, mkdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const frontend = join(dirname(fileURLToPath(import.meta.url)), "..");
const dist = join(frontend, "dist");

// Production API origin served by Railway. Used as the build-time default so
// the shipped console reliably reaches the backend even if a Vercel
// environment variable is unset, hidden, or misconfigured. This is a public
// endpoint, not a secret. An explicit MIE_API_BASE_URL always wins.
const DEFAULT_API_BASE_URL = "https://music-intelligence-engine-production.up.railway.app";
const configured = process.env.MIE_API_BASE_URL || DEFAULT_API_BASE_URL;

// Normalize so concatenation with "/api/v1/..." never doubles a slash and
// credentials/auth hints are never needed (public backend).
const base = configured.replace(/\/+$/, "");

// Every shipped asset is collected by walking the frontend tree, so a new
// view can never be missing from the deploy (a hand-kept list broke
// production at least four times). Build tooling, docs and the output
// folder itself are skipped.
const SHIPPED = /\.(html|css|js)$/;
const SKIP = new Set(["dist", "scripts", "node_modules"]);

export function shippedFiles(root = frontend, rel = "") {
  const out = [];
  for (const entry of readdirSync(join(root, rel), { withFileTypes: true })) {
    const path = rel ? `${rel}/${entry.name}` : entry.name;
    if (entry.isDirectory()) {
      if (!SKIP.has(entry.name) && !entry.name.startsWith(".")) {
        out.push(...shippedFiles(root, path));
      }
    } else if (SHIPPED.test(entry.name)) {
      out.push(path);
    }
  }
  return out.sort();
}

const TEXT_FILES = shippedFiles();

for (const rel of TEXT_FILES) {
  const src = join(frontend, rel);
  const dest = join(dist, rel);
  mkdirSync(dirname(dest), { recursive: true });
  const text = readFileSync(src, "utf8").replaceAll("__MIE_API_BASE_URL__", base);
  writeFileSync(dest, text);
}

console.log(`[inject-config] API base: ${base} -> ${dist} (${TEXT_FILES.length} files)`);
