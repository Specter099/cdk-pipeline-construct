// Runs the console's real auth.js against stand-ins for the browser and the sign-in host, and prints
// what each visit did. Used by test_console_auth.py: `node console_auth.mjs <web dir>`, with
// {search, local, session, replies, calls} as JSON on stdin. Each call is a function name, or
// "later" to move the clock 20 minutes on.
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

const input = JSON.parse(readFileSync(0, "utf8"));
const storage = (data) => ({ getItem: (k) => data[k] ?? null, setItem: (k, v) => (data[k] = v), removeItem: (k) => delete data[k] });
const local = input.local || {};
const requests = [];
const redirects = [];
const realNow = Date.now;
let ahead = 0;
Date.now = () => realNow() + ahead;
Object.assign(globalThis, {
  location: { origin: "https://console.test", search: input.search || "", hash: "", assign: (url) => redirects.push(url) },
  history: { replaceState() { location.search = ""; } },
  localStorage: storage(local),
  sessionStorage: storage(input.session || {}),
  fetch: async (url, options) => {
    requests.push(Object.fromEntries(options.body));
    const { status = 200, ...data } = input.replies.shift();
    return { ok: status === 200, status, json: async () => data };
  },
});

const auth = await import(pathToFileURL(`${process.argv[2]}/auth.js`));
const config = { authDomain: "auth.test", clientId: "client" };
const results = [];
for (const call of input.calls) {
  if (call === "later") ahead += 20 * 60 * 1000;
  else results.push(await Promise.resolve(auth[call](config)).catch((error) => `error: ${error.message}`));
}
console.log(JSON.stringify({ results, requests, redirects, local }));
