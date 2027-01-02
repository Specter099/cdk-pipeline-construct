# cdk-pipeline-construct

Reusable AWS CDK (Python) construct that gives every Specter099 repo the same
CI/CD pipeline: **CodePipeline + CodeBuild on Lambda compute**, source from
GitHub through a shared CodeConnections connection.

```python
from specter_pipeline import DeployStep, Gate, PostDeployStep, Runtime, StandardPipeline

StandardPipeline(
    self, "Pipeline",
    repo="Specter099/my-repo",
    connection_arn=connection_arn,
    gates=[
        Gate("unit", ["./scripts/ci-local.sh unit"], Runtime.PYTHON,
             install=["pip install -r requirements.txt"], memory_gb=4),
        Gate("lint", ["npm run lint"], Runtime.NODE, install=["npm ci"]),
    ],
    deploy_step=DeployStep("app", ["cdk deploy MyStack --require-approval never"],
                           runtime=Runtime.PYTHON_NODE, install=["pip install -r requirements.txt"]),
    synth_install=["pip install -r requirements-pipeline.txt"],
    synth_commands=['cdk -a "python3 pipeline_app.py" synth'],
    deploy_enabled=False,   # ship closed; flip in code via a reviewed PR
)
```

## What it builds

```
Source (main) -> Build (synth, compare the pipeline with the live one)
   -> UpdatePipeline (only when it changed: manual approval -> update)
   -> Gates (assembly step, then every check in parallel)
   -> Deploy (manual approval -> deploy -> post-deploy steps)
```

## Build once: the checked templates are the deployed templates

Without it, `cdk synth` runs separately in the synth gate, the Access Analyzer gate and the deploy,
each after its own `pip install`, so the template that passed the checks is not provably the one
that ships. With it, the application is synthesized once and every consumer reads that artifact.

```python
from specter_pipeline import DeployStep, StandardPipeline
from specter_pipeline.presets import python_cdk_assembly, python_cdk_gates

GATES = python_cdk_gates(assembly=True)          # cdk-synth and access-analyzer read cdk.out
StandardPipeline(
    self, "Pipeline", repo="Specter099/my-repo", connection_arn=connection_arn, gates=GATES,
    assembly=python_cdk_assembly(),                # pip install -r requirements.txt && cdk synth
    deploy_step=DeployStep("app", stacks=["MyStack"]),
    synth_commands=['cdk -a "python3 pipeline_app.py" synth'],
)
```

**What is guaranteed.** With an assembly, the deploy is an action only the construct writes:
* its only input is the assembly artifact, so there is no source checkout and no repo script in it;
* it checks the files against the hash CodePipeline recorded when they were built, so a later
  run's code cannot swap them while an approval waits;
* it copies the assembly to `/tmp/assembly`, and refuses an assembly that contains a `cdk.json`
  (the CLI would run that file's `build` hook before loading the snapshot);
* it installs the pinned CDK CLI and runs
  `/tmp/nodejs/bin/cdk deploy --app /tmp/assembly <stacks> <deploy_args>` from a fresh empty
  directory, by absolute path so a `PATH` change cannot swap the CLI;
* its only environment variables are `CI=true` and that hash. `DeployStep.env` goes to the `PreDeploy` action, so it
  cannot steer the CLI (for example with `NODE_OPTIONS`);
* it may assume the CDK bootstrap roles of the pipeline's own account and region, plus each
  `(account, region)` in `DeployStep(deploy_environments=[...])`, and nothing else;
* `--require-approval never` is added unless `deploy_args` sets `--require-approval`, and
  `deploy_args` may not set `--app`, `--build` or `--output` in any spelling the CLI accepts
  (`-va`, `--no-app`, camelCase).

Your `install` and `commands`, if any, run before it in a separate `PreDeploy-<name>` action, after
the approval. That action holds your `policy_statements` but cannot assume the CDK deploy roles, and
it cannot touch the deploy action's files. `assert_builds_once` checks the deploy action's inputs,
phases and exact command list. The standard contract runs it whenever the pipeline has an assembly
step.

**What is a guard, not a guarantee.** The `PreDeploy` commands may not mention the CDK CLI in any
spelling (`cdk`, `aws-cdk`, `cdk@2`, `.../bin/cdk`). This is a plain text match, so loops, comments,
backticks and wrappers cannot hide it. It does not see inside scripts or shell variables. A `cdk/`
directory in a path is allowed, but the bare word is refused (`cd cdk`, `npm ci --prefix cdk`); put
such work in a script. The guard is a second line of defence: without the deploy roles, a `cdk deploy`
there fails unless your own `policy_statements` grant CloudFormation access.

* `Assembly` runs first in the Gates stage on Python+Node with the pinned CDK CLI. Its `cdk.out` is
  linked into every gate with `Gate(uses_assembly=True)`, and is the deploy action's only input. A
  gate that reads it must name that directory in its commands, or the pipeline refuses it. Gates that do not
  read it start at the same time, so the stage is no slower.
* The assembly step takes no IAM permissions. Commit `cdk.context.json` instead of looking values up.
* With `application_stage` there is nothing to add: the Synth output is what the stage deploys, and
  `uses_assembly` gates read it.
* The preset's Access Analyzer gate scans the top-level templates and every nested `assembly-*`
  directory, so it covers a stage's stacks (`cdk.out/assembly-Prod/`) and an app's own stages. It
  follows the link CDK Pipelines puts at `cdk.out`, and fails if it finds no templates at all.
* A non-default assembly directory goes to both sides:
  `python_cdk_assembly(output_dir="infra/cdk.out")` with
  `python_cdk_gates(assembly=True, assembly_dir="infra/cdk.out")`. The contract fails when a gate
  never refers to the directory the assembly is linked at.
* On pull requests there is no pipeline assembly, so the PR project of a `uses_assembly` gate runs
  the assembly (or synth) commands first, with the assembly's (or synth's) memory. It also receives
  `Assembly.env` (or `synth_env`) beside the PR's code, so keep secrets out of both. The preset keeps
  a permission-free `cdk-synth` gate in assembly mode for this reason: every PR still synthesizes.
* Not yet proven on a live pipeline: deploying from the `/tmp/assembly` copy on Lambda compute.
  Try it once with `deploy_enabled=False`, then enable the deploy.

Pull requests are validated by **`PullRequestChecks`**: one CodeBuild project per
gate, triggered by a webhook, reporting a commit status per gate (see "Results on GitHub"). This is a
separate path on purpose. A CodePipeline V2 pull-request trigger runs the whole
pipeline, so a PR branch would run beside production and be one approval away
from rewriting the pipeline itself.

## The pipeline changes itself only after you approve

CDK Pipelines' own self-mutation deploys whatever a pushed commit says the pipeline is, with
administrator rights, before any approval. The construct turns it off and does this instead:

1. `Compare-pipeline`, after Synth, compares the new template of the pipeline's stack with the live
   one. It can read that one stack and nothing else.
2. No difference: `UpdatePipeline` is skipped. An ordinary commit still has one approval, the deploy's.
3. A difference: the stage waits at `Approve-pipeline-update`, which says what would change, worst
   first: an approval that disappears, a step that would run before the approval, when stages are
   skipped, new permissions, changed role trusts, changed commands, then counts.
4. After the approval, `Update-pipeline` checks the files against the hash recorded in step 1 and
   deploys only the pipeline's stack. The run then restarts, and the deploy asks separately.

Good to know:

* **Unsure counts as changed.** If the live template cannot be read, you are asked, and the text says so.
* **The summary is a pointer, not a review.** It is at most 300 characters. For anything but a plain
  version bump, open the commit from the approval's link.
* **Rejecting** leaves the pipeline as it was and stops the run, so the commit does not deploy either.
  Revert or fix it on `main`; the next run compares again.
* **An approval is about the run it is in.** If an update is approved while another run compared
  against the older pipeline, that run may skip or ask once too often. The next run puts it right.
* **What still runs before an approval:** the repo's own synth and gate commands, without deploy
  rights. The contract (`assert_pipeline_update_approved`) fails if any of those steps may assume the
  CDK deploy role.
* `require_approval=False` removes this approval too.

**Moving from 0.14 or older.** Merging the new version is the last update the old self-mutation makes
without asking. That run replaces the stage it is in and restarts.

## Create a pipeline without a laptop

A person deploys each pipeline's stack once; after that it updates itself behind an approval.
`scripts/from-cloudshell.sh` does that first deploy from [AWS CloudShell](https://docs.aws.amazon.com/cloudshell/latest/userguide/vm-specs.html),
also in the AWS Console app on a phone. Open CloudShell in the pipeline's account, us-east-1, and paste:

```bash
rm -rf /tmp/pipelines && git clone -q --depth 1 https://github.com/Specter099/cdk-pipeline-construct /tmp/pipelines && /tmp/pipelines/scripts/from-cloudshell.sh --check Specter099/my-repo
```

`--check` changes nothing. Run it again without `--check` to deploy: it shows the commit, the
pipeline's steps, a warning if anything deploys without your approval, and for an existing stack the
differences. Then it waits for a typed `yes`.

* **No GitHub token.** A private repository is read through the shared CodeConnections connection,
  with the shell's own AWS sign-in. The connection must be named `specter099-github` and allowed on the repository.
* **What it trusts.** It runs the newest commit of the default branch, that repository's pinned
  packages and the pinned CDK CLI, the same as a deploy from a laptop. They run without the AWS
  sign-in in their environment, which stops accidents but not an attacker: any code in that commit
  or its packages could still take your administrator sign-in. `cdk diff` and `cdk deploy` use the
  finished output, so nothing is built again after you looked.
* **This repository's own stacks**: `from-cloudshell.sh --check self updater/app.py -c connection_arn=<ARN>`,
  with the same `-c key=value` as on a laptop. The console also needs its git-ignored settings file in
  CloudShell: `self console/app.py -c settings=$HOME/console-settings.toml`. CloudShell deletes a
  home folder that nobody opened for 120 days, so keep another copy.

## Customising per repo (there is no user data)

Lambda compute has no instance, so there is no EC2 user data. The per-repo hooks are:

| Need | Where |
|---|---|
| Install tools or dependencies | `Gate(install=[...])` / `DeployStep(install=[...])` |
| Runtime and size | `runtime=Runtime.PYTHON \| NODE \| PYTHON_NODE`, `memory_gb=1/2/4/8/10` |
| Longer than 15 minutes | `ec2=Ec2(size="medium", timeout_minutes=90)` (see below) |
| Environment variables | `env={...}` (`CI=true` is always set) |
| Extra IAM for a step | `policy_statements=[...]` |
| Repo-specific logic | the repo's own script (e.g. `scripts/ci-local.sh`), called from `commands` |
| Inspect the deployed templates | `Gate(uses_assembly=True)` reads `cdk.out` |
| Show the approver what will change | `Gate(approval_summary_file="plan-summary.txt")` (see "Approvals and notifications") |
| Skip runs for docs-only pushes | `StandardPipeline(ignore_paths=["docs/**", "**/*.md"])` (below) |
| Track what the pipeline costs | always tagged `specter:pipeline=<repo name>`; `monthly_budget_usd=5` adds a budget (below) |
| Repo name longer than 23 characters | `StandardPipeline(name="short-name")`: AWS resource names (and the cost tag) use it; GitHub still sees the real repo |
| Go on Lambda compute | `Gate(go=True)`, and on `Assembly`, `DeployStep`, `PostDeployStep` (see "Runtimes") |
| Several small checks in one billed action | `Gate(group="quick-checks")` (below) |
| One deploy action per stack instead of two (`application_stage` only) | `StandardPipeline(use_change_sets=False)` (below) |
| Keep the number of billed actions from creeping up | `assert_billed_actions(template, at_most=8)` in the contract test (below) |
| A dead-letter queue and alarm of its own | `StandardPipeline(shared_dead_letters=False)` (see "Results on GitHub") |
| x86 instead of the half-price ARM default | `StandardPipeline(arch=Arch.X86_64)` (below) |
| Back up each run's code to S3 | `StandardPipeline(source_backup=SourceBackup(bucket="..."))` (below) |
| Back up the Git history too | `SourceBackup(..., history_schedule="cron(17 3 * * ? *)")` (below) |

### Pushes that change only ignored paths (`ignore_paths`)

The pipeline counterpart of GitHub Actions' `on.push.paths-ignore`. With
`ignore_paths=["docs/**", "**/*.md"]` the pipeline gets a V2 push trigger on its own branch with
those globs as file-path excludes, and plain change detection is turned off (both on would start
a run on every push). CodePipeline checks each changed file on its own: a push starts a run when
at least one changed file matches no exclude, so a docs-only merge starts nothing, and a merge
that touches code and docs runs as usual. Pull-request checks are unaffected and run on every PR.
A brand-new branch's first push never matches a file filter (CodePipeline has no file list for
it), which does not matter for the pipeline's long-lived branch. Release a skipped commit with
`aws codepipeline start-pipeline-execution` if you ever need to.

### What a pipeline costs (`specter:pipeline` tag, `monthly_budget_usd`)

Every resource the construct builds (the pipeline, its CodeBuild projects, buckets, functions,
topic and rules) carries `specter:pipeline=<repo name>`. The application's own stacks are not
tagged: the tag counts the cost of delivering, not of running. With
`monthly_budget_usd=5` the pipeline also gets a free AWS Budgets cost budget named
`<repo>-pipeline-monthly`, filtered on that tag, which alerts the pipeline's notification topic
when actual spend passes 80% or the month's forecast passes 100%.

One-time account setup: activate `specter:pipeline` as a cost allocation tag. In an AWS
Organization that is done in the **management** account (Billing > Cost allocation tags, or
`aws ce update-cost-allocation-tags-status --cost-allocation-tags-status TagKey=specter:pipeline,Status=Active`),
and the key is only offered once it has appeared on a billed resource (up to 24 hours). Until then
a tag-filtered budget reads $0 and stays silent, and costs are never back-filled to before
activation. Then group Cost Explorer by tag `specter:pipeline`, or filter one pipeline with
`TagKeyValue user:specter:pipeline$<repo>`.

### What makes a pipeline cheap, by default and by choice

| Setting | Default | Why |
|---|---|---|
| ARM Lambda compute | on | Half the price of x86 per GB-second |
| Small preset checks share one action | on with `python_cdk_gates()` | CodePipeline bills each action at least one minute ($0.002) |
| One CloudFormation action per stack | off: `use_change_sets=False` | Saves a billed minute per stack per run, with an `application_stage` only |
| Lambda instead of EC2 | on | Billed per second, not per started minute. Use `ec2=` only for Docker or steps over 15 minutes |
| Shared dead-letter alarm | on | Saves $0.10 a month per pipeline. The account needs the shared queue first (see "Results on GitHub") |
| Cost alert | off: `monthly_budget_usd=5` | Emails the pipeline's topic when its cost climbs |
| Rehearse before pushing | by choice: `python -m specter_pipeline.rehearse` | A push that fails its checks is paid for in full. The same commands run free on the machine at hand (below) |
| Memory fitted to what a check uses | off: `usage_report=True`, then `scripts/fit_memory.py` | Lambda compute is priced by memory: 4 GB costs twice what 2 GB does (below) |

A repo's pipeline also runs on every merge, so batch dependency updates (Dependabot `interval:
monthly` with `groups`). Dependabot security updates ignore the interval and still open at once.

### What a run pays for (`billed_actions`, `use_change_sets`)

CodePipeline V2 charges $0.002 per action minute and rounds each action up, so the number of
actions is the floor of a run's cost. Manual approvals are free.

A pipeline that deploys with a `DeployStep`, as every Specter099 CDK pipeline does today, pays for 8
actions at its leanest: Source, Synth, Compare-pipeline, Backup (with `source_backup`), Assemble,
the access-analyzer and quick-checks gates, and Deploy.
`python_cdk_gates(group_tests=True)` is what gets it there: the tests join the quick-checks action
(see below).

`StandardPipeline(use_change_sets=False)` is only for a pipeline with an `application_stage`. **It
changes nothing for a `DeployStep` or Terraform pipeline**, which already deploys in one action. With
an `application_stage`, it deploys each stack with one CloudFormation action (`CREATE_UPDATE`) where
there were two (`<stack>.Prepare` makes a change set, `<stack>.Deploy` executes it). The approval
already comes before both, so nobody reads the prepared change set, and a failed update rolls back
as before. What you give up: after a failed run there is no unexecuted change set left in the
CloudFormation console to look at.

A commit that changes the pipeline also pays for `Update-pipeline`, and then for a whole second
run, because the changed pipeline restarts.

Keep the number from growing by accident. In the repo's contract test:

```python
from specter_pipeline import testing as contract

contract.assert_standard_contract(template, repo=..., gates=GATES, max_billed_actions=8)
# or on its own; billed_actions(template) lists them as "Stage/Action"
contract.assert_billed_actions(template, at_most=8)
```

A step added later then fails the test with the list of actions, until the number is raised on
purpose.

### Several small gates in one action (`Gate(group=...)`)

Gates with the same `group` run as one pipeline action, `Gate-<group>`. Each gate still runs in a
subshell of its own (its directory and environment do not reach the next), every one of them runs
even when an earlier one fails, and the action fails if any did. Its log ends with
`failed: <gates>`, and the failure email and the GitHub status name the first of them. The group gets a runtime with every member's tools (a Python and a Node check
share Python+Node; no runtime has both Terraform and Node). Its gates share one venv and run in the
order given, so put the one with the most dependencies, usually the tests, first. A gate with `ec2`, `policy_statements` or
`approval_summary_file` cannot join. If one of them reads the assembly, the whole group waits for it.
Pull requests are not affected: each gate keeps its own check and status there.

`python_cdk_gates()` groups `lint`, `sast`, `dependency-audit` and, with `assembly=True`,
`cdk-synth` as `quick-checks`; `group_tests=True` adds `tests`. `terraform_gates()` groups `tf-fmt`
and `tf-validate` as `tf-static`. `group=None` keeps them apart.

### Fast installs (`pip_install`)

`specter_pipeline.runtimes.pip_install("-r requirements.txt")` returns install commands that use uv:
about 3 s for a CDK app's requirements, where pip takes 14 to 30 on Lambda compute. CodePipeline
bills each action by the started minute, so that is often a whole minute per action. If uv fails, pip
does the install. The presets and the Terraform plan check use it; use it for `synth_install`, an
`Assembly` and your own gates too:

```python
synth_install=pip_install("-r requirements-pipeline.txt")
```

### Rehearse the checks before pushing (`specter_pipeline.rehearse`)

Every push to a pull request starts one build per gate, and a push that fails is paid for in full.
A session that already has a machine (a Claude session's container, a laptop) can run the same
commands there first and push once:

```bash
python -m specter_pipeline.rehearse pipeline.gates:GATES --assembly pipeline.gates:ASSEMBLY
```

The arguments are `module:ATTRIBUTE` of the repo's list of gates and, for gates that read
`cdk.out`, of its `Assembly`. Each gate that runs on pull requests gets what its PR check gets: the
runtime set-up (the pinned Node, Terraform and Go, a fresh venv), the assembly commands if it reads
the assembly, then its `install` and `commands`, stopping at the first failing command. The exit
code is 1 if any check failed.

```text
check             result  time   cores  peak     size   hint
lint              passed  3 s    0.9    67 MB    2 GB
tests             passed  152 s  2.6    4968 MB  10 GB
dependency-audit  passed  48 s   0.8    584 MB   2 GB
```

* The source is a fresh clone of `HEAD`, what a push would send. `--working-tree` adds
  uncommitted changes (never ignored files).
* Each gate gets a private, empty `/tmp` and `HOME=/tmp`, as on Lambda compute. That needs Linux
  with user namespaces (`unshare`); elsewhere `--no-isolate` runs in the real `/tmp` and overwrites
  `/tmp/venv`, `/tmp/nodejs` and the other paths the checks use.
* AWS credentials are taken out of the environment. A gate with AWS permissions is listed as
  skipped, with the reason.
* `--only` and `--skip` choose checks, `--json FILE` writes the results, `--logs DIR` keeps each
  check's output.

The machine is not Lambda: another CPU, operating system and Python, and an EC2 gate runs without
pyenv. A pass is strong evidence, not proof, and the PR checks still run. Nothing about the
pipeline changes.

The table also shows what each check used. `hint` speaks up when a check stays near one core and
far below its memory, which is what the next section is about.

### Fit a check's memory to what it uses (`usage_report`, `scripts/fit_memory.py`)

Lambda compute is billed per second at a price that grows with memory, and it gets CPU in
proportion: one full vCPU at about 1.8 GB, more above. A check that stays near one core and far
below its memory pays for size it does not use: the same work at 2 GB costs half of 4 GB.
CodeBuild publishes memory and CPU metrics for EC2 builds only, so for Lambda builds nobody can
see this. `StandardPipeline(usage_report=True)` (also on `PullRequestChecks`) makes every PR
check on Lambda end its log with one line:

```text
SPECTER_USAGE peak_mb=612 total_mb=3884 cpu_s=41 wall_s=63 cpus=2
```

`peak_mb` is the most memory in use at once (sampled every two seconds), `total_mb` what the
build had, and `cpu_s / wall_s` the cores in use on average. The commands cannot fail a build,
and a failed build prints no line. Only PR checks report: a gate runs the same commands in the
pipeline, so a size that fits the check fits the gate. Then, read-only:

```bash
python3 scripts/fit_memory.py --days 14          # add --aws "cloud-aws run -- aws" where that is the CLI
```

It lists each check with the size it runs on, its highest peak, its cores, and the smallest size
that holds the peak with 40% to spare and still has a full core (2 GB). A check that uses several
cores is left alone: smaller would only be slower for the same money. A size is called too small
only when the peak passes 85% of it. Change one gate's
`memory_gb`, watch a few builds, then change the rest. Off by default.

### No `make` on Lambda compute

`make` cannot start programs on Lambda compute (`make: python3: Operation not permitted`), so a step
that runs it there is refused when the app synthesizes, which the pull request checks do. Write out
the commands the target runs, or run the step on EC2 with `ec2=Ec2(...)`. A `make` inside a script is
not seen.

### ARM (Graviton) Lambda compute (`arch`)

Every Lambda step runs on ARM: synth, the pipeline update, asset publishing, the gates, the deploy,
post-deploy steps and every pull-request check. Up to v0.15.0 the default was x86. A repo that
passes no `arch=` moves to ARM when it takes v0.16.0; `arch=Arch.X86_64` keeps it on x86.

* **Cost.** In us-east-1 ARM Lambda compute is $0.00001 per GB-second against $0.00002 for x86
  (AWS price list, December 2026): the same build at the same memory costs half.
* **Speed.** Use part of the saving for memory: Lambda gives CPU in proportion to memory, so
  `memory_gb=4` on ARM costs what `memory_gb=2` costs on x86, and CPU-bound steps (pip installs, tests, synth) can finish sooner.
* **Toolchain.** The ARM Python 3.12 and Node 22 images, the `linux-arm64` Node tarball checked
  against its own committed SHA-256 (`NODE_LINUX_ARM64_SHA256`, from Node's signed
  `SHASUMS256.txt`) and, for `Runtime.TERRAFORM`, the `linux_arm64` Terraform zip.
* **EC2 steps stay on x86** (`ec2=Ec2(...)`, Terraform plan and apply, drift checks): their image
  and toolchain set-up are only proven on x86.
* **What to check first.** Your own `install` must work on arm64: a Python package with native
  code and no `aarch64` wheel builds from source (or fails), and a downloaded binary must be the
  arm64 build. Several repos have run on ARM since December 2026; still, try a new repo with a
  full run and a PR check first.

```python
from specter_pipeline import Arch, StandardPipeline
StandardPipeline(self, "Pipeline", ..., arch=Arch.X86_64)  # only if something cannot run on ARM
```

### Back up the code to S3 (`source_backup`)

```python
from specter_pipeline import SourceBackup, StandardPipeline
StandardPipeline(self, "Pipeline", ..., source_backup=SourceBackup(bucket="my-backups"))
```

Every run then copies the commit it fetched to
`s3://<bucket>/pipeline-source/<owner>/<name>/<commit>.tar.gz`. Off by default.

* **Where.** A `Backup` action in the Build stage, beside Synth: no slower, and a commit whose
  synth or pipeline update fails is still backed up. No new stage, so the stage order and the
  per-stage commit statuses do not change.
* **What.** The source artifact: the files at the commit as CodePipeline fetched them, packed
  with `tar`. CodePipeline's zip has no `.git` history and drops symlinks, so neither is in the
  backup; keep history with a Git-level backup (a mirror or `git bundle`). A push that
  `ignore_paths` skips starts no run, so its files are backed up with the next run. For history,
  add `history_schedule` (next section).
* **Who can write.** A CodeBuild project on 1 GB Lambda compute that runs only the construct's
  commands; nothing from the repo runs. It refuses a commit variable that is not a commit id.
  Its role may `s3:PutObject` under the repo's prefix only, in a bucket owned by `bucket_owner`
  (default: the pipeline's account), enforced twice: an `aws:ResourceAccount` condition and
  `--expected-bucket-owner` on the upload, so a bucket name that changed hands never gets the
  code. It cannot read, list or delete anything in the backup bucket.
* **A failed backup fails the run**, so you learn it from the failure email, not on the day you
  need the backup. To release while the bucket is being fixed, remove `source_backup` in a
  reviewed change.
* **The bucket is yours, not the construct's.** Turn versioning on: a re-run of a commit writes
  the same key, and versions keep both copies. For protection from the pipeline's own account,
  put the bucket in another account or turn on Object Lock. A lifecycle rule on
  `pipeline-source/` moves old backups to Glacier or expires them, for every repo at once.
* **Another account.** `SourceBackup(bucket=..., bucket_owner="<account id>")`, and the bucket's
  policy must allow `s3:PutObject` on `<prefix>*` to the project's role
  (`StandardPipeline.source_backup.role`). With S3's default *Bucket owner enforced* object
  ownership the objects belong to the bucket's account. A bucket in another Region should work
  (the AWS CLI follows a bucket's Region), but a bucket in the pipeline's Region is simplest.
* **Many repos, one bucket.** Each repo writes under its own `pipeline-source/<owner>/<name>/`
  and cannot write anywhere else. Set `prefix="..."` (folders ending in `/`) for another layout.
* **Restore.** `aws s3 cp s3://<bucket>/pipeline-source/<owner>/<name>/<commit>.tar.gz - | tar -xzf - -C restored/`
* **Cost.** One CodePipeline V2 action minute per run ($0.002; the first 100 a month in an
  account are free) and about 10 seconds of 1 GB Lambda compute (about $0.0002), plus S3
  storage for one compressed copy per run.
* **Why not CodePipeline's S3 deploy action.** Its object key documents only `{datetime}` and
  `{uuid}`, not the commit, and CDK grants its role `s3:DeleteObject*` on the whole bucket.
* **Limits.** One `PutObject` per upload, so up to 5 GB. A bucket encrypted with a
  customer-managed KMS key is not supported yet: the role has no `kms:GenerateDataKey`.
* **If a backup failure blocks the pipeline.** The Backup action runs in Build, before
  `UpdatePipeline`, so a fix to the backup cannot deploy itself while Build fails. Deploy the
  pipeline stack once by hand from the fixed `main`
  (`cdk deploy -a "python3 pipeline_app.py" <PipelineStack>`), then retry the failed Build stage.
  To release while the bucket itself is being fixed, remove `source_backup` the same way.

#### Git history (`history_schedule`)

```python
SourceBackup(bucket="my-backups", history_schedule="cron(17 3 * * ? *)")   # daily, 03:17 UTC
```

The per-run backup has no history, so a separate CodeBuild project backs it up on a schedule,
built like the Terraform drift check. Each run clones the pipeline's branch through the shared
connection with full history and refuses a shallow clone. CodeBuild's clone keeps every branch but
the checked-out one as `refs/remotes/origin/*`, so each becomes a local branch first. It then logs
every branch and tag, runs `git bundle create HEAD --branches --tags` and `git bundle verify`, and
uploads
`s3://<bucket>/pipeline-history/<owner>/<name>/<date>-<commit>.bundle` (`history_prefix=` to change).

* **Restore.** `aws s3 cp s3://<bucket>/pipeline-history/<owner>/<name>/<file>.bundle /tmp/` then
  `git clone --mirror /tmp/<file>.bundle restored.git`: every branch and tag, as on GitHub. To put
  it back on a remote: `git -C restored.git push --mirror <new-remote-url>`. A plain `git clone`
  also gets every commit, with the other branches as `origin/*`.
* **Same rules as the per-run backup**: construct-only commands on 1 GB Lambda compute, put-only
  under its prefix, bucket owner pinned, no read, list or delete. It also holds the connection token
  for its own checkout, as the PR checks and drift checks do. A failed or stopped run is published to
  the pipeline's notification topic.
* **Which refs.** Every branch and tag on GitHub, confirmed on a live run (bundles made before
  v0.9.2 hold the other branches as `refs/remotes/origin/*`; `git clone --mirror` still restores
  them). The build log lists every ref that went into the bundle.
* **Limits.** Lambda compute stops at 15 minutes; a very large repo would need EC2 compute.
* **Cost.** About 20 seconds of 1 GB Lambda a run (about $0.0004), plus storage of one full
  bundle a run. Expire old bundles with a lifecycle rule on `pipeline-history/`.
* `StandardPipeline.history_backup.project` is the project; in another account, allow its role to
  put under the history prefix.

## Runtimes (verified against live Lambda compute images)

| `Runtime` | Image | Notes |
|---|---|---|
| `PYTHON` | `python3.12` | Python 3.12, git, AWS CLI. No Node. A `/tmp/venv` is created and the image's pip config is neutralised (it breaks build isolation). |
| `NODE` | `nodejs22` | Node 22.22, npm. Python is 3.9, so don't use it for Python checks. |
| `PYTHON_NODE` | `python3.12` + Node tarball | Pinned Node downloaded to `/tmp`, SHA-256 verified. Use for `cdk synth` / `cdk deploy` of a Python app. |

**Go.** `go=True` on any step adds Go to its runtime: a pinned release from go.dev, checked against a
SHA-256 committed in `GO_LINUX_SHA256` before it is unpacked, for the step's own architecture. The
Lambda images have no Go, so without this a Go step needs EC2. `GOPATH` and `GOCACHE` are under
`/tmp`. If a `go.mod` asks for a newer Go, the go command fetches it and checks it against Go's
checksum database. Lambda allows 15 minutes and 10 GB of memory, and a build sees all of its
`memory_gb` as CPU, so start with 4 or more. The PR check of a `uses_assembly` gate also gets Go
when the assembly has it, because it builds the assembly itself.

## Deploying an application: stage vs `DeployStep`

* `application_stage=` deploys through a CDK Pipelines `Stage` (CloudFormation change sets).
  Fine for **new** stacks. **Do not** use it for a stack that is already live: wrapping it
  in a Stage changes the construct path embedded in Lambda permission and event-source
  mapping logical IDs, so CloudFormation replaces them on the first deploy.
* `deploy_step=` runs your own deploy command (`cdk deploy <stack>`) and keeps every
  logical ID. The step may only assume the CDK bootstrap roles.

Exactly one of the two is required.

## Watch a deploy, and undo it if it breaks (`soak`)

With a soak, a deploy is finished only after the application has stayed healthy for 10 minutes. If it
breaks before that, CloudFormation puts the stack back as it was, without anyone being asked:

```python
DeployStep(
    "site",
    stacks=["MySite"],
    ec2=Ec2(timeout_minutes=60),
    soak=Soak([HealthCheck("https://app.example.com/health", contains="ok")]),
)
```

* **What watches.** A function in the pipeline's stack asks each URL (at most four) once a minute.
  Three bad minutes in a row set off the alarm `<name>-site-check`, and so does a check that stops
  running. `alarms=["my-api-errors"]` adds metric alarms you already have, up to five in all.
* **What undoes.** The deploy passes the alarms to CloudFormation as
  [rollback triggers](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/using-cfn-rollback-triggers.html)
  (`cdk deploy --rollback-trigger-alarm-arns`). The approval stays as it is, and a rollback does not
  ask for another one.
* **What is not undone.** Data that was written or deleted, stacks that finished earlier in the same
  deploy, and post-deploy steps. A post-deploy step starts after the soak, so a frontend published
  that way is not watched.
* **Pick a URL no cache answers for.** CloudFront can keep serving a good copy of a broken page.
* **Already broken?** If an alarm is on when the deploy starts, the deploy goes ahead without a soak:
  there is nothing good to go back to, and it may be the repair. The build log says so. An alarm that
  does not exist or cannot be read stops the deploy.
* **It takes longer.** Each stack that changed waits its own `minutes`. Lambda compute stops after 15,
  so the step needs `ec2=`, with room for every stack (synth checks this). For 10 minutes that is
  about $0.02 of CodePipeline and $0.05 of CodeBuild (small, x86) per deploy, and the alarm costs
  $0.10 a month.
* **The alarm also emails** the pipeline's topic, whether or not a deploy is running. It can go off
  once when it is created, before the first checks have run.
* **To turn it off,** deploy once with `soak=Soak(minutes=0)` before removing it. CloudFormation
  remembers a stack's triggers and fails every later update when their alarm is gone.

A soak works with `stacks=[...]` and an `Assembly`, in the pipeline's own account and region.

## Report which deploys would not need you (`release_report`)

With a soak in place, some deploys could go out without a person. `release_report=True` says which,
and changes nothing: every deploy still waits for its approval.

```python
DeployStep(
    "app",
    stacks=["AppStack"],
    soak=Soak([HealthCheck("https://app.example.com/health", contains="ok")]),
    release_report=True,
)
```

A new step, `Judge-release`, runs before the approval. It compares the templates about to be deployed
with the live ones, and its answer is shown with the approval. The commit gets the status
`specter/release-gate`, which is always green:

* **`Would release: ...`** when all three are true:
  1. The only changes in AWS are site files (`BucketDeployment`) and function code. A rollback undoes
     both completely.
  2. The soak's alarm exists and is not on, so a rollback would work.
  3. A person merged every pull request since the last deploy.
* **`Would ask: ...`** and the reason, for everything else and for anything it cannot read. New,
  changed or removed resources, permissions, and the code of functions named after sign-in or access
  always ask.

What it cannot see:

* It sees that function code changed, not what the code does.
* "A person" is what GitHub says about the account that merged. A tool that merges with a person's
  account counts as that person.
* A commit pushed to the branch without a pull request is noticed only when it is the last one.

It needs a soak and plain stack names, and `assert_standard_contract` checks that the step can only read.

## Presets: the shared CDK review checks as gates

`python_cdk_gates()` reproduces `Specter099/.github`'s `cdk-review.yml` for a repo that leaves
GitHub Actions: **ruff, bandit, unit tests, pip-audit, `cdk synth` and IAM Access Analyzer**, with
the same tool versions.

```python
from specter_pipeline.presets import python_cdk_gates
GATES = python_cdk_gates(env={"JSII_SILENCE_WARNING_UNTESTED_NODE_VERSION": "1"})
```

* The Access Analyzer gate fetches the shared script at a pinned commit and verifies a committed
  SHA-256 before running it. It has its own IAM (`access-analyzer:CheckNoPublicAccess`; the AWS
  reference lists no resource types, so `*` is required) and therefore **does not run on pull
  requests** by default: that path executes the PR head's code. With
  `python_cdk_gates(access_analyzer_on_pull_requests=True)` it does, so a resource that would be
  public fails the pull request, not the pipeline after the merge. The PR check's role then holds
  that one action, which judges the policy text it is sent and reads nothing in the account.
  `pull_request=True` on a gate with any other permission is refused (`gate.PR_SAFE_ACTIONS`).
* Not reproduced: CDK Nag (informational in the shared workflow), the PR diff comment (needs a
  GitHub write token; PR checks report a commit status per gate instead), CI log shipping
  (CodeBuild already writes every build to CloudWatch Logs).

## Terraform: static checks on every pull request

Step 2 of the Terraform pipeline. A Terraform repo's pipeline is still defined in CDK; these gates
check its root modules without AWS access, so they run on pull requests too.

```python
from specter_pipeline.presets import terraform_gates
GATES = terraform_gates(roots=["infra"])   # tf-fmt, tf-validate, tf-checkov
```

* `Runtime.TERRAFORM` is the Python image plus Terraform 1.17.2. The binary is downloaded from
  releases.hashicorp.com and checked against a committed SHA-256. That hash was copied from the
  release's `SHA256SUMS` after verifying the file's signature with HashiCorp's release key
  (C874 011F 0AB4 0511 0D02 1055 3436 5D94 72D7 468F). An unknown version is refused.
  `StandardPipeline(terraform_version=...)` picks among committed versions.
* `tf-fmt` runs `fmt -check -recursive`.
* `tf-validate` runs `init -backend=false -lockfile=readonly` and then `validate`, so it never reads
  state. The root must commit `.terraform.lock.hcl` (an empty file if it has no providers), and
  every provider in it must list hashes: `init` would otherwise install an unhashed provider as
  "unauthenticated". The lock file must keep the layout `terraform init` writes: unindented
  `provider "host[:port]/namespace/name" {` blocks, a `hashes = [` list with at least one entry,
  no comments inside a provider block and no other syntax. Regenerate it with `terraform providers lock` rather than
  editing it by hand; anything else is refused, so a comment cannot hide a missing hash. A committed `terraform.d/` or `.terraform/` is refused, because it could supply
  provider binaries.
* `tf-checkov` runs pinned Checkov with its built-in policies, `--skip-download` (no platform calls)
  and `--hard-fail-on 'CKV*'`. A `.checkov.yaml` or `.checkov.yml` in the root, the working
  directory or `$HOME` is refused, because such a file can switch the gate off. A missing root, a
  file Checkov cannot parse, or a `*.tf.json` file anywhere in the repository, symlinked
  directories included (Checkov 3.4.4 skips JSON configuration), fails the gate. Inline `#checkov:skip=` comments still work and show
  in the diff.
* TFLint is opt-in (`tflint=(version, sha256)`), because its releases are on GitHub and no hash has
  been verified for this package yet. It runs without `--init`, so only its bundled Terraform rules
  run; plugins named by the repo's `.tflint.hcl` would otherwise be downloaded unpinned. Trivy is
  not included: for Terraform it overlaps Checkov.
* What these gates can and cannot do. Their roles hold only what every PR check holds: its own logs,
  and the GitHub connection token used for the checkout. They never read Terraform state. But
  `tf-validate` and `tf-lint` execute provider plugins, and those come from the PR. A PR that
  changes providers has to change the lock file, so the change shows in its diff, but its plugins
  still run in the check. Keep the repo private, or require approval for PRs from forks (the
  default). Plan and apply, with state and credentials, come in step 3, on EC2 compute.

## Terraform: plan once, apply exactly that plan

Step 3. The pipeline is still CDK; the infrastructure is a Terraform root module.

```python
from specter_pipeline import StandardPipeline, TerraformRoot
from specter_pipeline.presets import terraform_gates

ROOT = TerraformRoot(
    "infra",
    plan_policy_statements=[...],    # what refresh and plan read
    apply_policy_statements=[...],   # what apply creates and changes
)
StandardPipeline(..., gates=terraform_gates(roots=["infra"]), terraform=ROOT,
                 synth_commands=['cdk -a "python3 pipeline_app.py" synth'])
```

```
Gates:  Plan-main (EC2)  ->  Gate-tf-plan-check-main      + the static gates, in parallel
Deploy: Approve -> Deploy-main (EC2: terraform apply tfplan) -> post-deploy steps
```

* The construct creates the state bucket: `{repo}-tfstate-{account}-{region}-an`, versioned,
  encrypted, retained, with state never expired. Each root gets its own key and lock file
  (`<name>/terraform.tfstate`), using Terraform's own S3 lock file (no DynamoDB). The root declares
  a partial backend, and the construct supplies the rest at `init`:

  ```hcl
  terraform {
    backend "s3" {}
  }
  ```

  Plan and Deploy both stop if `init` did not end up on that backend. A root without the block
  would otherwise use local state on the build machine and create everything again on every run.
  The check covers the backend type, bucket, key and workspace prefix. Other settings in the
  root's backend block, such as a custom endpoint, `assume_role` or a profile, are code on main
  and are not second-guessed.
* `Plan-<name>` runs `plan -out=tfplan` and saves `show -json` and a text rendering. It can read
  state and hold the lock, but not write or delete state. The saved plan and its JSON go to the
  construct's plan bucket, `{repo}-tfplan-{account}-{region}-an`, under `<name>/<sha256>/`; its
  output artifact is the checkout plus the text rendering only (see "Secrets in the plan").
* `Gate-tf-plan-check-<name>` fetches the plan JSON by the hash Plan exported and reads only that,
  with no access to the state bucket. It fails on
  any delete or replace that `allow_destroy` does not permit, prints `forget` entries (from `removed`
  blocks) prominently, and runs Checkov's plan checks hardened as in the static gate. Reviewed
  inline `#checkov:skip=` comments apply here too: the checkout travels with the plan, and Checkov
  reads them from it (`--repo-root-for-plan-enrichment`).

  To let an intended delete through, list its exact address, as the failed check printed it:

  ```python
  TerraformRoot("infra", allow_destroy=['module.repos["old"].github_actions_variable.this["X"]'])
  ```

  Every other delete is still refused, and the listed ones still wait for the approval. Take the
  addresses out once they are applied. `allow_destroy=True` permits any delete in every later run.
* `Deploy-<name>` belongs to the construct. Its only input is the plan artifact. It fetches the
  saved plan by the approved hash, re-initialises against the committed lock file and runs exactly
  `terraform apply tfplan`. Only this role can write state.
* **The approval shows the plan.** `Plan-<name>` exports the saved plan's SHA-256 and a one-line
  summary, counted as Terraform's own `Plan:` line counts (a replace is one add and one destroy).
  The approval message, and so the approval email and the console, lists one line per root before
  the commit:

  ```
  infra: 3 to add, 1 to change, 0 to destroy (plan 1a2b3c4d5e6f)
  Specter099/my-repo commit 0c4f...
  ```

  `Deploy-<name>` receives Plan's hash through CodePipeline's variables, not through the artifact
  bucket, and refuses to apply a `tfplan` whose SHA-256 differs. So what is applied is the plan
  this execution made and the approver was shown, even if the artifact object were rewritten in
  between. With `require_approval=False` the hash check still runs.
* Plan and apply run on EC2 (`plan_ec2`, `apply_ec2`; defaults are small with 60 and 120 minutes),
  so a long apply is not killed half-way. `plan_ec2=None` runs the root's Plan and drift check on
  Lambda compute, billed by the second. Use it only when the plan always ends well inside 15
  minutes: Lambda kills it there, and a killed plan leaves its state lock behind (clear it with
  `terraform force-unlock`). It stays on x86 whatever `arch` is, so the plan is made on the same
  platform that applies it. The apply always stays on EC2.
* `TerraformRoot.env` and `secrets` may not set variables that redirect Terraform, the AWS SDK or
  CodeBuild: `TF_CLI_ARGS*`, `TF_WORKSPACE`, `TF_DATA_DIR`, `TF_CLI_CONFIG_FILE` and similar,
  `TF_LOG*` (debug logs can print secrets), `AWS_*` other than the retry settings
  (`AWS_MAX_ATTEMPTS`, `AWS_RETRY_MODE`), `CODEBUILD_*`, `PATH`, `HOME` and `CI`. The backend's
  region is the stack's; a provider that needs another region sets it in its own block.
* `assert_standard_contract(..., terraform=ROOT)` checks all of this, via `assert_applies_plan` and
  `assert_state_bucket`: exact command lists, environment variables, artifact wiring, that Deploy's
  only action-level variable is its own Plan's hash and that the approval shows each Plan's
  summary, and IAM with wildcards taken into account.
  * The Plan, plan-check and Deploy roles are read strictly: no managed policies, no `NotAction`.
  * Every other role, user and group, and any policy attached to a principal outside the
    template, is read leniently. That covers inline and managed policies of the template,
    `RolePolicy`/`UserPolicy`/`GroupPolicy`, `NotAction`/`NotResource`, explicit denies, and
    `Fn::Sub`/`Fn::Join`/parameter defaults. A construction it cannot read (an `Fn::If`, an unknown
    intrinsic, a parameter without a default or read from SSM) counts as reaching the state, and
    never as a Deny or `NotResource` that excludes it. So a grant on
    `Bucket.from_bucket_arn(CfnParameter)` with no default fails the contract: give the parameter
    a default, or keep such grants out of the pipeline stack.
  * Only the Deploy role may write the state or change the bucket (policy, versioning,
    lifecycle, public access, encryption, deletion).
  * **Not covered:** managed policies attached by a literal ARN (AWS-managed ones such as
    `AdministratorAccess`, or another stack's) cannot be read from the template, and principals
    in other stacks or accounts are not visible. Keep those off the state bucket in your account.

**Operating notes.**
* **Secrets in the plan:** the saved plan and `tfplan.json` contain the prior state and any
  sensitive values in clear text (a data source that reads a secret, a provider secret written
  into a resource). So they never go into the pipeline's artifact bucket, which every step can
  read. Plan writes them to the plan bucket (private, SSE-S3, retained, TLS only) under
  `<name>/<sha256>/`; only that root's plan check and Deploy may read them, each by the hash Plan
  exported through CodePipeline, which must be exactly 64 hex characters before it becomes part of
  a key. Saved plans expire a day after two approval waits (`approval_timeout`, default 48
  hours, so 5 days): a run can wait behind another run's approval before its own. The artifact keeps `tfplan.txt`, Terraform's redacted rendering.
  The contract (`assert_plan_bucket`, `assert_applies_plan`) checks all of this, and that no other
  role in the template can read, write, delete or reconfigure saved plans. As before, keep secrets
  out of Terraform variables where you can.
* **Stale plans:** a plan is applied only against the state it was made from. If another run
  changes the state first (two releases close together), the later apply fails with "Saved plan
  is stale"; release again to plan afresh. Retrying the stage re-applies the same stale plan.
  A plan that changes nothing (every resource and output change a no-op, and nothing imported or
  moved by a `moved` block) is not applied at all:
  Deploy logs that and succeeds, leaving the state as it is. Applying it would only rewrite the
  state, so two runs queued behind one approval would otherwise always fail the second one.
* **Failed state writes:** if apply fails after creating resources but before writing state,
  Terraform saves `errored.tfstate`, and the Deploy step pushes it to the backend before failing.
* **A stuck lock:** a cancelled Plan or Deploy can leave `<name>/terraform.tfstate.tflock`. Clear it
  with `terraform force-unlock <id>` from a machine with the deploy role, or delete the lock object
  once you are sure no run is in progress.
* **Renaming a root starts it on empty state:** the key is `<name>/terraform.tfstate`. Move the
  state object first.
* Not yet proven on a real account: the state bucket permissions, including the very first run with
  no state, and EC2 compute itself. Test both once with `deploy_enabled=False`.

## Terraform: several roots, and credentials for other providers

Step 4. `terraform=` also takes a list:

```python
GH = "arn:aws:secretsmanager:us-east-1:111122223333:secret:github-token-AbC123"
ROOTS = [
    TerraformRoot("network", name="network", plan_policy_statements=[...], apply_policy_statements=[...]),
    TerraformRoot("github", name="github", secrets={"GITHUB_TOKEN": GH}),
]
StandardPipeline(..., gates=terraform_gates(roots=["network", "github"]), terraform=ROOTS)
```

* Every root plans and is checked in the Gates stage. Then one approval covers all of them, and the
  applies run one at a time, in the order given. Each root has its own state key and lock in the
  repo's one state bucket, and its own Plan and Deploy roles.
* **Scope each root's S3 access.** A root's state and lock may be read only by its own Plan,
  Deploy and drift check. So with several roots, a broad grant such as `s3:Get*` on `*` in one
  root's `plan_policy_statements` fails the contract: it could read the other roots' state.
  Name the buckets Terraform manages instead.
* **Roots must be independent.** All plans are made before any apply. A root that reads another
  root's outputs (`terraform_remote_state`) would be planned against the outputs from before this
  release's applies, and Terraform would not flag it. Put dependent roots in separate pipelines,
  or release them in two steps.
* `secrets` maps environment variable names to Secrets Manager secret ARNs. Each ARN must be
  complete, with its random suffix; CodeBuild's `:json-key:version-stage:version-id` selectors are
  allowed. They go into the buildspec's `env.secrets-manager` of that root's Plan and Deploy only,
  and those two roles get `secretsmanager:GetSecretValue` on exactly those ARNs. (As CodeBuild
  project variables, CDK would add its own grant on `<arn>*`.) The static gates, the PR checks
  and the plan check never see a secret. Use it for providers such as GitHub (`GITHUB_TOKEN`) or
  Equinix (`METAL_AUTH_TOKEN`).
  * Check the ARN is copied whole. The construct cannot tell a real six-character suffix from a
    name that happens to end in a hyphen and six letters (`secret:github-tokens`), and IAM
    matches a grant on a suffix-less name against nothing.
  * `TF_VAR_*` names are refused: Terraform writes input variable values into the saved plan,
    which every pipeline step can read. Use the provider's own environment variable.
  * Several roots may share a secret; each one's Plan and Deploy may read it.
  * A secret encrypted with a customer-managed KMS key also needs `kms:Decrypt` on that key:
    add it to the root's `plan_policy_statements` and `apply_policy_statements`. The default
    `aws/secretsmanager` key needs nothing.
  * Names are upper-case, except Terraform's `TF_TOKEN_<host>` credentials (for example
    `TF_TOKEN_app_terraform_io`), which keep the lower-case host.
* The contract (`terraform=ROOTS`) checks each root as before, plus the apply order, that only a
  root's own Plan and Deploy can read its state or touch its lock, and that only the roots
  declaring a secret can read it, with no wider secret grant on those roles.

## Terraform: drift detection

Step 5. `StandardPipeline(..., terraform=ROOTS, drift_schedule="cron(17 6 * * ? *)")` adds one
CodeBuild project per root, started by an EventBridge schedule:

* It checks out the pipeline's branch through the shared GitHub connection, with no webhook, and
  initialises against the state bucket, with the same backend guard as Plan.
* It then runs `terraform plan -refresh-only -detailed-exitcode -lock=false`. Exit 2 means the real
  infrastructure differs from the state: the build fails and says so. `-lock=false` means a drift
  check never blocks a release.
* A build that fails or stops is published to the pipeline's notification topic, with the root,
  the build status and the build id. Drift (exit 2) and an error (exit 1, such as expired
  credentials) both fail the build: the log says which.
* Reports that are not drift:
  * The check plans the branch head, not the last applied commit. A merged change waiting at the
    approval that changes a root output also exits 2. One that only adds a `moved` block does not.
  * A check that runs while `Deploy-<root>` applies compares half-applied infrastructure with the
    state from before the apply. Schedule the check away from release times.
* Each root gets its own schedule rule (an EventBridge rule takes at most 5 targets) and its own
  failure rule, so the drift checks use two of the account's EventBridge rules per root.
* It runs on EC2 with the root's plan permissions, read-only access to its state object (no lock),
  and the root's provider secrets. It has no state write and no deploy rights.
* Like `Plan-<root>`, it runs the branch's code with those credentials before anyone approves a
  release. Unlike Plan it is a standalone project: anyone allowed `codebuild:StartBuild` on it can
  pass another source version or a buildspec override and run any code with its role. Grant
  `StartBuild` on the drift projects as you would grant the plan role itself.
* Pass `drift=True` to `assert_standard_contract` to check all of this, via `assert_drift_checks`.

## Terraform: an approval brief from Claude

Optional. With `approval_brief=True`, the approver gets a short reading of each plan next to the
plan's own summary line: what changes, what could break, what a revert would not undo, and how to
roll back.

```python
StandardPipeline(..., terraform=TerraformRoot("infra"), approval_brief=True)
```

* `Plan-<name>` writes `tfplan.digest.json` into its artifact (it does so in every Terraform
  pipeline, brief or not). The digest holds resource addresses, types, actions and the *names* of
  changed attributes, and a risk floor set by fixed rules: `high` for any delete, replace or
  forget, `medium` when access, network or key resources change or more than 20 resources do,
  otherwise `low`. It holds no attribute values and no state, so unlike the plan JSON it may sit
  in the artifact bucket.
* `Brief-<name>` (Gates stage, Lambda compute, beside the plan check) reads the digest, calls
  Claude on Amazon Bedrock through the Anthropic SDK (pinned), and exports `TF_PLAN_BRIEF` (one
  line of JSON for the approval console) and `TF_PLAN_BRIEF_LINE` (shown in the approval message
  and email, for example `main brief: HIGH risk. Replaces the site bucket`).
* It is advice, not a gate. No command in the step can fail the build. Without model access, on a
  refusal or on a malformed answer the brief says `unavailable` with the reason and still carries
  the digest's counts and risk floor.
* Claude may raise the risk above the floor and cannot lower it.
* The brief names the plan's hash and refuses a digest of any other plan; `Deploy-<name>` applies
  only the plan with that hash. What was briefed is what is applied.
* The step's role may call `bedrock:InvokeModel` on that one model (its inference profile in the
  pipeline's region, and the model behind it only through that profile). It cannot read the saved
  plan, the state or any secret, and it cannot approve.
* `brief_model` defaults to `us.anthropic.claude-opus-5-5`. The account needs access to the model
  in Amazon Bedrock. A plan with no changes makes no call. One brief is a few thousand tokens.
* Contract: pass `approval_brief=True` (and `brief_model` if you changed it) to
  `assert_standard_contract`. A `Brief-` step the contract was not told about fails it.

Not yet: CDK deploys (there is no saved plan to read), and a cost estimate.

## Contract tests: `specter_pipeline.testing`

Every consumer must prove the same things about its pipeline. Instead of copying a test file:

```python
from specter_pipeline import testing as contract

def test_pipeline(template):
    contract.assert_standard_contract(template, repo="Specter099/my-repo", gates=GATES,
                                      node_gates=["tests", "cdk-synth"])
```

Pass `assembly=`, `deploy_step=` and `post_deploy=` too, so that each step's expected runtime and
compute are known and its pinned toolchain is checked exactly. Pass `source_backup=` exactly as
the pipeline gets it: the Build stage must then back up the source (`assert_source_backup`), and
without it must be Synth alone. `post_deploy=` is required whenever
the pipeline has post-deploy steps: an undeclared `Post-*` step fails the contract instead of
skipping its checks.

It checks Lambda compute everywhere, the stage order, the gates, build-once (whenever the pipeline has an
assembly step or a gate reads the assembly), the deploy closed (or open),
approval strictly before deploy before post-deploy, no pipeline triggers, restart on update, the
account-regional artifact bucket, the PR-check filter and least-privilege roles, and Node on the
gates that need it. Each helper also exists on its own, and each is tested against a pipeline that
violates it. Add repo-specific checks next to it (for example: the deploy command equals the CI
workflow's, flag for flag and `-c` for `-c`).

## Safety defaults

* `deploy_enabled=False` writes `DisableInboundStageTransitions` into the pipeline
  template, so the first execution (which starts when the pipeline is created) cannot
  deploy. Enabling is a code change; it takes effect when you approve that pipeline update.
* Approval strictly precedes the deploy (explicit step dependencies; a test asserts the
  `RunOrder`).
* The artifact bucket is named `{repo}-pipeline-{account}-{region}-an`, encrypted,
  versioned, TLS-only, public access blocked, 30-day expiry.
* Pipeline failures publish to an SNS topic.

## Lambda compute limits to design around

No Docker, no root, writes only under `/tmp`, **15-minute hard limit**, no caching, no
custom timeouts, no VPC. (EC2 compute lifts the time limit; a Docker deploy is below.)

## EC2 compute for long steps

A step that can outlive 15 minutes opts into EC2 compute, one step at a time:

```python
from specter_pipeline import Ec2, Gate

Gate("tf-plan", ["terraform plan -out=tfplan"], ec2=Ec2(size="medium", timeout_minutes=90))
```

* Any step takes `ec2=`: `Gate`, `Assembly`, `DeployStep` (including the construct-only deploy
  action) and `PostDeployStep`. Everything else, including CDK Pipelines' own projects, stays on
  Lambda.
* Sizes are CodeBuild's: `small` (2 vCPU, 3 GB), `medium` (4, 7), `large` (8, 15), `xlarge`,
  `2xlarge`. `timeout_minutes` runs from 5 to 480 (CodePipeline's limit for a CodeBuild action) and
  defaults to 60. Choose it from the worst case: a timeout during an apply does the same damage as
  Lambda's limit. `memory_gb` is ignored on EC2; the size sets memory.
* The image is Amazon Linux 2023 standard 6.0 (`aws/codebuild/amazonlinux-x86_64-standard:6.0`),
  never privileged. The image's own Node and Python are not used. Node is the same pinned,
  hash-checked tarball as on Lambda, including for `Runtime.NODE` and the deploy action. The venv is
  built from `python3.12`, and the build stops if the image has none. So a step gets the same
  toolchain on both computes. What differs: EC2 builds run as root with `HOME=/root`, and AWS
  patches the image under the same tag.
* An EC2 gate's PR check runs on EC2 too. The PR check of a `uses_assembly` gate synthesizes first,
  so when the assembly step is on EC2 it gets the larger of the two sizes and both timeouts added
  together (at most 480). A Lambda side counts as its EC2 equal: at least its memory, and 15
  minutes. EC2 PR checks have no concurrency limit, because CodeBuild drops builds over a limit
  instead of queueing them, which would leave a PR without its status. They do run the PR's code
  as root for up to their timeout, so keep PR-facing EC2 gates' timeouts tight.
* `DeployStep(ec2=...)` applies to its `PreDeploy` action as well as the deploy action.
* Not yet: caching, VPC. The contract still refuses both. Docker: see below.
* The contract expects EC2 exactly where it is declared, and infers it from the steps. Gates with
  `ec2=` are inferred automatically. Pass `assembly=` and `deploy_step=` to
  `assert_standard_contract` and their EC2 steps are inferred too, including the PR checks of
  `uses_assembly` gates. Name anything else in `ec2_steps=[...]`. An undeclared EC2 project fails,
  and so does a declared name that matches more than one project.
* Python on EC2: the 6.0 image installs several Pythons through pyenv but activates only 3.14. EC2
  steps select 3.12 with `PYENV_VERSION="$PYTHON_312_VERSION"`, run it to prove it is 3.12, and stop
  with a clear message otherwise. This is from the image's published Dockerfile, not yet from a live
  build.

## Docker image assets (deploy only)

An app with Docker image assets (`DockerImageAsset`, `DockerImageFunction`, `ContainerImage.from_asset`)
needs Docker where `cdk deploy` builds and publishes them. Only the construct-only deploy action of a
build-once pipeline gets it:

```python
from specter_pipeline import Arch, Assembly, DeployStep, Ec2

assembly = Assembly(install=["pip install -r requirements.txt"])
deploy = DeployStep("app", stacks=["AppStack"],
                    ec2=Ec2("small", 45, arch=Arch.ARM64, docker=True))
```

* `docker=True` runs that action privileged (CodeBuild starts the Docker daemon). It holds the
  same things as any construct-only deploy: the checked assembly as its only input, `CI=true`, the
  CDK bootstrap roles, the pinned Node and CLI. It never runs on a pull request and runs only after
  the approval. Synthesis needs no Docker (an image asset is copied into the assembly, not built),
  so gates, the assembly step and PR checks stay on Lambda.
* `arch=Arch.ARM64` runs it on the Amazon Linux 2023 aarch64 standard 4.0 image
  (`aws/codebuild/amazonlinux-aarch64-standard:4.0`) with the pinned arm64 Node, so
  `Platform.LINUX_ARM64` images build natively instead of under QEMU.
* Anywhere else (a gate, the assembly, a post-deploy step, a Terraform root, a deploy step without
  an assembly) `StandardPipeline` refuses both. A `PreDeploy-<name>` action of a Docker deploy
  stays x86 and unprivileged.
* The contract infers it from `deploy_step=`: the deploy action must be privileged, on the
  declared image, and nothing else may be (`assert_lambda_compute(docker_steps=, arm_ec2_steps=)`).
* Base images are pulled by the Dockerfile as written. Docker Hub limits anonymous pulls per IP,
  and CodeBuild shares IPs, so prefer `public.ecr.aws/docker/library/...` base images.

## Build logs

Every CodeBuild project of a pipeline, CDK Pipelines' own and the PR checks included, logs to a
CloudWatch log group that keeps 90 days: `/aws/codebuild/<repo>-pipeline/<Stage>/<Step>` for a
pipeline step and `/aws/codebuild/<project>/builds` for the others. Deleting the pipeline's stack
deletes them.

A pipeline built before this logged to `/aws/codebuild/<project>`, which CodeBuild creates and
nothing expires. Those groups stay, with their old logs, until you set a retention on them. This
sets 90 days on every group under `/aws/codebuild/` that has none, in one region:

```bash
R=us-east-1; aws logs describe-log-groups --region "$R" --log-group-name-prefix /aws/codebuild/ \
  --query 'logGroups[?!retentionInDays].[logGroupName]' --output text | grep '^/' | while read -r g; do
  aws logs put-retention-policy --region "$R" --log-group-name "$g" --retention-in-days 90 && echo "90 days: $g"; done
```

## Results on GitHub: commit statuses

Every pipeline run and PR check is posted back to the commit it ran on, so anyone who can read the
repo (a person, a bot, an agent with no AWS access) can tell whether a deploy worked, as they could
with GitHub Actions:

| Context | What it reports |
| --- | --- |
| `specter/pipeline` | the whole execution: pending, then success (every stage, so the deploy and post-deploy steps, succeeded), failure or error |
| `specter/pipeline/<Stage>` | each stage: Source, Build, UpdatePipeline, Assets, Gates, Deploy. The deploy stage says "Waiting for approval" while it waits, and UpdatePipeline "Waiting for approval to update the pipeline", or "Skipped" when the commit does not change it |
| `specter/release-gate` | with `release_report`: whether this deploy would have needed you; only a report |
| `specter/<gate>` | each PR check. CodeBuild's own `AWS CodeBuild <region> (<project>)` status also shows on webhook-triggered builds: AWS posts it even with `reportBuildStatus` off, which the construct sets. Require the `specter/` one; with `commit_statuses=False` CodeBuild's is the only one |

The deploy of a merged pull request also reports to that PR, as statuses of its last commit, so that
a person or a Claude session watching the PR hears of it without AWS access or polling:

| Context | What it reports |
| --- | --- |
| `specter/merged/approval` | "Waiting for approval", then approved, or why that never came |
| `specter/merged/deploy` | how the run ended: deployed, failed (with the reason), rejected or superseded |

Every status ends in success, failure or error. A run that is superseded by a newer one, stopped,
cancelled, or rejected or expired at approval resolves whatever it left pending; a late event cannot
turn a result back into pending (only a retry can).

One commit can have more than one run: a pipeline that updates itself starts again on the same
commit, and both runs can go on. A run that ends without succeeding does not hide another that is
still going. Once one run has deployed the commit, that success stays: a second run that waits for
approval, is rejected, is superseded or fails a gate changes nothing that is live, so it changes no
status either. Only a run that had started deploying replaces the success, if it then fails or is
stopped. So redeploying a commit by hand shows no pending on GitHub; follow it in the pipeline
console. Each description ends with `[run <id>]`, the first 8 characters of the
execution or build id. Statuses link to `console_url` (for example your pipeline console,
`https://<host>/#pipeline/<name>`) or, without it, to the execution in the AWS console.

Read them with:

```bash
gh api repos/OWNER/REPO/commits/SHA/status --jq '.state, (.statuses[] | [.context, .state, .description] | @tsv)'
```

**Set-up, once per account.** The function posts as a GitHub App of your own, with only "Commit
statuses: write" and "Pull requests: read". Its private key is imported into a KMS signing key
(alias `alias/specter-pipeline-github-status`, `status_app_key=` to change it, tagged
`GitHubAppId=<id>`): the function asks KMS to sign a 9-minute JWT, swaps it for an installation
token limited to that one repo and those two permissions, and keeps the token for 50 minutes.
Nobody can read the key back out of KMS, and there is no long-lived token anywhere.

One script does all of it: creates the app from a manifest (you click "Create" on GitHub), imports
its key into KMS without writing it to disk, and opens the page to install the app on your repos:

```bash
cd /tmp && curl -fsSLO https://raw.githubusercontent.com/Specter099/cdk-pipeline-construct/main/scripts/create_status_app.py && python3 create_status_app.py --owner <github-owner> --region <region>
```

Until the key exists, or while the app is not installed on a repo, the function logs an error per
event and posts nothing; the pipeline is unaffected. Its own app is needed because CodePipeline has
no GitHub reporting, CodeBuild's covers only webhook builds (and posts its result under its default
name, not a custom one), and the CodeConnections app's token cannot be obtained by a Lambda function
(GetConnectionToken is an IAM permission, not an API). The KMS key costs $1 a month.
`commit_statuses=False` leaves the reporter out.

**When GitHub does not answer.** An expired token is renewed and the request sent again. On a rate
limit or a server error the function fails and Lambda runs it again after one and two more minutes.
An event that still fails is kept for 14 days in a dead-letter queue (`DeadLetters`), and an alarm
on that queue sends an email. The email function uses the same queue. Each
message holds the event (`requestPayload`), the function (`requestContext.functionArn`) and the
error (`responsePayload`); invoke that function with that event to post the result after all. The
alarm costs $0.10 a month.

**One alarm for every pipeline.** By default a pipeline makes no queue or alarm of its own and sends
its failed events to the account's queue, `specter-pipeline-dead-letters`. The message names the
function, and so the pipeline. The queue must exist first, once per account and region (without it a
pipeline fails to deploy or drops its failed events). Deploy the shared stack, unless another stack in
the account already makes that queue:

```bash
cdk -a "python3 shared_alarm/app.py" deploy -c notification_emails=<address>
```

Then confirm the subscription email. The alarm email comes from the shared topic, not the pipeline's.
In an account without the shared queue, or for an alarm on the pipeline's own topic, set
`shared_dead_letters=False`.

**Moving from 0.17 or older.** The update deletes the pipeline's own queue, with any events still in
it, and its alarm. Look in the queue before you approve the update.

## Approvals and notifications

* The pipeline's notification topic receives failed executions and, when `require_approval` is on,
  "manual approval needed", as plain-text emails (`readable_emails`, on by default). Each one says
  which pipeline and stage, what happened (the failed action and its error, or the Terraform plan
  summaries for an approval), the commit SHA and message with a link to it, when in
  `email_time_zone` (default `America/New_York`), when an approval expires, and a link to
  `console_url` (or the run in the AWS console):

  ```text
  Subject: [demo-pipeline] FAILED at Gates: 1a2b3c4 Fix the login redirect

  demo-pipeline failed in the Gates stage.

  Pipeline: demo-pipeline
  Stage:    Gates
  Result:   FAILED
  Why:      unit failed: Build terminated with state: FAILED
  Commit:   1a2b3c4  Fix the login redirect
            https://github.com/OWNER/demo/commit/1a2b3c4...
  When:     Fri Dec 4, 2026 9:46 AM EST
  Run:      11111111

  Details: https://<console>/#pipeline/demo-pipeline
  ```

  A small function (`PipelineEmails`, `specter_pipeline/pipeline_email/notify.py`) writes them from
  the CodePipeline events and publishes them to the topic, so existing subscriptions keep working.
  `readable_emails=False` brings back the CodeStar notification rule, whose emails are raw JSON but
  which AWS Chatbot can read.
* The approval carries the commit ID and message, and its review link opens that commit on GitHub.
  Check them before approving: an older execution can be waiting ahead of a newer one.
* A gate can tell the approver what the deploy will change, as a Terraform plan does: with
  `Gate("plan", [...], approval_summary_file="plan-summary.txt")` the first line of that file (cut
  to 300 characters) is shown in the approval, its email and the console. The pipeline fails if the
  gate did not write it.
* An unanswered approval expires after 48 hours, which fails the execution. Change it with
  `approval_timeout=cdk.Duration.hours(...)` (5 to 86400 minutes). The pipeline's files are kept for
  30 days, or for two such waits plus a day if that is longer.
* `notification_emails` subscribes addresses to the pipeline's own topic. Without it, and with no
  other subscription in the stack, synth warns that alerts reach nobody. To share one topic across
  pipelines, pass `notification_topic=` instead. For an imported topic (`Topic.from_topic_arn`) CDK
  cannot edit the policy, so it must already allow `cloudwatch.amazonaws.com` (the dead-letter
  alarm), with `drift_schedule` also `events.amazonaws.com`, and with `readable_emails=False` also
  `codestar-notifications.amazonaws.com`, to `sns:Publish`.
* Opening a closed deploy stage releases whatever is parked in front of it, which may be an old
  commit. Before turning `deploy_enabled` on, stop that execution.

## A role for Claude sessions: read pipelines, never approve

A Claude session that debugs a pipeline needs its state, its build logs and the events of the
stacks it deploys. It should not be able to approve a deploy, and "it was told not to" is not a
control. `tools_app.py` deploys one IAM role per account that puts the rule into IAM, where
CloudTrail records every call under the role's name:

```bash
cdk -a "python3 tools_app.py" deploy            # stack ClaudePipelineTools, role claude-pipeline-tools
```

| The role can | How |
| --- | --- |
| Read pipelines | definitions, state, executions, action executions (with their output variables) and tags |
| Read builds and logs | CodeBuild builds and projects, and log groups under `/aws/codebuild/` only |
| Read stacks | CloudFormation status, events and resources (not templates) |

Everything else is refused by an explicit Deny on every action that is not on that list, so
attaching a broader policy to the role later does not widen it, and the same policy is the role's
permissions boundary. `codepipeline:PutApprovalResult` is also denied by name, together with starts,
retry, rollback, stage transitions, condition overrides, pipeline updates and pipeline tagging.
Runs start by merging to `main`. The role cannot start one, because a start can name any commit, and
that commit's code runs in Synth and the gates before any approval.
The role cannot read secrets, parameters, S3 objects (saved plans,
state) or any other log group.

Use it through an AWS profile that assumes it:

```ini
[profile claude-pipelines]
role_arn = arn:aws:iam::<account>:role/claude-pipeline-tools
source_profile = <your own profile>
region = us-east-1
```

By default the account itself is trusted, so any of its users or roles that may call
`sts:AssumeRole` can use the role. Narrow that with `-c trusted=<arn>[,<arn>]`. Sessions last one
hour. `PipelineToolsRole` is the same thing as a construct, for a stack of your own.

## This repo's own CI

`ci_app.py` deploys the library's own `PullRequestChecks` for this repo, with a
`CommitStatusReporter`. Every PR gets four commit statuses, `specter/<check>` (with the GitHub
App set up) and CodeBuild's own:
* `lint`: ruff over the whole repo;
* `tests`: pytest, on Python+Node because the tests import `aws_cdk`, on 10 GB Lambda compute:
  the suite is about five minutes of CPU, spread over one worker per vCPU, against a limit of 15;
* `dependency-audit`: pinned pip-audit, after upgrading the venv's own pip;
* `ec2-smoke`: on EC2, the live check that the Amazon Linux 2023 standard 6.0 image gives Python
  3.12 (selected through pyenv) and the pinned Node 22.

The checks install from `requirements-dev.txt` with the exact versions in `constraints-dev.txt`,
so a new CDK release cannot turn unrelated PRs red; raise them in a PR of their own.

Nothing is deployed by the checks, and their roles hold only logs and the connection token.
* `lint`, `tests` and `dependency-audit` run the PR's code (its requirements, its package build,
  its tests) with that token, which reaches every repository the GitHub connection's app is
  installed on. PRs from forks wait for a maintainer's approval comment: before approving, read
  the PR's changes to `requirements-dev.txt`, `constraints-dev.txt`, `pyproject.toml` and the
  tests. A connection whose app is installed on this repository only would narrow the token.
* The checks are deployed from `main`. A PR that changes `ci/ci_stack.py` is still checked by the
  deployed projects until someone redeploys after the merge.

The same stack backs up this repo's Git history every day (it has no pipeline to do it): the
bundle goes to `pipeline-history/Specter099/cdk-pipeline-construct/` in the shared backup bucket.
It reports a failed backup to `alarm_topic_arn` (below); synth warns without one.

Deploy it once, into a CDK-bootstrapped account (the commit-status function is an asset, so the
stack needs the bootstrap bucket as well as the bootstrap roles):

```bash
cdk -a "python3 ci_app.py" deploy -c connection_arn=<the SpecterGitHubConnection ARN>
```

Add `-c alarm_topic_arn=<SNS topic ARN>` to be told when a result could not be posted or the
history backup failed. The topic must let `cloudwatch.amazonaws.com` and `events.amazonaws.com`
publish; without one the alarm only shows in CloudWatch.

## Moving a repo onto the pipeline (and retiring its GitHub Actions)

[`docs/migrating-a-repo.md`](docs/migrating-a-repo.md) is the checklist, in order: add the
pipeline with the deploy closed, prove its PR checks, move the required checks to `specter/*`,
delete the Actions CI, then hand deploys over in two PRs (open the deploy stage, then delete the
Actions deploy once the pipeline has deployed once). A migration is not finished while Actions
still runs next to the pipeline.

## Releases, and how consumer repos pick them up

Consumers pin the construct by commit SHA in `requirements-pipeline.txt`, so nothing changes in
them until that pin moves. Releases make moving it routine:

1. **Release.** Bump `version` in `pyproject.toml` in a PR. When it merges,
   `.github/workflows/release.yml` tags the merge commit `v<version>` and publishes a GitHub
   release with generated notes. A merge that keeps the version releases nothing.
2. **Pick it up.** The updater (`updater/`, stack `PipelinePinUpdater`, one per account) runs in
   CodeBuild every day and sends releases on the 1st and the 15th (and the two days after each, in
   case a run fails), so several releases reach a repo as one PR: each PR costs the repo its checks,
   a pipeline run and an approval. A release with `[urgent]` in its title or notes goes out the
   same day; a PR title carrying `[urgent]` is enough, because the generated notes quote it. For
   every repo that a pipeline in the account builds from, if the pin is
   older than the latest release it opens a PR that moves `requirements-pipeline.txt` to the
   release's commit SHA with the tag in a comment (`...git@<sha>  # v0.6.0`), and closes its own PRs
   for earlier releases. The PR runs the repo's checks like any other; closing it skips that
   release. Nothing needs setting up in the repo. A release that changes nothing under
   `specter_pipeline/` since a repo's pin (and in `pyproject.toml` only the version) opens no PR
   there: it cannot change that repo's pipeline.

Deploy the updater once, and again after a change to `updater/`:

```bash
cdk -a "python3 updater/app.py" deploy -c connection_arn=<the SpecterGitHubConnection ARN> -c notification_emails=<address>
```

A run that could not update some repo fails and is emailed to `notification_emails`. To send the
latest release now, whatever the day (use `name=DRY_RUN,value=true` instead to only list what it
would do):

```bash
aws codebuild start-build --project-name specter-pipeline-updater --environment-variables-override name=ROLLOUT_DAYS,value=any
```

`PipelinePinUpdaterStack(rollout_days=[...])` changes the days, and `schedule=` the daily time.

It writes to GitHub with the shared connection's own token, which CodeBuild gives a build through
`git-credential-helper`. See `updater/stack.py` for what that token reaches and why the build never
runs code from its checkout.

## Development

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt -c constraints-dev.txt
ruff check .
JSII_RUNTIME_PACKAGE_CACHE_ROOT=$TMPDIR/jsii-cache pytest -q   # env var only needed in a sandbox
```

`GitHubConnectionStack` creates the shared connection (retained). A new connection starts
`PENDING` and must be authorized once in the AWS console.
