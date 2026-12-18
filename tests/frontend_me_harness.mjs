/* Behavioral harness: run the REAL frontend api.js under Node with minimal
 * browser shims. The OAuth return URL carries a one-time handoff code (never a
 * session token). The harness strips the OAuth parameters from the address bar,
 * redeems the code with a POST, then calls api.me() and reports what the client
 * actually produced: the cleaned URL, the redeem request, and the Authorization
 * header on the /auth/me read. Node stands in for the browser runtime; fetch is
 * stubbed, so no network is touched.
 *
 * Env: MIE_TEST_API_JS (absolute path to api.js), MIE_TEST_TOKEN (session
 * token the stub returns from the redeem call), MIE_TEST_HANDOFF_CODE (code the
 * callback issued), MIE_TEST_ORIGIN (optional console origin).
 */
import { pathToFileURL } from "node:url";

const apiPath = process.env.MIE_TEST_API_JS;
const token = process.env.MIE_TEST_TOKEN || "";
const code = process.env.MIE_TEST_HANDOFF_CODE || "";
const origin = process.env.MIE_TEST_ORIGIN || "https://console.example";

if (!apiPath) {
  console.error("MIE_TEST_API_JS is not set");
  process.exit(2);
}

const shim = { cleanedUrl: null };

globalThis.window = {
  location: {
    href: `${origin}/?oauth=connected&oauth_code=${encodeURIComponent(code)}`,
    origin,
    hash: "",
  },
  history: {
    replaceState(_state, _title, url) {
      shim.cleanedUrl = String(url);
    },
  },
};

globalThis.localStorage = {
  _data: {},
  getItem(key) {
    return Object.prototype.hasOwnProperty.call(this._data, key)
      ? this._data[key]
      : null;
  },
  setItem(key, value) {
    this._data[key] = String(value);
  },
  removeItem(key) {
    delete this._data[key];
  },
};

const calls = [];
globalThis.fetch = async (url, options) => {
  const u = String(url);
  calls.push({
    url: u,
    method: (options && options.method) || "GET",
    body: options && options.body,
    headers: options && options.headers,
    credentials: options && options.credentials,
  });
  if (u.includes("/api/v1/auth/handoff")) {
    return {
      status: 200,
      json: async () => ({ ok: true, data: { session: { session_token: token } } }),
    };
  }
  return {
    status: 200,
    json: async () => ({ ok: true, data: { user: { user_id: "u1" } } }),
  };
};

const mod = await import(pathToFileURL(apiPath).href);
const adopted = mod.api.adoptAuthFromUrl();
const redeemed = await mod.api.redeemAuthHandoff(adopted.handoffCode);
await mod.api.me();

const redeemCall = calls.find((c) => c.url.includes("/api/v1/auth/handoff")) || {};
const meCall = calls.find((c) => c.url.includes("/api/v1/auth/me")) || {};
const meHeaders = new Headers(meCall.headers || {});
console.log(JSON.stringify({
  handoffCode: adopted.handoffCode,
  cleanedUrl: shim.cleanedUrl,
  redeemed,
  redeemMethod: redeemCall.method,
  redeemBody: redeemCall.body,
  storedToken: globalThis.localStorage.getItem("mie_auth_token"),
  requestUrl: meCall.url,
  authorization: meHeaders.get("Authorization"),
  credentials: meCall.credentials,
}));
