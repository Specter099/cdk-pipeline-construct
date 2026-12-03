"""The pipeline console (read-only milestone): S3 + CloudFront + HTTP API + one Lambda.

Sign-in reuses an existing Cognito user pool: this stack adds only its own app client, that
client's managed-login branding and one group. It never changes the pool's settings. Everything
specific to an account comes from a git-ignored settings file, because this repository is public.
"""

from __future__ import annotations

from pathlib import Path

import aws_cdk as cdk
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_authorizers as authorizers
from aws_cdk import aws_apigatewayv2_integrations as integrations
from aws_cdk import aws_certificatemanager as acm
from aws_cdk import aws_cloudfront as cloudfront
from aws_cdk import aws_cloudfront_origins as origins
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_route53 as route53
from aws_cdk import aws_route53_targets as targets
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_s3_deployment as s3deploy
from constructs import Construct

from console.settings import Settings

HERE = Path(__file__).parent

#: Everything the API may do. Reads only: approving is a later milestone with its own role.
READ_ACTIONS = [
    "codepipeline:GetPipeline",
    "codepipeline:GetPipelineExecution",
    "codepipeline:GetPipelineState",
    "codepipeline:ListActionExecutions",
    "codepipeline:ListPipelineExecutions",
]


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
            memory_size=256,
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
                        f"connect-src 'self' https://{auth_domain}; base-uri 'none'; "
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
        distribution = cloudfront.Distribution(
            self,
            "Site",
            default_root_object="index.html",
            domain_names=[domain_name] if domain_name else None,
            certificate=certificate,
            minimum_protocol_version=cloudfront.SecurityPolicyProtocol.TLS_V1_2_2021,
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(bucket),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                response_headers_policy=headers,
            ),
            additional_behaviors={
                "/api/*": cloudfront.BehaviorOptions(
                    origin=origins.HttpOrigin(
                        f"{api.api_id}.execute-api.{self.region}.{self.url_suffix}"
                    ),
                    viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.HTTPS_ONLY,
                    cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
                    # forwards Authorization
                    origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
                    response_headers_policy=headers,
                )
            },
        )
        if zone is not None:
            alias = route53.RecordTarget.from_alias(targets.CloudFrontTarget(distribution))
            route53.ARecord(self, "A", zone=zone, record_name=domain_name, target=alias)
            route53.AaaaRecord(self, "Aaaa", zone=zone, record_name=domain_name, target=alias)
        url = f"https://{domain_name or distribution.distribution_domain_name}/"

        # --- sign-in: the existing pool, this app's own client ----------------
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
            refresh_token_validity=cdk.Duration.hours(1),  # never stored by the page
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

        authorizer = authorizers.HttpJwtAuthorizer(
            "Jwt",
            f"https://cognito-idp.{self.region}.{self.url_suffix}/{user_pool_id}",
            jwt_audience=[client.user_pool_client_id],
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
                        "pollSeconds": config.poll_seconds,
                        "staleSeconds": config.stale_seconds,
                    },
                ),
            ],
            distribution=distribution,
            cache_control=[s3deploy.CacheControl.no_cache()],
        )

        cdk.CfnOutput(self, "Url", value=url)
        cdk.CfnOutput(self, "ClientId", value=client.user_pool_client_id)
