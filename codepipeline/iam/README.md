# CloudFormation deploy roles and the deploy user

Policy templates for the two CloudFormation execution roles and for the IAM user that deploys the pipeline. They are
created by hand, once per AWS account, because they have to exist before either stack does. The design is the same as
`codepipeline/iam/` in the `ironbear-agentcore` repo; its README explains the boundaries and trust policies in full.
These roles are separate from the gateway's, so a deploy here can't change the gateway stack or its pipeline.

| Role | Deploys | Policies to attach |
| --- | --- | --- |
| `agentcore-nanobanana-cfn-deployment` | `agentcore/template.yaml`: Gemini key secret, runtime, gateway target | `agentcore-nanobanana-app-policy`, `agentcore-nanobanana-runtime-role-policy` |
| `agentcore-nanobanana-codepipeline-cfn-deployment` | `codepipeline/template.yaml`: the pipeline | `agentcore-nanobanana-codepipeline-policy`, `agentcore-nanobanana-codepipeline-role-policy` |

| File | Covers |
| --- | --- |
| `app-trust-policy.json` | Trust policy of `agentcore-nanobanana-cfn-deployment` |
| `codepipeline-trust-policy.json` | Trust policy of `agentcore-nanobanana-codepipeline-cfn-deployment` |
| `app-policy.json` | Nested stacks, SAM artifacts, the runtime and its resource policies, the gateway target, the secret |
| `runtime-role-policy.json` | Creating, editing and passing the runtime role, and AgentCore's service-linked role |
| `runtime-boundary-policy.json` | Permissions boundary: the most the runtime role can do. **Don't attach it** |
| `codepipeline-policy.json` | Pipeline, CodeBuild projects, artifact bucket, build logs |
| `codepipeline-role-policy.json` | Creating, editing and passing the pipeline and CodeBuild roles |
| `codepipeline-boundary-policy.json` | Permissions boundary: the most any pipeline or CodeBuild role can do. **Don't attach it** |
| `iam-user-deployment-policy.json` | The deploy user: running `sam deploy` in `codepipeline/`, nothing else |

Every managed policy is named `agentcore-nanobanana-` plus its file name.

## Step 1: Fill in the placeholders

Run this from `codepipeline/iam/` in Git Bash, macOS or Linux, with the same values as `codepipeline/samconfig.toml`. The
output folder is gitignored, so real account details stay out of the repo.

```bash
ACCOUNT_ID=123456789012
SAM_BUCKET=your-sam-deployments-bucket
CONNECTION_ARN=arn:aws:codeconnections:us-east-1:123456789012:connection/your-connection-id

mkdir -p rendered.local
for f in *.json; do
  sed -e "s|<YOUR_ACCOUNT_ID>|$ACCOUNT_ID|g" \
      -e "s|<YOUR_SAM_DEPLOYMENTS_BUCKET>|$SAM_BUCKET|g" \
      -e "s|<CODECONNECTIONS_ARN>|$CONNECTION_ARN|g" "$f" > "rendered.local/$f"
done
grep -l '<' rendered.local/*.json   # should print nothing
```

The region is fixed to `us-east-1`.

## Step 2: Create the policies, roles and user

Run this in the same shell, with an admin identity.

```bash
cd rendered.local

aws iam create-role --role-name agentcore-nanobanana-cfn-deployment \
  --assume-role-policy-document file://app-trust-policy.json
aws iam create-role --role-name agentcore-nanobanana-codepipeline-cfn-deployment \
  --assume-role-policy-document file://codepipeline-trust-policy.json

for p in app-policy runtime-role-policy runtime-boundary-policy \
  codepipeline-policy codepipeline-role-policy codepipeline-boundary-policy iam-user-deployment-policy; do
  aws iam create-policy --policy-name "agentcore-nanobanana-$p" --policy-document "file://$p.json"
done

# The two boundaries are not attached to anything here: the templates set them on the roles they create.
attach() { aws iam attach-role-policy --role-name "$1" --policy-arn "arn:aws:iam::$ACCOUNT_ID:policy/agentcore-nanobanana-$2"; }
attach agentcore-nanobanana-cfn-deployment app-policy
attach agentcore-nanobanana-cfn-deployment runtime-role-policy
attach agentcore-nanobanana-codepipeline-cfn-deployment codepipeline-policy
attach agentcore-nanobanana-codepipeline-cfn-deployment codepipeline-role-policy

# The deploy user. Pick your own name, or attach the policy to the gateway's existing deploy user instead.
DEPLOY_USER=agentcore-nanobanana-deployment
aws iam create-user --user-name "$DEPLOY_USER"
aws iam attach-user-policy --user-name "$DEPLOY_USER" \
  --policy-arn "arn:aws:iam::$ACCOUNT_ID:policy/agentcore-nanobanana-iam-user-deployment-policy"
```

Create the user's access key in the console (**IAM > Users > Security credentials**), then store it with
`aws configure --profile agentcore-nanobanana` and deploy with `sam deploy --profile agentcore-nanobanana`.

| File | Setting | Role |
| --- | --- | --- |
| `codepipeline/samconfig.toml` | `role_arn` | `agentcore-nanobanana-codepipeline-cfn-deployment` |
| `codepipeline/samconfig.toml` | `CfnDeployRoleArn` | `agentcore-nanobanana-cfn-deployment` |
| `agentcore/samconfig.toml` (manual deploys) | `role_arn` | `agentcore-nanobanana-cfn-deployment` |

To change a policy later, edit the file, render it again and publish a new version. IAM keeps at most five versions.

```bash
aws iam create-policy-version --set-as-default \
  --policy-arn "arn:aws:iam::$ACCOUNT_ID:policy/agentcore-nanobanana-app-policy" \
  --policy-document file://app-policy.json
```

## What to know

- **Names are literal.** The stacks must be named `agentcore-nanobanana` and `agentcore-nanobanana-pipeline`, with the
  same values as `s3_prefix`, and `AppName`, `Environment`, `ProjectShortName` and `SharedExportPrefix` must keep the
  values in the examples (`nanobanana`, `prd`, `agentcore-nanobanana`, `ironbear-agentcore`).
- **A new permission on a role needs the boundary too.** The runtime role's is `runtime-boundary-policy.json`; the
  pipeline and CodeBuild roles' is `codepipeline-boundary-policy.json`.
- **The app deploy role can add or change targets on any gateway in the account.** IAM can't scope target actions
  below the gateway. It can't change a gateway itself.
- **No delete for the secret.** It is `DeletionPolicy: Retain`, so the role has no `secretsmanager:DeleteSecret`. If the
  first deploy fails and rolls back, delete the secret by hand before retrying if the event says it already exists.
