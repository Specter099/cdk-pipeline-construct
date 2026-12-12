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
// One card per waiting approval, shown as a release: every commit that approving would make live,
// from the live one (exclusive) to the newest, newest first, each with its PR. The branch is
// cumulative, so the newest commit contains every PR below it: closing an older run never drops
// its code, and rejecting a run does not keep its PR out (only a revert does). Only one run waits
// at the approval at a time; a newer merge queues behind it.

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

// A commit as people name it: its PR when it has one.
const ref = (c) => (c.pr ? `#${c.pr}` : c.short);
const prName = (c) => (c.pr ? `PR #${c.pr}` : c.short);
// in merge order, oldest first, though the card lists newest first
function names(list) {
  const refs = list.map(ref).reverse();
  return refs.length < 2 ? refs.join("") : `${refs.slice(0, -1).join(", ")} and ${refs[refs.length - 1]}`;
}
function count(list) {
  const n = list.length;
  return list.every((c) => c.pr) ? `${n} PR${n === 1 ? "" : "s"}` : `${n} commit${n === 1 ? "" : "s"}`;
}

const planBlock = (label, plans, briefs) =>
  ((plans && plans.length) || (briefs && briefs.length)) &&
  el("div", { class: "plan-block" }, el("div", { class: "mut small" }, label), planList(plans), briefList(briefs));

// Everything the card and its decision panel say, worked out once.
function release(w) {
  const newest = w.newer.length ? w.newer[0] : null; // the API lists newer commits newest first
  const queuedNewest = newest && w.queued.find((q) => q.sha === newest.sha);
  // an API from before the release view, or a list that could not be built: the waiting commit
  const list = w.included && w.included.length ? w.included : [{ ...w.commit, role: "waiting" }];
  const at = Math.max(0, list.findIndex((c) => c.sha === w.commit.sha));
  return { newest, queuedNewest, list, rest: list.slice(0, at), upTo: list.slice(at) };
}

function prRow(c, r) {
  const tag = c.role === "newest"
    ? r.queuedNewest ? ["newest", "Newest · checks passed"] : ["building", "Newest · checks running"]
    : c.role === "waiting" ? ["waiting", "At the approval"] : ["in", "In this deploy"];
  return el("li", { class: c.role === "newest" && !r.queuedNewest ? "building" : "" },
    el("code", {}, c.short),
    // a squash merge's title ends in "(#54)": the chip beside it already says so
    el("span", { class: "t" }, c.pr ? c.title.replace(` (#${c.pr})`, "") : c.title),
    link(c.url, prName(c), "chip"),
    el("div", { class: "sub" },
      el("span", { class: `tag ${tag[0]}` }, tag[1]),
      c.role === "included" && c.status === "Failed" && el("span", { class: "mut small" }, "its own run failed"),
      c.body && el("details", { class: "message" }, el("summary", {}, "Full commit message"), el("pre", {}, c.body))));
}

const REVERT = "Rejecting doesn't take a PR off main: to leave one out, revert it, and the revert gets its own run.";

function approval(pipeline, w) {
  const card = el("section", { class: "card approval" });
  if (!w.commit) {
    card.append(el("p", {}, "A run is waiting for approval, but its commit could not be read."),
      link(consoleUrl(pipeline.name), "Answer in the AWS console", "button"));
    return card;
  }
  const r = release(w);
  const { newest, queuedNewest, list, rest, upTo } = r;
  const top = list[0];
  const live = "live" in w ? w.live : pipeline.live; // what this approval's stage last deployed

  const ask = newest
    ? queuedNewest ? `Deploy ${count(list)}?` : `Deploy ${count(list)} when ${ref(newest)} passes?`
    : list.length > 1 ? `Deploy ${count(list)}?` : `Deploy ${w.commit.short}?`;
  const intro = live && !w.includedUnknown
    ? `Everything merged since live ${live.short}${live.pr ? ` (PR #${live.pr})` : ""}, newest first.`
    : "Newest first.";
  const warn = w.newerUnknown
    ? el("div", { class: "explain warn" }, el("strong", {}, "This run is old. "),
        "It is too old to tell whether newer commits exist. Check GitHub before approving.")
    : w.includedUnknown
      ? el("div", { class: "explain warn" }, el("strong", {}, "There may be more. "),
          "This list starts at the waiting commit: the page cannot tell which commits since live it misses. Check GitHub before approving.")
      : null;
  const all = compareUrl(top, live);

  card.append(...[
    el("div", { class: "row" },
      el("span", { class: "eyebrow" }, `${pipeline.name} · ${w.stage}`),
      el("span", { class: "mut small" }, `waiting ${ago(w.since)}`)),
    el("h3", { class: "ask" }, ask),
    el("p", { class: "mut small intro" }, list.length > 1 ? `${intro} Each commit contains the ones below it.` : intro),
    warn,
    el("ul", { class: "prs" }, ...list.map((c) => prRow(c, r))),
    all && el("div", { class: "links" }, link(all, `All changes on GitHub (${live.short}…${top.short})`, "chip")),
    pipeline.pathFilters && el("p", { class: "mut small" },
      "Merges that changed only ignored paths start no run, so they aren't listed. They still deploy."),
    queuedNewest
      ? planBlock(`If you deploy all ${list.length}: the plan of ${newest.short}`, queuedNewest.plans, queuedNewest.briefs)
      : null,
    planBlock(newest ? `If you deploy only up to ${ref(w.commit)}: the plan of ${w.commit.short}` : `The plan of ${w.commit.short}`,
      w.plans, w.briefs),
    el("dl", { class: "meta" },
      el("dt", {}, "Live now"), el("dd", {}, live ? commitLine(live) : "nothing deployed yet"),
      w.expires && el("dt", {}, "Expires"), w.expires && el("dd", {}, `${until(w.expires)} (${when(w.expires)})`)),
  ].filter(Boolean));

  if (!canApprove(pipeline, w)) {
    card.append(link(consoleUrl(pipeline.name), "Answer in the AWS console", "button"),
      el("p", { class: "mut small" }, "This console is not set up to approve this pipeline."));
    return card;
  }

  const only = (moment) => upTo.length > 1 ? `Deploy only up to ${prName(w.commit)} ${moment}` : `Deploy only ${prName(w.commit)} ${moment}`;
  const choices = [];
  if (queuedNewest) {
    choices.push(["ApproveLatest", "approve big", `Deploy all ${count(list)} (${newest.short})`]);
    choices.push(["Approved", "ghost", only("first")]);
  } else if (newest) {
    choices.push(["Wait", "approve big", `Wait for ${prName(newest)}, then deploy all ${list.length}`]);
    choices.push(["Approved", "ghost", only("now")]);
  } else {
    choices.push(["Approved", "approve big", list.length > 1 ? `Deploy ${count(list)} (${w.commit.short})` : `Approve ${w.commit.short}`]);
  }
  choices.push(["Rejected", "reject", "Reject…"]);

  const slot = el("div");
  const buttons = el("div", { class: "choices" },
    ...choices.map(([decision, cls, label]) => el("button", { class: cls, onclick: () => open(decision) }, label)));
  const hint = el("p", { class: "mut small hint" },
    newest && rest.length
      ? `${upTo.length > 1 ? `Deploying only up to ${ref(w.commit)}` : `Deploying ${ref(w.commit)} alone`} means ` +
        `${names(rest)} ${rest.length > 1 ? "need" : "needs"} a second approval. `
      : "",
    REVERT);
  card.append(buttons, hint, slot);

  function open(decision) {
    deciding = true;
    buttons.hidden = true;
    hint.hidden = true;
    slot.replaceChildren(panel(pipeline, w, decision, r, () => {
      deciding = false;
      buttons.hidden = false;
      hint.hidden = false;
      slot.replaceChildren();
    }));
  }
  return card;
}

function panel(pipeline, w, decision, r, close) {
  const { newest, list, rest, upTo } = r;
  const older = decision === "Approved" && (newest || w.newerUnknown);
  const comment = el("textarea", { id: "comment", maxlength: "300", placeholder: decision === "Rejected" ? "Optional reason" : "Optional note" });
  const confirm = older
    ? el("input", { id: "confirm", autocomplete: "off", autocapitalize: "off", spellcheck: "false", placeholder: w.commit.short })
    : null;
  const error = el("div", { class: "error", role: "alert" });
  const email = "You may get a \"failed\" email for that run; that's expected.";
  const label = {
    ApproveLatest: `Yes, deploy ${newest && newest.short}`,
    Approved: `Yes, deploy ${w.commit.short}`,
    Wait: `Yes, wait for ${newest && newest.short}`,
    Rejected: `Yes, reject ${w.commit.short}`,
  }[decision];
  const question = {
    ApproveLatest: newest &&
      `Deploy ${newest.short} to ${pipeline.name}? It ships ${names(list)}. The separate run for ${w.commit.short} ` +
      `is closed as folded into this deploy. ${email}`,
    Approved: newest
      ? `Deploy ${w.commit.short} first? It ships ${names(upTo)}. ${names(rest)} then ${rest.length > 1 ? "wait" : "waits"} for a second approval.`
      : w.newerUnknown
        ? `Deploy ${w.commit.short} "${w.commit.title}" to ${pipeline.name}? This run is too old to tell whether newer commits exist.`
        : `Deploy ${w.commit.short} "${w.commit.title}" to ${pipeline.name}?${list.length > 1 ? ` It ships ${names(list)}.` : ""}`,
    Wait: newest &&
      `Close the run for ${w.commit.short} and wait for ${newest.short}? ${ref(w.commit)} is in ${newest.short} and ships ` +
      `when you approve that; ${newest.short} comes up for approval once its checks pass. ${email}`,
    Rejected: newest
      ? `Reject the run for ${w.commit.short}? Its code stays on main: ${newest.short} contains it and comes up for approval next. ` +
        `To leave ${ref(w.commit)} out, revert it on main. ${email}`
      : `Reject ${w.commit.short}? It won't deploy now, but its code stays on main and ships with the next deploy you approve. ` +
        `To leave it out, revert it on main. ${email}`,
  }[decision];
  const submit = el("button", { class: decision === "Rejected" ? "primary-reject" : "approve" }, label);
  const noted = decision === "Approved" || decision === "Rejected";
  submit.addEventListener("click", async () => {
    error.textContent = "";
    if (confirm && confirm.value.trim().toLowerCase() !== w.commit.short) {
      error.textContent = `Type ${w.commit.short} to deploy the older commit.`;
      return;
    }
    submit.disabled = true;
    submit.textContent = decision === "ApproveLatest" ? "Closing the older run, then approving…" : "Working…";
    const result = await decide(pipeline, w, decision, comment.value, confirm ? confirm.value : "", newest);
    if (result.ok) {
      close();
      toast(result.decision === "Skipped" ? result.message : {
        ApproveLatest: `Approved ${newest && newest.short}. Deploying ${count(list)} now.`,
        Approved: `Approved ${w.commit.short}. Deploying now.`,
        Wait: `Closed the run for ${w.commit.short}. ${newest && newest.short} comes up for approval once its checks pass.`,
        Rejected: `Rejected ${w.commit.short}.`,
      }[decision]);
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
    noted && el("label", { for: "comment" }, decision === "Rejected" ? "Reason (optional)" : "Note (optional)"),
    noted && comment,
    error,
    el("div", { class: "actions" }, el("button", { class: "ghost", onclick: close }, "Cancel"), submit),
  );
}

// "Wait" is a rejection of the waiting run: the server knows only Approved, Rejected and ApproveLatest.
async function decide(pipeline, w, decision, comment, confirm, newest) {
  try {
    const token = await accessToken(config);
    if (!token) return { ok: false, error: "Signing in…" };
    const reason = comment.trim() ||
      (decision === "Wait" ? `folded into ${newest.short}` : decision === "Rejected" ? "rejected in the console" : "");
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
        decision: decision === "Wait" ? "Rejected" : decision,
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
  // where each commit's code is, whatever its own runs did: a superseded commit ships with a later one
  const deployed = (row) => ({
    live: ["live", "live now"],
    "in-live": ["live", p.live ? `live, in ${p.live.short}` : "live"],
    waiting: ["waiting", "in the waiting deploy"],
  })[row.deployed];
  const history = p.history.map((row) =>
    el("li", {},
      commitLine(row.commit),
      el("div", { class: "runs" },
        deployed(row) && el("span", { class: `run ${deployed(row)[0]}` }, deployed(row)[1]),
        ...row.runs.map((run) =>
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
