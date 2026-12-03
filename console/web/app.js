// Read-only console. Everything from the API is rendered as text, never as HTML.
import { accessToken, forgetToken, signIn } from "./auth.js";

const POLL_MS = 15000;
const STALE_MS = 30000;
const main = document.getElementById("main");
const banner = document.getElementById("banner");
let config;
let lastGood = 0;
let timer;
let generation = 0;

function el(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attributes)) if (value) node.setAttribute(key, value);
  node.append(...children.filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

const link = (href, text, cls) =>
  href && (href.startsWith("https://") || href.startsWith("#"))
    ? el("a", { href, class: cls, rel: "noreferrer", target: href.startsWith("#") ? null : "_blank" }, text)
    : el("span", {}, text);

const when = (iso) => (iso ? new Date(iso).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) : "");

const consoleUrl = (name) =>
  `https://${config.region}.console.aws.amazon.com/codesuite/codepipeline/pipelines/` +
  `${encodeURIComponent(name)}/view?region=${config.region}`;

const prLabel = (c) => (c.pr ? `PR #${c.pr}` : `commit ${c.short}`);

function commitLine(c) {
  if (!c) return el("span", { class: "mut" }, "no commit");
  return el("span", {}, el("code", {}, c.short), ` ${c.title} · `, link(c.url, prLabel(c)));
}

const status = (value) => el("span", { class: `status ${value}` }, value);

function approval(pipeline, w) {
  const newer = w.newer.length
    ? el("div", { class: "warn" }, `NOT THE NEWEST. ${w.newer.length} newer commit(s):`,
        el("ul", {}, ...w.newer.map((c) => el("li", {}, commitLine(c), ` (${c.status})`))))
    : w.newerUnknown
      ? el("div", { class: "warn" }, "This run is old. Cannot tell whether a newer commit exists.")
      : null;
  return el("section", { class: "card waiting" },
    el("div", { class: "mut" }, `${pipeline.name} · ${w.action} · waiting since ${when(w.since)}`),
    el("div", { class: "sha" }, w.commit ? w.commit.short : "unknown"),
    w.commit && el("div", {}, el("strong", {}, w.commit.title)),
    w.commit && el("div", {}, link(w.commit.url, `View ${prLabel(w.commit)}`)),
    el("div", { class: "mut" }, "Live now: ", commitLine(pipeline.live)),
    w.expires && el("div", { class: "mut" }, `Expires ${when(w.expires)}`),
    newer,
    link(consoleUrl(pipeline.name), "Approve or reject in the AWS console", "button"),
  );
}

function inbox(data) {
  const waiting = data.pipelines.flatMap((p) => p.waiting.map((w) => approval(p, w)));
  const order = { waiting: 0, failed: 1, unknown: 2, running: 3, ok: 4 };
  const cards = [...data.pipelines]
    .sort((a, b) => order[a.status] - order[b.status])
    .map((p) =>
      el("section", { class: "card" },
        el("div", {}, link(`#pipeline/${p.name}`, p.name), " ", status(p.status)),
        p.error
          ? el("div", { class: "mut" }, "Could not read this pipeline.")
          : el("div", { class: "mut" }, "Live: ", p.live ? commitLine(p.live) : "nothing deployed yet"),
      ),
    );
  return [
    el("h1", {}, waiting.length ? `${waiting.length} waiting for approval` : "Nothing waiting for approval"),
    ...waiting,
    el("h2", {}, "All pipelines"),
    ...(cards.length ? cards : [el("p", {}, "No pipelines found.")]),
  ];
}

function detail(p) {
  const stages = p.stages.map((s) =>
    el("li", {},
      el("strong", {}, s.name), " ", s.status || "not run",
      s.commit && el("div", {}, commitLine(s.commit)),
      s.closed && el("div", { class: "warn" }, `Stage closed: ${s.closedReason || "transition disabled"}`),
      ...s.queued.map((c) => el("div", { class: "mut" }, "Held before this stage: ", commitLine(c))),
      ...s.failedActions.map((a) => el("div", {}, "Failed: ", link(a.url, a.name))),
    ),
  );
  const history = p.history.map((row) =>
    el("li", {},
      commitLine(row.commit),
      ...row.runs.map((run) =>
        el("div", { class: "mut" }, `${run.status} · ${when(run.started)}${run.restarted ? " · restarted by self-update" : ""}`)),
    ),
  );
  return [
    el("h1", {}, p.name, " ", status(p.status)),
    ...p.waiting.map((w) => approval(p, w)),
    el("div", { class: "card" }, "Live: ", p.live ? commitLine(p.live) : "nothing deployed yet"),
    el("h2", {}, "Stages"),
    el("div", { class: "card" }, el("ul", {}, ...stages)),
    el("h2", {}, "History"),
    el("div", { class: "card" }, el("ul", {}, ...history)),
    link(consoleUrl(p.name), "Open in the AWS console", "button"),
  ];
}

function showStale() {
  const stale = lastGood && Date.now() - lastGood > STALE_MS;
  document.body.classList.toggle("stale", Boolean(stale));
  if (stale) {
    banner.hidden = false;
    banner.textContent = `Out of date: last updated ${when(new Date(lastGood).toISOString())}.`;
  }
}

async function refresh() {
  clearTimeout(timer);
  const mine = ++generation;
  try {
    const token = await accessToken(config);
    if (!token) return;
    const name = location.hash.startsWith("#pipeline/") ? location.hash.slice("#pipeline/".length) : null;
    const response = await fetch(name ? `/api/pipelines/${encodeURIComponent(name)}` : "/api/overview", {
      headers: { authorization: `Bearer ${token}` },
      cache: "no-store",
    });
    if (response.status === 401) {
      forgetToken();
      await signIn(config); // the pool's session usually makes this silent
      return;
    }
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
    if (mine !== generation) return; // the view changed while this was loading
    main.replaceChildren(...(name ? detail(data) : inbox(data)));
    document.getElementById("asof").textContent = `as of ${new Date(data.asOf).toLocaleTimeString()}`;
    lastGood = Date.now();
    banner.hidden = true;
    document.body.classList.remove("stale");
  } catch (error) {
    banner.hidden = false;
    banner.textContent = error.message;
    showStale();
  }
  if (!document.hidden) timer = setTimeout(refresh, POLL_MS);
}

async function start() {
  config = await (await fetch("config.json", { cache: "no-store" })).json();
  addEventListener("hashchange", () => {
    main.replaceChildren(el("p", {}, "Loading…"));
    refresh();
  });
  document.addEventListener("visibilitychange", () => {
    showStale();
    if (document.hidden) clearTimeout(timer);
    else refresh();
  });
  setInterval(showStale, 5000);
  refresh();
}

start();
