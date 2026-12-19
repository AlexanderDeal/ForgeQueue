#!/bin/sh
# Writes the .env file that compose.prod.yaml reads, with a freshly
# generated database password. Run it once on the server, from the
# repository folder:
#
#   deploy/create-env.sh <bucket> <region>
#
# The password is generated on the server and never leaves it: it is not in
# the repository, the CloudFormation template or EC2 user data, all of which
# other people or AWS APIs can read.
set -eu

if [ "$#" -ne 2 ]; then
    echo "usage: $0 <s3-bucket> <aws-region>" >&2
    exit 2
fi
bucket=$1
region=$2
env_file=${ENV_FILE:-.env}

# Never overwrite: the Postgres volume keeps the password it was created
# with, so a new password would lock the application out of its own data.
if [ -e "$env_file" ]; then
    echo "$env_file already exists; refusing to replace its password" >&2
    exit 1
fi

# 32 random bytes as hex: 256 bits, and no characters that need quoting.
password=$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')
if [ "${#password}" -ne 64 ]; then
    echo "could not generate a password" >&2
    exit 1
fi

# umask 077 creates the file as mode 600 from the start, so there is no
# moment when other users on the machine could read it.
umask 077
{
    echo "FORGEQUEUE_DB_PASSWORD=$password"
    echo "FORGEQUEUE_S3_BUCKET=$bucket"
    echo "FORGEQUEUE_S3_REGION=$region"
} > "$env_file"
echo "wrote $env_file"
