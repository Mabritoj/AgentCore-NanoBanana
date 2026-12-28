# agentcore-nanobanana CodePipeline - setup runbook

CodePipeline (V2) that tests, builds and deploys the Nano Banana MCP server. It follows the pipeline in the
`ironbear-agentcore` repo, with an extra action that builds the container image.

```
Source (GitHub) -> Verify -> Approve -> Deploy
                                          1. Build_Image     arm64 image -> ECR, tagged with the commit ID
                                          2. Deploy_Runtime  sam build + sam deploy of agentcore/template.yaml, then tool sync
```

- **Verify** runs `sam validate --lint`, `cfn-lint` on the nested templates and the server's `pytest` suite.
- **Approve** is automatic by default; set `EnableManualApproval=true` for a manual gate.
- **Build_Image** builds on an arm64 host (AgentCore Runtime only runs linux/arm64), starts the container,
  checks that it lists its tools, and only then pushes it.
- **Deploy_Runtime** runs `sam deploy` with `--role-arn <CfnDeployRoleArn>`, so CloudFormation (not the CodeBuild
  role) creates the resources. It then has the gateway re-read the tool list (`sync_gateway_target.py`) and fails
  if the gateway can't.

`agentcore/samconfig.toml` is gitignored, so the pipeline passes every `sam deploy` setting explicitly. It always
deploys `Environment=prd` with `RegisterWithGateway=true`.

## Prerequisites

- The **`ironbear-agentcore` stack deployed** in the same account and region, with `nanobanana` in its
  `AppRepositories`. Both this pipeline stack and the app stack import its exports.
- AWS CLI v2 and SAM CLI, credentials for the target account.
- A CodeConnections connection that can read **this** GitHub repo, status `Available`. The gateway's connection can
  be reused if its GitHub app installation includes this repo.
- An admin identity for Step 1. After that, a deploy-only IAM user is enough for `sam deploy` in this folder.
- An existing SAM package bucket (`SamArtifactsBucketName`); the gateway's can be reused.
- A Google AI Studio API key.

## Step 1 - Create the IAM roles, policies and deploy user

Follow [`iam/README.md`](iam/README.md).

## Step 2 - Fill in `samconfig.toml`

```bash
cp samconfig.toml.example samconfig.toml
```

Replace every `<PLACEHOLDER>`.

## Step 3 - Deploy the pipeline stack

```bash
cd codepipeline
sam validate --lint --template-file template.yaml --region us-east-1
sam deploy
```

Creating the pipeline starts its first run.

## Step 4 - First run, then set the Gemini key

The first run creates the secret with a placeholder value. The server starts and registers without a key, but
generating an image fails until you set it, once, with an admin identity:

```bash
read -rs GEMINI_API_KEY
aws secretsmanager put-secret-value --region us-east-1 \
  --secret-id nanobanana/prd/gemini-api-key --secret-string "$GEMINI_API_KEY"
```

Later deploys don't overwrite it. A running session keeps the key it has already read, so after changing the key
allow up to `MaxSessionLifetimeSeconds` (1 hour) for every session to pick it up.

Watch a run with an admin identity (the deploy user can't):

```bash
aws codepipeline get-pipeline-state --name agentcore-nanobanana --region us-east-1 --query "stageStates[].{Stage:stageName,Status:latestExecution.status}" --output table
aws logs tail /aws/codebuild/agentcore-nanobanana --follow --region us-east-1
```

## Day-2 operations

- Change pipeline stages, compute or IAM by editing `codepipeline/template.yaml` and re-running `sam deploy`.
- Change a **model ID or session timeout** through this stack's `Model*`, `IdleSessionTimeoutSeconds` and
  `MaxSessionLifetimeSeconds` parameters: redeploy it, then run the pipeline.
- Files under `codepipeline/infrastructure/` need no redeploy: CodeBuild reads them from the source artifact at run time.
- Pause automatic deploys by redeploying with `SourceDetectChanges=false`.
- **Roll back** by reverting the commit. The ECR repository keeps the last 10 images.
- A **new nested stack** in `agentcore/template.yaml` must be added in four places: `CodeBuildDeployRole` in
  `codepipeline/template.yaml`, and `app-trust-policy.json`, `app-policy.json` and
  `codepipeline-boundary-policy.json` in `iam/`.
- If a deploy fails on a permission, the stack event names the action. See `iam/README.md` for where it belongs.

## Teardown

This needs an admin identity. Delete the app stack first, then the pipeline stack:

```bash
aws cloudformation delete-stack --stack-name agentcore-nanobanana --region us-east-1
aws cloudformation delete-stack --stack-name agentcore-nanobanana-pipeline --region us-east-1
```

The Gemini key secret, the pipeline's artifact bucket and the CodeBuild log group are `DeletionPolicy: Retain` and
survive on purpose. Only after both stacks are gone can `nanobanana` be removed from the gateway's `AppRepositories`.
