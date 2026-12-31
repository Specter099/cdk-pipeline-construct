#!/usr/bin/env python3
"""CDK app for the pipeline console's MCP server. Deploy it with ``console/claude_mcp/deploy.sh``.

The server is ours (``servers/pipeline-console``). The rest is imported from the package
``serverless-mcp-gateway``: sign-in, API, runtime and asset build. deploy.sh installs that package's
latest ``main`` first, so its updates arrive with the next deploy and nothing is copied here.

Parameters come from console/settings.toml, or from the file named by -c settings=<path>.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import aws_cdk as cdk
from mcp_gateway_cdk.app import build_app
from mcp_gateway_cdk.build import build
from mcp_gateway_cdk.config import GatewayConfig

from console import settings

SERVERS = Path(__file__).resolve().parent / "servers"
READ_API = ROOT / "console" / "lambda" / "pipeline_console_api"
ASSETS = ROOT / "build" / "claude_mcp"
NAME_PREFIX = "pipeline-mcp"


def gateway_config(config: settings.Settings) -> GatewayConfig:
    """This account's names. Every other setting is the gateway's own default."""
    if not config.mcp_domain_name:
        raise ValueError("set mcp_domain_name in the settings file to deploy the MCP server")
    return GatewayConfig(
        name_prefix=NAME_PREFIX,
        domain_name=config.mcp_domain_name,
        hosted_zone_id=config.hosted_zone_id,
        hosted_zone_name=config.hosted_zone_name,
        log_retention_days=config.log_retention_days,
        alarm_email=config.notification_emails[0] if config.notification_emails else "",
    )


def add_read_api(assets: Path) -> None:
    """Put the console's read API next to server.py. approve.py stays out: this server only reads."""
    shutil.copytree(
        READ_API,
        assets / "functions" / "pipeline-console" / READ_API.name,
        ignore=shutil.ignore_patterns("__pycache__", "approve.py", "feed.py", "reader.py"),
        dirs_exist_ok=True,
    )


def mcp_app(config: settings.Settings, assets: Path) -> cdk.App:
    return build_app(
        env=cdk.Environment(account=config.account, region=config.region),
        context={
            "console_url": f"https://{config.domain_name}",
            # as in the gateway's own cdk.json, which an importing app does not read
            "@aws-cdk/core:defaultCrossStackReferences": "strong",
        },
        servers_dir=SERVERS,
        config=gateway_config(config),
        asset_root=assets,
    )


def main() -> None:
    try:
        path = cdk.App(auto_synth=False).node.try_get_context("settings") or settings.DEFAULT_PATH
        config = settings.load(path)
        gateway_config(config)
    except (OSError, ValueError) as error:
        raise SystemExit(f"pipeline console MCP: {error}") from None
    build(SERVERS, ASSETS)
    add_read_api(ASSETS)
    mcp_app(config, ASSETS).synth()


if __name__ == "__main__":
    main()
