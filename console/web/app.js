// The console page. Everything from the API is rendered as text, never as HTML.
import { BATCH_MINUTES, clearBatch, loadBatch, newBatch, runsOf, saveBatch, stepBatch } from "./batch.js";
import { accessToken, forgetSignIn, forgetToken, forgetView, saveView, savedView, signIn, signedInRecently } from "./auth.js";

const main = document.getElementById("main");
const banner = document.getElementById("banner");
const toastBox = document.getElementById("toast");
let config;
let lastGood = 0;
let timer;
let generation = 0;
let drawn = {}; // the view on screen: which page, of which version, since when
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

const STATUS = { InProgress: "running", Succeeded: "succeeded", Failed: "failed", Superseded: "superseded", Skipped: "skipped", Stopped: "stopped", Stopping: "stopping" };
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
// One card per waiting approval, built around one commit and one recommended button: the newest
// commit, or the waiting one when no newer run can reach the approval. The branch is cumulative, so
// the newest commit contains every PR merged before it: those are folded under "Also included".
// Closing an older run never drops its code, and rejecting a run does not keep its PR out (only a
// revert does). The rarer choices are folded under "Other options". What changes the decision (a
// rollback, a failed newest run, a list that may be incomplete, the plan of what the button deploys)
// is never folded. Only one run waits at the approval at a time; a newer merge queues behind it.

const compareUrl = (c, base) =>
  c && base && c.repo && base.sha !== c.sha ? `https://github.com/${c.repo}/compare/${base.sha}...${c.sha}` : null;

// A closed section. The page redraws itself on every refresh, so what the reader opened is
// remembered and stays open.
const unfolded = new Set();
function fold(key, summary, ...children) {
  const node = el("details", { class: "fold", open: unfolded.has(key) }, el("summary", {}, summary), ...children);
  node.addEventListener("toggle", () => (node.open ? unfolded.add(key) : unfolded.delete(key)));
  return node;
}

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

// Claude's reading of everything behind this approval at once (console/lambda reader.py). Advice too.
function readingCard(x) {
  if (!x) return null;
  if (x.state !== "ok") {
    return el("p", { class: "mut small reading" }, x.state === "reading"
      ? "Claude is reading what is behind this approval…" : `No reading from Claude: ${x.why}.`);
  }
  return el("div", { class: `brief reading ${x.risk}` },
    el("div", { class: "row" }, el("span", { class: "eyebrow" }, "Read together by Claude"),
      el("span", { class: `risk ${x.risk}` }, `${x.risk} risk`)),
    el("div", { class: "brief-headline" }, x.headline),
    x.why && el("p", { class: "small" }, x.why),
    briefItems("Seen together", x.together),
    briefItems("Look at first", x.check),
    el("div", { class: "mut small" }, `Written by ${x.model} from commit messages and plan summaries. ` +
      "It has not seen the code or the test results. Advice only."));
}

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
const plural = (list, one, many) => (list.length > 1 ? many : one);
const shipsText = (list) => (list.length ? `It ships ${names(list)}.` : "It deploys the live commit again.");

const planBlock = (label, plans, briefs) =>
  ((plans && plans.length > 0) || (briefs && briefs.length > 0)) &&
  el("div", { class: "plan-block" }, el("div", { class: "mut small" }, label), planList(plans), briefList(briefs));

// Everything the card and its decision panel say, worked out once. ``latest`` is the newest commit
// merged after the waiting one, which contains it; ``state`` says where its run is: next (first in
// line at this stage, so "deploy all" can approve it), queued (behind another run), running (still
// in its checks) or stopped (failed or stopped: it never reaches the approval).
function release(pipeline, w) {
  // an API from before the release view: the waiting commit alone
  const list = w.included && w.included.length ? w.included : [{ ...w.commit, role: "waiting" }];
  const latest = w.latest || null;
  const state = latest ? w.latestState : null;
  const at = Math.max(0, list.findIndex((c) => c.role === "waiting"));
  const rest = list.slice(0, at); // merged after the waiting commit
  const each = pipeline.mode === "QUEUED"; // queued runs each come up for approval on their own
  const alive = state === "next" || state === "queued" || state === "running";
  const lead = alive ? 0 : at;
  return {
    latest, state, rest, alive,
    main: list[lead], // the commit the card is about: what its recommended button deploys or waits for
    older: list.slice(lead + 1).filter((c) => !c.alreadyLive), // merged before it, so contained in it
    again: Boolean(list[at].alreadyLive),
    next: w.next || null,
    rollback: w.rollback || [],
    reruns: w.reruns || [],
    upTo: list.slice(at).filter((c) => !c.alreadyLive), // what approving the waiting commit ships
    ships: list.filter((c) => !c.alreadyLive), // what deploying the newest ships
    queuedLatest: latest && w.queued.find((q) => q.sha === latest.sha),
    second: each ? (rest.length > 1 ? "their own approvals" : "its own approval") : "a second approval",
  };
}

function prRow(c, r) {
  const tag = c.role === "newest"
    ? { next: ["newest", "Newest · checks passed"],
        queued: ["newest", "Newest · checks passed, in line"],
        running: ["building", "Newest · checks running"] }[r.state] || ["bad", `Newest · its run ${human(c.status)}`]
    : c.role === "waiting" ? ["waiting", c.alreadyLive ? "At the approval · already live" : "At the approval"] : null;
  return el("li", { class: c.role === "newest" && r.state === "running" ? "building" : "" },
    el("code", {}, c.short),
    // a squash merge's title ends in "(#54)": the chip beside it already says so
    el("span", { class: "t" }, c.pr ? c.title.replace(` (#${c.pr})`, "") : c.title),
    link(c.url, prName(c), "chip"),
    el("div", { class: "sub" },
      tag && el("span", { class: `tag ${tag[0]}` }, tag[1]),
      c.role === "included" && c.status === "Failed" && el("span", { class: "mut small" }, "its own run failed"),
      c.body && el("details", { class: "message" }, el("summary", {}, "Full commit message"), el("pre", {}, c.body))));
}
const prRows = (list, r) => el("ul", { class: "prs" }, ...list.map((c) => prRow(c, r)));

const REVERT = "Rejecting doesn't take a PR off main: to leave one out, revert it, and the revert gets its own run.";

// Why the card points at this commit, and what its button leads to. Null when the headline says it all.
function reason(w, r, mayApprove) {
  const name = prName(r.main);
  const kind = r.older.every((c) => c.pr) ? "PR" : "commit";
  const older = `the ${r.older.length > 1 ? `${r.older.length} ` : ""}older ${plural(r.older, kind, `${kind}s`)}`;
  const deploys = `so this one approval deploys ${plural(r.older, "both", "them all")}.`;
  if (!r.alive) return r.older.length ? `${name} already contains ${older}, ${deploys}` : null;
  const newest = `${name} is the newest${r.older.length ? ` and already contains ${older}` : ""}`;
  const idle = r.again ? ` The run at the approval now is for ${ref(w.commit)}, which is already live.` : "";
  // the AWS console answers only the run at the approval, which is not the newest
  const how = mayApprove ? `Close the older run now, then approve ${name} when it comes up here.`
    : `In the AWS console, reject the older run, then approve ${name} when it comes up.`;
  if (r.state === "running") return `${newest}, but its checks are still running.${idle} ${how}`;
  if (r.state === "queued") return `${newest}, but another run is ahead of it in line.${idle} ${how}`;
  if (!mayApprove) return `${newest}.${idle} ${how}`;
  return `${newest}${r.older.length ? `, ${deploys}` : "."}${idle}`;
}

// What else the approver must know, as [kind, lead, text] notes that are always in view.
function notes(w, r, live) {
  const found = [];
  const comesNext = (c) => (r.next && r.next.sha === c.sha ? " It comes up next if you close this run." : "");
  if (r.rollback.length) {
    found.push(["warn", "This rolls back. ", `${live.short} is live and newer than ${w.commit.short}: approving takes ${names(r.rollback)} off live.`]);
  }
  if (r.state === "running" && r.next && r.next.sha !== r.latest.sha) {
    found.push(["", `${prName(r.next)} comes up first. `,
      `If you close this run, ${r.next.short} is next at the approval: it is already through its checks.`]);
  } else if (r.state === "queued") {
    found.push(["", `${r.next ? prName(r.next) : "Another run"} comes up first. `,
      "Each queued run comes up for approval on its own."]);
  } else if (r.state === "stopped") {
    found.push(["warn", `${prName(r.latest)}'s run ${human(r.latest.status)}. `,
      `It can't reach the approval, so ${names(r.rest)} ${plural(r.rest, "ships", "ship")} with the next merge that passes its checks.` +
      (r.next ? ` If you close this run, ${r.next.short} (${prName(r.next)}) comes up next.` : "")]);
  }
  if (r.reruns.length) {
    found.push(["warn", "Not in this list: ", `${r.reruns.map((c) => `${c.short} (${prName(c)})`).join(", ")}, ` +
      `${plural(r.reruns, "a run of an older commit", "runs of older commits")} started by hand or by a rollback.` +
      r.reruns.map(comesNext).join("")]);
  }
  if (w.newerUnknown) {
    found.push(["warn", "This run is old. ", "It is too old to tell whether newer commits exist. Check GitHub before approving."]);
  } else if (w.includedUnknown) {
    found.push(["warn", "There may be more. ",
      "This list starts at the waiting commit: the page cannot place it, or what is live, among the runs it reads. Check GitHub before approving."]);
  }
  return found;
}

function approval(pipeline, w) {
  const card = el("section", { class: "card approval" });
  if (!w.commit) {
    card.append(el("p", {}, "A run is waiting for approval, but its commit could not be read."),
      link(consoleUrl(pipeline.name), "Answer in the AWS console", "button"));
    return card;
  }
  const r = release(pipeline, w);
  const { latest, rest, upTo, main: lead, older } = r;
  const live = "live" in w ? w.live : pipeline.live; // what this approval's stage last deployed
  const mayApprove = canApprove(pipeline, w);
  const key = (name) => [pipeline.name, w.stage, w.execution, name].join("/");

  // this approval changes the pipeline itself; the deploy is asked for separately, afterwards
  const updates = w.updatesPipeline === true;
  const verb = updates ? "Update the pipeline with" : "Deploy";
  const ask = r.rollback.length ? `Roll back to ${w.commit.short}?`
    : r.state === "next" ? `${verb} ${prName(lead)}?`
      : r.alive ? `Wait for ${prName(lead)}`
        : `${verb} ${prName(lead)}${r.again && !updates ? " again" : ""}?`;
  const why = r.rollback.length ? null : reason(w, r, mayApprove);

  const changes = r.rollback.length
    ? link(compareUrl(live, w.commit), `What the rollback removes (${w.commit.short}…${live.short})`, "chip")
    : !live
      ? lead.repo && link(`https://github.com/${lead.repo}/commits/${lead.sha}`, `History on GitHub up to ${lead.short}`, "chip")
      : compareUrl(lead, live) && link(compareUrl(lead, live), `All changes on GitHub (${live.short}…${lead.short})`, "chip");

  // the plan of what the recommended button deploys stays in view; the waiting run's own plan
  // matters only for deploying that run alone, so it goes with that choice
  const ownPlan = planBlock(`The plan of ${w.commit.short}`, w.plans, w.briefs);
  let plan = ownPlan;
  if (r.alive) {
    const queued = r.queuedLatest || {};
    plan = planBlock(`The plan of ${lead.short}`, queued.plans, queued.briefs) ||
      (ownPlan && el("p", { class: "mut small" }, r.state === "running"
        ? `The Terraform plan of ${lead.short} shows here once its checks pass.`
        : `No Terraform plan was found for ${lead.short}.`));
  }

  card.append(...[
    el("div", { class: "row" },
      el("span", { class: "eyebrow" }, `${pipeline.name} · ${w.stage}`),
      el("span", { class: "mut small" }, `waiting ${ago(w.since)}`)),
    el("h3", { class: "ask" }, ask),
    updates && el("div", { class: "explain warn" }, el("strong", {}, "This changes the pipeline itself, "),
      "with administrator rights. Nothing is deployed yet: the deploy comes up for its own approval afterwards."),
    !updates && why && el("p", { class: "why" }, why),
    ...notes(w, r, live).map(([kind, bold, text]) => el("div", { class: `explain ${kind}` }, el("strong", {}, bold), text)),
    readingCard(w.reading),
    prRows([lead], r),
    older.length > 0 && fold(key("included"), `Also included (${older.length})`, prRows(older, r)),
    r.state === "stopped" && fold(key("left out"), `Not in this deploy (${rest.length})`, prRows(rest, r)),
    changes && el("div", { class: "links" }, changes),
    pipeline.pathFilters && el("p", { class: "mut small" },
      "Merges that changed only ignored paths start no run, so they aren't listed. They still deploy."),
    plan,
    el("dl", { class: "meta" },
      el("dt", {}, "Live now"), el("dd", {}, live ? commitLine(live) : el("span", { class: "mut" }, "not found in the recent runs read")),
      w.expires && el("dt", {}, "Expires"), w.expires && el("dd", {}, `${until(w.expires)} (${when(w.expires)})`)),
  ].filter(Boolean));

  if (!mayApprove) {
    card.append(link(consoleUrl(pipeline.name), "Answer in the AWS console", "button"),
      el("p", { class: "mut small" }, "This console is not set up to approve this pipeline."));
    return card;
  }

  const button = (decision, cls, label) => el("button", { class: cls, onclick: () => open(decision) }, label);
  const reject = button("Rejected", "reject", "Reject…");
  const slot = el("div");
  const hideWhileDeciding = [];
  if (r.rollback.length) {
    // neither choice is recommended, so neither is folded away
    hideWhileDeciding.push(el("div", { class: "choices" }, button("Approved", "ghost", `Roll back to ${w.commit.short}`), reject));
    card.append(hideWhileDeciding[0], slot);
  } else {
    const recommended = el("div", { class: "choices" },
      r.state === "next" ? button("ApproveLatest", "approve big", `${verb} ${prName(lead)}`)
        : r.alive ? button("Wait", "approve big", `Close ${ref(w.commit)}'s run, wait for ${ref(lead)}`)
          : button("Approved", "approve big", `${verb} ${prName(lead)}${r.again && !updates ? " again" : ""}`));
    const only = r.alive && button("Approved", "ghost",
      `${upTo.length > 1 ? "Deploy only up to" : "Deploy only"} ${prName(w.commit)} ${r.state === "next" ? "first" : "now"}`);
    const mine = r.alive && live && compareUrl(w.commit, live);
    const others = el("div", { class: "choices" }, only, reject);
    const hint = el("p", { class: "mut small hint" },
      r.alive
        ? `${upTo.length > 1 ? `Deploying only up to ${ref(w.commit)}` : `Deploying ${ref(w.commit)} alone`} means ` +
          `${names(rest)} ${plural(rest, "needs", "need")} ${r.second}. `
        : "",
      REVERT);
    const options = fold(key("options"), "Other options",
      r.alive && ownPlan,
      mine && el("div", { class: "links" }, link(mine, `Only up to ${ref(w.commit)} (${live.short}…${w.commit.short})`, "chip")),
      others, hint);
    // the waiting run's plan stays readable while its deploy is being confirmed
    hideWhileDeciding.push(recommended, ...(r.alive && ownPlan ? [others, hint] : [options]));
    card.append(recommended, options, slot);
  }

  function open(decision) {
    deciding = true;
    hideWhileDeciding.forEach((node) => (node.hidden = true));
    slot.replaceChildren(panel(pipeline, w, decision, r, live, () => {
      deciding = false;
      hideWhileDeciding.forEach((node) => (node.hidden = false));
      slot.replaceChildren();
    }));
  }
  return card;
}

function panel(pipeline, w, decision, r, live, close) {
  const { latest, rest, upTo } = r;
  // the server asks for the typed commit whenever newer runs exist; a rollback asks for it too
  const typed = decision === "Approved" && (w.newer.length > 0 || w.newerUnknown || r.rollback.length > 0);
  const updates = w.updatesPipeline === true;
  const comment = el("textarea", { id: "comment", maxlength: "300", placeholder: decision === "Rejected" ? "Optional reason" : "Optional note" });
  const confirm = typed
    ? el("input", { id: "confirm", autocomplete: "off", autocapitalize: "off", spellcheck: "false", placeholder: w.commit.short })
    : null;
  const error = el("div", { class: "error", role: "alert" });
  const email = "You may get a \"failed\" email for that run; that's expected.";
  // what becomes of the waiting commit's code if its run is closed, and what comes up next
  const fate = r.again ? " (it is already live)"
    : r.alive ? ` and ships in ${latest.short}`
      : r.state === "stopped" ? " and ships with the next merge that passes its checks"
        : " and ships with the next deploy you approve";
  const after = r.next ? ` Next at the approval: ${r.next.short} (${prName(r.next)}).`
    : r.state === "running" ? ` ${latest.short} comes up once its checks pass; approve it then.` : "";
  const label = {
    ApproveLatest: `Yes, ${updates ? "update with" : "deploy"} ${latest && latest.short}`,
    Approved: updates ? `Yes, update the pipeline` : r.rollback.length ? `Yes, roll back to ${w.commit.short}` : `Yes, deploy ${w.commit.short}`,
    Wait: `Yes, close ${w.commit.short}'s run`,
    Rejected: `Yes, reject ${w.commit.short}`,
  }[decision];
  const question = {
    ApproveLatest: latest &&
      (updates ? `Update ${pipeline.name} itself with ${latest.short}? Nothing is deployed yet.`
        : `Deploy ${latest.short} to ${pipeline.name}? ${shipsText(r.ships)}`) +
      ` The separate run for ${w.commit.short} is closed as folded into this ${updates ? "update" : "deploy"}. ${email}`,
    Approved: updates
      ? `Update ${pipeline.name} itself with ${w.commit.short}? Nothing is deployed yet: the deploy asks for its own approval.`
      : r.rollback.length
      ? `Roll ${pipeline.name} back to ${w.commit.short}? It takes ${names(r.rollback)} off live.`
      : rest.length && r.alive
        ? `Deploy ${w.commit.short} first? ${shipsText(upTo)} ${names(rest)} then ${plural(rest, "waits", "wait")} for ${r.second}.`
        : rest.length
          ? `Deploy ${w.commit.short}? ${shipsText(upTo)} ${names(rest)} ${plural(rest, "ships", "ship")} with the next merge that passes its checks.`
          : `Deploy ${w.commit.short} "${w.commit.title}" to ${pipeline.name}?${upTo.length > 1 ? ` ${shipsText(upTo)}` : ""}` +
            (w.newerUnknown ? " This run is too old to tell whether newer commits exist." : ""),
    Wait: `Close the run for ${w.commit.short}? ${ref(w.commit)}'s code stays on main${fate}.${after} ${email}`,
    Rejected: r.rollback.length
      ? `Reject the rollback to ${w.commit.short}? ${live.short} stays live. ${email}`
      : `Reject the run for ${w.commit.short}? Its code stays on main${fate}.${after} ` +
        `${r.again ? "" : `To leave ${ref(w.commit)} out, revert it on main. `}${email}`,
  }[decision];
  const submit = el("button", { class: decision === "Rejected" ? "primary-reject" : "approve" }, label);
  const noted = decision !== "ApproveLatest";
  submit.addEventListener("click", async () => {
    error.textContent = "";
    if (confirm && confirm.value.trim().toLowerCase() !== w.commit.short) {
      error.textContent = `Type ${w.commit.short} to confirm.`;
      return;
    }
    submit.disabled = true;
    asking.hidden = true;
    sending.hidden = false;
    submit.textContent = decision === "ApproveLatest" ? "Closing the older run, then approving…" : "Working…";
    const result = await decide(pipeline, w, decision, comment.value, confirm ? confirm.value : "", latest);
    if (result.ok) {
      close();
      toast(result.decision === "Skipped" ? result.message : {
        ApproveLatest: updates ? `Approved ${latest && latest.short}. Updating the pipeline now.`
          : `Approved ${latest && latest.short}. Deploying ${count(r.ships)} now.`,
        Approved: updates ? `Approved ${w.commit.short}. Updating the pipeline now.` : r.rollback.length ? `Approved the rollback to ${w.commit.short}.` : `Approved ${w.commit.short}. Deploying now.`,
        Wait: `Closed the run for ${w.commit.short}.` +
          (r.next ? ` ${r.next.short} is next at the approval.` : latest ? ` Approve ${latest.short} once its checks pass.` : ""),
        Rejected: `Rejected ${w.commit.short}.`,
      }[decision]);
      refresh();
      return;
    }
    asking.hidden = false;
    sending.hidden = true;
    submit.disabled = false;
    submit.textContent = label;
    error.textContent = result.error;
    if (result.code === "changed" || result.code === "not-ready") {
      close();
      toast(result.error, "bad");
      refresh();
    }
  });
  const asking = el("div", {},
    el("p", {}, question),
    confirm && el("label", { for: "confirm" }, `Type ${w.commit.short} to confirm.`),
    confirm,
    noted && el("label", { for: "comment" }, decision === "Rejected" ? "Reason (optional)" : "Note (optional)"),
    noted && comment,
    error,
    el("div", { class: "actions" }, el("button", { class: "ghost", onclick: close }, "Cancel"), submit),
  );
  // what the tap leads to, ready before it: shown in the same frame, and never as done until AWS says so
  const sending = el("div", { class: "sending", role: "status" },
    el("div", { class: "row" }, el("strong", {}, {
      ApproveLatest: `${updates ? "Updating the pipeline with" : "Deploying"} ${latest && prName(latest)}`,
      Approved: updates ? `Updating the pipeline with ${prName(w.commit)}` : r.rollback.length ? `Rolling back to ${w.commit.short}` : `Deploying ${prName(w.commit)}`,
      Wait: `Closing ${ref(w.commit)}'s run`,
      Rejected: `Rejecting ${prName(w.commit)}`,
    }[decision]), el("span", { class: "tag waiting" }, "Sending, not confirmed yet")),
    el("p", { class: "small" }, {
      ApproveLatest: updates ? "The deploy asks for its own approval afterwards." : shipsText(r.ships),
      Approved: updates ? "The deploy asks for its own approval afterwards." : r.rollback.length ? `${names(r.rollback)} ${plural(r.rollback, "goes", "go")} off live.` : shipsText(upTo),
      Wait: r.next ? `${prName(r.next)} is next at the approval.` : `${latest ? prName(latest) : "The newest run"} comes up once its checks pass.`,
      Rejected: live ? `${live.short} stays live.` : "Nothing is deployed.",
    }[decision]));
  sending.hidden = true;
  return el("div", { class: "panel" }, asking, sending);
}

// What a request needs to be let in, or null after starting a redirect to sign in. With the sign-in
// off, the browser sends the device's certificate by itself.
async function credentials() {
  if (config.signIn === false) return {};
  const token = await accessToken(config);
  return token && { authorization: `Bearer ${token}` };
}

// Sends one decision. An old sign-in comes back as the code "sign-in-again"; what to do about it is
// the caller's choice. With the sign-in off that code never comes back: there is nothing to renew.
async function send(pipeline, w, decision, { comment = "", confirm = "", latest = null } = {}) {
  try {
    const headers = await credentials();
    if (!headers) return { ok: false, code: "signing-in", error: "Signing in…" };
    const response = await fetch("/api/approve", {
      method: "POST",
      headers: { ...headers, "content-type": "application/json" },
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
        ...(decision === "ApproveLatest" ? { latest: latest.sha } : {}),
      }),
    });
    const data = await response.json().catch(() => ({}));
    if (response.ok) {
      decided.set(pipeline.name, Date.now());
      drawn = {};
      return { ok: true, ...data };
    }
    const old = data.code === "sign-in-again" || response.status === 401;
    const code = !old ? data.code : config.signIn === false ? "refused" : "sign-in-again";
    return { ok: false, code, error: data.error || `Request failed (${response.status})` };
  } catch {
    return { ok: false, error: "Network error. Nothing may have been decided: refresh and look again." };
  }
}

// "Wait" is a rejection of the waiting run: the server knows only Approved, Rejected and ApproveLatest.
async function decide(pipeline, w, decision, comment, confirm, latest) {
  const reason = comment.trim() || {
    Wait: latest && `folded into ${latest.short}`,
    Rejected: latest ? `rejected in the console; newest is ${latest.short}` : "rejected in the console",
  }[decision] || "";
  const result = await send(pipeline, w, decision === "Wait" ? "Rejected" : decision, { comment: reason, confirm, latest });
  if (result.code !== "sign-in-again") return result;
  if (signedInRecently()) {
    return { ok: false, error: "Your sign-in is still too old. Sign out of the sign-in page, then try again." };
  }
  forgetToken();
  deciding = false;
  await signIn(config, { fresh: true }); // comes back to this page; tap again
  return { ok: false, error: "Signing in again…" };
}

// --- the same change waiting in several pipelines ------------------------------------------------
//
// One card for approvals the server gave the same groupKey (see _group_key in model.py). One pipeline
// goes first; the others are approved only when that run has succeeded, checks after the deploy
// included. Each approval is still its own request: the server checks and records every one.

const apart = new Set(); // groups the reader chose to see as separate cards
const picks = new Map(); // group key -> {off: names left out, first: the one that goes first}

function groupsOf(data) {
  const found = new Map();
  for (const p of data.pipelines) {
    for (const w of p.waiting) {
      if (!w.groupKey || !canApprove(p, w) || apart.has(w.groupKey)) continue;
      found.set(w.groupKey, [...(found.get(w.groupKey) || []), { p, w }]);
    }
  }
  return [...found].filter(([, items]) => items.length > 1);
}

const plainTitle = (c) => (c.pr ? c.title.replace(` (#${c.pr})`, "") : c.title);

function groupCard(key, items) {
  const pick = picks.get(key) || { off: new Set(), first: null };
  picks.set(key, pick);
  const chosen = () => items.filter(({ p }) => !pick.off.has(p.name));
  const leader = () => chosen().find(({ p }) => p.name === pick.first) || chosen()[0];
  const go = el("button", { class: "approve big" });
  const first = el("select", { id: "goes-first" });
  const slot = el("div");

  function sync() {
    const list = chosen();
    const lead = leader() || {};
    first.replaceChildren(...list.map(({ p }) => el("option", { value: p.name, selected: p === lead.p }, p.name)));
    first.disabled = list.length < 2;
    go.disabled = list.length < 2;
    go.textContent = list.length < 2 ? "Pick at least two" : `Deploy ${list.length}, one first`;
  }
  // a redraw would close an open list
  first.addEventListener("focus", () => (deciding = true));
  first.addEventListener("blur", () => (deciding = !slot.hidden && slot.children.length > 0));
  first.addEventListener("change", () => (pick.first = first.value));

  const rows = items.map(({ p, w }) => {
    const box = el("input", { type: "checkbox", checked: !pick.off.has(p.name), "aria-label": p.name });
    box.addEventListener("change", () => {
      if (box.checked) pick.off.delete(p.name);
      else pick.off.add(p.name);
      sync();
    });
    const changes = compareUrl(w.commit, w.live);
    return el("li", {},
      el("label", { class: "pick" }, box, el("span", { class: "name" }, p.name)),
      el("div", { class: "links" },
        link(w.commit.url, prName(w.commit), "chip"),
        changes && link(changes, "Changes", "chip"),
        w.plans.length > 0 && el("span", { class: "chip" }, "Terraform: no changes")),
      el("div", { class: "mut small" }, `waiting ${ago(w.since)}${w.expires ? `, ${until(w.expires) === "expired" ? "expired" : `expires ${until(w.expires)}`}` : ""}`));
  });

  const choices = el("div", { class: "choices" }, go,
    el("button", { class: "ghost", onclick: () => { apart.add(key); drawn = {}; refresh(); } }, "Show separate cards"));
  const setup = el("div", {}, el("label", { for: "goes-first" }, "Goes first"), first, choices);
  go.addEventListener("click", () => {
    const list = chosen();
    if (list.length < 2) return;
    const lead = leader();
    const close = () => { deciding = false; setup.hidden = false; slot.replaceChildren(); };
    deciding = true;
    setup.hidden = true;
    slot.replaceChildren(el("div", { class: "panel" },
      el("p", {}, `Deploy to ${lead.p.name} now, then to ${list.length - 1} more once that run succeeds: ` +
        `${list.filter((i) => i !== lead).map(({ p }) => p.name).join(", ")}.`),
      el("div", { class: "actions" },
        el("button", { class: "ghost", onclick: close }, "Cancel"),
        el("button", { class: "approve", onclick: async () => {
          close();
          saveBatch(newBatch(plainTitle(lead.w.commit), lead, list.filter((i) => i !== lead)));
          drawn = {};
          await refresh();
        } }, `Yes, deploy ${list.length}`))));
  });
  sync();
  return el("section", { class: "card approval group" },
    el("div", { class: "row" }, el("span", { class: "eyebrow" }, `${items.length} pipelines · ${items[0].w.stage}`)),
    el("h3", { class: "ask" }, `Deploy "${plainTitle(items[0].w.commit)}" to ${items.length} pipelines?`),
    el("p", { class: "why" }, "Each deploy ships only this one change. They are grouped by title: open Changes to compare the contents."),
    items.some(({ p }) => p.pathFilters) && el("p", { class: "mut small" },
      "Merges that changed only ignored paths start no run, so they aren't listed. They still deploy."),
    el("ul", { class: "picks" }, ...rows), setup, slot);
}

const NEXT = {
  start: () => "Sending the first approval…",
  first: (b) => `Waiting for ${b.items[0].name} to finish. The others are approved only if it succeeds.`,
  rest: () => "The first one succeeded. Approving the others…",
  paused: (b) => `${b.items[0].name} succeeded, but your sign-in is too old to approve the others. Confirm it is you to go on.`,
  done: () => "Every approval in this group has been sent or left out.",
  stopped: (b) => `Stopped: ${b.why} Whatever was not approved is still waiting.`,
};

function batchCard(batch, data) {
  const run = (item) => {
    const p = data.pipelines.find((other) => other.name === item.name);
    return p && runsOf(p).find((r) => r.id === item.execution);
  };
  const over = batch.phase === "done" || batch.phase === "stopped";
  const status = (item) => {
    if (item.sent === "approved") return `approved, ${human((run(item) || {}).status || "InProgress")}`;
    if (item.sent) return item.sent;
    return over ? "not approved" : "waiting its turn";
  };
  const end = () => { clearBatch(); drawn = {}; refresh(); };
  return el("section", { class: "card approval group" },
    el("div", { class: "eyebrow" }, `${batch.items.length} pipelines`),
    el("h3", { class: "ask" }, batch.title),
    el("p", { class: "why" }, NEXT[batch.phase](batch)),
    el("ul", { class: "picks" }, ...batch.items.map((item) =>
      el("li", { class: "row" }, link(`#pipeline/${encodeURIComponent(item.name)}`, item.name, "name"),
        el("span", { class: "mut small" }, status(item))))),
    !over && el("p", { class: "mut small" },
      `Keep this page open. If you leave, nothing more is approved until you come back, and after ${BATCH_MINUTES} minutes it stops.`),
    el("div", { class: "choices" },
      batch.phase === "paused" && el("button", { class: "approve big", onclick: async () => {
        saveBatch({ ...batch, phase: "rest" });
        forgetToken();
        await signIn(config, { fresh: true });
      } }, "Confirm and approve the others"),
      el("button", { class: "ghost", onclick: end }, over ? "Close" : "Stop here, leave the rest waiting")));
}

let stepping = false;
// Moves a running group on by what the page has just read. True when something was sent.
async function advance(data) {
  const batch = loadBatch();
  if (!batch || stepping) return false;
  stepping = true;
  try {
    return await stepBatch(batch, data, {
      send: (p, w, comment) => send(p, w, "Approved", { comment }),
      signInAgain: async () => {
        if (signedInRecently()) return false;
        forgetToken();
        await signIn(config, { fresh: true });
        return true;
      },
    });
  } finally {
    stepping = false;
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

// When a running pipeline should ask for approval, going by its earlier runs. Silent once overdue: the
// guess was wrong, and repeating it would not help.
function expected(p) {
  const e = p.expected;
  if (!e || new Date(e.at) <= Date.now()) return null;
  return el("div", { class: "small expected", title: `The median of ${e.samples} earlier runs` },
    `${e.commit ? prName(e.commit) : "This run"} should ask for approval ${until(e.at)}`);
}

function inbox(data) {
  const batch = loadBatch();
  // a running group speaks for its approvals; so does a group card
  const spoken = new Set(batch && !["done", "stopped"].includes(batch.phase) ? batch.items.map((i) => i.execution) : []);
  const rest = { pipelines: data.pipelines.map((p) => ({ ...p, waiting: p.waiting.filter((w) => !spoken.has(w.execution)) })) };
  const groups = batch ? [] : groupsOf(rest); // one group at a time
  const grouped = new Set(groups.flatMap(([, items]) => items.map(({ w }) => w)));
  const waiting = [
    ...groups.map(([key, items]) => groupCard(key, items)),
    ...rest.pipelines.flatMap((p) => p.waiting.filter((w) => !grouped.has(w)).map((w) => approval(p, w))),
  ];
  const left = rest.pipelines.reduce((n, p) => n + p.waiting.length, 0);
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
             expected(p),
             el("div", { class: "small" }, p.live ? commitLine(p.live, `live ${ago(p.live.at)}`) : el("span", { class: "mut" }, "Nothing deployed yet"))]),
      ),
    );
  return [
    el("div", { class: "tiles" },
      ...[["waiting", "Waiting"], ["failed", "Failed"], ["running", "Running"], ["ok", "Healthy"]].map(([k, label]) =>
        el("div", { class: `tile ${k}` }, el("b", {}, String(count(k))), el("span", {}, label)))),
    batch && batchCard(batch, data),
    left
      ? el("h2", {}, left === 1 ? "Waiting for you" : `${left} waiting for you`)
      : !batch && el("div", { class: "card empty" }, el("span", { class: "big" }, "✓"), "Nothing is waiting for approval."),
    ...waiting,
    el("h2", {}, "Pipelines"),
    ...(cards.length ? cards : [el("p", { class: "mut" }, "No pipelines found.")]),
  ].filter(Boolean);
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
    "in-live": ["live", row.liveIn ? `live, in ${row.liveIn}` : "live"],
    waiting: ["waiting", "in the waiting deploy"],
  })[row.deployed];
  const history = (p.history || []).map((row) =>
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
    expected(p),
    ...p.waiting.map((w) => approval(p, w)),
    el("h2", {}, "Live"),
    el("div", { class: "card" }, p.live ? commitLine(p.live, `since ${ago(p.live.at)}`) : el("span", { class: "mut" }, "Nothing deployed yet")),
    el("h2", {}, "Stages"),
    el("div", { class: "card" }, stripOf(p), el("ul", { class: "timeline" }, ...stages)),
    el("h2", {}, "History"),
    el("div", { class: "card" }, history.length ? el("ul", { class: "history" }, ...history) : el("p", { class: "mut" }, p.history ? "No runs yet." : "Loading…")),
    link(consoleUrl(p.name), "Open in the AWS console", "button ghost"),
  ].filter(Boolean);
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

// What the page read last, from this visit or (once signed in) from the one before. It is drawn at once
// and replaced when the current answer arrives. Until then nothing on it can be approved or rejected.
let known = null;
let listed = null; // the last list exactly as the server sent it; `known` may hold newer pipelines

const openPipeline = () =>
  location.hash.startsWith("#pipeline/") ? decodeURIComponent(location.hash.slice("#pipeline/".length)) : null;
const clock = (iso) => new Date(iso).toLocaleTimeString([], { timeStyle: "short" });

function drawKnown() {
  const name = openPipeline();
  try {
    const p = known && name && known.pipelines.find((one) => one.name === name);
    if (!known || (name && (!p || p.error))) return false;
    const nodes = (name ? detail(p) : inbox(known)).filter(Boolean);
    for (const node of nodes) if (/\bapproval\b/.test(node.className)) node.inert = true;
    main.replaceChildren(...nodes);
  } catch { // saved by another version of this page
    known = listed = null;
    forgetView();
    return false;
  }
  drawn = {};
  if (visit) {
    visit.shown = performance.now() - visit.at;
    if (visit.kind === "first") visit.kind = "again";
  }
  document.getElementById("asof").textContent = `from ${when(known.asOf)}, updating…`;
  return true;
}

// After a decision the ready-made list lags CodePipeline by a moment: have the server read that
// pipeline itself meanwhile.
const decided = new Map();
function overviewUrl() {
  if (!config.live) return "/api/overview";
  const fresh = [...decided].filter(([, at]) => Date.now() - at < 15000).map(([name]) => name);
  const query = new URLSearchParams();
  if (listed && listed.version) query.set("seen", listed.version);
  if (fresh.length) query.set("fresh", fresh.join(","));
  return query.size ? `/api/overview?${query}` : "/api/overview";
}

// The answer to one read, or null when the page is on its way to the sign-in page.
async function read(path, headers) {
  const sent = performance.now();
  const response = await fetch(took ? `${path}${path.includes("?") ? "&" : "?"}took=${took}` : path, { headers, cache: "no-store" });
  took = null;
  if (response.status === 401 && config.signIn !== false) {
    forgetSignIn();
    await signIn(config); // the pool's session usually makes this silent
    return null;
  }
  const data = await response.json();
  if (visit) {
    const [, source, ms] = /^(\w+);dur=(\d+)/.exec((response.headers && response.headers.get("server-timing")) || "") || [];
    visit.wait += performance.now() - sent;
    visit.server += Number(ms || 0);
    visit.source = source || visit.source;
  }
  if (response.status === 403) { // no longer allowed in: nothing read before stays on this device
    known = listed = null;
    forgetView();
    main.replaceChildren();
  }
  if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
  return data;
}

// How long a visit took and where the time went. It goes with the next request as plain numbers, and
// the function logs them (console/slow_visits.py). No names, commits or user.
let visit = null;
let took = null;
function startVisit(kind, start = 0) {
  visit = { kind, at: performance.now() - start, start, shown: 0, sign: 0, wait: 0, server: 0, source: "list" };
}
function endVisit(drawing) {
  if (!visit || document.hidden) return void (visit = null);
  const fresh = performance.now() - visit.at;
  const numbers = [visit.shown || fresh, fresh, visit.start, visit.sign, visit.wait, visit.server, performance.now() - drawing,
    known ? known.pipelines.length : 0].map((n) => Math.min(999999, Math.max(0, Math.round(n))));
  took = [visit.kind, config.release || "", visit.source, ...numbers].join("~");
  visit = null;
}

const listedEntry = (name) => JSON.stringify(((listed && listed.pipelines) || []).find((p) => p.name === name) || null);

// The current list. With live updates the server says "same" when the page already has it.
async function readList(headers) {
  const data = await read(overviewUrl(), headers);
  if (data && data.same) return { ...listed, asOf: data.asOf };
  if (data) saveView(data);
  return data;
}

async function refresh() {
  clearTimeout(timer);
  if (deciding) return;
  const mine = ++generation;
  let pause = config.pollSeconds;
  try {
    const asked = performance.now();
    const headers = await credentials();
    if (!headers) return;
    if (visit) visit.sign = performance.now() - asked;
    if (!lastGood && !known && (known = listed = savedView())) drawKnown();
    const name = openPipeline();
    let list = null;
    // a pipeline's page is read again only when the list says that something changed there
    if (!name || config.live || loadBatch()) {
      list = await readList(headers);
      if (!list) return;
      listed = list;
      // no version: the server is asking CodePipeline itself, so do not make it do that every moment
      if (config.live && !list.version) pause = Math.max(pause, 15);
    }
    const entry = name ? listedEntry(name) : list.version;
    const current = config.live && list.version && drawn.name === name && drawn.entry === entry && Date.now() - drawn.at < 60000;
    const data = name && !current ? await read(`/api/pipelines/${encodeURIComponent(name)}`, headers) : list;
    if (!data) return;
    if (mine !== generation || deciding) return; // the view changed, or a decision started, while loading
    if (list) known = list;
    const drawing = performance.now();
    if (!current) {
      if (name && known) known = { ...known, pipelines: known.pipelines.map((p) => (p.name === name ? data : p)) };
      main.replaceChildren(...(name ? detail(data) : inbox(data)));
      drawn = { name, entry, at: Date.now() };
    }
    document.title = name ? `${name} · Pipelines` : "Pipelines";
    document.getElementById("asof").textContent = `updated ${clock(data.asOf)}`;
    lastGood = Date.now();
    banner.hidden = true;
    document.body.classList.remove("stale");
    endVisit(drawing);
    if (loadBatch() && (await advance(list)) && !name && mine === generation && !deciding) {
      main.replaceChildren(...inbox(list));
    }
  } catch (error) {
    banner.hidden = false;
    banner.textContent = error.message;
    showStale();
  }
  if (!document.hidden) timer = setTimeout(refresh, pause * 1000);
}

async function start() {
  config = await (await fetch("config.json", { cache: "no-store" })).json();
  if (config.signIn === false) forgetSignIn({ keepView: true }); // left over from when this console had one
  addEventListener("hashchange", () => {
    deciding = false;
    drawn = {};
    startVisit(openPipeline() ? "open" : "back");
    if (!drawKnown()) main.replaceChildren(el("div", { class: "loading" }, el("span", { class: "spinner" }), "Loading…"));
    scrollTo(0, 0);
    refresh();
  });
  document.addEventListener("visibilitychange", () => {
    showStale();
    if (document.hidden) clearTimeout(timer);
    else refresh();
  });
  setInterval(showStale, 5000);
  if (!document.hidden) startVisit("first", performance.now());
  refresh();
}

start();
