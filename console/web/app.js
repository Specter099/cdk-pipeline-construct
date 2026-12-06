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

const approvable = (name) => (config.approvable || []).some((n) => n === "*" || n === name);
const canApprove = (pipeline, w) => Boolean(w.commit) && approvable(pipeline.name);

// --- the approval card -------------------------------------------------------------------------
//
// One card per waiting approval, showing every commit in line for it as a stack, newest first.
// The plain-language rule: only one run of a pipeline waits at the approval at a time; a newer
// merge queues behind it. Approving the waiting one deploys that older code first.

const compareUrl = (c, base) =>
  c && base && c.repo && base.sha !== c.sha ? `https://github.com/${c.repo}/compare/${base.sha}...${c.sha}` : null;

const planList = (plans) =>
  plans && plans.length > 0 && el("div", { class: "plans" },
    el("div", { class: "eyebrow" }, "Terraform plan"),
    el("ul", {}, ...plans.map((line) => el("li", { class: "mono small" }, line))));

// Claude's reading of a plan. Advice for the approver: it never approves or blocks anything.
const briefPart = (label, text) => text && el("div", { class: "brief-part" }, el("strong", {}, label), " ", text);
const briefItems = (label, items) =>
  items && items.length > 0 && el("div", { class: "brief-part" }, el("strong", {}, label),
    el("ul", {}, ...items.map((item) => el("li", {}, item))));

const briefCard = (b) =>
  el("div", { class: `brief ${b.risk || "none"}` },
    el("div", { class: "row" },
      el("span", { class: "eyebrow" }, `Brief${b.root ? ` · ${b.root}` : ""}`),
      b.risk && el("span", { class: `risk ${b.risk}` }, `${b.risk} risk`)),
    b.ok
      ? el("div", { class: "brief-headline" }, b.headline)
      : el("div", { class: "mut small" }, `No brief for this plan${b.unavailable ? `: ${b.unavailable}` : "."}`),
    b.summary && el("p", { class: "small" }, b.summary),
    briefItems("Found by the pipeline's rules", b.reasons),
    briefPart("Could break:", b.blastRadius),
    briefItems("A revert would not undo", b.irreversible),
    briefPart("To roll back:", b.rollback),
    briefItems("Check after the apply", b.watch),
    b.omitted > 0 && el("div", { class: "mut small" }, `${b.omitted} more resources change that the brief does not cover.`),
    el("div", { class: "mut small" },
      b.ok && b.model ? `Written by Claude (${b.model}) from the plan's resource names, not its values. ` : "",
      b.plan ? `Plan ${b.plan}. ` : "", "Advice only: read the plan before approving."));

const briefList = (briefs) => briefs && briefs.length > 0 && el("div", { class: "briefs" }, ...briefs.map(briefCard));

function commitDetails(c, live, role, plans, briefs) {
  return el("div", { class: `stack-item ${role}` },
    el("div", { class: "row" },
      el("span", { class: "sha-chip" }, c.short),
      el("span", { class: `tag ${role}` },
        role === "newest" ? "Newest" : role === "building" ? "Newest · still building" : "Waiting now")),
    el("div", { class: "commit-title" }, c.title),
    el("div", { class: "links" },
      link(c.url, c.pr ? `PR #${c.pr} on GitHub` : "Commit on GitHub", "chip"),
      compareUrl(c, live) && link(compareUrl(c, live), "Changes since live", "chip")),
    c.body && el("details", { class: "message" }, el("summary", {}, "Full commit message"), el("pre", {}, c.body)),
    planList(plans),
    briefList(briefs),
  );
}

function approval(pipeline, w) {
  const card = el("section", { class: "card approval" });
  if (!w.commit) {
    card.append(el("p", {}, "A run is waiting for approval, but its commit could not be read."),
      link(consoleUrl(pipeline.name), "Answer in the AWS console", "button"));
    return card;
  }
  const newest = w.newer.length ? w.newer[0] : null; // the API lists newer commits newest first
  const queuedNewest = newest && w.queued.find((q) => q.sha === newest.sha);
  const others = w.newer.length - 1;

  const explain = newest
    ? el("div", { class: "explain" },
        el("strong", {}, `A newer commit (${newest.short}) is ${queuedNewest ? "queued" : "being built"} behind this one.`),
        ` The waiting commit ${w.commit.short} is still fine to deploy, but approving it deploys this older code first; `,
        `${newest.short} would then need its own approval. Most of the time you want the newest.`,
        others > 0 ? ` (${others} more commit${others > 1 ? "s were" : " was"} replaced along the way.)` : "")
    : w.newerUnknown
      ? el("div", { class: "explain warn" }, el("strong", {}, "This run is old. "),
          "It is too old to tell whether newer commits exist. Check GitHub before approving.")
      : null;

  const stack = el("div", { class: "stack" },
    newest && commitDetails(newest, pipeline.live, queuedNewest ? "newest" : "building",
      queuedNewest && queuedNewest.plans, queuedNewest && queuedNewest.briefs),
    commitDetails(w.commit, pipeline.live, "waiting", w.plans, w.briefs));

  card.append(...[
    el("div", { class: "row" },
      el("span", { class: "eyebrow" }, `${pipeline.name} · ${w.stage}`),
      el("span", { class: "mut small" }, `waiting ${ago(w.since)}`)),
    el("h3", { class: "ask" }, newest ? `${1 + w.newer.length} commits in line` : `Deploy ${w.commit.short}?`),
    explain,
    stack,
    el("dl", { class: "meta" },
      el("dt", {}, "Live now"), el("dd", {}, pipeline.live ? commitLine(pipeline.live) : "nothing deployed yet"),
      w.expires && el("dt", {}, "Expires"), w.expires && el("dd", {}, `${until(w.expires)} (${when(w.expires)})`)),
  ].filter(Boolean));

  if (!canApprove(pipeline, w)) {
    card.append(link(consoleUrl(pipeline.name), "Answer in the AWS console", "button"),
      el("p", { class: "mut small" }, "This console is not set up to approve this pipeline."));
    return card;
  }

  const slot = el("div");
  const choices = [];
  if (queuedNewest) {
    choices.push(["ApproveLatest", "approve big", `Approve latest (${newest.short})`]);
    choices.push(["Approved", "ghost", `Deploy older ${w.commit.short} first`]);
    choices.push(["Rejected", "reject", `Skip ${w.commit.short}`]);
  } else if (newest) {
    choices.push(["Rejected", "approve big", `Skip ${w.commit.short}, wait for ${newest.short}`]);
    choices.push(["Approved", "ghost", `Deploy older ${w.commit.short} anyway`]);
  } else {
    choices.push(["Approved", "approve big", `Approve ${w.commit.short}`]);
    choices.push(["Rejected", "reject", "Reject"]);
  }
  const buttons = el("div", { class: "choices" },
    ...choices.map(([decision, cls, label]) => el("button", { class: cls, onclick: () => open(decision) }, label)));
  card.append(buttons, slot);

  function open(decision) {
    deciding = true;
    buttons.hidden = true;
    slot.replaceChildren(panel(pipeline, w, decision, newest, () => {
      deciding = false;
      buttons.hidden = false;
      slot.replaceChildren();
    }));
  }
  return card;
}

function panel(pipeline, w, decision, newest, close) {
  const older = decision === "Approved" && (newest || w.newerUnknown);
  const comment = el("textarea", {
    id: "comment", maxlength: "300",
    placeholder: decision === "Rejected" ? "Optional reason" : "Optional note",
  });
  const confirm = older
    ? el("input", { id: "confirm", autocomplete: "off", autocapitalize: "off", spellcheck: "false", placeholder: w.commit.short })
    : null;
  const error = el("div", { class: "error", role: "alert" });
  const label = {
    ApproveLatest: `Yes, deploy ${newest && newest.short}`,
    Approved: `Yes, deploy ${w.commit.short}`,
    Rejected: `Yes, skip ${w.commit.short}`,
  }[decision];
  const question = {
    ApproveLatest: `Deploy ${newest && newest.short} "${newest && newest.title}"? The older ${w.commit.short} is skipped, so it never deploys.`,
    Approved: older
      ? `Deploy the older ${w.commit.short} first? ${newest ? `${newest.short} will then wait for its own approval.` : ""}`
      : `Deploy ${w.commit.short} "${w.commit.title}" to ${pipeline.name}?`,
    Rejected: newest
      ? `Skip ${w.commit.short}? It won't deploy, and ${newest.short} moves up to the approval. You may get a "failed" email for the skipped run; that's expected.`
      : `Reject ${w.commit.short}? It won't deploy. You may get a "failed" email; that's expected.`,
  }[decision];
  const submit = el("button", { class: decision === "Rejected" && !newest ? "primary-reject" : "approve" }, label);
  submit.addEventListener("click", async () => {
    error.textContent = "";
    if (confirm && confirm.value.trim().toLowerCase() !== w.commit.short) {
      error.textContent = `Type ${w.commit.short} to deploy the older commit.`;
      return;
    }
    submit.disabled = true;
    submit.textContent = decision === "ApproveLatest" ? "Skipping the older one, then approving…" : "Working…";
    const result = await decide(pipeline, w, decision, comment.value, confirm ? confirm.value : "", newest);
    if (result.ok) {
      close();
      toast(result.decision === "Skipped" ? result.message
        : decision === "Rejected" ? `Skipped ${w.commit.short}.`
          : `Approved ${decision === "ApproveLatest" ? newest.short : w.commit.short}. Deploying now.`);
      refresh();
      return;
    }
    submit.disabled = false;
    submit.textContent = label;
    error.textContent = result.error;
    if (result.code === "changed" || result.code === "not-ready") {
      close();
      toast(result.error, "bad");
      refresh();
    }
  });
  return el("div", { class: "panel" },
    el("p", {}, question),
    confirm && el("label", { for: "confirm" }, `Type ${w.commit.short} to confirm you want the older commit.`),
    confirm,
    decision !== "ApproveLatest" && el("label", { for: "comment" }, decision === "Rejected" ? "Reason (optional)" : "Note (optional)"),
    decision !== "ApproveLatest" && comment,
    error,
    el("div", { class: "actions" }, el("button", { class: "ghost", onclick: close }, "Cancel"), submit),
  );
}

async function decide(pipeline, w, decision, comment, confirm, newest) {
  try {
    const token = await accessToken(config);
    if (!token) return { ok: false, error: "Signing in…" };
    const reason = comment.trim() || (decision === "Rejected" ? (newest ? `skipped for newer ${newest.short}` : "rejected in the console") : "");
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
        comment: reason,
        confirm,
        newerShown: w.newer.map((c) => c.sha),
        ...(decision === "ApproveLatest" ? { latest: newest.sha } : {}),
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
