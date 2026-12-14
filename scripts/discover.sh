#!/usr/bin/env bash
# Read-only discovery of the GovEase workshop resources. Changes nothing.
# Run from the project root in Git Bash / UCRT64: bash scripts/discover.sh
set -uo pipefail
export AWS_REGION="${AWS_REGION:-us-west-2}" AWS_DEFAULT_REGION="${AWS_REGION:-us-west-2}"
export MSYS_NO_PATHCONV=1   # keep /app/workshop/... from being rewritten into Windows paths
FUNCTION="${TOOL_LAMBDA:-workshop-govease-tools}"

echo "== Caller"; aws sts get-caller-identity --query Arn --output text
echo; echo "== SSM parameters under /app/workshop"
aws ssm get-parameters-by-path --path /app/workshop --recursive --query "Parameters[].[Name,Value]" --output text

param() { aws ssm get-parameter --name "$1" --query Parameter.Value --output text 2>/dev/null | tr -d '\r'; }
for p in services-table applications-table records-table; do
  name="$(param "/app/workshop/govease/$p")"
  echo; echo "== $p: ${name:-<not set>}"
  [ -n "$name" ] || continue
  aws dynamodb describe-table --table-name "$name" \
    --query "Table.{Status:TableStatus,Keys:KeySchema,Items:ItemCount,Indexes:GlobalSecondaryIndexes[].IndexName}" --output json
  echo "-- first 3 items"
  aws dynamodb scan --table-name "$name" --max-items 3 --output json --query "Items"
done

echo; echo "== Documents bucket"
bucket="$(param /app/workshop/govease/documents-bucket)"
[ -n "$bucket" ] && aws s3 ls "s3://$bucket/" --recursive | head -20

echo; echo "== Lambda $FUNCTION"
aws lambda get-function-configuration --function-name "$FUNCTION" \
  --query "{Runtime:Runtime,Role:Role,Timeout:Timeout,Env:Environment.Variables,LastModified:LastModified}" --output json

role="$(aws lambda get-function-configuration --function-name "$FUNCTION" --query Role --output text 2>/dev/null | tr -d '\r')"
if [ -n "$role" ]; then
  echo; echo "== Role policies (may be denied in event accounts)"
  aws iam list-attached-role-policies --role-name "${role##*/}" --output text 2>&1 | head -20
  aws iam list-role-policies --role-name "${role##*/}" --output text 2>&1 | head -20
fi
