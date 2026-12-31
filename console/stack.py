"""The pipeline console: S3 + CloudFront + HTTP API, a read Lambda and an approve Lambda.

Reading and deciding are split. The read function can only read. The approve function can read
the pipelines listed in ``approvable_pipelines`` and assume a separate approver role, which can do
nothing but answer those pipelines' approvals; it writes every attempt to an audit table.

Sign-in reuses an existing Cognito user pool: this stack adds only its own app client, that
client's managed-login branding and one group. It never changes the pool's settings. Everything
specific to an account comes from a git-ignored settings file, because this repository is public.

With ``sign_in = false`` nobody signs in: the approved device certificate, checked at CloudFront and
again in both functions, is the only way in.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import aws_cdk as cdk
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_authorizers as authorizers
from aws_cdk import aws_apigatewayv2_integrations as integrations
from aws_cdk import aws_certificatemanager as acm
from aws_cdk import aws_cloudfront as cloudfront
from aws_cdk import aws_cloudfront_origins as origins
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as events_targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_lambda_event_sources as sources
from aws_cdk import aws_logs as logs
from aws_cdk import aws_route53 as route53
from aws_cdk import aws_route53_targets as targets
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_s3_deployment as s3deploy
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subscriptions
from aws_cdk import aws_sqs as sqs
from constructs import Construct

from console.client_certs import ClientCertificates
from console.settings import Settings
from specter_pipeline.brief import bedrock_policy

HERE = Path(__file__).parent

#: Everything the read API may do.
READ_ACTIONS = [
    "codepipeline:GetPipeline",
    "codepipeline:GetPipelineExecution",
    "codepipeline:GetPipelineState",
    "codepipeline:ListActionExecutions",
    "codepipeline:ListPipelineExecutions",
]
#: What the approve function reads to check an approval before deciding it.
CHECK_ACTIONS = [
    "codepipeline:GetPipeline",
    "codepipeline:GetPipelineExecution",
    "codepipeline:GetPipelineState",
    "codepipeline:ListPipelineExecutions",
]


#: What CloudFront adds to API requests; lambda/pipeline_console_api/origin.py checks it.
ORIGIN_HEADER = "X-Origin-Verify"


#: How often the open page looks for changes with live_updates on.
LIVE_POLL_SECONDS = 2


def _release() -> str:
    """The last commit that changed the console, so a slow visit can be traced to it. "" outside git."""
    try:
        found = subprocess.run(
            ["git", "log", "-1", "--format=%h", "--abbrev=12", "--", "."],
            cwd=HERE, capture_output=True, text=True, timeout=10, check=False,
        ).stdout.strip()
    except OSError:
        return ""
    return found if re.fullmatch("[0-9a-f]{7,12}", found) else ""


def _retention(days: int) -> logs.RetentionDays:
    return {
        1: logs.RetentionDays.ONE_DAY,
        3: logs.RetentionDays.THREE_DAYS,
        5: logs.RetentionDays.FIVE_DAYS,
        7: logs.RetentionDays.ONE_WEEK,
        14: logs.RetentionDays.TWO_WEEKS,
        30: logs.RetentionDays.ONE_MONTH,
        60: logs.RetentionDays.TWO_MONTHS,
        90: logs.RetentionDays.THREE_MONTHS,
        180: logs.RetentionDays.SIX_MONTHS,
        365: logs.RetentionDays.ONE_YEAR,
    }[days]


class PipelineConsoleStack(cdk.Stack):
    def __init__(self, scope: Construct, construct_id: str, *, config: Settings, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        user_pool_id, auth_domain = config.user_pool_id, config.auth_domain
        approvers_group, domain_name = config.approvers_group, config.domain_name or None

        bucket = s3.Bucket(
            self,
            "Web",
            # {purpose}-{account}-{region}-an: S3 builds the name from the prefix
            bucket_name_prefix="pipeline-console-web",
            bucket_namespace=s3.BucketNamespace.ACCOUNT_REGIONAL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            removal_policy=cdk.RemovalPolicy.RETAIN,
        )

        # --- api -------------------------------------------------------------
        function = lambda_.Function(
            self,
            "Read",
            runtime=lambda_.Runtime.PYTHON_3_13,
            architecture=lambda_.Architecture.ARM_64,
            handler="pipeline_console_api.handler.handler",
            code=lambda_.Code.from_asset(str(HERE / "lambda"), exclude=["**/__pycache__"]),
            memory_size=1769,  # one whole vCPU: reading many pipelines at once is mostly parsing
            timeout=cdk.Duration.seconds(25),
            log_group=logs.LogGroup(
                self,
                "ReadLogs",
                retention=_retention(config.log_retention_days),
                removal_policy=cdk.RemovalPolicy.DESTROY,
            ),
        )
        function.add_to_role_policy(
            # ListPipelines has no resource-level permission
            iam.PolicyStatement(actions=["codepipeline:ListPipelines"], resources=["*"])
        )
        function.add_to_role_policy(
            iam.PolicyStatement(
                actions=READ_ACTIONS,
                resources=[
                    self.format_arn(service="codepipeline", resource="*"),
                ],
            )
        )

        self._origin_secret = (
            secretsmanager.Secret(
                self,
                "OriginSecret",
                description="Header CloudFront sends the pipeline console's API",
                generate_secret_string=secretsmanager.SecretStringGenerator(
                    password_length=48, exclude_punctuation=True
                ),
            )
            if config.origin_check
            else None
        )
        self._check_origin(config, function)

        api = apigw.HttpApi(self, "Api", create_default_stage=False)
        apigw.HttpStage(
            self,
            "Stage",
            http_api=api,
            stage_name="$default",
            auto_deploy=True,
            throttle=apigw.ThrottleSettings(rate_limit=config.throttle_rate, burst_limit=config.throttle_burst
        ),
        )

        # --- site ------------------------------------------------------------
        certificate = zone = None
        if domain_name:
            # by id, not lookup: no AWS call at synth and no cdk.context.json
            zone = route53.HostedZone.from_hosted_zone_attributes(
                self,
                "Zone",
                hosted_zone_id=config.hosted_zone_id,
                zone_name=config.hosted_zone_name,
            )
            # CloudFront needs us-east-1, which Settings enforces
            certificate = acm.Certificate(
                self,
                "Certificate",
                domain_name=domain_name,
                validation=acm.CertificateValidation.from_dns(zone),
            )

        headers = cloudfront.ResponseHeadersPolicy(
            self,
            "Headers",
            security_headers_behavior=cloudfront.ResponseSecurityHeadersBehavior(
                content_security_policy=cloudfront.ResponseHeadersContentSecurityPolicy(
                    content_security_policy=(
                        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
                        f"connect-src 'self'{f' https://{auth_domain}' if config.sign_in else ''}; base-uri 'none'; "
                        "form-action 'none'; frame-ancestors 'none'"
                    ),
                    override=True,
                ),
                strict_transport_security=cloudfront.ResponseHeadersStrictTransportSecurity(
                    access_control_max_age=cdk.Duration.days(365), override=True
                ),
                content_type_options=cloudfront.ResponseHeadersContentTypeOptions(override=True),
                frame_options=cloudfront.ResponseHeadersFrameOptions(
                    frame_option=cloudfront.HeadersFrameOption.DENY, override=True
                ),
                referrer_policy=cloudfront.ResponseHeadersReferrerPolicy(
                    referrer_policy=cloudfront.HeadersReferrerPolicy.NO_REFERRER, override=True
                ),
            ),
        )
        certs = (
            ClientCertificates(
                self,
                "ClientCertificates",
                ca_file=config.client_ca_file,
                approved=config.approved_certificates,
                required=config.require_client_certificate,
                required_by_tls=not config.sign_in,
            )
            if config.client_ca_file
            else None
        )
        site_origin = origins.S3BucketOrigin.with_origin_access_control(bucket)
        distribution = cloudfront.Distribution(
            self,
            "Site",
            default_root_object="index.html",
            domain_names=[domain_name] if domain_name else None,
            certificate=certificate,
            minimum_protocol_version=cloudfront.SecurityPolicyProtocol.TLS_V1_3_2025,
            # not HTTP/3: CloudFront cannot ask for client certificates over it
            http_version=cloudfront.HttpVersion.HTTP2,
            default_behavior=cloudfront.BehaviorOptions(
                origin=site_origin,
                viewer_protocol_policy=(
                    certs.protocol if certs else cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS
                ),
                response_headers_policy=headers,
                **(certs.site_options() if certs else {}),
            ),
            additional_behaviors={
                "/api/*": cloudfront.BehaviorOptions(
                    origin=origins.HttpOrigin(
                        f"{api.api_id}.execute-api.{self.region}.{self.url_suffix}",
                        # replaces the same header from a viewer. The template holds a reference;
                        # CloudFormation looks up the value
                        custom_headers=(
                            {ORIGIN_HEADER: self._origin_secret.secret_value.unsafe_unwrap()}
                            if self._origin_secret
                            else None
                        ),
                    ),
                    viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.HTTPS_ONLY,
                    # CloudFront answers any other method with its own 403 before the API sees
                    # it, so approving needs POST through; read-only keeps GET and HEAD only
                    allowed_methods=(
                        cloudfront.AllowedMethods.ALLOW_ALL
                        if config.approvable_pipelines
                        else cloudfront.AllowedMethods.ALLOW_GET_HEAD
                    ),
                    # forwards Authorization
                    origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
                    response_headers_policy=headers,
                    **{
                        "cache_policy": cloudfront.CachePolicy.CACHING_DISABLED,
                        **(certs.api_options() if certs else {}),
                    },
                )
            },
        )
        if certs:
            certs.add_to(distribution, site_origin, headers)
        if zone is not None:
            alias = route53.RecordTarget.from_alias(targets.CloudFrontTarget(distribution))
            route53.ARecord(self, "A", zone=zone, record_name=domain_name, target=alias)
            route53.AaaaRecord(self, "Aaaa", zone=zone, record_name=domain_name, target=alias)
        url = f"https://{domain_name or distribution.distribution_domain_name}/"

        # --- sign-in: the existing pool, this app's own client ----------------
        # kept with sign_in off, when its tokens open nothing: removing the group would lose its
        # members, and turning the sign-in back on would mean adding them again
        pool = cognito.UserPool.from_user_pool_id(self, "Pool", user_pool_id)
        client = pool.add_client(
            "Client",
            user_pool_client_name="pipeline-console",
            generate_secret=False,  # a browser app: PKCE instead
            # USER_AUTH is the choice-based sign-in that passkeys need
            auth_flows=cognito.AuthFlow(user=True, user_srp=True),
            o_auth=cognito.OAuthSettings(
                flows=cognito.OAuthFlows(authorization_code_grant=True),
                scopes=[cognito.OAuthScope.OPENID],
                callback_urls=[url],
                logout_urls=[url],
            ),
            supported_identity_providers=[cognito.UserPoolClientIdentityProvider.COGNITO],
            access_token_validity=cdk.Duration.minutes(config.access_token_minutes),
            id_token_validity=cdk.Duration.minutes(config.access_token_minutes),
            # the page keeps it to stay signed in; approving goes by the time of the sign-in itself
            refresh_token_validity=cdk.Duration.hours(config.sign_in_hours),
            prevent_user_existence_errors=True,
        )
        # managed login (v2) shows nothing for a client without a branding record
        cognito.CfnManagedLoginBranding(
            self,
            "LoginStyle",
            user_pool_id=user_pool_id,
            client_id=client.user_pool_client_id,
            use_cognito_provided_values=True,
        )
        cognito.CfnUserPoolGroup(
            self,
            "Approvers",
            user_pool_id=user_pool_id,
            group_name=approvers_group,
            description="May use the pipeline console",
        )

        authorizer = (
            authorizers.HttpJwtAuthorizer(
                "Jwt",
                f"https://cognito-idp.{self.region}.{self.url_suffix}/{user_pool_id}",
                jwt_audience=[client.user_pool_client_id],
            )
            if config.sign_in
            else None
        )
        integration = integrations.HttpLambdaIntegration("ReadIntegration", function)
        for path in ("/api/overview", "/api/pipelines/{name}"):
            api.add_routes(
                path=path,
                methods=[apigw.HttpMethod.GET],
                integration=integration,
                authorizer=authorizer,
            )
        function.add_environment("CLIENT_ID", client.user_pool_client_id)
        function.add_environment("APPROVERS_GROUP", approvers_group)
        function.add_environment("CACHE_SECONDS", str(config.cache_seconds))
        self._devices_instead_of_sign_in(config, function)
        if config.live_updates:
            self._live_updates(config, function)

        if config.approvable_pipelines:
            self._approving(config, api, authorizer, client, url)
        if config.notification_emails:
            self._approval_emails(config, url)

        s3deploy.BucketDeployment(
            self,
            "Files",
            destination_bucket=bucket,
            sources=[
                s3deploy.Source.asset(str(HERE / "web")),
                s3deploy.Source.json_data(
                    "config.json",
                    {
                        "clientId": client.user_pool_client_id,
                        "authDomain": auth_domain,
                        "region": self.region,
                        "pollSeconds": LIVE_POLL_SECONDS if config.live_updates else config.poll_seconds,
                        "live": config.live_updates,
                        "release": _release(),
                        "staleSeconds": config.stale_seconds,
                        "approvable": list(config.approvable_pipelines),
                        "freshSignInMinutes": config.fresh_sign_in_minutes,
                        "signIn": config.sign_in,
                    },
                ),
            ],
            distribution=distribution,
            cache_control=[s3deploy.CacheControl.no_cache()],
        )

        cdk.CfnOutput(self, "Url", value=url)
        cdk.CfnOutput(self, "ReadLogGroup", value=function.log_group.log_group_name)
        cdk.CfnOutput(self, "ClientId", value=client.user_pool_client_id)

    def _check_origin(self, config: Settings, function: lambda_.Function) -> None:
        """Let the function tell whether a request came through CloudFront."""
        if self._origin_secret is None:
            return
        function.add_environment("ORIGIN_CHECK", config.origin_check)
        function.add_environment("ORIGIN_SECRET_ARN", self._origin_secret.secret_arn)
        function.add_to_role_policy(
            iam.PolicyStatement(
                actions=["secretsmanager:GetSecretValue"], resources=[self._origin_secret.secret_arn]
            )
        )

    @staticmethod
    def _devices_instead_of_sign_in(config: Settings, function: lambda_.Function) -> None:
        if config.sign_in:
            return
        function.add_environment("SIGN_IN", "off")
        function.add_environment("APPROVED_DEVICES", ",".join(sorted(set(config.approved_certificates))))

    # --- live updates ---------------------------------------------------------
    def _live_updates(self, config: Settings, read: lambda_.Function) -> None:
        """A ready-made list of pipelines, kept current by CodePipeline's own events (feed.py)."""
        table = dynamodb.Table(
            self,
            "Views",
            partition_key=dynamodb.Attribute(name="name", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            removal_policy=cdk.RemovalPolicy.DESTROY,  # a copy: the next full read makes it again
        )
        changes = sqs.Queue(
            self,
            "Changes",
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            enforce_ssl=True,
            visibility_timeout=cdk.Duration.seconds(360),
            # a change this old has been covered by a full read
            retention_period=cdk.Duration.minutes(10),
        )
        feed = lambda_.Function(
            self,
            "Feed",
            runtime=lambda_.Runtime.PYTHON_3_13,
            architecture=lambda_.Architecture.ARM_64,
            handler="pipeline_console_api.feed.handler",
            code=lambda_.Code.from_asset(str(HERE / "lambda"), exclude=["**/__pycache__"]),
            memory_size=512,
            timeout=cdk.Duration.seconds(60),
            log_group=logs.LogGroup(
                self,
                "FeedLogs",
                retention=_retention(config.log_retention_days),
                removal_policy=cdk.RemovalPolicy.DESTROY,
            ),
            environment={"FEED_TABLE": table.table_name, "FEED_QUEUE": changes.queue_url},
        )
        feed.add_event_source(
            sources.SqsEventSource(
                changes,
                batch_size=100,
                max_batching_window=cdk.Duration.seconds(1),
                max_concurrency=2,
            )
        )
        pipelines = self.format_arn(service="codepipeline", resource="*")
        for statement in (
            iam.PolicyStatement(actions=["codepipeline:ListPipelines"], resources=["*"]),
            iam.PolicyStatement(actions=READ_ACTIONS, resources=[pipelines]),
            iam.PolicyStatement(
                actions=["dynamodb:DeleteItem", "dynamodb:PutItem", "dynamodb:Scan"],
                resources=[table.table_arn],
            ),
            iam.PolicyStatement(actions=["sqs:SendMessage"], resources=[changes.queue_arn]),
        ):
            feed.add_to_role_policy(statement)
        events.Rule(
            self,
            "PipelineChanged",
            description="A pipeline changed: the console reads it again",
            event_pattern=events.EventPattern(
                source=["aws.codepipeline"],
                detail_type=[
                    "CodePipeline Pipeline Execution State Change",
                    "CodePipeline Stage Execution State Change",
                    "CodePipeline Action Execution State Change",
                ],
            ),
            targets=[events_targets.SqsQueue(changes)],
        )
        events.Rule(
            self,
            "FullRead",
            description="The console reads every pipeline, in case an event was missed",
            schedule=events.Schedule.rate(cdk.Duration.minutes(5)),
            targets=[events_targets.LambdaFunction(feed)],
        )
        # every five minutes, with the full read: opening the console then finds it running
        feed.add_environment("READ_FUNCTION", read.function_name)
        read.grant_invoke(feed)
        read.add_environment("FEED_TABLE", table.table_name)
        read.add_to_role_policy(
            iam.PolicyStatement(actions=["dynamodb:Scan"], resources=[table.table_arn])
        )

        if config.approval_readings:
            self._approval_readings(config, read, feed)

    def _approval_readings(self, config: Settings, read: lambda_.Function, feed: lambda_.Function) -> None:
        """Claude on Bedrock reads what is behind each approval (reader.py). Costs money per approval."""
        table = dynamodb.Table(
            self,
            "Readings",
            partition_key=dynamodb.Attribute(name="id", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            time_to_live_attribute="expires",
            removal_policy=cdk.RemovalPolicy.DESTROY,  # advice, not a record
        )
        reader = lambda_.Function(
            self,
            "Reader",
            runtime=lambda_.Runtime.PYTHON_3_13,
            architecture=lambda_.Architecture.ARM_64,
            handler="pipeline_console_api.reader.handler",
            code=lambda_.Code.from_asset(str(HERE / "lambda"), exclude=["**/__pycache__"]),
            memory_size=256,
            timeout=cdk.Duration.seconds(300),
            retry_attempts=0,  # the feed asks again, a set number of times
            log_group=logs.LogGroup(
                self,
                "ReaderLogs",
                retention=_retention(config.log_retention_days),
                removal_policy=cdk.RemovalPolicy.DESTROY,
            ),
            environment={
                "READINGS_TABLE": table.table_name,
                "READING_MODEL": config.reading_model,
                "READINGS_PER_DAY": str(config.readings_per_day),
            },
        )
        reader.add_to_role_policy(
            iam.PolicyStatement(actions=["dynamodb:UpdateItem"], resources=[table.table_arn])
        )
        for statement in bedrock_policy(config.reading_model):
            reader.add_to_role_policy(statement)
        reader.grant_invoke(feed)
        feed.add_environment("READER_FUNCTION", reader.function_name)
        for function in (feed, read):
            function.add_environment("READINGS_TABLE", table.table_name)
            function.add_to_role_policy(
                iam.PolicyStatement(actions=["dynamodb:BatchGetItem"], resources=[table.table_arn])
            )

    # --- approving ------------------------------------------------------------
    def _approving(self, config: Settings, api, authorizer, client, url: str) -> None:
        names = config.approvable_pipelines
        # "*": every pipeline in this account and region, including ones made later
        everything = names == ("*",)
        pipelines = ["*"] if everything else list(names)
        audit = dynamodb.Table(
            self,
            "Audit",
            partition_key=dynamodb.Attribute(name="id", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            removal_policy=cdk.RemovalPolicy.RETAIN,  # the record outlives the app
        )
        function = lambda_.Function(
            self,
            "Approve",
            runtime=lambda_.Runtime.PYTHON_3_13,
            architecture=lambda_.Architecture.ARM_64,
            handler="pipeline_console_api.approve.handler",
            code=lambda_.Code.from_asset(str(HERE / "lambda"), exclude=["**/__pycache__"]),
            memory_size=256,
            timeout=cdk.Duration.seconds(25),
            reserved_concurrent_executions=2,
            log_group=logs.LogGroup(
                self,
                "ApproveLogs",
                retention=_retention(config.log_retention_days),
                removal_policy=cdk.RemovalPolicy.DESTROY,
            ),
        )
        function.add_to_role_policy(
            iam.PolicyStatement(
                actions=CHECK_ACTIONS,
                resources=[self.format_arn(service="codepipeline", resource=n) for n in pipelines],
            )
        )
        self._check_origin(config, function)
        # write only: no read, update or delete of past records
        function.add_to_role_policy(
            iam.PolicyStatement(actions=["dynamodb:PutItem"], resources=[audit.table_arn])
        )
        assert function.role is not None
        approver = iam.Role(
            self,
            "Approver",
            description=(
                "Answers approvals of every pipeline, for the pipeline console only"
                if everything
                else "Answers approvals of the listed pipelines, for the pipeline console only"
            ),
            assumed_by=iam.ArnPrincipal(function.role.role_arn),
            max_session_duration=cdk.Duration.hours(1),
        )
        # the session carries the signed-in user, so CloudTrail names who decided
        assert approver.assume_role_policy is not None
        approver.assume_role_policy.add_statements(
            iam.PolicyStatement(
                actions=["sts:SetSourceIdentity"],
                principals=[iam.ArnPrincipal(function.role.role_arn)],
            )
        )
        approver.add_to_policy(
            iam.PolicyStatement(
                actions=["codepipeline:PutApprovalResult"],
                # pipeline/stage/action: any approval action of these pipelines
                resources=[
                    self.format_arn(service="codepipeline", resource=f"{n}/*/*") for n in pipelines
                ],
            )
        )
        function.add_to_role_policy(
            iam.PolicyStatement(
                actions=["sts:AssumeRole", "sts:SetSourceIdentity"], resources=[approver.role_arn]
            )
        )
        function.add_environment("CLIENT_ID", client.user_pool_client_id)
        function.add_environment("APPROVERS_GROUP", config.approvers_group)
        function.add_environment("APPROVABLE_PIPELINES", ",".join(names))
        function.add_environment("APPROVER_ROLE_ARN", approver.role_arn)
        function.add_environment("AUDIT_TABLE", audit.table_name)
        function.add_environment("ORIGIN", url.rstrip("/"))
        function.add_environment("FRESH_SIGN_IN_SECONDS", str(config.fresh_sign_in_minutes * 60))
        self._devices_instead_of_sign_in(config, function)
        api.add_routes(
            path="/api/approve",
            methods=[apigw.HttpMethod.POST],
            integration=integrations.HttpLambdaIntegration("ApproveIntegration", function),
            authorizer=authorizer,
        )
        cdk.CfnOutput(self, "AuditTable", value=audit.table_name)

    # --- approval emails ------------------------------------------------------
    def _approval_emails(self, config: Settings, url: str) -> None:
        """An email per waiting approval, linking to that pipeline's page in the console.

        EventBridge straight to SNS: no code, and the message never holds the approval token.
        """
        topic = sns.Topic(self, "ApprovalEmails", enforce_ssl=True)
        for address in config.notification_emails:
            topic.add_subscription(subscriptions.EmailSubscription(address))
        pipeline = events.EventField.from_path("$.detail.pipeline")
        stage = events.EventField.from_path("$.detail.stage")
        events.Rule(
            self,
            "ApprovalWaiting",
            description="A pipeline waits for approval: email a link to the console",
            event_pattern=events.EventPattern(
                source=["aws.codepipeline"],
                detail_type=["CodePipeline Action Execution State Change"],
                detail={"state": ["STARTED"], "type": {"category": ["Approval"]}},
            ),
            targets=[
                events_targets.SnsTopic(
                    topic,
                    message=events.RuleTargetInput.from_text(
                        f"{pipeline} is waiting for your approval at {stage}. "
                        f"See which commit it is and approve or reject it here: "
                        f"{url}#pipeline/{pipeline}"
                    ),
                )
            ],
        )
