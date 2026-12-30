#!/usr/bin/env bash
# Deploys a repository's pipeline stack from AWS CloudShell, also on a phone. No laptop, no GitHub token.
#
#   from-cloudshell.sh [--check] OWNER/REPO                      its pipeline_app.py
#   from-cloudshell.sh [--check] self APP [-c KEY=VALUE ...]     an app of this repository, such as updater/app.py
#
# --check does everything except the deploy. Without it, the script shows what would change and waits for "yes".
#
# Needed once per pipeline: after that a pipeline updates itself, behind Approve-pipeline-update.
# It always uses the newest commit of the default branch and says which one that is. A private repository is
# read through the account's CodeConnections connection, with the shell's own sign-in. The repository's code
# and its packages run without the sign-in in their environment. That stops accidents, not an attacker: any
# code in that commit or its packages runs as the same user and could still take your administrator sign-in.
# So, as on a laptop, merge only what you would run.
set -euo pipefail

OWNER=Specter099
CONNECTION=specter099-github
export AWS_REGION=us-east-1 AWS_DEFAULT_REGION=us-east-1 AWS_PAGER=
here=$(cd "$(dirname "$0")/.." && pwd)

stop() { echo "Stopped: $*" >&2; exit 1; }
# Text from the repository, without the control characters that could rewrite the screen.
clean() { LC_ALL=C tr -d '\000-\010\013-\037\177'; }
usage() { sed -n '4,5p' "$0" | cut -c3- >&2; exit 2; }

check=
if [ "${1:-}" = --check ]; then check=1; shift; fi
[ $# -ge 1 ] || usage
target=$1; shift
context=()
if [ "$target" = self ]; then
  [ $# -ge 1 ] || usage
  app=$1; shift
  [[ $app =~ ^[a-z_]+(/[a-z_]+)*\.py$ && -f $here/$app ]] || stop "$app is not an app of this repository"
  while [ $# -gt 0 ]; do
    [ "$1" = -c ] && [ $# -ge 2 ] || usage
    context+=(-c "$2"); shift 2
  done
else
  [[ $target =~ ^$OWNER/[A-Za-z0-9._-]+$ ]] || stop "the repository must be $OWNER/NAME"
  [ $# = 0 ] || usage
  app=pipeline_app.py
fi

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir "$work/home"

# Runs code from the repository or a package: no AWS sign-in in its environment.
plain() (
  unset $(compgen -e AWS_ || true)
  export HOME="$work/home" CDK_DISABLE_VERSION_CHECK=1 CDK_CLI_NOTICES=false
  "$@"
)

account=$(aws sts get-caller-identity --query Account --output text) || stop "this shell is not signed in to AWS"
echo "Account:  $account, $AWS_REGION"

if [ "$target" = self ]; then
  source=$here
else
  # The connection's ID is part of the address, not a secret. AWS answers only a caller who may use it.
  arn=$(aws codeconnections list-connections --provider-type-filter GitHub --output text \
    --query "Connections[?ConnectionName=='$CONNECTION' && ConnectionStatus=='AVAILABLE'].ConnectionArn")
  [[ $arn =~ ^arn:aws:code(star-)?connections:$AWS_REGION:$account:connection/[0-9a-f-]+$ ]] ||
    stop "no single available connection named $CONNECTION in this account"
  source=$work/repo
  GIT_TERMINAL_PROMPT=0 git -c credential.helper= -c 'credential.helper=!aws codecommit credential-helper $@' \
    -c credential.useHttpPath=true clone -q --depth 1 \
    "https://codeconnections.$AWS_REGION.amazonaws.com/git-http/$account/$AWS_REGION/${arn##*/}/$target.git" \
    "$source" ||
    stop "could not read $target through the connection. Is the AWS Connector app allowed on it?"
fi
echo "Commit:   $(git -C "$source" log -1 --format='%h %s (%an, %ad)' --date=short | clean)"
[ -z "$(git -C "$source" status --porcelain)" ] || stop "$source has changes that are not committed"
[ -f "$source/$app" ] || stop "$target has no $app"

python=
for name in python3.13 python3.12 python3.11; do
  if command -v $name > /dev/null; then python=$name; break; fi
done
if [ -z "$python" ]; then # CloudShell's own python3 can be too old for the construct
  echo "Installing Python 3.12 for this session"
  sudo dnf install -y -q python3.12 > /dev/null || stop "could not install Python 3.12"
  python=python3.12
fi

echo "Installing the pinned packages (a few minutes)"
plain $python -m venv "$work/venv"
if [ "$target" = self ]; then
  plain "$work/venv/bin/pip" install -q --disable-pip-version-check -c "$here/constraints-dev.txt" "$here"
else
  [ -f "$source/requirements-pipeline.txt" ] || stop "$target has no requirements-pipeline.txt"
  (cd "$source" && plain "$work/venv/bin/pip" install -q --disable-pip-version-check -r requirements-pipeline.txt)
fi
version=$(cd "$work" && plain "$work/venv/bin/python" -c \
  'from specter_pipeline.runtimes import DEFAULT_CDK_CLI_VERSION as v; print(v)')
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || stop "cannot tell which CDK CLI to use"
plain npm install --silent --no-fund --no-audit --ignore-scripts --prefix "$work/cli" "aws-cdk@$version" ||
  stop "could not install the CDK CLI $version"
cdk=$work/cli/node_modules/.bin/cdk

out=$work/cdk.out
(cd "$source" && plain env PATH="$work/venv/bin:$PATH" PYTHONPATH="$source" \
  CDK_DEFAULT_ACCOUNT="$account" CDK_DEFAULT_REGION="$AWS_REGION" \
  "$cdk" -a "python3 $app" ${context[@]+"${context[@]}"} synth -q -o "$out" > "$work/synth.log" 2>&1) ||
  { tail -n 30 "$work/synth.log" | clean >&2; stop "the pipeline could not be built"; }
grep -i '^ *\(\[\?warning\|warning\)' "$work/synth.log" | clean || true

# One stack, in this account and region. Prints its name.
stack=$(python3 -I "$here/scripts/pipeline_summary.py" stack "$out" "$account" "$AWS_REGION")
export CDK_DISABLE_VERSION_CHECK=1 CDK_CLI_NOTICES=false
cd "$work" # away from any cdk.json: the checked output is deployed, and nothing is built again
echo
if aws cloudformation describe-stacks --stack-name "$stack" --query 'Stacks[0].StackStatus' \
  --output text > "$work/status" 2> "$work/error"; then
  echo "$stack exists ($(cat "$work/status")). What would change:"
  # --method template: compares only, where the default may make a change set.
  "$cdk" --app "$out" diff "$stack" --method template --no-color 2>&1 | clean || stop "the changes cannot be shown"
elif grep -q "does not exist" "$work/error"; then
  echo "$stack is new."
else
  cat "$work/error" >&2
  stop "cannot tell if $stack exists"
fi
python3 -I "$here/scripts/pipeline_summary.py" show "$out"

if [ -n "$check" ]; then echo; echo "Only checked. Nothing was changed."; exit 0; fi
while read -r -t 0.3; do :; done # what was pasted along must not answer
printf '\nThis uses your administrator rights. Type yes to deploy %s: ' "$stack"
read -r answer || answer=
[ "$answer" = yes ] || { echo "Nothing was changed."; exit 1; }
"$cdk" --app "$out" deploy "$stack" --require-approval never --progress events
echo "Done: $stack"
