"""StandardPipeline: the shared CI/CD pipeline every Specter099 repo uses.

Shape (main branch only; PRs are handled by ``PullRequestChecks``)::

    Source (CodeConnections)  ->  Build (synth, compare the pipeline with the live one)
        ->  UpdatePipeline (only if it changed: manual approval -> update the pipeline)
        ->  Gates (all checks, in parallel)
        ->  <Stage> (manual approval -> deploy the application -> post-deploy steps)

Design rules baked in:

* Every CodeBuild project -- including CDK Pipelines' own synth and asset-publishing
  projects -- runs on Lambda compute.
* Nothing a commit says runs with deploy rights before a person approves it: not the application,
  and not the pipeline's own definition (see ``self_update.py``).
* The deploy stage can be held closed from the pipeline's own template
  (``deploy_enabled=False`` => ``DisableInboundStageTransitions``), so the very
  first execution, which starts as soon as the pipeline is created, cannot
  deploy. Flip it in code via a reviewed change rather than in the console, so
  the pipeline's definition and its live state cannot disagree. (CloudFormation
  only acts on a property *diff*, so a manual console change is not reliably
  reverted by a later no-change update.)
* Results go back to GitHub (``commit_statuses``, on by default): ``specter/pipeline`` for the
  whole run, ``specter/pipeline/<Stage>`` per stage and ``specter/<gate>`` per PR check, each
  ending in success, failure or error (see ``status.CommitStatusReporter``; needs the GitHub App's
  key in KMS under ``status_app_key``). ``console_url`` is where they link.
* The artifact bucket has an explicit ``{purpose}-{account}-{region}-an`` name. AWS names
  (pipeline, buckets, projects, cost tag, budget) start with the repo's name, or with ``name``
  when that is too long (the bucket purpose is at most 32 characters, so repo names up to 23);
  GitHub-facing values (source, statuses, backup keys) always use the real repo.
* Build once: the cloud assembly that is deployed is the one the gates inspect. With
  ``application_stage`` that is the Synth output; with ``deploy_step`` an ``Assembly`` step
  builds it at the start of the Gates stage, and the deploy step snapshots it and deploys the
  snapshot with a command the construct writes (``DeployStep(stacks=[...])``), after checking it
  against the hash recorded when it was built (``integrity.py``).
* Optional source backup (``source_backup=SourceBackup(...)``): a ``Backup`` action beside Synth
  copies each run's code to ``s3://<bucket>/<prefix><commit>.tar.gz`` (see ``backup.py``).
"""

from __future__ import annotations

import dataclasses
import itertools
import re
from collections.abc import Sequence

import aws_cdk as cdk
from aws_cdk import aws_codebuild as codebuild
from aws_cdk import aws_codepipeline as codepipeline
from aws_cdk import aws_codepipeline_actions as codepipeline_actions
from aws_cdk import aws_iam as iam
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subscriptions
from aws_cdk import pipelines
from constructs import Construct

from .backup import (
    BACKUP_ACTION,
    COMMIT_ENV,
    GitHistoryBackup,
    SourceBackup,
    backup_commands,
)
from .brief import (
    BRIEF_LINE_VAR,
    BRIEF_MODEL_ENV,
    BRIEF_PLAN_ENV,
    BRIEF_VAR,
    DEFAULT_BRIEF_MODEL,
    bedrock_policy,
    brief_commands,
    validate_model,
)
from .compute import Ec2, build_environment, build_timeout
from .costs import COST_TAG_KEY, PipelineBudget
from .dead_letters import DeadLetters
from .drift import TerraformDriftChecks
from .gate import (
    BASE_ENV,
    SNAPSHOT_DIR,
    Assembly,
    DeployStep,
    Gate,
    PostDeployStep,
    _Step,
    deploy_command,
    mentions_cdk_cli,
    names_path,
    pipeline_gates,
    snapshot_commands,
    summary_commands,
)
from .integrity import ASSEMBLY_SHA256_VAR, check_command, seal_commands
from .notifications import DEFAULT_TIME_ZONE, PipelineEmails, warn_if_unheard
from .pull_request import PullRequestChecks
from .release_report import (
    JUDGE_ACTION,
    VERDICT_VAR,
    judge_commands,
    read_stacks_statement,
)
from .retention import expire_build_logs
from .runtimes import (
    DEFAULT_CDK_CLI_VERSION,
    DEFAULT_NODE_VERSION,
    DEFAULT_TERRAFORM_VERSION,
    Arch,
    Runtime,
    cdk_cli_install,
    join,
    pip_install,
    prelude,
)
from .self_update import ApprovedSelfUpdate
from .soak import (
    MIN_CLI_VERSION,
    SiteCheck,
    alarm_arn,
    before_deploy_command,
    either_command,
    read_alarms_statement,
    soak_args,
)
from .status import DEFAULT_APP_KEY, CommitStatusReporter
from .terraform import (
    APPROVED_PLAN_ENV,
    CHECK_PLAN_ENV,
    PLAN_BUCKET_ENV,
    PLAN_SHA256_VAR,
    PLAN_SUMMARY_VAR,
    TerraformRoot,
    apply_commands,
    plan_bucket_policy,
    plan_check_commands,
    plan_commands,
    secrets_buildspec,
    secrets_policy,
    state_policy,
)
from .terraform import CHECKOV as TF_CHECKOV

#: Pipeline stage name used when deploying through a ``DeployStep`` (with an
#: ``application_stage`` the stage's own name is used instead).
DEPLOY_WAVE = "Deploy"

# S3 bucket names are max 63 chars: purpose + "-" + 12 (account) + "-" + <=14
# (longest region, ap-southeast-N) + "-an".
_MAX_PURPOSE_LEN = 63 - len("-an") - 1 - 14 - 1 - 12


def plan_retention_days(approval_minutes: int) -> int:
    """Days a saved plan is kept: two approval waits, plus a day. A run can wait behind another
    run's approval before its own approval starts."""
    return -(-2 * approval_minutes // 1440) + 1


def artifact_retention_days(approval_minutes: int) -> int:
    """Days the pipeline's files are kept: 30, or longer when an approval can wait longer. The
    deploy reads them after the approval."""
    return max(30, plan_retention_days(approval_minutes))


def artifact_bucket_purpose(name: str) -> str:
    # House rule: replace dots with hyphens. S3 bucket names are lowercase.
    purpose = f"{name.lower().replace('.', '-')}-pipeline"
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", purpose):
        raise ValueError(f"pipeline name {name!r} cannot form a valid S3 bucket name")
    if len(purpose) > _MAX_PURPOSE_LEN:
        raise ValueError(
            f"pipeline name {name!r} is too long for the artifact bucket naming pattern "
            f"({len(purpose)} > {_MAX_PURPOSE_LEN} chars)"
        )
    return purpose


def _environment(
    runtime: Runtime, memory_gb: int, ec2: Ec2 | None = None, arch: Arch = Arch.X86_64
) -> codebuild.BuildEnvironment:
    return build_environment(runtime, memory_gb, ec2, arch)


def _secrets_spec(root: TerraformRoot) -> codebuild.BuildSpec | None:
    """The root's provider secrets as a partial buildspec (see ``secrets_buildspec``)."""
    spec = secrets_buildspec(root)
    return codebuild.BuildSpec.from_object(spec) if spec else None


def _codebuild_step(
    step_id: str,
    spec: _Step,
    *,
    source: pipelines.IFileSetProducer,
    node_version: str,
    terraform_version: str = DEFAULT_TERRAFORM_VERSION,
    cdk_cli_version: str | None = None,
    arch: Arch = Arch.X86_64,
    extra_policies: Sequence[iam.PolicyStatement] = (),
    additional_inputs: dict[str, pipelines.IFileSetProducer] | None = None,
    primary_output_directory: str | None = None,
    after: Sequence[str] = (),
) -> pipelines.CodeBuildStep:
    """The one way a step becomes a CodeBuild action: runtime prelude, optional CDK CLI, the
    step's install and commands, then the construct's own ``after``; CI env, its IAM, Lambda
    compute."""
    return pipelines.CodeBuildStep(
        step_id,
        input=source,
        additional_inputs=additional_inputs or None,
        primary_output_directory=primary_output_directory,
        commands=join(
            prelude(
                spec.runtime,
                node_version,
                terraform_version,
                ec2=spec.ec2 is not None,
                arch=arch,
                go=spec.go,
            ),
            cdk_cli_install(cdk_cli_version) if cdk_cli_version else (),
            spec.install,
            spec.commands,
            after,
        ),
        env=spec.environment,
        role_policy_statements=[*extra_policies, *spec.policy_statements],
        build_environment=_environment(spec.runtime, spec.memory_gb, spec.ec2, arch),
        timeout=build_timeout(spec.ec2),
    )


DEFAULT_APPROVAL_TIMEOUT = cdk.Duration.hours(48)


class StandardPipeline(Construct):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        repo: str,
        connection_arn: str,
        gates: Sequence[Gate],
        application_stage: cdk.Stage | None = None,
        deploy_step: DeployStep | None = None,
        assembly: Assembly | None = None,
        terraform: TerraformRoot | Sequence[TerraformRoot] | None = None,
        bootstrap_qualifier: str = "hnb659fds",
        synth_commands: Sequence[str],
        synth_install: Sequence[str] = (),
        synth_env: dict[str, str] | None = None,
        branch: str = "main",
        post_deploy: Sequence[PostDeployStep] = (),
        deploy_enabled: bool = False,
        notification_emails: Sequence[str] = (),
        require_approval: bool = True,
        approval_timeout: cdk.Duration | None = None,
        notification_topic: sns.ITopic | None = None,
        pull_request_checks: bool = True,
        synth_output_dir: str = "cdk.out",
        synth_memory_gb: int = 4,
        cdk_cli_version: str = DEFAULT_CDK_CLI_VERSION,
        node_version: str = DEFAULT_NODE_VERSION,
        terraform_version: str = DEFAULT_TERRAFORM_VERSION,
        drift_schedule: str | None = None,
        commit_statuses: bool = True,
        status_app_key: str = DEFAULT_APP_KEY,
        console_url: str | None = None,
        readable_emails: bool = True,
        email_time_zone: str = DEFAULT_TIME_ZONE,
        approval_brief: bool = False,
        brief_model: str = DEFAULT_BRIEF_MODEL,
        ignore_paths: Sequence[str] = (),
        monthly_budget_usd: float | None = None,
        arch: Arch = Arch.ARM64,
        source_backup: SourceBackup | None = None,
        name: str | None = None,
        shared_dead_letters: bool = True,
        use_change_sets: bool = True,
        usage_report: bool = False,
    ) -> None:
        super().__init__(scope, construct_id)
        if not isinstance(use_change_sets, bool):
            raise TypeError(f"use_change_sets must be True or False, got {use_change_sets!r}")
        if not isinstance(arch, Arch):
            raise TypeError(f"arch must be an Arch (Arch.X86_64 or Arch.ARM64), got {arch!r}")
        if source_backup is not None and not isinstance(source_backup, SourceBackup):
            raise TypeError(
                f"source_backup must be a SourceBackup(bucket=...), got {source_backup!r}"
            )
        approval_minutes = int(
            (approval_timeout or DEFAULT_APPROVAL_TIMEOUT).to_minutes()
        )
        if not 5 <= approval_minutes <= 86400:
            raise ValueError(
                f"approval_timeout must be 5 to 86400 minutes (CodePipeline's range), got {approval_minutes}"
            )
        if notification_topic is not None and notification_emails:
            raise ValueError(
                "notification_emails subscribes to the pipeline's own topic; with notification_topic "
                "subscribe to that topic instead"
            )
        if approval_brief and terraform is None:
            raise ValueError(
                "approval_brief reads a Terraform plan; CDK deploys are not briefed yet"
            )
        if approval_brief and not require_approval:
            raise ValueError("approval_brief is for the approver; this pipeline has no approval")
        if any(g.approval_summary_file for g in gates) and not require_approval:
            raise ValueError("approval_summary_file is for the approver; this pipeline has no approval")
        validate_model(brief_model)
        if drift_schedule is not None and terraform is None:
            raise ValueError("drift_schedule checks Terraform roots; this pipeline has none")
        if drift_schedule is not None and not (
            drift_schedule.startswith(("cron(", "rate(")) and drift_schedule.endswith(")")
        ):
            raise ValueError(f"drift_schedule must be a cron(...) or rate(...) expression, got {drift_schedule!r}")

        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise ValueError(f"repo must be 'owner/name', got {repo!r}")
        if name is None:
            _, _, name = repo.partition("/")
        elif not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
            raise ValueError(
                f"name must be lowercase letters, digits and hyphens (it names AWS resources), got {name!r}"
            )
        for pattern in ignore_paths:
            if not pattern or pattern.startswith("/"):
                raise ValueError(
                    f"ignore_paths entries are repo-relative globs like 'docs/**', got {pattern!r}"
                )
        if not gates:
            raise ValueError("at least one gate is required")
        if len({g.name for g in gates}) != len(gates):
            raise ValueError("gate names must be unique")
        run_gates = pipeline_gates(gates)  # each group of small gates is one action
        if len({p.name for p in post_deploy}) != len(post_deploy):
            raise ValueError("post-deploy step names must be unique")

        roots: list[TerraformRoot] = (
            []
            if terraform is None
            else [terraform] if isinstance(terraform, TerraformRoot) else list(terraform)
        )
        if terraform is not None and (not roots or not all(isinstance(r, TerraformRoot) for r in roots)):
            raise TypeError("terraform takes a TerraformRoot or a non-empty list of them")
        if len({r.name for r in roots}) != len(roots):
            raise ValueError("terraform root names must be unique: each names a state key")
        if sum(x is not None for x in (application_stage, deploy_step, terraform)) != 1:
            raise ValueError("provide exactly one of application_stage, deploy_step or terraform")
        if terraform is not None and (assembly is not None or any(g.uses_assembly for g in gates)):
            raise ValueError(
                "terraform pipelines have no cloud assembly: the plan is what the checks read"
            )

        if assembly is not None and application_stage is not None:
            raise ValueError(
                "assembly is for deploy_step pipelines: with application_stage the Synth step "
                "already builds the assembly that is deployed"
            )
        if deploy_step is not None and assembly is None and any(g.uses_assembly for g in gates):
            raise ValueError("a gate has uses_assembly=True but the pipeline has no assembly")
        if deploy_step is not None and assembly is None and deploy_step.stacks:
            raise ValueError("DeployStep(stacks=...) deploys an Assembly; the pipeline has none")
        if assembly is not None and deploy_step is not None:
            if not (deploy_step.install or deploy_step.commands) and (
                deploy_step.env or deploy_step.policy_statements
            ):
                raise ValueError(
                    f"deploy step {deploy_step.name!r}: env and policy_statements apply to its "
                    "own install/commands (the PreDeploy action); with none they would be dropped. "
                    "The deploy itself gets only CI=true and the CDK bootstrap roles"
                )
            if not deploy_step.stacks:
                raise ValueError(
                    f"deploy step {deploy_step.name!r}: with an assembly, name the stacks "
                    "(DeployStep(stacks=[...])) and the construct deploys the checked assembly"
                )
            for command in [*deploy_step.install, *deploy_step.commands]:
                if mentions_cdk_cli(command):
                    raise ValueError(
                        f"deploy step {deploy_step.name!r}: {command!r} uses the CDK CLI. With an "
                        "assembly the construct runs the only `cdk deploy`; any other CDK command "
                        "here could deploy or synthesize something the gates never checked"
                    )

        # Docker (privileged) and ARM EC2 are for the construct-only deploy action alone: its only
        # input is the checked assembly, it never runs a PR's code, and it runs after the approval.
        special = [
            (f"{kind} {step.name!r}", step.ec2)
            for kind, steps in (
                ("gate", gates),
                ("assembly", [assembly] if assembly is not None else []),
                ("post-deploy step", post_deploy),
            )
            for step in steps
        ] + [
            (f"terraform root {r.name!r}", e) for r in roots for e in (r.plan_ec2, r.apply_ec2)
        ]
        if deploy_step is not None and not (assembly is not None and deploy_step.stacks):
            special.append((f"deploy step {deploy_step.name!r} without an assembly", deploy_step.ec2))
        for what, ec2 in special:
            if ec2 is not None and not ec2.plain:
                raise ValueError(
                    f"{what}: Ec2(docker=True) and Ec2(arch=Arch.ARM64) are only for the "
                    "construct-only deploy of a build-once pipeline (an Assembly plus "
                    "DeployStep(stacks=[...], ec2=...))"
                )

        mount = assembly.output_dir if assembly is not None else synth_output_dir
        for gate in gates:
            if gate.uses_assembly and not any(names_path(c, mount) for c in gate.commands):
                raise ValueError(
                    f"gate {gate.name!r} reads the assembly, which is linked at {mount!r}, but "
                    "none of its commands names that directory. Pass it as an argument, "
                    f"for example ./scripts/scan.sh {mount}"
                )

        deploy_stage_name = (
            application_stage.stage_name if application_stage else DEPLOY_WAVE
        )
        for root in roots:
            if any(g.name == f"tf-plan-check-{root.name}" for g in [*gates, *run_gates]):
                raise ValueError(f"gate name tf-plan-check-{root.name} is the construct's")

        # --- artifact bucket (explicit, account-namespaced name) -------------
        self.artifact_bucket = s3.Bucket(
            self,
            "Artifacts",
            # House naming rule {purpose}-{account}-{region}-an. A "...-an" name is
            # reserved for S3 account-regional namespaces: creating one with a literal
            # bucket_name fails ("missing the required x-amz-bucket-namespace header").
            # With the namespace set, S3 builds the name from this prefix.
            bucket_name_prefix=artifact_bucket_purpose(name),
            bucket_namespace=s3.BucketNamespace.ACCOUNT_REGIONAL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            versioned=True,
            lifecycle_rules=[
                s3.LifecycleRule(
                    expiration=cdk.Duration.days(artifact_retention_days(approval_minutes)),
                    noncurrent_version_expiration=cdk.Duration.days(7),
                )
            ],
            removal_policy=cdk.RemovalPolicy.RETAIN,
        )

        # --- Terraform state (only for terraform pipelines) -------------------
        self.state_bucket: s3.Bucket | None = None
        if roots:
            self.state_bucket = s3.Bucket(
                self,
                "TerraformState",
                # House naming rule, as for the artifact bucket: {purpose}-{account}-{region}-an.
                bucket_name_prefix=artifact_bucket_purpose(name).removesuffix("-pipeline") + "-tfstate",
                bucket_namespace=s3.BucketNamespace.ACCOUNT_REGIONAL,
                encryption=s3.BucketEncryption.S3_MANAGED,
                enforce_ssl=True,
                block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
                versioned=True,
                # State is never expired; old versions are kept 90 days for recovery.
                lifecycle_rules=[
                    s3.LifecycleRule(noncurrent_version_expiration=cdk.Duration.days(90)),
                    # Each lock cycle leaves a delete marker on <key>.tflock.
                    s3.LifecycleRule(expired_object_delete_marker=True),
                ],
                removal_policy=cdk.RemovalPolicy.RETAIN,
            )

        # --- saved Terraform plans (only for terraform pipelines) --------------
        # A saved plan and its JSON hold the prior state and every sensitive value in clear
        # text. They never go into the artifact bucket, which every step can read: Plan writes
        # them here under <root>/<sha256>/, and only that root's plan check and Deploy may read
        # them. They expire once no approval can still be waiting for them.
        self.plan_bucket: s3.Bucket | None = None
        if roots:
            self.plan_bucket = s3.Bucket(
                self,
                "TerraformPlans",
                bucket_name_prefix=artifact_bucket_purpose(name).removesuffix("-pipeline") + "-tfplan",
                bucket_namespace=s3.BucketNamespace.ACCOUNT_REGIONAL,
                encryption=s3.BucketEncryption.S3_MANAGED,
                enforce_ssl=True,
                block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
                lifecycle_rules=[
                    s3.LifecycleRule(
                        expiration=cdk.Duration.days(plan_retention_days(approval_minutes)),
                        abort_incomplete_multipart_upload_after=cdk.Duration.days(1),
                    )
                ],
                removal_policy=cdk.RemovalPolicy.RETAIN,
            )

        # --- source ----------------------------------------------------------
        source = pipelines.CodePipelineSource.connection(
            repo, branch, connection_arn=connection_arn, trigger_on_push=True
        )

        # --- synth (needs Python for the app and Node for the CDK CLI) -------
        synth = pipelines.CodeBuildStep(
            "Synth",
            input=source,
            commands=join(
                prelude(Runtime.PYTHON_NODE, node_version, arch=arch),
                cdk_cli_install(cdk_cli_version),
                synth_install,
                synth_commands,
            ),
            env={**BASE_ENV, **(synth_env or {})},
            primary_output_directory=synth_output_dir,
            build_environment=_environment(Runtime.PYTHON, synth_memory_gb, arch=arch),
        )

        # CDK Pipelines' own projects default to EC2 compute; pin them all.
        node_small = pipelines.CodeBuildOptions(
            build_environment=_environment(Runtime.NODE, 2, arch=arch)
        )

        cp_pipeline = codepipeline.Pipeline(
            self,
            "CodePipeline",
            pipeline_name=f"{name}-pipeline",
            pipeline_type=codepipeline.PipelineType.V2,
            artifact_bucket=self.artifact_bucket,
            # CodePipeline otherwise fails the running execution when the pipeline is
            # updated (Update-pipeline does exactly that), so a commit that changes the
            # pipeline would end "failed" at UpdatePipeline and never be deployed.
            restart_execution_on_update=True,
        )

        self.pipeline = pipelines.CodePipeline(
            self,
            "Pipeline",
            code_pipeline=cp_pipeline,
            synth=synth,
            cli_version=cdk_cli_version,
            code_build_defaults=node_small,
            synth_code_build_defaults=node_small,
            asset_publishing_code_build_defaults=node_small,
            docker_enabled_for_synth=False,
            # CDK's own self-mutation deploys the commit's pipeline before any approval.
            # ApprovedSelfUpdate (below) replaces it.
            self_mutation=False,
            # False: one CloudFormation action a stack instead of Prepare and Deploy. CodePipeline
            # bills every action at least a minute, and nobody reads the prepared change set: the
            # approval comes before it. A failed update rolls back the same way.
            use_change_sets=use_change_sets,
        )

        # --- build once: the assembly gates inspect is the one deployed -----
        # (application_stage: the Synth output; deploy_step: an Assembly step)
        assembly_inputs: dict[str, pipelines.IFileSetProducer] = {}
        assemble: pipelines.CodeBuildStep | None = None
        if assembly is not None:
            assemble = _codebuild_step(
                assembly.name,
                assembly,
                source=source,
                node_version=node_version,
                terraform_version=terraform_version,
                arch=arch,
                cdk_cli_version=cdk_cli_version,
                primary_output_directory=assembly.output_dir,
                after=seal_commands(assembly.output_dir),
            )
            assembly_inputs = {assembly.output_dir: assemble}
        elif application_stage is not None:
            assembly_inputs = {synth_output_dir: synth}

        # --- gates: all run in parallel after any update of the pipeline -----
        # (gates that read the assembly start once it exists; the rest do not wait)
        gate_steps = [
            _codebuild_step(
                f"Gate-{gate.name}",
                gate,
                source=source,
                node_version=node_version,
                terraform_version=terraform_version,
                arch=arch,
                additional_inputs=assembly_inputs if gate.uses_assembly else None,
                after=(
                    summary_commands(gate.approval_summary_file, PLAN_SUMMARY_VAR)
                    if gate.approval_summary_file
                    else ()
                ),
            )
            for gate in run_gates
        ]
        # What each such gate says the deploy will change, for the approval. The console reads the
        # same variable from the action.
        gate_summaries = [
            step.exported_variable(PLAN_SUMMARY_VAR)
            for gate, step in zip(run_gates, gate_steps, strict=True)
            if gate.approval_summary_file
        ]
        plans: dict[str, pipelines.CodeBuildStep] = {}
        for root in roots:
            assert self.state_bucket is not None and self.plan_bucket is not None
            # Plan once. Reads state and holds the lock; cannot write state.
            plans[root.name] = pipelines.CodeBuildStep(
                f"Plan-{root.name}",
                input=source,
                primary_output_directory=".",
                commands=join(
                    prelude(
                        Runtime.TERRAFORM, node_version, terraform_version,
                        ec2=root.plan_ec2 is not None,
                    ),
                    plan_commands(root),
                ),
                env={
                    **root.environment,
                    "TF_STATE_BUCKET": self.state_bucket.bucket_name,
                    PLAN_BUCKET_ENV: self.plan_bucket.bucket_name,
                },
                role_policy_statements=[
                    *root.plan_policy_statements,
                    *state_policy(self.state_bucket.bucket_arn, root, write_state=False),
                    *plan_bucket_policy(self.plan_bucket.bucket_arn, root, write=True),
                    *secrets_policy(root),
                ],
                build_environment=_environment(Runtime.TERRAFORM, 2, root.plan_ec2),
                partial_build_spec=_secrets_spec(root),
                timeout=build_timeout(root.plan_ec2),
            )
            # Check the plan with no other AWS access: destroys, then Checkov's plan policies.
            gate_steps.append(
                pipelines.CodeBuildStep(
                    f"Gate-tf-plan-check-{root.name}",
                    input=plans[root.name],
                    commands=join(
                        prelude(Runtime.PYTHON, node_version, arch=arch),
                        pip_install(TF_CHECKOV),
                        plan_check_commands(root, root.path),
                    ),
                    env={
                        **BASE_ENV,
                        PLAN_BUCKET_ENV: self.plan_bucket.bucket_name,
                        # The hash Plan recorded in this execution: the JSON it fetches and checks.
                        CHECK_PLAN_ENV: plans[root.name].exported_variable(PLAN_SHA256_VAR),
                    },
                    role_policy_statements=plan_bucket_policy(
                        self.plan_bucket.bucket_arn, root, write=False
                    ),
                    build_environment=_environment(Runtime.PYTHON, 2, arch=arch),
                )
            )
        # Advice for the approver, never a gate: Claude on Bedrock reads Plan's digest (no
        # values, no state) and exports a brief. The role can invoke that one model, no more.
        briefs: dict[str, pipelines.CodeBuildStep] = {}
        for root in roots if approval_brief else []:
            briefs[root.name] = pipelines.CodeBuildStep(
                f"Brief-{root.name}",
                input=plans[root.name],
                commands=join(
                    prelude(Runtime.PYTHON, node_version, arch=arch),
                    brief_commands(root.path, root.name),
                ),
                env={
                    **BASE_ENV,
                    BRIEF_MODEL_ENV: brief_model,
                    # The hash Plan recorded in this execution: the brief names that plan.
                    BRIEF_PLAN_ENV: plans[root.name].exported_variable(PLAN_SHA256_VAR),
                },
                role_policy_statements=bedrock_policy(brief_model),
                build_environment=_environment(Runtime.PYTHON, 2, arch=arch),
            )
            # The console reads the JSON from the action's output variables.
            briefs[root.name].exported_variable(BRIEF_VAR)
        # Advice too: would fixed rules have let this deploy go out without asking?
        reports: list[pipelines.CodeBuildStep] = []
        if deploy_step is not None and deploy_step.release_report:
            if assemble is None:
                raise ValueError("release_report needs an Assembly: it judges what will be deployed")
            assert deploy_step.soak is not None
            watched = deploy_step.soak.alarm_names(name)
            here = cdk.Stack.of(self)
            judge = pipelines.CodeBuildStep(
                JUDGE_ACTION,
                input=assemble,
                commands=join(
                    prelude(Runtime.PYTHON_NODE, node_version, arch=arch),
                    judge_commands(deploy_step.stacks, watched),
                ),
                env={**BASE_ENV, ASSEMBLY_SHA256_VAR: assemble.exported_variable(ASSEMBLY_SHA256_VAR)},
                role_policy_statements=[
                    read_stacks_statement(here, deploy_step.stacks),
                    read_alarms_statement([alarm_arn(here, alarm) for alarm in watched]),
                ],
                build_environment=_environment(Runtime.PYTHON_NODE, 2, arch=arch),
            )
            judge.exported_variable(VERDICT_VAR)  # the commit status reads it
            gate_summaries.append(judge.exported_variable(PLAN_SUMMARY_VAR))
            reports.append(judge)
        self.pipeline.add_wave(
            "Gates",
            pre=[*([assemble] if assemble else []), *plans.values()],
            post=[*gate_steps, *briefs.values(), *reports],
        )

        # --- deploy stage: approval -> deploy -> post-deploy -----------------
        pre: list[pipelines.Step] = []
        if require_approval:
            # For Terraform, what the plan does comes first: "infra: 3 to add, ... (plan 1a2b..)".
            plan_lines = "".join(
                f"{plans[root.name].exported_variable(PLAN_SUMMARY_VAR)}\n" for root in roots
            )
            plan_lines += "".join(f"{line}\n" for line in gate_summaries)
            # Then, with approval_brief, Claude's one-line reading of each plan.
            plan_lines += "".join(
                f"{step.exported_variable(BRIEF_LINE_VAR)}\n" for step in briefs.values()
            )
            # The approver sees which commit this is. CodePipeline resolves the variables, so
            # an approval for an older execution shows the older commit.
            commit = source.source_attribute("CommitId")
            pre.append(
                pipelines.ManualApprovalStep(
                    f"Approve-{deploy_stage_name}",
                    comment=(
                        f"{plan_lines}{repo} commit {commit}\n{source.source_attribute('CommitMessage')}\n"
                        "Check that this is the commit you expect: a newer one may be waiting behind it."
                    ),
                    review_url=f"https://github.com/{repo}/commit/{commit}",
                )
            )

        post: list[pipelines.Step] = [
            _codebuild_step(
                f"Post-{step.name}",
                step,
                source=source,
                node_version=node_version,
                terraform_version=terraform_version,
                arch=arch,
            )
            for step in post_deploy
        ]
        if roots:
            assert self.state_bucket is not None and self.plan_bucket is not None
            # Apply exactly each saved plan, one root after another in the order given.
            # Construct-only: each apply's only input is its own plan artifact.
            applies = [
                pipelines.CodeBuildStep(
                    f"Deploy-{root.name}",
                    input=plans[root.name],
                    commands=join(
                        prelude(Runtime.TERRAFORM, node_version, terraform_version, ec2=True),
                        apply_commands(root),
                    ),
                    env={
                        **root.environment,
                        "TF_STATE_BUCKET": self.state_bucket.bucket_name,
                        PLAN_BUCKET_ENV: self.plan_bucket.bucket_name,
                        # The hash Plan recorded in this execution: apply refuses any other file.
                        APPROVED_PLAN_ENV: plans[root.name].exported_variable(PLAN_SHA256_VAR),
                    },
                    role_policy_statements=[
                        *root.apply_policy_statements,
                        *state_policy(self.state_bucket.bucket_arn, root, write_state=True),
                        *plan_bucket_policy(self.plan_bucket.bucket_arn, root, write=False),
                        *secrets_policy(root),
                    ],
                    build_environment=_environment(Runtime.TERRAFORM, 2, root.apply_ec2),
                    partial_build_spec=_secrets_spec(root),
                    timeout=build_timeout(root.apply_ec2),
                )
                for root in roots
            ]
            for approval in pre:
                applies[0].add_step_dependency(approval)
            for earlier, later in itertools.pairwise(applies):
                later.add_step_dependency(earlier)
            for step in post:
                step.add_step_dependency(applies[-1])
            self.pipeline.add_wave(DEPLOY_WAVE, pre=pre, post=[*applies, *post])
        elif application_stage is not None:
            self.pipeline.add_stage(application_stage, pre=pre, post=post)
        else:
            assert deploy_step is not None
            # `cdk deploy` assumes the CDK bootstrap roles (deploy, file/image publishing,
            # lookup); nothing else.
            assume_bootstrap = iam.PolicyStatement(
                actions=["sts:AssumeRole"],
                resources=[
                    f"arn:{cdk.Aws.PARTITION}:iam::{account}:role/"
                    f"cdk-{bootstrap_qualifier}-*-role-{account}-{region}"
                    for account, region in [
                        (cdk.Aws.ACCOUNT_ID, cdk.Aws.REGION),
                        *deploy_step.deploy_environments,
                    ]
                ],
            )
            steps: list[pipelines.Step] = []
            if assembly is not None and assemble is not None:
                # Build once. Repo work runs in its own action, without deploy rights; the
                # deploy action is the construct's alone: its only input is the assembly (no
                # source, so no repo code or cdk.json), it snapshots it and deploys the
                # snapshot with the pinned CLI.
                if deploy_step.install or deploy_step.commands:
                    # The repo's own commands never get Docker or the ARM image: x86, unprivileged.
                    pre_spec = deploy_step
                    if deploy_step.ec2 is not None and not deploy_step.ec2.plain:
                        pre_spec = dataclasses.replace(
                            deploy_step,
                            ec2=Ec2(deploy_step.ec2.size, deploy_step.ec2.timeout_minutes),
                        )
                    steps.append(
                        _codebuild_step(
                            f"PreDeploy-{deploy_step.name}",
                            pre_spec,
                            source=source,
                            node_version=node_version,
                            terraform_version=terraform_version,
                            arch=arch,
                        )
                    )
                deploy_commands = [deploy_command(deploy_step.stacks, deploy_step.deploy_args)]
                deploy_policies = [assume_bootstrap]
                if deploy_step.soak is not None:
                    # Watch the application after the deploy, and undo the deploy if it breaks.
                    if tuple(int(n) for n in cdk_cli_version.split(".")) < MIN_CLI_VERSION:
                        raise ValueError(
                            f"a soak needs CDK CLI {'.'.join(map(str, MIN_CLI_VERSION))} or newer, "
                            f"got {cdk_cli_version}"
                        )
                    without_soak = deploy_command(
                        deploy_step.stacks, [*deploy_step.deploy_args, *soak_args([], 0)]
                    )
                    deploy_commands = [without_soak]
                    alarms = deploy_step.soak.alarm_names(name)
                    if alarms:
                        alarm_arns = [alarm_arn(cdk.Stack.of(self), alarm) for alarm in alarms]
                        with_soak = deploy_command(
                            deploy_step.stacks,
                            [
                                *deploy_step.deploy_args,
                                *soak_args(alarm_arns, deploy_step.soak.minutes),
                            ],
                        )
                        deploy_commands = [
                            before_deploy_command(alarms),
                            either_command(without_soak, with_soak),
                        ]
                        deploy_policies.append(read_alarms_statement(alarm_arns))
                steps.append(
                    pipelines.CodeBuildStep(
                        f"Deploy-{deploy_step.name}",
                        input=assemble,
                        commands=join(
                            # On EC2, the pinned Node (not the image's) runs the CLI.
                            prelude(
                                Runtime.NODE,
                                node_version,
                                ec2=deploy_step.ec2 is not None,
                                arch=arch,
                                ec2_arch=deploy_step.ec2.arch if deploy_step.ec2 else Arch.X86_64,
                            ),
                            snapshot_commands("."),
                            [check_command(SNAPSHOT_DIR)],
                            cdk_cli_install(cdk_cli_version),
                            deploy_commands,
                        ),
                        # Nothing of the step's own env: it could steer the CLI (NODE_OPTIONS ...).
                        # The hash is CodePipeline's record of what Assemble built in this run.
                        env={
                            **BASE_ENV,
                            ASSEMBLY_SHA256_VAR: assemble.exported_variable(ASSEMBLY_SHA256_VAR),
                        },
                        role_policy_statements=deploy_policies,
                        build_environment=_environment(
                            Runtime.NODE, deploy_step.memory_gb, deploy_step.ec2, arch
                        ),
                        timeout=build_timeout(deploy_step.ec2),
                    )
                )
            else:
                steps.append(
                    _codebuild_step(
                        f"Deploy-{deploy_step.name}",
                        deploy_step,
                        source=source,
                        node_version=node_version,
                        terraform_version=terraform_version,
                        arch=arch,
                        cdk_cli_version=cdk_cli_version,
                        extra_policies=[assume_bootstrap],
                    )
                )
            deploy = steps[-1]
            for earlier, later in itertools.pairwise(steps):
                later.add_step_dependency(earlier)
            # In a wave with no stacks, `pre` and `post` steps are NOT ordered
            # by position alone: without these dependencies the approval and
            # the deploy get the same RunOrder and run in parallel, i.e. the
            # deploy would not wait for approval. Make the order explicit.
            for approval in pre:
                steps[0].add_step_dependency(approval)
            for step in post:
                step.add_step_dependency(deploy)
            self.pipeline.add_wave(DEPLOY_WAVE, pre=pre, post=[*steps, *post])

        self.pipeline.build_pipeline()

        # --- the pipeline's own update: compared, and approved when it changes ---
        self.self_update = ApprovedSelfUpdate(
            self,
            "SelfUpdate",
            pipeline=cp_pipeline,
            pipeline_name=f"{name}-pipeline",
            repo=repo,
            require_approval=require_approval,
            node_version=node_version,
            cdk_cli_version=cdk_cli_version,
            bootstrap_qualifier=bootstrap_qualifier,
            arch=arch,
        )

        # --- source backup: each run's code to S3, beside Synth --------------
        # In the Build stage, not the Gates wave, so a commit whose synth or pipeline update fails
        # is still backed up. Construct-only commands; the repo's files are only packed.
        self.source_backup: codebuild.PipelineProject | None = None
        if source_backup is not None:
            (source_action,) = cp_pipeline.stages[0].actions
            (source_artifact,) = source_action.action_properties.outputs or []
            # source.source_attribute() resolves only inside CDK Pipelines' own steps; this is
            # a plain action, so name the source action's variable directly.
            namespace = source_action.action_properties.variables_namespace
            assert namespace, "the source action has no variables namespace"
            (build_stage,) = [s for s in cp_pipeline.stages if s.stage_name == "Build"]
            self.source_backup = codebuild.PipelineProject(
                self,
                "SourceBackup",
                description=f"Pipeline step {name}-pipeline/Build/{BACKUP_ACTION}",
                environment=_environment(Runtime.PYTHON, 1, arch=arch),
                environment_variables={
                    key: codebuild.BuildEnvironmentVariable(value=value)
                    for key, value in {**BASE_ENV, **source_backup.environment(repo)}.items()
                },
                build_spec=codebuild.BuildSpec.from_object(
                    {"version": "0.2", "phases": {"build": {"commands": backup_commands()}}}
                ),
            )
            for statement in source_backup.policy_statements(repo):
                self.source_backup.add_to_role_policy(statement)
            build_stage.add_action(
                codepipeline_actions.CodeBuildAction(
                    action_name=BACKUP_ACTION,
                    project=self.source_backup,
                    input=source_artifact,
                    # Beside Synth (same run order): no slower, and runs even if Synth fails.
                    run_order=1,
                    environment_variables={
                        COMMIT_ENV: codebuild.BuildEnvironmentVariable(
                            value=f"#{{{namespace}.CommitId}}"
                        )
                    },
                )
            )

        # --- pushes that change only ignored paths do not start a run --------
        # GitHub Actions' `on.push.paths-ignore`, for the pipeline. A V2 push trigger with file
        # path excludes replaces plain change detection (DetectChanges must be off, or every
        # push would still start a run). CodePipeline checks each changed file on its own: a
        # push starts a run when at least one changed file matches no exclude, the same rule as
        # paths-ignore. Pull-request checks are unaffected (they run on every PR).
        if ignore_paths:
            source_stage = cp_pipeline.stages[0]
            (source_action,) = source_stage.actions
            cp_pipeline.add_trigger(
                provider_type=codepipeline.ProviderType.CODE_STAR_SOURCE_CONNECTION,
                git_configuration=codepipeline.GitConfiguration(
                    source_action=source_action,
                    push_filter=[
                        codepipeline.GitPushFilter(
                            branches_includes=[branch],
                            file_paths_excludes=list(ignore_paths),
                        )
                    ],
                ),
            )
            cp_pipeline.node.default_child.add_property_override(
                "Stages.0.Actions.0.Configuration.DetectChanges", False
            )

        # --- an unanswered approval expires ---------------------------------
        # CDK exposes no timeout for the approval step. CodePipeline's default is 7 days, long
        # enough for a forgotten approval of an old commit to still be waiting.
        for stage_index, stage in enumerate(cp_pipeline.stages):
            for action_index, action in enumerate(stage.actions):
                if action.action_properties.category == codepipeline.ActionCategory.APPROVAL:
                    cp_pipeline.node.default_child.add_property_override(
                        f"Stages.{stage_index}.Actions.{action_index}.TimeoutInMinutes",
                        approval_minutes,
                    )

        # --- hold the deploy stage closed unless explicitly enabled ----------
        if not deploy_enabled:
            cfn_pipeline = cp_pipeline.node.default_child
            cfn_pipeline.add_property_override(
                "DisableInboundStageTransitions",
                [
                    {
                        "StageName": deploy_stage_name,
                        "Reason": "Deploy disabled in pipeline definition (deploy_enabled=False)",
                    }
                ],
            )

        # --- failure and approval notifications -----------------------------
        # Not KMS-encrypted on purpose: CodeStar Notifications (readable_emails=False) and
        # EventBridge (drift) cannot publish to a topic encrypted with the AWS-managed SNS key.
        if notification_topic is None:
            self.notification_topic = sns.Topic(self, "Notifications", enforce_ssl=True)
            for email in notification_emails:
                self.notification_topic.add_subscription(
                    subscriptions.EmailSubscription(email)
                )
            warn_if_unheard(self, self.notification_topic)
        else:
            self.notification_topic = notification_topic
            scheduled = drift_schedule is not None or (
                source_backup is not None and source_backup.history_schedule is not None
            )
            if not isinstance(notification_topic, sns.Topic) and (scheduled or not readable_emails):
                publishers = " and ".join(
                    ([] if readable_emails else ["codestar-notifications.amazonaws.com"])
                    + (["events.amazonaws.com"] if scheduled else [])
                )
                cdk.Annotations.of(self).add_warning(
                    "notification_topic is imported, so CDK cannot edit its policy: it must already "
                    f"allow {publishers} to sns:Publish, or notifications are silently dropped"
                )
        # --- what the deploy's soak watches (``DeployStep(soak=...)``) ----------
        self.site_check: SiteCheck | None = None
        if deploy_step is not None and deploy_step.soak is not None and deploy_step.soak.checks:
            self.site_check = SiteCheck(
                self,
                "SiteCheck",
                name=name,
                checks=deploy_step.soak.checks,
                topic=self.notification_topic,
            )

        # --- cost: one tag on everything here, and an optional budget on it ---
        # The application stage is not a child, so this counts the pipeline's own costs only.
        cdk.Tags.of(self).add(COST_TAG_KEY, name)
        self.budget: PipelineBudget | None = None
        if monthly_budget_usd is not None:
            self.budget = PipelineBudget(
                self,
                "Budget",
                name=name,
                limit_usd=monthly_budget_usd,
                topic=self.notification_topic,
            )

        # --- events the functions below could not handle: kept, and an alarm to the topic ---
        self.dead_letters: DeadLetters | None = None
        if readable_emails or commit_statuses:
            self.dead_letters = DeadLetters(
                self,
                "DeadLetters",
                subject=f"{name}-pipeline",
                topic=self.notification_topic,
                shared=shared_dead_letters,
            )

        # Not the approval action's own SNS option either way: its message carries the approval
        # token.
        self.emails: PipelineEmails | None = None
        if readable_emails:
            # Plain-text emails written by a small function (see notifications.PipelineEmails).
            self.emails = PipelineEmails(
                self,
                "Emails",
                pipeline_name=f"{name}-pipeline",
                topic=self.notification_topic,
                repo=repo,
                approvals=require_approval,
                approval_minutes=approval_minutes,
                console_url=console_url,
                time_zone=email_time_zone,
                dead_letters=self.dead_letters,
            )
        else:
            # The CodeStar rule (raw JSON emails; the format AWS Chatbot reads). The id stays
            # "Failed": renaming replaces the rule.
            events_to_publish = [codepipeline.PipelineNotificationEvents.PIPELINE_EXECUTION_FAILED]
            if require_approval:
                events_to_publish.append(
                    codepipeline.PipelineNotificationEvents.MANUAL_APPROVAL_NEEDED
                )
            cp_pipeline.notify_on("Failed", self.notification_topic, events=events_to_publish)

        # --- Terraform drift (scheduled, read-only) ----------------------------
        self.drift_checks: TerraformDriftChecks | None = None
        if drift_schedule is not None:
            assert self.state_bucket is not None
            self.drift_checks = TerraformDriftChecks(
                self,
                "DriftChecks",
                repo=repo,
                branch=branch,
                connection_arn=connection_arn,
                roots=roots,
                state_bucket=self.state_bucket,
                schedule=drift_schedule,
                topic=self.notification_topic,
                name_prefix=name,
                node_version=node_version,
                terraform_version=terraform_version,
            )

        # --- Git history backup (scheduled, outside the pipeline's stages) ------
        self.history_backup: GitHistoryBackup | None = None
        if source_backup is not None and source_backup.history_schedule is not None:
            self.history_backup = GitHistoryBackup(
                self,
                "HistoryBackup",
                repo=repo,
                branch=branch,
                connection_arn=connection_arn,
                backup=source_backup,
                topic=self.notification_topic,
                name_prefix=name,
                arch=arch,
            )

        # --- PR validation (separate, deploy-less path) ----------------------
        self.pull_request_checks: PullRequestChecks | None = None
        if pull_request_checks:
            self.pull_request_checks = PullRequestChecks(
                self,
                "PullRequestChecks",
                repo=repo,
                base_branch=branch,
                connection_arn=connection_arn,
                gates=[g for g in gates if g.runs_on_pull_requests],
                name_prefix=name,
                node_version=node_version,
                terraform_version=terraform_version,
                arch=arch,
                # One status per check: specter/<gate> from the reporter below, else CodeBuild's.
                report_build_status=not commit_statuses,
                assembly_commands=join(
                    cdk_cli_install(cdk_cli_version),
                    assembly.install if assembly else synth_install,
                    assembly.commands if assembly else synth_commands,
                ),
                assembly_env=(assembly.env if assembly else dict(synth_env or {})),
                assembly_memory_gb=assembly.memory_gb if assembly else synth_memory_gb,
                assembly_ec2=assembly.ec2 if assembly else None,
                assembly_go=assembly.go if assembly else False,
                usage_report=usage_report,
            )

        # --- results on GitHub: every stage, the whole deploy, each PR check --
        self.commit_statuses: CommitStatusReporter | None = None
        if commit_statuses:
            self.commit_statuses = CommitStatusReporter(
                self,
                "CommitStatuses",
                repo=repo,
                pipeline_name=f"{name}-pipeline",
                app_key=status_app_key,
                console_url=console_url,
                pr_checks=(
                    self.pull_request_checks.gate_by_project
                    if self.pull_request_checks is not None
                    else None
                ),
                dead_letters=self.dead_letters,
            )

        # A new pipeline starts its first run the moment it exists. Create it only after the rules
        # that report on it and their permission to invoke the functions. Otherwise an event of
        # that first run can be refused, land in the dead-letter queue and set off its alarm
        # (one did: the rule existed two seconds before its permission). A rule cannot wait for
        # its own permission, which names the rule, so the pipeline waits for both.
        for reporter in (self.emails, self.commit_statuses):
            if reporter is not None:
                cp_pipeline.node.find_child("Resource").node.add_dependency(reporter)

        # --- build logs that expire: every project above, CDK Pipelines' own included ---
        expire_build_logs(self, f"{name}-pipeline")
