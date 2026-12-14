#!/usr/bin/env bash
# Configure web sign-in for GovEase.
#
#   bash scripts/configure_web_auth.sh            # report only, plus create missing SSM parameters
#   bash scripts/configure_web_auth.sh --apply    # also enable self sign-up and email verification
#
# Always: creates /app/workshop/govease/cognito-user-pool-id and /web-client-id if missing
# (never overwrites), so the Lambda can verify web tokens.
# With --apply: updates the user pool so citizens can sign up, verify their email with a code,
# and reset passwords by email. UpdateUserPool resets any setting it is not given, so this
# script copies every current setting from DescribeUserPool and changes only those three.
set -euo pipefail
export AWS_REGION="${AWS_REGION:-us-west-2}" AWS_DEFAULT_REGION="${AWS_REGION:-us-west-2}"
export MSYS_NO_PATHCONV=1
POOL_NAME="${COGNITO_POOL:-workshop-gateway-auth}"
WEB_CLIENT_NAME="${WEB_CLIENT_NAME:-workshop-web}"
APPLY="${1:-}"

PY=""
for c in python3 python; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)" >/dev/null 2>&1; then
    PY="$c"; break
  fi
done
[ -n "$PY" ] || { echo "ERROR: Python 3 is required." >&2; exit 1; }

POOL_ID="$(aws cognito-idp list-user-pools --max-results 60 --query "UserPools[?Name=='$POOL_NAME'].Id | [0]" --output text | tr -d '\r')"
[ -n "$POOL_ID" ] && [ "$POOL_ID" != "None" ] || { echo "ERROR: user pool $POOL_NAME not found." >&2; exit 1; }
CLIENT_ID="$(aws cognito-idp list-user-pool-clients --user-pool-id "$POOL_ID" --max-results 60 --query "UserPoolClients[?ClientName=='$WEB_CLIENT_NAME'].ClientId | [0]" --output text | tr -d '\r')"
[ -n "$CLIENT_ID" ] && [ "$CLIENT_ID" != "None" ] || { echo "ERROR: app client $WEB_CLIENT_NAME not found." >&2; exit 1; }
echo "Pool: $POOL_ID  Web client: $CLIENT_ID"

put_param() {
  if aws ssm get-parameter --name "$1" >/dev/null 2>&1; then
    echo "SSM $1 already set: $(aws ssm get-parameter --name "$1" --query Parameter.Value --output text | tr -d '\r')"
  else
    aws ssm put-parameter --name "$1" --type String --value "$2" >/dev/null && echo "Created SSM $1 = $2"
  fi
}
put_param /app/workshop/govease/cognito-user-pool-id "$POOL_ID"
put_param /app/workshop/govease/web-client-id "$CLIENT_ID"

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
aws cognito-idp describe-user-pool --user-pool-id "$POOL_ID" --output json > "$TMP/pool.json"
"$PY" - "$TMP/pool.json" "$TMP/update.json" "$APPLY" <<'PYCFG'
import json, sys
pool = json.load(open(sys.argv[1], encoding="utf-8"))["UserPool"]
apply = sys.argv[3] == "--apply"
admin_only = pool.get("AdminCreateUserConfig", {}).get("AllowAdminCreateUserOnly", False)
print("Current settings:")
print("  Self sign-up allowed:      ", not admin_only)
print("  Auto-verified attributes:  ", pool.get("AutoVerifiedAttributes") or "none (no verification code is sent)")
print("  Account recovery:          ", [m["Name"] for m in pool.get("AccountRecoverySetting", {}).get("RecoveryMechanisms", [])] or "default")
print("  Email sending:             ", pool.get("EmailConfiguration", {}).get("EmailSendingAccount", "COGNITO_DEFAULT"),
      "(the Cognito default sender allows about 50 emails a day)")
print("  Password policy:           ", pool.get("Policies", {}).get("PasswordPolicy"))
ready = (not admin_only) and "email" in (pool.get("AutoVerifiedAttributes") or [])
if ready:
    print("Self sign-up and email verification are already enabled. Nothing to change.")
    sys.exit(0)
if not apply:
    print("\nTo enable self sign-up, email verification and email password reset, re-run with --apply.")
    sys.exit(0)
# Copy every setting UpdateUserPool accepts, then change only what sign-up needs.
keys = ["Policies", "DeletionProtection", "LambdaConfig", "AutoVerifiedAttributes", "VerificationMessageTemplate",
        "SmsAuthenticationMessage", "UserAttributeUpdateSettings", "MfaConfiguration", "DeviceConfiguration",
        "EmailConfiguration", "SmsConfiguration", "UserPoolTags", "AdminCreateUserConfig", "UserPoolAddOns",
        "AccountRecoverySetting", "PoolName", "UserPoolTier"]
update = {k: pool[k] for k in keys if k in pool}
update["UserPoolId"] = pool["Id"]
update["AutoVerifiedAttributes"] = sorted(set(update.get("AutoVerifiedAttributes", [])) | {"email"})
acu = dict(update.get("AdminCreateUserConfig", {}))
acu.pop("UnusedAccountValidityDays", None)  # deprecated; conflicts with the password policy setting
acu["AllowAdminCreateUserOnly"] = False
update["AdminCreateUserConfig"] = acu
update.setdefault("AccountRecoverySetting", {"RecoveryMechanisms": [{"Priority": 1, "Name": "verified_email"}]})
json.dump(update, open(sys.argv[2], "w", encoding="utf-8"))
print("\nApplying: self sign-up on, email auto-verification on, other settings unchanged.")
PYCFG

if [ "$APPLY" = "--apply" ] && [ -s "$TMP/update.json" ]; then
  cp "$TMP/pool.json" "./cognito-pool-backup-$(date +%Y%m%d%H%M%S).json"
  echo "Saved the current pool settings to ./cognito-pool-backup-*.json"
  aws cognito-idp update-user-pool --cli-input-json "file://$TMP/update.json"
  echo "User pool updated."
fi
