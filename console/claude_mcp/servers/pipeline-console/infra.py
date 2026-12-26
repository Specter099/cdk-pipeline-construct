"""What the pipeline-console MCP function may do: the console's own reads and nothing else."""

from aws_cdk import Stack
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from mcp_gateway_cdk.nag import suppress

from console.stack import READ_ACTIONS


def configure(function: lambda_.Function, stack: Stack) -> None:
    pipelines = stack.format_arn(service="codepipeline", resource="*")
    function.add_to_role_policy(
        # ListPipelines has no resource-level permission
        iam.PolicyStatement(actions=["codepipeline:ListPipelines"], resources=["*"])
    )
    function.add_to_role_policy(iam.PolicyStatement(actions=READ_ACTIONS, resources=[pipelines]))
    arn = pipelines.replace(stack.partition, "<AWS::Partition>")
    suppress(
        function.role,
        "AwsSolutions-IAM5",
        "Read-only: the console shows every pipeline of the region, including ones made later, and "
        "ListPipelines has no resource-level permission.",
        applies_to=["Resource::*", f"Resource::{arn}"],
        children=True,
    )
    function.add_environment("CONSOLE_URL", stack.node.get_context("console_url"))
