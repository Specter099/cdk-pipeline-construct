"""The pipeline updates itself, but only after a person approves the change.

CDK Pipelines' own self-mutation deploys whatever the pushed commit says the pipeline is, with the
CDK deploy role (an administrator), before any approval. Here instead:

* ``Compare-pipeline``, after Synth in the Build stage, compares the new template of the pipeline's
  stack with the live one. It can only read that stack.
* The ``UpdatePipeline`` stage is skipped when they are the same, so an ordinary commit needs only
  the deploy's approval.
* Otherwise the stage waits at ``Approve-pipeline-update``, which says what would change, and then
  ``Update-pipeline`` deploys exactly the files that were compared.

All of it runs only this construct's commands. A changed pipeline then restarts, as before.
"""

from __future__ import annotations

import shlex
from pathlib import Path

import aws_cdk as cdk
from aws_cdk import aws_codebuild as codebuild
from aws_cdk import aws_codepipeline as codepipeline
from aws_cdk import aws_codepipeline_actions as actions
from aws_cdk import aws_iam as iam
from constructs import Construct

from .compute import build_environment
from .gate import BASE_ENV, SNAPSHOT_DIR, deploy_command, snapshot_commands
from .integrity import digest_commands, verify_command
from .runtimes import Arch, Runtime, cdk_cli_install, join, prelude
from .terraform import PLAN_SUMMARY_VAR

UPDATE_STAGE = "UpdatePipeline"
COMPARE_ACTION = "Compare-pipeline"
APPROVE_ACTION = "Approve-pipeline-update"
UPDATE_ACTION = "Update-pipeline"

CHANGED_VAR = "PIPELINE_CHANGED"
SHA256_VAR = "PIPELINE_SHA256"
_NAMESPACE = "ComparePipeline"

_SCRIPT = Path(__file__).resolve().parent / "pipeline_change" / "compare.py"
_CHANGED_FILE = "/tmp/pipeline-changed"  # nosec B108 (one build's own container)
_SUMMARY_FILE = "/tmp/pipeline-summary"  # nosec B108


def variable(name: str) -> str:
    """One of Compare-pipeline's variables, as CodePipeline resolves it."""
    return f"#{{{_NAMESPACE}.{name}}}"


def compare_commands(template_file: str, stack_name: str) -> list[str]:
    """What ``Compare-pipeline`` runs after the prelude. The summary is exported under the name
    the console already shows, and only when there is something to approve."""
    script = shlex.quote("exec(" + repr(_SCRIPT.read_text()) + ")")
    args = shlex.join([template_file, stack_name, _CHANGED_FILE, _SUMMARY_FILE])
    return [
        f"python3 -I -c {script} {args}",
        f"{CHANGED_VAR}=$(cat {_CHANGED_FILE}) && export {CHANGED_VAR}",
        f"if [ -s {_SUMMARY_FILE} ]; then {PLAN_SUMMARY_VAR}=$(cat {_SUMMARY_FILE}); export {PLAN_SUMMARY_VAR}; fi",
        *digest_commands(".", SHA256_VAR),
    ]


def update_commands(stack_path: str, cdk_cli_version: str) -> list[str]:
    """What ``Update-pipeline`` runs: snapshot, check, and deploy only the compared stack."""
    return [
        *snapshot_commands("."),
        verify_command(SNAPSHOT_DIR, SHA256_VAR),
        *cdk_cli_install(cdk_cli_version),
        deploy_command([stack_path], ["--exclusively"]),
    ]


def update_policy(stack: cdk.Stack, qualifier: str) -> iam.PolicyStatement:
    """`cdk deploy` of the pipeline's stack: the bootstrap roles of its own account and region."""
    return iam.PolicyStatement(
        actions=["sts:AssumeRole"],
        resources=[
            f"arn:{cdk.Aws.PARTITION}:iam::{stack.account}:role/cdk-{qualifier}-{role}-role-{stack.account}-{stack.region}"
            for role in ("deploy", "file-publishing", "image-publishing", "lookup")
        ],
    )


class ApprovedSelfUpdate(Construct):
    """Adds the comparison and the stage to a built pipeline (see the module's description)."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        pipeline: codepipeline.Pipeline,
        pipeline_name: str,
        repo: str,
        require_approval: bool,
        node_version: str,
        cdk_cli_version: str,
        bootstrap_qualifier: str,
        arch: Arch,
    ) -> None:
        super().__init__(scope, construct_id)
        stack = cdk.Stack.of(self)
        source = pipeline.stages[0].actions[0].action_properties.variables_namespace
        assert source, "the source action has no variables namespace"
        (build,) = [s for s in pipeline.stages if s.stage_name == "Build"]
        (synth,) = [a for a in build.actions if a.action_properties.action_name == "Synth"]
        assembly = (synth.action_properties.outputs or [])[0]

        def project(stage: str, action: str, runtime: Runtime, commands: list[str], exports: list[str]):
            spec: dict = {"version": "0.2", "phases": {"build": {"commands": commands}}}
            if exports:
                spec["env"] = {"exported-variables": exports}
            return codebuild.PipelineProject(
                self,
                action,
                description=f"Pipeline step {pipeline_name}/{stage}/{action}",
                environment=build_environment(runtime, 2, None, arch),
                environment_variables={
                    key: codebuild.BuildEnvironmentVariable(value=value) for key, value in BASE_ENV.items()
                },
                build_spec=codebuild.BuildSpec.from_object(spec),
            )

        self.compare = project(
            "Build",
            COMPARE_ACTION,
            Runtime.PYTHON_NODE,
            join(
                prelude(Runtime.PYTHON_NODE, node_version, arch=arch),
                compare_commands(stack.template_file, stack.stack_name),
            ),
            [CHANGED_VAR, SHA256_VAR, PLAN_SUMMARY_VAR],
        )
        self.compare.add_to_role_policy(
            iam.PolicyStatement(
                actions=["cloudformation:DescribeStacks", "cloudformation:GetTemplate"],
                resources=[
                    stack.format_arn(
                        service="cloudformation", resource="stack", resource_name=f"{stack.stack_name}/*"
                    )
                ],
            )
        )
        build.add_action(
            actions.CodeBuildAction(
                action_name=COMPARE_ACTION,
                project=self.compare,
                input=assembly,
                run_order=(synth.action_properties.run_order or 1) + 1,
                variables_namespace=_NAMESPACE,
            )
        )

        self.update = project(
            UPDATE_STAGE,
            UPDATE_ACTION,
            Runtime.NODE,
            join(prelude(Runtime.NODE, node_version, arch=arch), update_commands(stack.node.path, cdk_cli_version)),
            [],
        )
        self.update.add_to_role_policy(update_policy(stack, bootstrap_qualifier))

        steps: list[codepipeline.IAction] = []
        if require_approval:
            commit = f"#{{{source}.CommitId}}"
            steps.append(
                actions.ManualApprovalAction(
                    action_name=APPROVE_ACTION,
                    run_order=1,
                    additional_information=(
                        f"{variable(PLAN_SUMMARY_VAR)}\n{repo} commit {commit}\n"
                        "This changes the pipeline itself, with administrator rights. The deploy is "
                        "approved separately, afterwards."
                    ),
                    external_entity_link=f"https://github.com/{repo}/commit/{commit}",
                )
            )
        steps.append(
            actions.CodeBuildAction(
                action_name=UPDATE_ACTION,
                project=self.update,
                input=assembly,
                run_order=2,
                environment_variables={
                    SHA256_VAR: codebuild.BuildEnvironmentVariable(value=variable(SHA256_VAR))
                },
            )
        )
        pipeline.add_stage(
            stage_name=UPDATE_STAGE,
            placement=codepipeline.StagePlacement(just_after=build),
            before_entry=codepipeline.Conditions(
                conditions=[
                    codepipeline.Condition(
                        result=codepipeline.Result.SKIP,
                        rules=[
                            codepipeline.Rule(
                                name="PipelineChanged",
                                provider="VariableCheck",
                                version="1",
                                configuration={
                                    "Variable": variable(CHANGED_VAR),
                                    "Value": "yes",
                                    "Operator": "EQ",
                                },
                            )
                        ],
                    )
                ]
            ),
            actions=steps,
        )
