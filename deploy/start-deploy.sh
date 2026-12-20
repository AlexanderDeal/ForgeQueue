#!/bin/sh
# Asks AWS to deploy a published image, waits, and reports the result:
#
#   deploy/start-deploy.sh <commit> <sha256:digest>
#
# GitHub Actions runs this after signing in to AWS. The server does the work,
# through the one command that the GitHub role may run. Without a server it
# skips, so main stays green while the application stack is deleted. Every
# other problem fails.
set -eu

stack=${APP_STACK:-forgequeue}
# 20 minutes in total. The server gives up on a deploy after 15.
poll_limit=${POLL_LIMIT:-240}

if [ "$#" -ne 2 ] || [ -z "$1" ] || [ -z "$2" ]; then
    echo "usage: $0 <commit> <sha256:digest>" >&2
    exit 2
fi
commit=$1
digest=$2

error() {
    # An annotation holds one line.
    echo "::error::$(printf '%s' "$*" | tr '\n' ' ')"
    exit 1
}

if ! instance=$(aws cloudformation describe-stacks --stack-name "$stack" \
    --query "Stacks[0].Outputs[?OutputKey=='InstanceId'].OutputValue" \
    --output text 2>&1); then
    case $instance in
        *"(ValidationError)"*"Stack with id $stack does not exist"*)
            echo "::notice::No server is running, so nothing was deployed"
            exit 0 ;;
    esac
    error "could not look up the $stack stack: $instance"
fi
case $instance in
    i-*) echo "::add-mask::$instance" ;;
    *) error "the $stack stack has no instance yet" ;;
esac

# --timeout-seconds is how long the server may take to pick the command up.
if ! command_id=$(aws ssm send-command \
    --document-name "$stack-deploy" \
    --instance-ids "$instance" \
    --parameters "{\"Commit\":[\"$commit\"],\"Digest\":[\"$digest\"]}" \
    --timeout-seconds 120 \
    --comment "deploy $commit" \
    --query Command.CommandId --output text 2>&1); then
    error "AWS did not accept the deploy: $command_id"
fi
echo "Deploying $commit, command $command_id"

invocation() { # <query>
    aws ssm get-command-invocation --command-id "$command_id" \
        --instance-id "$instance" --query "$1" --output text 2>&1
}

polls=0
while :; do
    polls=$((polls + 1))
    [ "$polls" -le "$poll_limit" ] || error "no result from the server in time"
    sleep 5
    if ! result=$(invocation '[Status, ResponseCode]'); then
        # For a moment after sending, AWS may not know the command yet.
        case $result in
            *InvocationDoesNotExist*) continue ;;
        esac
        error "could not read the result: $result"
    fi
    status=$(echo "$result" | cut -f1)
    code=$(echo "$result" | cut -f2)
    case $status in
        Pending | InProgress | Delayed | Cancelling) ;;
        *) break ;;
    esac
done

# Only deploy.sh's own short messages. Application logs stay on the server.
invocation '[StandardOutputContent, StandardErrorContent]' || true

case $status/$code in
    Success/*) echo "::notice::Deployed $commit" ;;
    Failed/1) error "Deploy failed, but the server still runs what it ran before" ;;
    Failed/3) error "Deploy failed, and the application may be down" ;;
    *) error "Deploy ended as $status with code $code; check the server" ;;
esac
