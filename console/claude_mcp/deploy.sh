#!/usr/bin/env bash
# Deploy the pipeline console's MCP server, with the latest serverless-mcp-gateway.
# Uses the AWS credentials in the environment. Extra arguments go to `cdk deploy`.
set -euo pipefail
cd "$(dirname "$0")/../.."

GATEWAY="git+https://github.com/Specter099/serverless-mcp-gateway@main"

[ -d .venv ] || python3 -m venv .venv
# shellcheck disable=SC1091
source .venv/bin/activate
pip install --quiet -r requirements-dev.txt -c constraints-dev.txt
# pip keeps an installed copy with the same version number, so ask for the newest commit by force.
pip install --quiet --force-reinstall --no-deps "serverless-mcp-gateway @ $GATEWAY"

cdk -a "python3 console/claude_mcp/app.py" deploy --all --require-approval broadening "$@"
