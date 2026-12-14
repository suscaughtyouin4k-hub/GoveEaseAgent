#!/usr/bin/env bash
# Set up GovEase notifications: EventBridge Scheduler schedules for the jobs, and optionally email (SES)
# and SMS (SNS). Safe to run again.
#
#   bash scripts/configure_notifications.sh                     # schedules only: in-app notifications
#   EMAIL_FROM=noreply@example.com bash scripts/configure_notifications.sh      # + email through SES
#   EMAIL_FROM=... SMS_ENABLED=true bash scripts/configure_notifications.sh     # + SMS through SNS
#
# What it creates:
#   - IAM role govease-scheduler-invoke (trusted by scheduler.amazonaws.com) that may invoke only the
#     tools Lambda;
#   - schedule govease-expiry-reminders: every day 05:00 UTC, job expiry_reminders;
#   - schedule govease-notification-dispatch: every 5 minutes, job dispatch_notifications;
#   - with EMAIL_FROM: an SES identity verification request, and an inline policy on the Lambda role
#     allowing ses:SendEmail from that address only; with SMS_ENABLED=true: sns:Publish for SMS;
#   - SSM parameter /app/workshop/govease/notification-settings.
# Without SES/SNS (or if your workshop account does not allow them) nothing else is needed: notifications
# stay in the app's notification centre, and each delivery is recorded as "not available".
# SES starts in the sandbox: it only sends to verified addresses until production access is granted.
set -euo pipefail

REGION="${AWS_REGION:-us-west-2}"
FUNCTION="${GOVEASE_TOOLS_FUNCTION:-workshop-govease-tools}"
EMAIL_FROM="${EMAIL_FROM:-}"
SMS_ENABLED="${SMS_ENABLED:-false}"
SCHEDULER_ROLE="govease-scheduler-invoke"

ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
FUNCTION_ARN=$(aws lambda get-function --function-name "$FUNCTION" --region "$REGION" \
  --query Configuration.FunctionArn --output text)
LAMBDA_ROLE=$(aws lambda get-function --function-name "$FUNCTION" --region "$REGION" \
  --query Configuration.Role --output text | awk -F/ '{print $NF}')
echo "Lambda: $FUNCTION_ARN (role $LAMBDA_ROLE)"

# ---- scheduler role ------------------------------------------------------------------------------
TRUST=$(cat <<JSON
{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"scheduler.amazonaws.com"},
 "Action":"sts:AssumeRole","Condition":{"StringEquals":{"aws:SourceAccount":"$ACCOUNT"}}}]}
JSON
)
if ! aws iam get-role --role-name "$SCHEDULER_ROLE" >/dev/null 2>&1; then
  aws iam create-role --role-name "$SCHEDULER_ROLE" --assume-role-policy-document "$TRUST" >/dev/null
  echo "Created role $SCHEDULER_ROLE"
fi
aws iam put-role-policy --role-name "$SCHEDULER_ROLE" --policy-name invoke-govease-tools --policy-document \
  "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Action\":\"lambda:InvokeFunction\",\"Resource\":[\"$FUNCTION_ARN\",\"$FUNCTION_ARN:*\"]}]}"
ROLE_ARN="arn:aws:iam::$ACCOUNT:role/$SCHEDULER_ROLE"
sleep 10  # IAM propagation

# ---- schedules ---------------------------------------------------------------------------------------
schedule() {  # name expression job
  local target
  target="{\"Arn\":\"$FUNCTION_ARN\",\"RoleArn\":\"$ROLE_ARN\",\"Input\":\"{\\\"source\\\":\\\"govease.scheduler\\\",\\\"job\\\":\\\"$3\\\"}\",\"RetryPolicy\":{\"MaximumRetryAttempts\":2}}"
  if aws scheduler get-schedule --name "$1" --region "$REGION" >/dev/null 2>&1; then
    aws scheduler update-schedule --name "$1" --region "$REGION" --schedule-expression "$2" \
      --schedule-expression-timezone UTC --flexible-time-window Mode=OFF --target "$target" >/dev/null
    echo "Updated schedule $1 ($2)"
  else
    aws scheduler create-schedule --name "$1" --region "$REGION" --schedule-expression "$2" \
      --schedule-expression-timezone UTC --flexible-time-window Mode=OFF --target "$target" >/dev/null
    echo "Created schedule $1 ($2)"
  fi
}
schedule govease-expiry-reminders "cron(0 5 * * ? *)" expiry_reminders
schedule govease-notification-dispatch "rate(5 minutes)" dispatch_notifications

# ---- optional email and SMS ------------------------------------------------------------------------------
STATEMENTS=""
if [ -n "$EMAIL_FROM" ]; then
  aws ses verify-email-identity --email-address "$EMAIL_FROM" --region "$REGION"
  echo "SES: verification email sent to $EMAIL_FROM. Click the link before emails can be sent."
  STATEMENTS="{\"Effect\":\"Allow\",\"Action\":[\"ses:SendEmail\"],\"Resource\":\"*\",\"Condition\":{\"StringEquals\":{\"ses:FromAddress\":\"$EMAIL_FROM\"}}}"
fi
if [ "$SMS_ENABLED" = "true" ]; then
  # SNS SMS publishing to phone numbers cannot be limited to a resource ARN.
  STATEMENTS="${STATEMENTS:+$STATEMENTS,}{\"Effect\":\"Allow\",\"Action\":\"sns:Publish\",\"Resource\":\"*\"}"
  echo "SNS: SMS enabled. New accounts are in the SMS sandbox (verified numbers only)."
fi
if [ -n "$STATEMENTS" ]; then
  aws iam put-role-policy --role-name "$LAMBDA_ROLE" --policy-name govease-notifications \
    --policy-document "{\"Version\":\"2012-10-17\",\"Statement\":[$STATEMENTS]}"
  echo "Allowed the Lambda role to send notifications"
fi
EMAIL_JSON=null
[ -n "$EMAIL_FROM" ] && EMAIL_JSON="\"$EMAIL_FROM\""
SETTINGS="{\"email_from\": $EMAIL_JSON, \"sms_enabled\": $SMS_ENABLED, \"max_attempts\": 3}"
aws ssm put-parameter --name /app/workshop/govease/notification-settings --type String --overwrite \
  --value "$SETTINGS" --region "$REGION" >/dev/null
echo "Notification settings: $SETTINGS"
echo "Done. Run a job now from the Administration Portal (Notifications) or:"
echo "  aws lambda invoke --function-name $FUNCTION --payload '{\"source\":\"govease.scheduler\",\"job\":\"expiry_reminders\"}' --cli-binary-format raw-in-base64-out /dev/stdout"
