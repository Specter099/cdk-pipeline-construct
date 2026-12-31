// The same change approved in several pipelines: one first, the others once its run has succeeded.
// This file holds the order and the stopping rules; the page draws it and sends the approvals.
//
// The group lives in this tab's session storage, so it survives the sign-in page and a reload. It
// only ever approves the runs and commits it was confirmed with, and the server checks each again.
const KEY = "batch";
export const BATCH_MINUTES = 30; // an unfinished group is not picked up again after this long

export const saveBatch = (batch) => sessionStorage.setItem(KEY, JSON.stringify(batch));
export const clearBatch = () => sessionStorage.removeItem(KEY);

export function loadBatch() {
  try {
    return JSON.parse(sessionStorage.getItem(KEY) || "null");
  } catch {
    return null;
  }
}

const itemOf = ({ p, w }) => ({ name: p.name, stage: w.stage, execution: w.execution, sha: w.commit.sha, key: w.groupKey });

export const newBatch = (title, first, others) =>
  ({ title, at: Date.now(), phase: "start", items: [first, ...others].map(itemOf) });

// The statuses of a pipeline's listed runs: the overview lists them, a pipeline's own page has them in
// its history.
export const runsOf = (p) => p.runs || (p.history || []).flatMap((row) => row.runs);

// The item's approval as the page reads it now, or null unless it is exactly the one confirmed.
function current(item, data) {
  const p = data.pipelines.find((other) => other.name === item.name);
  const w = p && p.waiting.find((one) => one.stage === item.stage && one.execution === item.execution);
  return w && w.commit && w.commit.sha === item.sha && w.groupKey === item.key ? { p, w } : null;
}

// One move, by what the page has just read. Returns whether anything changed.
export async function stepBatch(batch, data, { send, signInAgain }) {
  const { items } = batch;
  const [first, ...others] = items;
  // the reader can end the group while a request is on its way: then nothing is written back
  const alive = () => (loadBatch() || {}).at === batch.at;
  const save = (change) => {
    Object.assign(batch, change);
    if (alive()) saveBatch(batch);
    return true;
  };
  const stop = (why) => save({ phase: "stopped", why });

  if (!["start", "first", "rest"].includes(batch.phase)) return false;
  if (Date.now() - batch.at > BATCH_MINUTES * 60000) return stop(`more than ${BATCH_MINUTES} minutes passed.`);

  if (batch.phase === "start") {
    const now = current(first, data);
    if (!now) return stop(`${first.name} changed since you confirmed.`);
    const result = await send(now.p, now.w, `group of ${items.length}, goes first`);
    if (result.code === "signing-in") return false;
    if (result.code === "sign-in-again") {
      return (await signInAgain()) ? false : stop("your sign-in is still too old.");
    }
    if (!result.ok) return stop(`${first.name}: ${result.error}`);
    first.sent = "approved";
    return save({ phase: "first" });
  }

  if (batch.phase === "first") {
    const p = data.pipelines.find((other) => other.name === first.name);
    if (!p || p.error) return false; // could not be read this time
    const run = runsOf(p).find((r) => r.id === first.execution);
    if (!run) return stop(`the run of ${first.name} is no longer listed.`);
    if (run.status === "InProgress") return false;
    if (run.status !== "Succeeded") return stop(`${first.name} did not succeed (${run.status.toLowerCase()}).`);
    save({ phase: "rest" });
  }

  for (const item of others) {
    if (item.sent) continue;
    if (!alive()) return true;
    const p = data.pipelines.find((other) => other.name === item.name);
    if (!p || p.error) return stop(`${item.name} could not be read.`);
    const now = current(item, data);
    if (!now) {
      item.sent = "left out: it changed since you confirmed";
      save({});
      continue;
    }
    const result = await send(now.p, now.w, `group of ${items.length}, after ${first.name} succeeded`);
    if (result.code === "signing-in") return false;
    if (result.code === "sign-in-again") return save({ phase: "paused" });
    if (result.ok) item.sent = "approved";
    else if (result.code === "changed" || result.code === "confirm") item.sent = "left out: it changed since you confirmed";
    else return stop(`${item.name}: ${result.error}`);
    save({});
  }
  return save({ phase: "done" });
}
