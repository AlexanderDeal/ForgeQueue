# AWS Deployment

ForgeQueue runs on AWS as one EC2 instance with its media in a private S3
bucket. [`infra/forgequeue.yaml`](../infra/forgequeue.yaml) creates the
infrastructure, and [`compose.prod.yaml`](../compose.prod.yaml) runs the
application on it. This guide covers cost, setup, deployment, daily
operations and teardown.

The design was deployed and tested on 2026-12-19 in `us-east-2`, then torn
down the same day to stop the cost. No live copy is running.
[What was tested](#what-was-tested) separates what was run from what was not.

## Architecture

```mermaid
flowchart LR
    Browser[Browser at one allowed IP] -->|HTTP, port 80| API
    subgraph EC2[EC2 t4g.small running Docker Compose]
        API[FastAPI API] --> DB[(PostgreSQL)]
        API --> Queue[(Redis)]
        Queue --> Workers[2 workers]
        Workers --> DB
    end
    API -->|Store uploads| S3[(Private S3 bucket)]
    Workers -->|Read uploads, store results| S3
    Browser -->|Presigned URL, 5 minutes| S3
    Operator[Operator in CloudShell] -->|Systems Manager| EC2
```

| Decision | Why | What it gives up |
| --- | --- | --- |
| One instance running Compose, not ECS with RDS and ElastiCache | Lowest cost, and the same containers as local development | No failover. Losing the instance loses the database |
| Media in S3, not on the instance | Media outlives the instance, and the API and workers need no shared disk | Extra network calls for each job |
| Instance role, not access keys | Credentials are temporary and rotated by AWS, so there is no key to leak | Works only on AWS |
| Systems Manager, not SSH | No open admin port and no key files. AWS logs each request | Needs the agent and outbound HTTPS |
| One allowed IP address | The app has no accounts or rate limits, so it must not be public | Only one network can use it |
| Default VPC with a public subnet | Avoids the hourly charge for a NAT gateway | The instance has a public address, so the firewall rule matters |

## Cost

On-demand prices for `us-east-2`, read from the AWS Price List API on
2026-12-19. A month is 730 hours.

| Item | Price | Per month |
| --- | --- | ---: |
| `t4g.small` instance | $0.0168 per hour | $12.26 |
| Public IPv4 address | $0.005 per hour | $3.65 |
| 20 GB gp3 disk | $0.08 per GB-month | $1.60 |
| S3 storage | $0.023 per GB-month | Cents at demo scale |
| S3 uploads | $0.005 per 1,000 PUT requests | Cents at demo scale |
| **Total** | | **About $17.51** |

AWS offers a `t4g.small` free trial of 750 hours per month. While it applies,
the total is about $5.25 per month. AWS pages disagree on when it ends: the
[T4g page](https://aws.amazon.com/ec2/instance-types/t4/) says December 31,
2027, and the [Graviton page](https://aws.amazon.com/pm/ec2-graviton/) says
December 31, 2026. Plan for the higher figure and check the actual charge.

Cost risks:

- Everything except S3 usage bills by the hour, whether or not anyone uses
  the app. Tear it down when it is not needed.
- CPU credits are set to `standard`, so a busy instance slows down instead of
  billing for extra credits.
- Deleting the stack keeps the S3 bucket on purpose, and the bucket keeps
  billing for storage until it is deleted.

## Set up

Run these commands in
[AWS CloudShell](https://console.aws.amazon.com/cloudshell), which is free,
already signed in, and uses the Region selected in the console. They are Bash
commands, not PowerShell.

### 1. Create a budget first

A budget sends email. It does not stop spending. `IncludeCredit` is false so
that it counts usage even while credits are paying for it. Budget data can
lag by a day.

```bash
EMAIL=you@example.com

cat > budget.json <<'EOF'
{
  "BudgetName": "monthly-usage",
  "BudgetLimit": {"Amount": "10", "Unit": "USD"},
  "TimeUnit": "MONTHLY",
  "BudgetType": "COST",
  "CostTypes": {"IncludeCredit": false}
}
EOF

cat > notifications.json <<EOF
[
  {"Notification": {"NotificationType": "ACTUAL", "ComparisonOperator": "GREATER_THAN", "Threshold": 50, "ThresholdType": "PERCENTAGE"},
   "Subscribers": [{"SubscriptionType": "EMAIL", "Address": "$EMAIL"}]},
  {"Notification": {"NotificationType": "ACTUAL", "ComparisonOperator": "GREATER_THAN", "Threshold": 80, "ThresholdType": "PERCENTAGE"},
   "Subscribers": [{"SubscriptionType": "EMAIL", "Address": "$EMAIL"}]},
  {"Notification": {"NotificationType": "FORECASTED", "ComparisonOperator": "GREATER_THAN", "Threshold": 100, "ThresholdType": "PERCENTAGE"},
   "Subscribers": [{"SubscriptionType": "EMAIL", "Address": "$EMAIL"}]}
]
EOF

aws budgets create-budget \
  --account-id "$(aws sts get-caller-identity --query Account --output text)" \
  --budget file://budget.json \
  --notifications-with-subscribers file://notifications.json
```

### 2. Look up the inputs

Find your public IP by opening <https://checkip.amazonaws.com> in your own
browser. Do not run that check in CloudShell, which has a different address.

```bash
MY_IP=203.0.113.7   # replace with your address

IMAGE_ID=$(aws ssm get-parameter \
  --name /aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64 \
  --query Parameter.Value --output text)
VPC_ID=$(aws ec2 describe-vpcs --filters Name=is-default,Values=true \
  --query 'Vpcs[0].VpcId' --output text)
SUBNET_ID=$(aws ec2 describe-subnets \
  --filters Name=vpc-id,Values="$VPC_ID" Name=default-for-az,Values=true \
  --query 'Subnets[0].SubnetId' --output text)
echo "$IMAGE_ID $VPC_ID $SUBNET_ID"
```

All three values must be printed, and none may be `None`.

### 3. Create the stack

This is the step that starts billing. `CAPABILITY_IAM` acknowledges that the
template creates a role.

```bash
git clone https://github.com/AlexanderDeal/ForgeQueue.git
cd ForgeQueue

aws cloudformation create-stack --stack-name forgequeue \
  --template-body file://infra/forgequeue.yaml \
  --capabilities CAPABILITY_IAM \
  --tags Key=Project,Value=forgequeue \
  --parameters \
    ParameterKey=AllowedHttpCidr,ParameterValue="$MY_IP/32" \
    ParameterKey=VpcId,ParameterValue="$VPC_ID" \
    ParameterKey=SubnetId,ParameterValue="$SUBNET_ID" \
    ParameterKey=ImageId,ParameterValue="$IMAGE_ID"

aws cloudformation wait stack-create-complete --stack-name forgequeue
```

It took about 6 minutes. The instance reports to CloudFormation when its
bootstrap script finishes, so `CREATE_COMPLETE` means Docker is installed and
ready, not only that the instance was launched.

The bootstrap does not start the application. Keeping the two apart means a
new version can be deployed without replacing the server.

## Deploy or update the application

Use the full or short hash of a pushed commit that passed CI. Naming a commit
instead of a branch makes it clear which code is running.

```bash
COMMIT=1e8ec43   # replace with the commit to deploy

INSTANCE_ID=$(aws cloudformation describe-stacks --stack-name forgequeue \
  --query "Stacks[0].Outputs[?OutputKey=='InstanceId'].OutputValue" --output text)
BUCKET=$(aws cloudformation describe-stacks --stack-name forgequeue \
  --query "Stacks[0].Outputs[?OutputKey=='BucketName'].OutputValue" --output text)

cat > deploy.json <<EOF
{"commands": [
  "set -eu",
  "[ -d /opt/forgequeue ] || git clone -q https://github.com/AlexanderDeal/ForgeQueue.git /opt/forgequeue",
  "cd /opt/forgequeue",
  "git fetch -q origin",
  "git checkout -q $COMMIT",
  "[ -f .env ] || deploy/create-env.sh $BUCKET $AWS_REGION",
  "docker compose -f compose.prod.yaml up -d --build > /var/log/forgequeue-deploy.log 2>&1 || { tail -n 40 /var/log/forgequeue-deploy.log; exit 1; }",
  "sleep 20",
  "git log --oneline -1",
  "ls -l .env",
  "docker compose -f compose.prod.yaml ps",
  "curl -fsS http://localhost/health"
]}
EOF

COMMAND_ID=$(aws ssm send-command --instance-ids "$INSTANCE_ID" \
  --document-name AWS-RunShellScript --comment "deploy $COMMIT" \
  --parameters file://deploy.json --query Command.CommandId --output text)
echo "$COMMAND_ID"
```

A command ID means AWS accepted the request, not that the deployment worked.
The first deployment took 66 seconds. Read the result:

```bash
aws ssm get-command-invocation --command-id "$COMMAND_ID" \
  --instance-id "$INSTANCE_ID" \
  --query '[Status, StandardOutputContent, StandardErrorContent]' --output text
```

Success shows the status `Success`, five running containers, and
`{"status":"ok"}`. If it shows `InProgress`, wait and run it again.

The first deployment creates the database password on the server, in `.env`
with mode 600. Later deployments keep that file, because the database volume
keeps the password it was created with. The password is not in the
repository, the template, the user data or the command output.

Open the application at:

```bash
aws cloudformation describe-stacks --stack-name forgequeue \
  --query "Stacks[0].Outputs[?OutputKey=='AppUrl'].OutputValue" --output text
```

To roll back, deploy an earlier commit. That changes the code only. It does
not undo database migrations, and it fails if a newer commit has already
migrated the database, because the earlier code does not know that revision.
In that case, fix the problem in a new commit instead.

### Deploy automatically from GitHub

Every push to `main` that passes CI also runs a `deploy` job:

1. GitHub signs an identity token for the run, and AWS exchanges it for
   credentials that last at most an hour. No AWS key is stored. Only `main` of
   this repository is trusted, through the role in
   `infra/forgequeue-github.yaml`.
2. The job runs one fixed command on the server, the `forgequeue-deploy`
   document in `infra/forgequeue.yaml`. It accepts a commit and an image digest,
   and refuses a commit that is not on `main`.
3. `deploy/deploy.sh` on the server downloads the image, migrates the database,
   switches, and checks the API and workers. If the new version is unhealthy, it
   restores the last healthy one and the job fails.

Without a `forgequeue` stack the job skips. The job output is public, so
application logs stay on the server in `/opt/forgequeue/.deploy.log`.

There is one server, so each deploy has a few seconds of downtime. A rollback
does not undo migrations, so each one must also work with the version before it.

Status: tested end to end against a local server in a container. It has not yet
deployed to AWS.

## Operate

### Change the allowed IP address

A home IP address can change, and the page then times out. Preview the update
before applying it:

```bash
NEW_IP=203.0.113.8   # replace with your new address

aws cloudformation create-change-set --stack-name forgequeue \
  --change-set-name allow-new-ip --use-previous-template \
  --capabilities CAPABILITY_IAM \
  --parameters \
    ParameterKey=AllowedHttpCidr,ParameterValue="$NEW_IP/32" \
    ParameterKey=VpcId,UsePreviousValue=true \
    ParameterKey=SubnetId,UsePreviousValue=true \
    ParameterKey=ImageId,UsePreviousValue=true
aws cloudformation wait change-set-create-complete \
  --stack-name forgequeue --change-set-name allow-new-ip
aws cloudformation describe-change-set --stack-name forgequeue \
  --change-set-name allow-new-ip --include-property-values \
  --query 'Changes[].ResourceChange.[LogicalResourceId,Action,Replacement]' --output text
```

Continue only if the single line printed is
`WebSecurityGroup  Modify  False`:

```bash
aws cloudformation execute-change-set --stack-name forgequeue \
  --change-set-name allow-new-ip
```

Without `--include-property-values`, the preview also lists `LaunchTemplate`
and `AppInstance`, because CloudFormation then reports everything that refers
to the security group as possibly changing.

**Keep `ImageId` on its previous value.** A new image creates a new launch
template version, and a new version replaces the instance. That destroys the
PostgreSQL and Redis data. The preview with property values does not warn
about this: for an image change it lists only `LaunchTemplate`. The same
applies to any other edit to the launch template, including its user data.

### Read logs

Open a shell on the instance, with no SSH:

```bash
aws ssm start-session --target "$INSTANCE_ID"
```

Then, on the instance:

```bash
sudo -i
cd /opt/forgequeue
docker compose -f compose.prod.yaml logs --tail 100 api worker
docker compose -f compose.prod.yaml ps
docker compose -f compose.prod.yaml exec api python -m app.dlq list
```

Container logs are capped at three 10 MB files each. The bootstrap log is
`/var/log/cloud-init-output.log`, and the last deployment's log is
`/var/log/forgequeue-deploy.log`.

### Troubleshooting

| Symptom | Likely cause | What to do |
| --- | --- | --- |
| The page times out | Your IP address changed | [Change the allowed IP](#change-the-allowed-ip-address) |
| A result link returns 403 | The presigned URL is over 5 minutes old | Open the result from the dashboard again |
| The stack rolls back on `AppInstance` | The bootstrap failed or took over 15 minutes | Create it with `--disable-rollback`, read the bootstrap log, then delete it |
| A command ends as `Failed` with `AccessDenied` | The caller was refused, not the instance | Send it from CloudShell, as described below |

During this deployment, commands sent through the AWS MCP server, a connector
for AI tools, were accepted and then ended with `AccessDenied`. The same kind
of command sent from CloudShell in the same account succeeded. The cause was
not found.

## Tear down

**This permanently deletes the database and every uploaded image.** Download
anything you want to keep first.

1. Note the bucket name, because the stack's outputs disappear with it:

   ```bash
   aws cloudformation describe-stacks --stack-name forgequeue \
     --query "Stacks[0].Outputs[?OutputKey=='BucketName'].OutputValue" --output text
   ```

2. Delete the stack. This removes the instance, its disk, its public address,
   the role and the firewall rule, which ends the hourly charges:

   ```bash
   aws cloudformation delete-stack --stack-name forgequeue
   aws cloudformation wait stack-delete-complete --stack-name forgequeue
   ```

3. Delete the bucket in the [S3 console](https://console.aws.amazon.com/s3/):
   select it, choose **Empty**, confirm, then choose **Delete**. Use
   **Empty** rather than `aws s3 rm`, because the bucket is versioned and
   `aws s3 rm` leaves the old versions behind.

4. Check that nothing is left. The first command should print nothing, and
   the second should say that the stack does not exist:

   ```bash
   aws s3 ls | grep forgequeue
   aws cloudformation describe-stacks --stack-name forgequeue
   ```

Keep the budget. It costs nothing and covers the whole account.

## What was tested

Tested on the real deployment on 2026-12-19, at commit `1e8ec43`:

| Check | Result |
| --- | --- |
| Application deployment, including the image build | 66 seconds |
| PNG and JPEG uploads, from upload to thumbnail | Both completed, in the correct format |
| Objects in S3 | Encrypted, with correct content types |
| Result endpoint | 302 redirect to a working presigned URL |
| Same object without a signature | 403 |
| Presigned URL over plain HTTP | 403 |
| PNG sent as a JPEG | Rejected with 400 |
| Credential source in both worker logs | The instance role |
| Request from the allowed address | 200 |
| Request from another address (CloudShell) | Timed out |
| Ports 22, 5432 and 6379 from the allowed address | Timed out |
| Instance reboot | Health check answered again about 23 seconds after it stopped. Earlier jobs were intact and a new job completed |
| Stack deletion | Completed in 38 seconds. The bucket was kept, as designed |
| Bucket deletion | All 14 object versions and the bucket were removed. No instance, disk, address or bucket was left |

Not tested:

- **Setup and teardown commands as written here.** The same operations were
  run with the same settings, but through the AWS API rather than by pasting
  these commands or using the S3 console.
- **An update to a newer commit.** Only the first deployment was run.
- **Applying an IP address change.** It was previewed, not executed.
- **Load.** The benchmark figures in the README are from a development
  machine, not from this instance.

## Known limits

- The site uses plain HTTP, so traffic between the browser and the instance
  is not encrypted. Use test images only.
- The application has no accounts, rate limits or storage quota. Do not open
  port 80 to everyone.
- There are no database backups. PostgreSQL and Redis live on the instance's
  disk, which is deleted with the instance.
- The image is built on the instance, and dependency versions are not locked,
  so building the same commit later can install different versions.
- `/health` reports only that the API process is running. It does not check
  PostgreSQL or Redis.
