#!/usr/bin/env bash
# Deploy the Nano Banana MCP runtime for one environment.
#   1. sam deploy  -> Gemini key secret (runtime is skipped while ImageTag is empty)
#   2. store the Gemini key, build + push the linux/arm64 image to the shared ECR repository
#   3. sam deploy  -> same stack with ImageTag set, which creates/updates the AgentCore Runtime
#
# The ECR repository (ironbear-agentcore/<AppName>) and the artifacts bucket come from the shared
# ironbear-agentcore stack, which must be deployed first with this app listed in AppRepositories.
#
# Usage: GEMINI_API_KEY=... ./scripts/deploy.sh [dev|prd]
# Prereqs: AWS credentials + region, sam CLI, docker with buildx.
set -euo pipefail
cd "$(dirname "$0")/.."

ENV="${1:-dev}"
TAG="${IMAGE_TAG:-$(git rev-parse --short HEAD 2>/dev/null || date +%s)}"

cfg() { python3 - "$ENV" "$1" <<'PY'
import shlex, sys, tomllib
env, key = sys.argv[1:]
val = tomllib.load(open("samconfig.toml", "rb"))[env]["deploy"]["parameters"][key]
# parameter_overrides may be a TOML list; sam takes it as one space-separated string.
print(" ".join(shlex.quote(v) for v in val) if isinstance(val, list) else val)
PY
}
STACK="$(cfg stack_name)"
OVERRIDES="$(cfg parameter_overrides)"
override() { python3 - "$OVERRIDES" "$1" "$2" <<'PY2'
import shlex, sys
overrides, key, default = sys.argv[1:]
vals = dict(item.split("=", 1) for item in shlex.split(overrides))
print(vals.get(key, default))
PY2
}
APP="$(override AppName nanobanana)"
SHARED="$(override SharedExportPrefix ironbear-agentcore)"
REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-$(aws configure get region)}}"
export AWS_DEFAULT_REGION="$REGION"

out() { aws cloudformation describe-stacks --stack-name "$STACK" \
  --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
deploy() { sam deploy --config-env "$ENV" --no-confirm-changeset --no-fail-on-empty-changeset "$@"; }

echo "==> sam build + deploy (secret)"
sam build
deploy

if [[ -n "${GEMINI_API_KEY:-}" ]]; then
  echo "==> Storing Gemini API key in Secrets Manager"
  aws secretsmanager put-secret-value --secret-id "$(out GeminiSecretArn)" --secret-string "$GEMINI_API_KEY" >/dev/null
else
  echo "!! GEMINI_API_KEY not set; secret left as-is. Set it with:"
  echo "   aws secretsmanager put-secret-value --secret-id $(out GeminiSecretArn) --secret-string <key>"
fi

REPO_URI="$(aws cloudformation list-exports --query "Exports[?Name=='$SHARED-ecr-$APP-uri'].Value" --output text)"
if [[ -z "$REPO_URI" || "$REPO_URI" == "None" ]]; then
  echo "!! No export $SHARED-ecr-$APP-uri. Add '$APP' to AppRepositories on the ironbear-agentcore stack and deploy it first." >&2
  exit 1
fi
echo "==> Building and pushing $REPO_URI:$TAG (linux/arm64)"
aws ecr get-login-password | docker login --username AWS --password-stdin "${REPO_URI%%/*}"
docker buildx build --platform linux/arm64 -t "$REPO_URI:$TAG" --push containers/nanobanana

echo "==> sam deploy (runtime, ImageTag=$TAG)"
# Passing --parameter-overrides replaces the samconfig.toml value, so the config's overrides are re-supplied here.
deploy --parameter-overrides "$OVERRIDES ImageTag=\"$TAG\""

RUNTIME_ARN="$(out RuntimeArn)"

cat <<MSG

Runtime: $RUNTIME_ARN
MSG
if [[ -n "$(out GatewayTargetName 2>/dev/null | grep -v '^None$')" ]]; then
  echo "Registered on the gateway as target '$(out GatewayTargetName)'; tools appear as $(out GatewayTargetName)___generate_image, ___edit_image."
else
  echo "RegisterWithGateway is not true for '$ENV' in samconfig.toml, so the gateway target was not created."
fi
