// The console page. Everything from the API is rendered as text, never as HTML.
import { accessToken, forgetToken, signIn, signedInRecently } from "./auth.js";

const main = document.getElementById("main");
const banner = document.getElementById("banner");
const toastBox = document.getElementById("toast");
let config;
let lastGood = 0;
let timer;
let generation = 0;
let deciding = false; // an open decision panel pauses refreshing, so it is not redrawn away

function el(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attributes)) {
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (value === true) node.setAttribute(key, "");
    else if (value) node.setAttribute(key, value);
  }
  node.append(...children.filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

const link = (href, text, cls) =>
  href && (href.startsWith("https://") || href.startsWith("#"))
    ? el("a", { href, class: cls, rel: "noreferrer", target: href.startsWith("#") ? null : "_blank" }, text)
    : el("span", { class: cls }, text);

const when = (iso) => (iso ? new Date(iso).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) : "");

function ago(iso) {
  if (!iso) return "";
  const minutes = Math.round((Date.now() - new Date(iso)) / 60000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes} min ago`;
  if (minutes < 48 * 60) return `${Math.round(minutes / 60)} h ago`;
  return `${Math.round(minutes / 1440)} days ago`;
}

function until(iso) {
  const minutes = Math.round((new Date(iso) - Date.now()) / 60000);
  if (minutes <= 0) return "expired";
  if (minutes < 60) return `in ${minutes} min`;
  return `in ${Math.round(minutes / 60)} h`;
}

const consoleUrl = (name) =>
  `https://${config.region}.console.aws.amazon.com/codesuite/codepipeline/pipelines/` +
  `${encodeURIComponent(name)}/view?region=${config.region}`;

const prLabel = (c) => (c.pr ? `PR #${c.pr}` : "commit");

function commitLine(c, extra) {
  if (!c) return el("span", { class: "mut" }, "no commit");
  const line = el("div", { class: "commit" },
    el("code", {}, c.short),
    el("span", { class: "title", title: c.title }, c.title),
    link(c.url, prLabel(c), "chip"),
  );
  return extra ? el("div", {}, line, el("div", { class: "mut small sub" }, extra)) : line;
}

const STATUS = { InProgress: "running", Succeeded: "succeeded", Failed: "failed", Superseded: "superseded", Stopped: "stopped", Stopping: "stopping" };
const human = (status) => STATUS[status] || (status ? status.toLowerCase() : "not run");

const pill = (value) => el("span", { class: `pill ${value}` }, value);

function toast(text, kind = "ok") {
  toastBox.textContent = text;
  toastBox.className = `toast ${kind}`;
  toastBox.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => (toastBox.hidden = true), 6000);
}

const canApprove = (pipeline, w) => Boolean(w.commit) && (config.approvable || []).includes(pipeline.name);

// --- the approval card -------------------------------------------------------------------------

function approval(pipeline, w) {
  const old = w.newer.length > 0 || w.newerUnknown;
  const card = el("section", { class: `card approval${old ? " stale-commit" : ""}` });
  const newer = w.newer.length
    ? el("div", { class: "alert" },
        el("strong", {}, "Not the newest commit"),
        `${w.newer.length === 1 ? "A newer commit is" : `${w.newer.length} newer commits are`} queued behind this one. ` +
          "Rejecting this one lets the newest go next.",
        el("ul", { class: "history" }, ...w.newer.map((c) => el("li", {}, commitLine(c, human(c.status))))))
    : w.newerUnknown
      ? el("div", { class: "alert warn" }, el("strong", {}, "Old run"),
          "This run is too old to tell whether a newer commit exists. Check before approving.")
      : null;

  const body = [
    el("div", { class: "row" },
      el("span", { class: "eyebrow" }, `${pipeline.name} · ${w.stage}`),
      pill("waiting")),
    el("div", { class: "sha" }, w.commit ? w.commit.short : "unknown"),
    w.commit && el("div", { class: "commit-title" }, w.commit.title),
    w.commit && link(w.commit.url, `View ${prLabel(w.commit)} on GitHub`, "chip"),
    el("dl", { class: "meta" },
      el("dt", {}, "Waiting"), el("dd", {}, `${ago(w.since)}`),
      w.expires && el("dt", {}, "Expires"), w.expires && el("dd", {}, `${until(w.expires)} (${when(w.expires)})`),
      el("dt", {}, "Live now"), el("dd", {}, pipeline.live ? commitLine(pipeline.live) : "nothing deployed yet"),
    ),
    (w.plans || []).length > 0 && el("div", { class: "plans" },
      el("div", { class: "eyebrow" }, "Terraform plan"),
      el("ul", {}, ...w.plans.map((line) => el("li", { class: "mono small" }, line)))),
    newer,
  ];

  if (!canApprove(pipeline, w)) {
    card.append(...body, link(consoleUrl(pipeline.name), "Answer in the AWS console", "button"),
      el("p", { class: "mut small" }, "This console is not set up to approve this pipeline."));
    return card;
  }
  const slot = el("div");
  const buttons = old
    ? el("div", { class: "actions" },
        el("button", { class: "primary-reject", onclick: () => open("Rejected") }, "Reject old commit"),
        el("button", { class: "ghost", onclick: () => open("Approved") }, "Approve anyway…"))
    : el("div", { class: "actions" },
        el("button", { class: "approve", onclick: () => open("Approved") }, `Approve ${w.commit.short}`),
        el("button", { class: "reject", onclick: () => open("Rejected") }, "Reject"));
  card.append(...body, buttons, slot);

  function open(decision) {
    deciding = true;
    buttons.hidden = true;
    slot.replaceChildren(panel(pipeline, w, decision, old, () => {
      deciding = false;
      buttons.hidden = false;
      slot.replaceChildren();
    }));
  }
  return card;
}

function panel(pipeline, w, decision, old, close) {
  const approving = decision === "Approved";
  const comment = el("textarea", {
    id: "comment", maxlength: "300",
    placeholder: approving ? "Optional note" : "Why? For example: superseded by a newer commit",
  });
  const confirm = old && approving
    ? el("input", { id: "confirm", autocomplete: "off", autocapitalize: "off", spellcheck: "false",
        inputmode: "text", placeholder: w.commit.short })
    : null;
  const error = el("div", { class: "error", role: "alert" });
  const submit = el("button", { class: approving ? "approve" : "primary-reject" },
    approving ? `Approve ${w.commit.short} for deploy` : `Reject ${w.commit.short}`);
  submit.addEventListener("click", async () => {
    error.textContent = "";
    if (!approving && !comment.value.trim()) {
      error.textContent = "Say why you are rejecting it.";
      return;
    }
    if (confirm && confirm.value.trim().toLowerCase() !== w.commit.short) {
      error.textContent = `Type ${w.commit.short} to approve the older commit.`;
      return;
    }
    submit.disabled = true;
    submit.textContent = approving ? "Approving…" : "Rejecting…";
    const result = await decide(pipeline, w, decision, comment.value, confirm ? confirm.value : "");
    if (result.ok) {
      close();
      toast(approving ? `Approved ${w.commit.short}. Deploying now.` : `Rejected ${w.commit.short}.`);
      refresh();
      return;
    }
    submit.disabled = false;
    submit.textContent = approving ? `Approve ${w.commit.short} for deploy` : `Reject ${w.commit.short}`;
    error.textContent = result.error;
    if (result.code === "changed") {
      close();
      toast(result.error, "bad");
      refresh();
    }
  });
  return el("div", { class: "panel" },
    el("p", {}, approving
      ? `Deploy ${w.commit.short} "${w.commit.title}" to ${pipeline.name}?`
      : `Reject ${w.commit.short}? This run stops and counts as failed, so expect a failure email.`),
    confirm && el("label", { for: "confirm" }, `This is not the newest commit. Type ${w.commit.short} to approve it anyway.`),
    confirm,
    el("label", { for: "comment" }, approving ? "Note (optional)" : "Reason"),
    comment,
    error,
    el("div", { class: "actions" }, el("button", { class: "ghost", onclick: close }, "Cancel"), submit),
  );
}

async function decide(pipeline, w, decision, comment, confirm) {
  try {
    const token = await accessToken(config);
    if (!token) return { ok: false, error: "Signing in…" };
    const response = await fetch("/api/approve", {
      method: "POST",
      headers: { authorization: `Bearer ${token}`, "content-type": "application/json" },
      cache: "no-store",
      body: JSON.stringify({
        pipeline: pipeline.name,
        stage: w.stage,
        action: w.action,
        execution: w.execution,
        sha: w.commit.sha,
        decision,
        comment,
        confirm,
        newerShown: w.newer.map((c) => c.sha),
      }),
    });
    const data = await response.json().catch(() => ({}));
    if (response.ok) return { ok: true, ...data };
    if (data.code === "sign-in-again" || response.status === 401) {
      if (signedInRecently()) {
        return { ok: false, error: "Your sign-in is still too old. Sign out of the sign-in page, then try again." };
      }
      forgetToken();
      deciding = false;
      await signIn(config, { fresh: true }); // comes back to this page; tap again
      return { ok: false, error: "Signing in again…" };
    }
    return { ok: false, code: data.code, error: data.error || `Request failed (${response.status})` };
  } catch {
    return { ok: false, error: "Network error. Nothing may have been decided: refresh and look again." };
  }
}

// --- pages -------------------------------------------------------------------------------------

function stripOf(p) {
  return el("div", { class: "strip", "aria-hidden": "true" },
    ...(p.stages || []).map((s) => {
      const waiting = p.waiting.some((w) => w.stage === s.name);
      return el("i", { class: waiting ? "waiting" : s.closed && !s.status ? "closed" : s.status || "", title: `${s.name}: ${human(s.status)}` });
    }));
}

function inbox(data) {
  const waiting = data.pipelines.flatMap((p) => p.waiting.map((w) => approval(p, w)));
  const count = (s) => data.pipelines.filter((p) => p.status === s).length;
  const order = { waiting: 0, failed: 1, unknown: 2, running: 3, ok: 4 };
  const cards = [...data.pipelines]
    .sort((a, b) => order[a.status] - order[b.status] || a.name.localeCompare(b.name))
    .map((p) =>
      el("a", { class: "card", href: `#pipeline/${encodeURIComponent(p.name)}` },
        el("div", { class: "row" }, el("span", { class: "name" }, p.name), pill(p.status)),
        ...(p.error
          ? [el("p", { class: "mut small" }, "Could not read this pipeline right now.")]
          : [stripOf(p),
             el("div", { class: "small" }, p.live ? commitLine(p.live, `live ${ago(p.live.at)}`) : el("span", { class: "mut" }, "Nothing deployed yet"))]),
      ),
    );
  return [
    el("div", { class: "tiles" },
      ...[["waiting", "Waiting"], ["failed", "Failed"], ["running", "Running"], ["ok", "Healthy"]].map(([k, label]) =>
        el("div", { class: `tile ${k}` }, el("b", {}, String(count(k))), el("span", {}, label)))),
    waiting.length
      ? el("h2", {}, waiting.length === 1 ? "Waiting for you" : `${waiting.length} waiting for you`)
      : el("div", { class: "card empty" }, el("span", { class: "big" }, "✓"), "Nothing is waiting for approval."),
    ...waiting,
    el("h2", {}, "Pipelines"),
    ...(cards.length ? cards : [el("p", { class: "mut" }, "No pipelines found.")]),
  ];
}

function detail(p) {
  const stages = p.stages.map((s) => {
    const waiting = p.waiting.some((w) => w.stage === s.name);
    return el("li", {},
      el("span", { class: `dot ${waiting ? "waiting" : s.status || ""}` }),
      el("div", { class: "row" }, el("span", { class: "stage-name" }, s.name),
        el("span", { class: "mut small" }, waiting ? "waiting for approval" : human(s.status))),
      s.commit && el("div", { class: "note" }, commitLine(s.commit)),
      s.closed && el("div", { class: "alert warn note" }, `Stage closed: ${s.closedReason || "transition disabled"}`),
      ...s.queued.map((c) => el("div", { class: "note mut" }, "Held before this stage: ", commitLine(c))),
      ...s.failedActions.map((a) => el("div", { class: "note" }, "Failed: ", link(a.url, `${a.name} (logs)`))),
    );
  });
  const history = p.history.map((row) =>
    el("li", {},
      commitLine(row.commit),
      el("div", { class: "runs" }, ...row.runs.map((run) =>
        el("span", { class: `run ${run.status}`, title: when(run.started) },
          `${human(run.status)} · ${ago(run.started)}${run.restarted ? " · restarted" : ""}`))),
    ),
  );
  return [
    el("a", { class: "back", href: "#" }, "← All pipelines"),
    el("div", { class: "row" }, el("h1", {}, p.name), pill(p.status)),
    p.repo && el("div", { class: "mut small" }, link(`https://github.com/${p.repo}`, p.repo), ` · ${p.mode.toLowerCase()} mode`),
    ...p.waiting.map((w) => approval(p, w)),
    el("h2", {}, "Live"),
    el("div", { class: "card" }, p.live ? commitLine(p.live, `since ${ago(p.live.at)}`) : el("span", { class: "mut" }, "Nothing deployed yet")),
    el("h2", {}, "Stages"),
    el("div", { class: "card" }, stripOf(p), el("ul", { class: "timeline" }, ...stages)),
    el("h2", {}, "History"),
    el("div", { class: "card" }, history.length ? el("ul", { class: "history" }, ...history) : el("p", { class: "mut" }, "No runs yet.")),
    link(consoleUrl(p.name), "Open in the AWS console", "button ghost"),
  ];
}

// --- refreshing --------------------------------------------------------------------------------

function showStale() {
  const stale = lastGood && Date.now() - lastGood > config.staleSeconds * 1000;
  document.body.classList.toggle("stale", Boolean(stale));
  if (stale) {
    banner.hidden = false;
    banner.textContent = `Out of date: last updated ${when(new Date(lastGood).toISOString())}.`;
  }
}

async function refresh() {
  clearTimeout(timer);
  if (deciding) return;
  const mine = ++generation;
  try {
    const token = await accessToken(config);
    if (!token) return;
    const name = location.hash.startsWith("#pipeline/") ? decodeURIComponent(location.hash.slice("#pipeline/".length)) : null;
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
    if (mine !== generation || deciding) return; // the view changed, or a decision started, while loading
    main.replaceChildren(...(name ? detail(data) : inbox(data)));
    document.title = name ? `${name} · Pipelines` : "Pipelines";
    document.getElementById("asof").textContent = `updated ${new Date(data.asOf).toLocaleTimeString([], { timeStyle: "short" })}`;
    lastGood = Date.now();
    banner.hidden = true;
    document.body.classList.remove("stale");
  } catch (error) {
    banner.hidden = false;
    banner.textContent = error.message;
    showStale();
  }
  if (!document.hidden) timer = setTimeout(refresh, config.pollSeconds * 1000);
}

async function start() {
  config = await (await fetch("config.json", { cache: "no-store" })).json();
  addEventListener("hashchange", () => {
    deciding = false;
    main.replaceChildren(el("div", { class: "loading" }, el("span", { class: "spinner" }), "Loading…"));
    scrollTo(0, 0);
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
