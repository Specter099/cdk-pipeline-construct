# Moving a repo onto the pipeline

A repo is migrated when the pipeline is its **only** CI and CD: its PR checks are the `specter/*`
statuses, branch protection requires those, and no GitHub Actions workflow tests, synthesizes or
deploys it. Until then every change pays for the same checks twice and shows two sets of results.

Work through the steps in order. Each one is a PR (or a setting) that can be reverted on its own,
and nothing reaches production before step 6, which a person approves.

| # | Step | Done when |
| --- | --- | --- |
| 1 | Add the pipeline, deploy closed | the pipeline stack is deployed and runs on `main` |
| 2 | Prove the PR checks | a PR shows every `specter/<gate>` status, and they agree with Actions |
| 3 | Require `specter/*` | branch protection lists the `specter/<gate>` contexts, not the Actions jobs |
| 4 | Delete the Actions CI | no workflow runs tests, lint or synth on PRs or pushes |
| 5 | Open the deploy stage | `specter:deploy_enabled` is true; Actions deploy skips itself |
| 6 | First pipeline deploy | a person approves it and `specter/pipeline` is success |
| 7 | Delete the Actions deploy | no workflow holds AWS credentials or deploys |
| 8 | Clean up | the OIDC role and Actions secrets the old path used are gone |

## 1. Add the pipeline, deploy closed

- `pipeline_stack.py` with `StandardPipeline(..., deploy_enabled=_flag(context "specter:deploy_enabled"))`,
  gates that match the repo's existing Actions checks one for one, and
  `tests/pipeline/test_pipeline_stack.py` calling `specter_pipeline.testing.assert_standard_contract`.
- Pin the construct by commit SHA in `requirements-pipeline.txt` and copy
  [`consumer/specter-pipeline-update.yml`](../consumer/specter-pipeline-update.yml) to
  `.github/workflows/` (and turn on *Actions > General > Allow GitHub Actions to create and approve
  pull requests*).
- `cdk.json`: `"specter:deploy_enabled": false`. Actions keeps deploying.
- A person deploys the pipeline stack once (`cdk deploy -a "python3 pipeline_app.py"` with the
  account's profile). After that it updates itself from `main`.
- The commit-status GitHub App must be installed on the repo (see *Results on GitHub* in the
  README), or no `specter/*` status appears anywhere.

## 2. Prove the PR checks

Open any PR. Every gate must post `specter/<gate>` and end green, next to the Actions jobs it
replaces. Check with:

```bash
gh api repos/OWNER/REPO/commits/SHA/status --jq '.statuses[] | [.context, .state] | @tsv'
```

If a gate disagrees with its Actions job, fix the gate now: after step 4 nothing else checks.

## 3. Require `specter/*`

Change the required status checks before deleting the workflows: a PR that deletes a required
workflow can never get that check, so it cannot merge.

- Repos managed by `github-as-code`: edit `status_checks` (bash engine) or the ruleset's required
  checks (Terraform engine) in `repos/<name>.yaml` to the `specter/<gate>` names, and apply it
  (`make repo-update REPO=<name>`, or the github-as-code pipeline for Terraform-managed repos).
- Otherwise: *Settings > Branches* (or *Rules*), replace the Actions job names with the
  `specter/<gate>` contexts. Leave the app as "any source"; the statuses come from your
  commit-status app, not GitHub Actions.

Don't require `specter/pipeline`: it reports pushes to `main`, never PRs.

## 4. Delete the Actions CI

One PR deletes every workflow that runs on `pull_request` or on pushes to branches and only
repeats a gate (tests, lint, synth, security scans the presets already run). Keep workflows the
pipeline does not replace, and say why in the PR, for example:

- `specter-pipeline-update.yml` (picks up construct releases);
- a plan or diff that is posted as a PR comment (the pipeline's PR checks are static, so that
  comment can be the only preview of a change; github-as-code keeps `terraform-personal.yml` for
  this);
- scheduled jobs unrelated to CI (backups).

Also delete tests in the repo that pin the deleted workflows' contents, and `dependabot.yml`
entries for `github-actions` if no workflow with third-party actions is left.

## 5. Open the deploy stage

A PR that sets `"specter:deploy_enabled": true` in `cdk.json`. The Actions deploy workflow must read
the same flag and skip itself when it is true, so the two can never both deploy (copy the
`owner` job from an already-migrated repo). Before merging, stop any pipeline execution that is
still waiting at the approval for an older commit, so the first deploy is of this commit.

## 6. First pipeline deploy (a person)

After step 5 merges, the run for that commit stops at the approval action. A person reviews the
diff in the approval brief or console, approves it, and then checks the site or service. Claude
sessions never approve. `specter/pipeline` turns success when every stage, post-deploy included,
has passed.

## 7. Delete the Actions deploy

Only after step 6 succeeded: a PR deletes the deploy workflow, any OIDC verification workflow,
and scripts or docs that describe the Actions path. Add a test that no workflow deploys or holds
AWS credentials, so the old path cannot creep back.

Rollback until step 7: revert the step 5 PR and Actions deploys again. After step 7, revert both.

## 8. Clean up (a person)

Delete what only the old path used: the repo's GitHub OIDC deploy role in AWS, and Actions secrets
and environment secrets the deleted workflows read (for example `AWS_ROLE_ARN`). Check that no
other workflow still reads them first:

```bash
cd /path/to/repo && grep -rn "secrets\.\|vars\." .github/workflows/
```
