# Pipeline console

A phone-friendly web page over CodePipeline. It shows what is waiting for approval, **which commit**
each approval is for, whether a newer commit is waiting behind it, what is live, and each
pipeline's stages and history, with a link to every commit's PR.

## What an approval shows

Each waiting approval is one card with one recommended button. Main is cumulative, so the newest
commit contains every PR merged before it. When four PRs merge while one waits, the card asks
"Deploy PR #54?" and says that one approval ships them all. The older PRs since the live commit,
including the ones whose own runs were superseded on the way, are folded under **Also included**.

The recommended button depends on where the newest commit's run is:

- **Deploy PR #54**, when that run has passed its checks and is next in line at the approval. It
  closes the older run (its code ships in the newest one, so nothing is dropped) and approves the
  newest once it reaches the approval.
- **Close #51's run, wait for #54**, while the newest is still in its checks or queued behind
  another run. That closes the waiting run and nothing else: you approve the newest when it comes
  up. The console never approves a commit whose checks have not passed.
- **Deploy PR #51**, the waiting commit, when nothing newer can reach the approval. If that is
  because the newest commit's run failed or was stopped, the card says so and lists the PRs that
  have to wait under **Not in this deploy**.

**Other options** holds the rarer choices:

- **Deploy only up to PR #51** ships the waiting commit and everything before it; the newer PRs then
  need a second approval. Use it to ship a risky change on its own. In `QUEUED` mode, each queued
  run comes up for its own approval, oldest first, and the card says so. The waiting commit's own
  Terraform plan is shown here, next to that choice.
- **Reject** stops that run only. Its code stays on main and ships with the next approval: to keep a
  PR out, revert it on main.

What changes the decision is never folded: a rollback, a failed newest run, a list that may be
incomplete, and the Terraform plan of the commit the recommended button deploys. A rollback has no
recommended button: rolling back and rejecting are shown side by side.

"Newest" means the last commit merged, never the run that started last. A run started by hand, a
re-run or a rollback of an older commit is not new code: the card names it as not in the list and
says when it, not the newest, reaches the approval next if the waiting run is closed. When the
commit live now is newer than the waiting one (after a rollback, or in `PARALLEL` mode), the card
says that approving is a **rollback** and lists the PRs it would take out. When the waiting commit
is already live, the card says so and does not count it as new.

The list comes from the pipeline's own runs, so the console needs no GitHub access. Merges that
change only paths the pipeline ignores (`ignore_paths`) start no run, so they are not listed, and
the card says so. The list is not complete, and the card says there may be more, when:

- the live commit is older than the 30 runs the console reads, or nothing has deployed yet: the
  list starts at the waiting commit;
- the waiting run started before those 30 runs;
- the pipeline builds more than one branch, tags or pull requests: commits on different branches
  do not contain each other, so the console shows only the waiting commit.

The "All changes on GitHub" link compares the live commit with the newest. Those two ends are
known even when the list in between is not, so the link is complete. With nothing live, it opens
the history up to the newest instead. With several approval stages, each compares against what its own stage last deployed,
including stages deployed by the stage after a stage that holds only the approval. History marks
each commit **live**, **live, in <commit>** (shipped inside a later one) or **in the waiting
deploy**, measured at the last approval stage, so a commit waiting for production reads as waiting
even when staging already runs it.

## The same change in several pipelines

When the same change waits to deploy in two or more pipelines (a version update that reached every
repo, say), the page shows one card for all of them. You pick which to include and which goes first.
That one is approved at once; the others are approved only after its whole run has succeeded, checks
after the deploy included. If it fails or is stopped, nothing else is approved and the rest stay
waiting on their own cards.

An approval joins a group only when all of this holds, and otherwise keeps its own card:

- it is a deploy, never a change to the pipeline itself, and never a rollback;
- it ships exactly one commit: the one before it is live, and nothing newer is running or queued;
- every Terraform plan of the run says "no changes", none is missing, and no brief finds medium or
  high risk;
- this console may approve the pipeline.

Groups are formed by the commit's title without its PR number. A matching title does not prove
matching contents, so each row links to its own PR and its own changes.

Nothing about approving is loosened. The page sends one ordinary approval per pipeline, so the server
checks each one again, refuses any that changed, and writes each to the audit table, with
`group of N` in its summary. The sign-in must still be fresh for every approval: if the first run
takes longer than `fresh_sign_in_minutes`, the group pauses until you use your passkey again.
With `sign_in = false` there is no sign-in to age, so it never pauses for one.

The group lives in the open tab. Close the tab or stop the group and nothing more is approved; after
30 minutes an unfinished group stops by itself. **Show separate cards** brings back the usual cards.

You can **approve or reject** from the page for the pipelines listed in `approvable_pipelines` (`["*"]` means every pipeline, including ones made later);
every other pipeline is shown read-only, with a link to the AWS console. It is not part of the
`specter-pipeline` package: installing the construct does not pull it in.

## Approving

Approving goes through a separate function and role, never the read API:

- The page sends the execution, commit and newer commits it showed. The server reads the pipeline
  again and refuses (HTTP 409, nothing decided) if the approval was answered, a different run is
  waiting, the commit differs, or a newer commit arrived that the page did not show.
- Approving an older commit while a newer one waits needs its short SHA typed. Rejecting needs a reason.
- The approval token is read on the server, used once and never sent to the browser.
- The decision is made under an approver role that can only call `PutApprovalResult` on the listed
  pipelines, with your user name as the session's source identity, so CloudTrail names you. The
  approval's summary reads `via pipeline-console by <you> for <sha>`.
- Every attempt, refused or not, is written to a DynamoDB audit table (point-in-time recovery,
  kept when the stack is deleted). The function can only add records. A decision has two, with the
  same `attempt` id: `attempting`, written before it is sent (if that write fails, nothing is
  decided), and its outcome. An `attempting` record without an outcome means the outcome's own write
  failed or the function was cut off: the function's log and CloudTrail say what happened.
- Approving needs a sign-in at most `fresh_sign_in_minutes` old; otherwise the page sends you
  through the passkey prompt again. Staying signed in does not count: the server goes by the time you
  signed in, not by when the page last renewed its token.

## Loading

- The read API makes up to 16 CodePipeline calls at once. AWS publishes no limit for them; the client
  slows down when it is throttled, and a pipeline that still cannot be read shows as `unknown`.
- The list carries each run's status but not the history, which loads with the pipeline's own page.
- The page keeps the last list in the browser's local storage (commit titles, plans and briefs; never an
  approval token). It draws that list, dimmed, while it asks for the current one. Nothing on it can be
  approved or rejected until the current answer has arrived. With the sign-in on, it is drawn only after
  the sign-in has been renewed, and deleted when the sign-in is over or the API refuses you.

A running pipeline's card says when it **should ask for approval**: its start plus the median time that at
least three earlier runs took to get there. It is a guess, and disappears once it is overdue. A decision
shows what it leads to as soon as you tap, marked **not confirmed yet** until AWS has answered.

### Why was it slow?

The page times each visit and sends the numbers with its next request; the read function logs them. They
hold no pipeline, commit or user. This names the cause of every slow visit, and marks one that first
appears with a release (the last commit that had changed the console when it was deployed):

```bash
python3 console/slow_visits.py --days 7
```

[`bench/`](bench) measures the read API without AWS (`python3 console/bench/run.py --against main`), and a
test holds its calls and download size to a budget. [`bench/NIGHTLY.md`](bench/NIGHTLY.md) is what a scheduled
Claude session follows to look for a faster version each night. Nothing runs it until you schedule it.

### Live updates

With `live_updates = true` the console no longer asks CodePipeline about every pipeline to draw the
list. CodePipeline announces each change on EventBridge; a queue gathers a second's worth, and the feed
function (`feed.py`) reads the pipelines named there and keeps a ready-made list in a table. An open page
looks at that list every 2 seconds and is told "same" when nothing changed.

- An event only means "read this pipeline again", so a late, repeated or out-of-order one does no harm.
  Each pipeline is read a second time ten seconds later, and all of them every five minutes.
- If the last full read is more than 15 minutes old, or the table cannot be read, the console asks
  CodePipeline itself, as without this setting. So it does until the first full read after you turn it on.
- **Approving does not use the list**: the approve function still reads CodePipeline before every decision.
- The feed also keeps a copy of the read function running, so that a visit does not wait for one to start.
- Cost, estimated at on-demand prices in us-east-1 without the free tier: about $2 a month for 25
  pipelines, 300 runs and one page open 8 hours each working day. A page in a hidden tab does not ask.
- Undo: `live_updates = false` and deploy. The table holds only copies and is deleted.

### Claude reads what is waiting

With `approval_readings = true` (it needs `live_updates`), Claude on Amazon Bedrock reads everything
behind an approval together as soon as it comes up: all its commits' messages, the Terraform plan
lines and briefs, what is live and what a rollback would remove. The card then says what the deploy does
as a whole, what stands out only when the commits are read together, and what to look at first.

- **It sees only what the console already has.** No code, no test logs, no plan values. The card says so.
  Commit messages are sent to Bedrock in your own account.
- **Advice only.** It cannot approve, reject or block. It can raise the risk above what the plan briefs and
  a rollback already set, never lower it. An approval above low risk is not offered in a group.
- **Never out of date.** A reading belongs to the exact commits and plans it was made from. When one more
  arrives, the old reading goes and a new one is made.
- **It costs money**: about 5 cents an approval with `us.anthropic.claude-opus-5-5` ($4.40 per million tokens
  in, $22 out), if one takes 3,000 tokens in and 1,500 out. So about $5 a month for 100 approvals, $14 for 300.
  A merge that arrives while an approval waits is one more reading. An answer is at most 4,000 tokens (9
  cents). `readings_per_day` (40) ends a day's calls. These are estimates: the reader's log has a line
  `reading {"input_tokens": …}` for every call.
- The account needs access to the model. Without it the card says so, and nothing else changes.
- Undo: `approval_readings = false` and deploy.

## Staying signed in

This section and the point above do not apply with `sign_in = false`.

A browser stays signed in for `sign_in_hours` (24 by default) after each passkey sign-in, also after a
reload or in a new tab. The page keeps Cognito's refresh token in the browser's local storage and
renews its access token (`access_token_minutes`) with it, in memory.

To end it early on every device, run `aws cognito-idp admin-user-global-sign-out --user-pool-id <pool id>
--username <you>`. An open page can go on reading until its access token runs out. It signs you out of
the pool's other apps too.

## Only your own devices

Optional: CloudFront can ask each browser for a certificate from your own certificate authority
(mutual TLS) and refuse every device that is not on your list. The sign-in stays on behind it, unless
you [turn it off](#no-sign-in-the-device-is-enough). It needs CloudFront's pay-as-you-go or Premium
plan. Three settings, turned on in this order, with a deploy after each step:

1. **`client_ca_file`**: the authority's public certificate, never its key. `/cert-check` then says
   what each device sent. Nobody is refused.
2. **`approved_certificates`**: the fingerprints that `/cert-check` showed, one per device. Open the
   page again on every device: it must say "This device is approved."
3. **`require_client_certificate = true`**: every other device gets a 403, on every path except
   `/cert-check`.

- **Locked out?** Set `require_client_certificate = false` and deploy. Deploying needs no
  certificate. Meanwhile, approve in the AWS console: CodePipeline, the pipeline, **Review**.
- **A lost device**: remove its fingerprint and deploy.
- **A new or renewed certificate**: add its fingerprint and deploy before the old one expires.
- **iPhone**: only Safari can use an installed certificate. A link opened in another app's own
  browser is refused; open it in Safari.
- **Not affected**: the MCP server (its own host name, and it reads CodePipeline directly), the
  approval emails and the pipelines' links to the console.
- **Not covered**: the Cognito sign-in page stays public.

### The API's own address

The API also answers on its own `execute-api` address, which skips CloudFront and the certificate
check; a sign-in is still needed there. `origin_check` closes it: CloudFront adds a secret header to
what it sends the API, and the API looks for it. Two deploys, because the API updates before
CloudFront does:

1. **`origin_check = "log"`**. Then use the console, and look for `origin check` in the logs of the
   Read and Approve functions. There should be none for your own visits. A call straight to the
   `execute-api` address with a valid sign-in should log one; without a sign-in, API Gateway answers
   401 before the function runs, so nothing is logged.
2. **`origin_check = "enforce"`**. A request without the header now gets a 403, even with a sign-in.

If the console starts refusing you, set it back to `"log"` and deploy. To replace the secret, do the
same, rename `OriginSecret` in `stack.py`, deploy, and then enforce again; editing its value in AWS
does not reach CloudFront.

### No sign-in: the device is enough

`sign_in = false` removes the sign-in, for reading and for approving. The settings refuse it unless
`require_client_certificate = true` and `origin_check = "enforce"`. Have both live, and the console
working on your devices, before you deploy it.

- **What is given up**: whoever holds an approved device unlocked, or a copy of its certificate and
  key, can approve deploys. `fresh_sign_in_minutes` no longer applies. Remove a lost device from
  `approved_certificates` and deploy.
- **What checks the device**: CloudFront drops the connection of a browser without a valid certificate
  (so it sees a browser error, on `/cert-check` too), refuses certificates that are not on the list,
  and both functions check the list again. Approving still works only from the console's own page, so
  another site open on your device cannot do it for you.
- **The API's own address** has no authorizer then, so the functions themselves refuse (403) every
  request that skips CloudFront. Those requests now start the function before they are refused, so a
  stranger can use up the API's rate limit (`throttle_rate`) and slow the console for you.
- **What it rests on**: CloudFront telling the truth about the certificate. Before relying on it, check
  on the deployed console that a request without a certificate is refused when it types the
  `CloudFront-Viewer-Cert-*` headers itself, also when it connects under another of your
  distributions' names and asks for the console in the `Host` header.
- **Who approved**: the audit table, CloudTrail and the approval's summary name the device, as
  `device-` and the first 12 digits of its fingerprint, instead of a user.
- **Undo**: `sign_in = true` and deploy. The app client and the group stay in the pool meanwhile;
  their tokens open nothing.

## Approval emails

With `notification_emails` set, each address gets an email whenever a pipeline in the region waits
for approval, linking to that pipeline's page here. It goes EventBridge to SNS directly, so it holds
no approval token and needs no code. Confirm the subscription from the first email AWS sends.

## Claude: the MCP server

[`claude_mcp/`](claude_mcp) gives Claude what the page shows, read-only, through two tools:
`list_pipelines` and `get_pipeline`. It runs the page's own read API code, so the two always agree.

**Claude cannot approve.** The function's role has the read API's permissions and no others. Each
result carries the pipeline's `console_url`, where a person decides.

Sign-in, API and runtime are imported from
[`serverless-mcp-gateway`](https://github.com/Specter099/serverless-mcp-gateway), not copied. The
import follows that repo's `main`: `deploy.sh` installs its newest commit each time, so an update
there reaches this server with the next deploy, and the tests here run against it. A breaking
change there therefore shows up as a failing check on this repo's next pull request.

It is a gateway of its own (stacks `pipeline-mcp-auth` and `pipeline-mcp-gateway`), with its own user
pool, separate from the page's. Set `mcp_domain_name` in `settings.toml`, then, with Node.js, the CDK
CLI, Python 3.12 or later and credentials for the account:

```bash
console/claude_mcp/deploy.sh
```

Then create your user, add it to the group `pipeline-console` (the pool id is the `UserPoolId` output of
`pipeline-mcp-auth`), and add `https://<mcp_domain_name>/pipeline-console/mcp` to Claude as a custom
connector. No client ID is needed.

```bash
aws cognito-idp admin-create-user --user-pool-id <pool id> --username <email> --user-attributes Name=email,Value=<email> Name=email_verified,Value=true
aws cognito-idp admin-add-user-to-group --user-pool-id <pool id> --username <email> --group-name pipeline-console
```

```
web/      static page (plain HTML, CSS, JavaScript; no build step)
lambda/   read API (handler.py, model.py), the approve function (approve.py), live updates (feed.py, store.py)
claude_mcp/  MCP server for Claude, a separate CDK app
client_certs.py  the certificate check in front of the page
stack.py  S3 + CloudFront + HTTP API + Lambdas, signing in through an existing Cognito user pool
```

## Deploy

Every parameter lives in `console/settings.toml`. It is git-ignored, because this repository is
public; [`settings.example.toml`](settings.example.toml) is the template and describes each one.
From the repository root, with credentials for the account whose pipelines you want to see:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt -c constraints-dev.txt
cp console/settings.example.toml console/settings.toml   # then fill it in
cdk -a "python3 console/app.py" deploy
```

Use `-c settings=<path>` to read another file. Leave the three domain settings empty to use the
CloudFront address. The pool must use managed login with MFA. The stack adds an app client, its
login style and the approvers group to the pool and changes nothing else.

Then add yourself to the group, which the stack deliberately does not do:

```bash
aws cognito-idp admin-add-user-to-group --user-pool-id <pool id> --username <you> --group-name approvers
```

A valid sign-in alone is not enough: the API also requires the group, because the pool is shared.
