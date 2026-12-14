#!/usr/bin/env bash
# Create the GovEase records table and its SSM parameter if they do not exist.
# Idempotent and additive: it never modifies or deletes existing tables or parameters.
# Run from the project root: bash scripts/provision_records_table.sh
set -euo pipefail
export AWS_REGION="${AWS_REGION:-us-west-2}" AWS_DEFAULT_REGION="${AWS_REGION:-us-west-2}"
export MSYS_NO_PATHCONV=1
TABLE="${RECORDS_TABLE:-workshop-govease-records}"
PARAM="/app/workshop/govease/records-table"

existing="$(aws ssm get-parameter --name "$PARAM" --query Parameter.Value --output text 2>/dev/null | tr -d '\r' || true)"
if [ -n "$existing" ] && [ "$existing" != "$TABLE" ]; then
  echo "SSM $PARAM already points to '$existing'. Using that table name."
  TABLE="$existing"
fi

if aws dynamodb describe-table --table-name "$TABLE" >/dev/null 2>&1; then
  echo "Table $TABLE already exists. Not changing it."
else
  echo "Creating table $TABLE"
  gsi() { printf '{"IndexName":"gsi%s","KeySchema":[{"AttributeName":"gsi%spk","KeyType":"HASH"},{"AttributeName":"gsi%ssk","KeyType":"RANGE"}],"Projection":{"ProjectionType":"ALL"}}' "$1" "$1" "$1"; }
  attrs=""
  for a in pk sk gsi1pk gsi1sk gsi2pk gsi2sk gsi3pk gsi3sk; do attrs="$attrs AttributeName=$a,AttributeType=S"; done
  # shellcheck disable=SC2086
  aws dynamodb create-table --table-name "$TABLE" --billing-mode PAY_PER_REQUEST \
    --attribute-definitions $attrs \
    --key-schema AttributeName=pk,KeyType=HASH AttributeName=sk,KeyType=RANGE \
    --global-secondary-indexes "[$(gsi 1),$(gsi 2),$(gsi 3)]" \
    --tags Key=workshop-team,Value=govease Key=app,Value=govease >/dev/null
  aws dynamodb wait table-exists --table-name "$TABLE"
  echo "Table $TABLE is active."
fi

if aws dynamodb update-continuous-backups --table-name "$TABLE" \
     --point-in-time-recovery-specification PointInTimeRecoveryEnabled=true >/dev/null 2>&1; then
  echo "Point-in-time recovery enabled."
else
  echo "Could not enable point-in-time recovery (not permitted or already set). Continuing."
fi

if [ -z "$existing" ]; then
  aws ssm put-parameter --name "$PARAM" --type String --value "$TABLE" \
    --description "GovEase records table (citizens, users, documents, ...)" >/dev/null
  echo "Created SSM parameter $PARAM = $TABLE"
else
  echo "SSM parameter $PARAM already set."
fi
