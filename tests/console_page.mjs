// Runs the console's real page script against a small stand-in for the browser, and prints what the
// approval card shows. Used by test_console_page.py: `node console_page.mjs <web dir>`, with
// {view, config, open, steps, type} as JSON on stdin. For several pipelines: {frames, replies, script}
// (see test_console_batch.py).
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

class Element {
  constructor(tag) {
    Object.assign(this, { tag, attributes: {}, children: [], listeners: {}, hidden: false, className: "", value: "" });
    this.classList = { toggle() {}, remove() {} };
  }
  setAttribute(key, value) {
    this.attributes[key] = value;
    if (key === "class") this.className = value;
  }
  append(...nodes) { this.children.push(...nodes.map((n) => (n instanceof Element ? n : String(n)))); }
  replaceChildren(...nodes) { this.children = nodes; }
  addEventListener(type, handler) { (this.listeners[type] ||= []).push(handler); }
  async fire(type) { for (const handler of this.listeners[type] || []) await handler({ target: this }); }
  get open() { return "open" in this.attributes; }
  set open(on) { on ? (this.attributes.open = "") : delete this.attributes.open; }
  set textContent(text) { this.children = [text]; }
  get textContent() { return this.children.map((c) => (typeof c === "string" ? c : c.textContent)).join(""); }
}

const input = JSON.parse(readFileSync(0, "utf8"));
const setTimeoutReal = globalThis.setTimeout;
const byId = {};
const posts = [];
const visits = []; // the timings it sent along
const reads = []; // what the page asked the API for
const authorized = []; // requests that carried a sign-in token
let tokenRequests = 0;
const frames = input.frames || [[input.view]]; // what the overview answers: the next one after each {poll}
let frame = 0;
let left = false; // the page went to the sign-in page
const stored = { pkce: JSON.stringify({ verifier: "v", state: "s", hash: "" }) }; // back from the sign-in page
let pause;
let poll; // the page's next refresh
const kept = { ...input.kept }; // what an earlier visit left in this browser
const onWindow = {};
let held = Boolean(input.hold); // the API has not answered yet
Object.assign(globalThis, {
  document: {
    hidden: false, body: new Element("body"), createElement: (tag) => new Element(tag),
    getElementById: (id) => (byId[id] ||= new Element("div")), addEventListener() {},
  },
  location: { origin: "https://console.test", search: input.noCode ? "" : "?code=c&state=s", hash: "", assign() { left = true; } },
  history: { replaceState() {} },
  sessionStorage: { getItem: (k) => stored[k] ?? null, setItem: (k, v) => (stored[k] = v), removeItem: (k) => delete stored[k] },
  localStorage: { getItem: (k) => kept[k] ?? null, setItem: (k, v) => (kept[k] = v), removeItem: (k) => delete kept[k] },
  addEventListener: (type, handler) => { onWindow[type] = handler; }, scrollTo() {}, setInterval() {}, clearTimeout() {},
  setTimeout: (run, ms) => { poll = run; pause = ms; },
  fetch: async (url, options = {}) => {
    const reply = (data) => ({ ok: true, status: 200, json: async () => data });
    if (url === "config.json") return reply({ region: "us-east-1", authDomain: "auth.test", pollSeconds: 30, staleSeconds: 90, signIn: input.signIn ?? true, ...input.config });
    if (options.headers?.authorization) authorized.push(url);
    if (url.endsWith("/oauth2/token")) tokenRequests += 1;
    if (url.endsWith("/oauth2/token") && input.tokenStatus) return { ok: false, status: input.tokenStatus };
    if (url.endsWith("/oauth2/token")) return reply({ access_token: "t", expires_in: 900, refresh_token: "r" });
    if (url === "/api/approve") {
      posts.push(JSON.parse(options.body));
      if (input.slowApproval) await new Promise(() => {});
      const refused = ((input.replies || {})[posts.at(-1).pipeline] || []).shift();
      if (refused) return { ok: false, status: refused.status, json: async () => refused };
      return reply({ decision: posts.at(-1).decision });
    }
    if (input.apiStatus) return { ok: false, status: input.apiStatus, json: async () => ({ error: "refused" }) };
    while (held) await new Promise((resolve) => setTimeoutReal(resolve, 1));
    const now = frames[Math.min(frame, frames.length - 1)];
    reads.push(url.replace(/[?&]took=.*/, ""));
    if (url.includes("took=")) visits.push(url.split("took=")[1]);
    if (url.startsWith("/api/pipelines/")) return reply({ asOf: "2026-12-03T15:00:00+00:00", ...now.find((p) => url.endsWith(`/${p.name}`)) });
    const version = input.config?.live && !input.noVersion ? `v${Math.min(frame, frames.length - 1)}` : undefined;
    if (version && url.includes(`seen=${version}`)) return reply({ asOf: "2026-12-03T15:00:01+00:00", same: true, version });
    return reply({ version, asOf: "2026-12-03T15:00:00+00:00", pipelines: frames[Math.min(frame, frames.length - 1)] });
  },
});

const settle = () => new Promise((resolve) => setImmediate(resolve));
async function idle() { for (let i = 0; i < 20; i += 1) await settle(); }

function* walk(node, folded = false) {
  if (typeof node === "string" || node.hidden) return;
  yield [node, folded];
  const closed = node.tag === "details" && !node.open;
  for (const child of node.children) yield* walk(child, folded || (closed && child.tag !== "summary"));
}
// the text in view, or everything including what is folded away
function text(node, all) {
  if (typeof node === "string") return node;
  if (node.hidden) return "";
  const shown = node.tag === "details" && !node.open && !all ? node.children.filter((c) => c.tag === "summary") : node.children;
  return shown.map((c) => text(c, all)).join(["span", "code", "strong", "a"].includes(node.tag) ? "" : " ");
}
const card = () => [...walk(byId.main)].map(([n]) => n).find((n) => n.className === "card approval");
const all = (tag) => [...walk(card())].filter(([n]) => n.tag === tag);

await import(pathToFileURL(`${process.argv[2]}/app.js`));
await idle();
for (const label of input.open || []) {
  const [node] = all("details").find(([n]) => text(n.children[0], true).startsWith(label));
  node.open = true;
  await node.fire("toggle");
}
if (input.refresh) {
  await poll();
  await idle();
}
for (const label of input.steps || []) {
  for (const [field] of all("input")) field.value = input.type || "";
  const found = all("button").find(([n, folded]) => !folded && n.textContent === label);
  if (!found) throw new Error(`no button in view: ${label}`);
  await found[0].fire("click");
  await idle();
}
const clean = (s) => s.replace(/\s+/g, " ").trim();
// several pipelines: press buttons, tick boxes and let the page refresh, anywhere on the page
const everywhere = (tag) => [...walk(byId.main)].filter(([n, folded]) => n.tag === tag && !folded).map(([n]) => n);
for (const step of input.script || []) {
  if (step.poll) {
    frame += 1;
    await poll();
  }
  if (step.answer) held = false;
  if (step.answer) await new Promise((resolve) => setTimeoutReal(resolve, 20));
  // hashing for the sign-in link runs on another thread, so it can outlast idle()
  for (let i = 0; step.leave && !left && i < 2000; i += 1) await new Promise((resolve) => setTimeoutReal(resolve, 1));
  if (step.hold) held = true;
  if (step.go !== undefined) {
    location.hash = step.go;
    onWindow.hashchange();
  }
  if (step.press) {
    const button = everywhere("button").find((n) => n.textContent === step.press);
    if (!button) throw new Error(`no button in view: ${step.press}`);
    if (input.slowApproval) button.fire("click");
    else await button.fire("click");
  }
  if (step.untick) {
    const box = everywhere("input").find((n) => n.attributes["aria-label"] === step.untick);
    box.checked = false;
    await box.fire("change");
  }
  if (step.first) {
    const [select] = everywhere("select");
    select.value = step.first;
    await select.fire("change");
  }
  await idle();
}
if (input.frames) {
  const cards = [...walk(byId.main)].map(([n]) => n).filter((n) => n.tag === "section");
  console.log(JSON.stringify({
    cards: cards.map((n) => clean(text(n))),
    buttons: everywhere("button").map((n) => n.textContent),
    page: clean(text(byId.main)),
    posts, left, authorized, tokenRequests, kept, reads, visits, pause: pause / 1000,
    inert: cards.map((n) => Boolean(n.inert)),
    asof: byId.asof ? clean(text(byId.asof)) : "",
  }));
  process.exit(0);
}
console.log(JSON.stringify({
  ask: card() && clean(text([...walk(card())].find(([n]) => n.className === "ask")[0], true)),
  shown: clean(text(card())),
  everything: clean(text(card(), true)),
  folds: all("details").filter(([n]) => n.className === "fold").map(([n]) => ({ label: n.children[0].textContent, open: n.open, text: clean(text(n, true)) })),
  buttons: all("button").map(([n, folded]) => ({ label: n.textContent, recommended: n.className.includes("big"), folded })),
  posts, authorized, tokenRequests,
}));
