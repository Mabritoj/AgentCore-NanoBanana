# AgentCore-NanoBanana

An MCP server, packaged as a container for **Amazon Bedrock AgentCore Runtime**, that exposes Google's
Nano Banana (Gemini image) models. Register it as a target on an AgentCore Gateway and any
MCP client (Claude, Cursor, ...) can generate and edit images through the gateway.

```
Claude / Cursor ──MCP──▶ AgentCore Gateway ──MCP (IAM)──▶ AgentCore Runtime (this container) ──▶ Gemini API
```

## Tools

| Tool | Purpose |
|---|---|
| `generate_image` | Text → image. Args: `prompt`, `model` (`flash` default, `pro`, `flash-lite`, `legacy`), `aspect_ratio`, `resolution` (`512`/`1K`/`2K`/`4K`), `delivery` |
| `edit_image` | Edit/combine images. Same args plus `images_base64` (PNG/JPEG/WEBP, ≤10, ≤7 MB each) |

`delivery`: `inline` (MCP image content), `url` (presigned S3 link), or `both`. Default is `both` when the S3
bucket is configured (as deployed), otherwise `inline`. Images go to the shared ironbear-agentcore artifacts bucket
under `nanobanana/<env>/images/` and expire with that bucket's rule (7 days by default).

Model aliases map to `gemini-3.1-flash-image`, `gemini-3.1-flash-lite-image`, `gemini-3-pro-image`,
`gemini-2.5-flash-image` (see `containers/nanobanana/app/gemini.py`). Verify these IDs against your AI Studio account; edit `MODELS` if they differ.

## Layout (follows the AWS SAM conventions)

```
template.yaml            # root stack: SAM transform + AWS::CloudFormation::Stack declarations only
samconfig.toml.example   # copy to samconfig.toml (gitignored): [dev] / [prd] stack name, parameter_overrides, BACKUP tag
infrastructure/
  storage.yaml           # StorageStack  - Gemini API key secret
  runtime.yaml           # RuntimeStack  - runtime execution role + AWS::BedrockAgentCore::Runtime
  agentcore-target.yaml  # AgentCoreTargetStack - gateway target + runtime invoke permission (prd only)
containers/nanobanana/   # the MCP server container: Dockerfile, app/, tests/, requirements*.txt (Python)
scripts/deploy.sh        # sam build/deploy, image build + push, runtime rollout
```

Values reach nested stacks only through the root (`Parameters:` on each `AWS::CloudFormation::Stack`; sibling
outputs are read with `!GetAtt` in the root and forwarded). All resources have explicit names, stateful ones
(the secret) are `Retain`, and the only tag is `BACKUP=<stack name>` from `samconfig.toml`.

### Shared infrastructure (ironbear-agentcore)

The ECR repository and the image bucket are not in this repo. They belong to the shared `ironbear-agentcore`
stack (`agentcore/` in the ironbear-agentcore repo), which every AgentCore app uses, and are imported here:

| Import | Used for |
|---|---|
| `ironbear-agentcore-ecr-nanobanana-uri` / `-arn` | runtime container image, ECR pull permission, `deploy.sh` push target |
| `ironbear-agentcore-artifactsbucketname` / `-artifactsbucketarn` | `IMAGE_BUCKET`; the runtime role may only use `nanobanana/<env>/*` |
| `ironbear-agentcore-gatewayid` / `-gatewayrolearn` | gateway target registration (prd) |

`SharedExportPrefix` (default `ironbear-agentcore`) is the prefix of all of these. dev and prd share the one ECR
repository (images are tagged by commit) and the one bucket (separate prefixes).
There is no `Globals` block because the project has no `AWS::Serverless::Function`; compute is the AgentCore
Runtime container.

## Deploy

Prereqs: AWS credentials and region, SAM CLI, Docker with buildx, a Google AI Studio API key, and the
ironbear-agentcore stack deployed in the same account and region with `nanobanana` in its `AppRepositories`.
Copy `samconfig.toml.example` to `samconfig.toml` and fill it in (add a `[dev]` section the same way, with
`Environment=dev` and `RegisterWithGateway=false`).

```bash
GEMINI_API_KEY=... ./scripts/deploy.sh dev     # or prd
```

The script runs `sam build` + `sam deploy --config-env <env>` twice: first without `ImageTag` (creates the
secret; the `RuntimeStack` is skipped by the `HasImage` condition), then, after building and
pushing the **linux/arm64** image to `ironbear-agentcore/nanobanana`, with `ImageTag` set so the runtime (`serverProtocol=MCP`, default IAM inbound auth) is
created or updated. In prd it then calls `SynchronizeGatewayTargets` so the gateway picks up any change to the
tools, and waits for the target to be `READY` again. It prints the gateway target settings at the end.

## Add to the Gateway

`infrastructure/agentcore-target.yaml` registers the runtime on a shared AgentCore Gateway (see the
`agentcore-consumer` skill for the contract). It is created only when `RegisterWithGateway=true`: `prd` sets it;
`dev` leaves it `false` so a dev deploy cannot land on the one (production) gateway.

- **Target:** an MCP server target with `GATEWAY_IAM_ROLE` credentials (IAM service `bedrock-agentcore`), so the
  gateway signs requests to the runtime with SigV4. There is no OAuth.
- **Permission:** an `AWS::BedrockAgentCore::ResourcePolicy` on the runtime allows the gateway role (imported from
  `ironbear-agentcore-gatewayrolearn`) to call `bedrock-agentcore:InvokeAgentRuntime`. The gateway repo is not modified.
- **Tool names:** `nanobanana___generate_image` and `nanobanana___edit_image` (target name + three underscores).
- **Tool list sync:** the target uses `ListingMode: DEFAULT`, so the gateway keeps its own copy of the tool list.
  `deploy.sh` re-synchronizes it after every prd deploy. If you change the runtime any other way, run
  `aws bedrock-agentcore-control synchronize-gateway-targets --gateway-identifier <gateway id> --target-id-list <GatewayTargetId output>`.
- **Order:** the gateway stack must already be deployed in the same account and region.

MCP clients (Claude, Cursor) connect to the gateway's own `/mcp` URL using the gateway's inbound auth.

## Teardown

`sam delete --config-env <env>` removes everything except the `Retain` secret. Delete it manually, or redeploys with the same name will conflict. The ECR repository and bucket stay with the shared stack; to drop the repository, remove `nanobanana` from `AppRepositories` there after this stack is gone.

## Local development

```bash
cd containers/nanobanana
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest                        # mocked Gemini, real MCP client over HTTP
GEMINI_API_KEY=... .venv/bin/python -m app.server # serves http://localhost:8000/mcp
```

## Notes

- Runtime contract: stateless streamable HTTP on `0.0.0.0:8000/mcp`, arm64.
- MCP SDK: `mcp` 2.x (`MCPServer`). The server negotiates protocol 2026-07-28 with clients that support it and
  falls back to earlier versions (2025-06-18 tested) for older clients.
- Sessions: the server keeps no state, so `IdleSessionTimeoutSeconds` (default 300) and `MaxSessionLifetimeSeconds`
  (default 3600) are set below AgentCore's defaults (900 and 28800) to release idle compute sooner. Raise them if
  cold starts show up in latency.
- Observability: the container runs under `opentelemetry-instrument` (`aws-opentelemetry-distro`) and the runtime
  role can write X-Ray traces and `bedrock-agentcore` metrics. Traces only appear in the AgentCore Observability
  views once CloudWatch Transaction Search is enabled for the account (one-time, in the CloudWatch console under
  Application Signals > Transaction Search).
- Presigned URLs are signed with the runtime role's temporary credentials, so they may expire earlier than
  `IMAGE_URL_TTL_SECONDS` (credential lifetime caps them).
- Large inline images inflate MCP responses; prefer `delivery=url` for 2K/4K output.
- Generated images carry Google's SynthID watermark.
