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
| `generate_image` | Text → image. Args: `prompt`, `model` (`flash` default, `pro`, `flash-lite`, `nano-banana-3`), `aspect_ratio`, `resolution` (`512`/`1K`/`2K`, 1K when omitted), `delivery` |
| `edit_image` | Edit or combine up to 10 images. Same args plus `image_ids` (images made earlier) and/or `images_base64` (other PNG/JPEG/WEBP images, 4 MB in total) |
| `get_image_link` | New download link for an image made earlier. Args: `image_id` |

- **Image ID:** every result has one. Images are kept in the shared ironbear-agentcore artifacts bucket under
  `nanobanana/<env>/images/` and expire with that bucket's rule (7 days by default). An ID works until then.
- **`delivery`:** `inline` (image in the result), `url` (presigned S3 link) or `both` (default). An image over 4 MB is
  returned as a link only, because AgentCore Gateway caps a tool call at 6 MB and base64 adds a third.
- **Links** work for anyone who has them, for up to an hour (`IMAGE_URL_TTL_SECONDS`). They stop earlier if the runtime
  role's temporary credentials that signed them expire first; the result gives the actual time.

Without a bucket (local development) only `inline` works, and there are no image IDs or links.

### Models

Each `model` option maps to a Gemini model ID set by a template parameter:

| Option | Parameter | Default ID | Resolutions |
|---|---|---|---|
| `flash` (default) | `ModelFlash` | `gemini-3.1-flash-image` | 512, 1K, 2K |
| `flash-lite` | `ModelFlashLite` | `gemini-3.1-flash-lite-image` | 1K |
| `pro` | `ModelPro` | `gemini-3-pro-image` | 1K, 2K |
| `nano-banana-3` | `ModelNanoBanana3` | `gemini-nano-banana-3` | 1K, 2K |

`flash`, `pro` and `nano-banana-3` can also produce 4K or more, which the tools don't offer.

To change an ID, set the parameter in `codepipeline/samconfig.toml`, redeploy the pipeline stack, then release the
pipeline. Changing a default in `agentcore/template.yaml` has no effect on a stack that already exists.

## Layout (follows the AWS SAM conventions)

```
agentcore/                 # the app
  template.yaml            # root stack: SAM transform + AWS::CloudFormation::Stack declarations only
  samconfig.toml.example   # for deploying by hand; the pipeline passes its own settings
  infrastructure/
    secrets.yaml           # SecretsStack  - Gemini API key secret
    runtime.yaml           # RuntimeStack  - runtime execution role + AWS::BedrockAgentCore::Runtime
    agentcore-target.yaml  # AgentCoreTargetStack - gateway target, runtime invoke permissions, tool policy, dashboard + alarms
  containers/nanobanana/   # the MCP server container: Dockerfile, app/, tests/, requirements*.txt (Python)
codepipeline/              # the pipeline: SAM template, buildspecs, hand-created IAM policies, setup runbook
```

Values reach nested stacks only through the root (`Parameters:` on each `AWS::CloudFormation::Stack`; sibling
outputs are read with `!GetAtt` in the root and forwarded). All resources have explicit names, stateful ones
(the secret) are `Retain`, and the only tag is `BACKUP=<stack name>` from `samconfig.toml`.

### Shared infrastructure (ironbear-agentcore)

The ECR repository and the image bucket are not in this repo. They belong to the shared `ironbear-agentcore`
stack (`agentcore/` in the ironbear-agentcore repo), which every AgentCore app uses, and are imported here:

| Import | Used for |
|---|---|
| `ironbear-agentcore-ecr-nanobanana-uri` / `-arn` | runtime container image, ECR pull permission, pipeline push target |
| `ironbear-agentcore-artifactsbucketname` / `-artifactsbucketarn` | `IMAGE_BUCKET`; the runtime role may only use `nanobanana/<env>/*` |
| `ironbear-agentcore-gatewayid` / `-gatewayrolearn` | gateway target registration (prd) |
| `ironbear-agentcore-gatewayloggroupname` | the user column on the dashboard |
| `ironbear-agentcore-gatewayarn` / `-policyengineid` / `-userpoolid` | tool access policy and its Cognito group (prd) |

`SharedExportPrefix` (default `ironbear-agentcore`) is the prefix of all of these. dev and prd share the one ECR
repository (images are tagged by commit) and the one bucket (separate prefixes).
There is no `Globals` block because the project has no `AWS::Serverless::Function`; compute is the AgentCore
Runtime container.

## Deploy

A push to the pipeline's branch tests the server, builds and pushes the arm64 image, and deploys this stack. Set it up
once with [`codepipeline/README.md`](codepipeline/README.md), which also covers setting the Gemini API key.

The image has to exist before the stack deploys, which is why the stack takes an `ImageTag`: the pipeline pushes the
image tagged with the commit ID, then deploys with that tag. To deploy by hand, copy
`agentcore/samconfig.toml.example` to `agentcore/samconfig.toml`, set `ImageTag` to a tag already in ECR, and run:

```bash
cd agentcore
sam build
sam deploy --config-env prd
```

## Add to the Gateway

`agentcore/infrastructure/agentcore-target.yaml` registers the runtime on a shared AgentCore Gateway (see the
`agentcore-consumer` skill for the contract). It is created only when `RegisterWithGateway=true`: `prd` sets it;
the default is `false` so another environment cannot land on the one (production) gateway.

- **Target:** an MCP server target with `GATEWAY_IAM_ROLE` credentials (IAM service `bedrock-agentcore`), so the
  gateway signs requests to the runtime with SigV4. There is no OAuth.
- **Permission:** two `AWS::BedrockAgentCore::ResourcePolicy` resources, on the runtime and on its `DEFAULT` endpoint,
  allow the gateway role (imported from `ironbear-agentcore-gatewayrolearn`) to call
  `bedrock-agentcore:InvokeAgentRuntime`. AgentCore checks both. The gateway repo is not modified; its role's
  permissions boundary already allows runtime targets.
- **Tool names:** `nanobanana___generate_image`, `nanobanana___edit_image` and `nanobanana___get_image_link` (target name + three underscores).
- **Tool list sync:** the target uses `ListingMode: DEFAULT`, so the gateway keeps its own copy of the tool list.
  The pipeline re-synchronizes it after every deploy. If you change the runtime any other way, run
  `aws bedrock-agentcore-control synchronize-gateway-targets --gateway-identifier <gateway id> --target-id-list <GatewayTargetId output>`.
- **Order:** the gateway stack must already be deployed in the same account and region.

### Who may use the tools

The same template creates a Cognito group named `nanobanana` and a Cedar policy that lets its members call the three
tools. Until the gateway's `PolicyEngineMode` is `ENFORCE`, a denial is only logged. Add someone with:

```bash
aws cognito-idp admin-add-user-to-group --region us-east-1 \
  --user-pool-id <UserPoolId output of ironbear-agentcore> --username you@example.com --group-name nanobanana
```

Groups are written into the token when it is issued, so reconnect the connector, or wait for the token to renew.

**Adding a tool takes two deploys.** AgentCore rejects a policy that names a tool the gateway doesn't have yet, and the
gateway only learns of it at the end of a deploy. Deploy the tool, then add it to `ToolAccessPolicy`. To remove or
rename one, take it out of the policy first.

MCP clients (Claude, Cursor) connect to the gateway's own `/mcp` URL using the gateway's inbound auth.

## Monitoring

- **Dashboard:** `nanobanana-prd` in CloudWatch: images per day, Gemini response time, tokens by model, who asked for
  what, and failures. The gateway has its own, `ironbear-agentcore-gateway`, with what it allowed and refused.
- **Alarms:** `nanobanana-prd-failed-images` (3 or more in an hour) and `nanobanana-prd-slow-images` (p90 over 60
  seconds). They notify nobody; add `AlarmActions` with an SNS topic to change that.
- **Per-image log line:** the server writes one JSON line per image (`"event": "image"`) with the tool, prompt, status or
  error, model ID, the version that answered, size options, `gemini_ms`, tokens, the image's ID, the IDs it was edited
  from, and `s3_link`. That link opens the S3 console, so it needs an AWS sign-in, and works until the bucket expires the
  image. The dashboard and the alarms' metrics use these fields by name, so rename them everywhere.
- **Who asked:** only the gateway knows the user, so the dashboard matches its log to the server's by trace ID. It shows
  the Cognito user ID. To get the person behind it:

  ```bash
  aws cognito-idp list-users --region us-east-1 --user-pool-id <user pool id> --filter 'sub = "<user id>"'
  ```

- **Traces:** need CloudWatch Transaction Search; see the `ironbear-agentcore` README. The server hooks its web app into
  tracing itself (`create_app` in `app/server.py`), so its spans join the gateway's trace.
- **Log expiry:** AgentCore creates the runtime's log group itself and never expires it, and it now holds prompts. Set
  that once by hand, and again if the runtime is ever replaced:

  ```bash
  aws logs put-retention-policy --region us-east-1 --retention-in-days 30 \
    --log-group-name "/aws/bedrock-agentcore/runtimes/<runtime id>-DEFAULT"
  ```

## Teardown

See [`codepipeline/README.md`](codepipeline/README.md#teardown). The Gemini key secret is `Retain`: delete it by hand, or a
redeploy with the same name will conflict.

## Local development

```bash
cd agentcore/containers/nanobanana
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
- Tracing: the container runs under `opentelemetry-instrument` (`aws-opentelemetry-distro`) and the runtime
  role can write X-Ray traces and `bedrock-agentcore` metrics. Traces only appear in the AgentCore Observability
  views once CloudWatch Transaction Search is enabled for the account (one-time, in the CloudWatch console under
  Application Signals > Transaction Search).
- Generated images carry Google's SynthID watermark.
