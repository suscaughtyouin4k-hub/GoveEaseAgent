# GovEase: AWS resources and permissions needed from the workshop organizer

Account `349194017780`, region `us-west-2`, participant role `WSParticipantRole` (session `Participant`).
Checked on 2026-12-13 with side-effect-free probes: requests against non-existent resources, or writes
that cannot change anything (for example an existing username or a no-overwrite parameter). An
"AccessDenied" answer means not permitted; "not found" / "already exists" means permitted.
`iam:SimulatePrincipalPolicy` is itself denied, so every result below comes from these probes.

**AWS deployment of the GovEase backend is not complete.** Until the items below are provided, use LOCAL
mode (see README.md, "Local development").

## Current state (read only, nothing was changed)
| Resource | State |
|---|---|
| DynamoDB `workshop-govease-citizens`, `-applications`, `-services` | exist, 4 items each, unchanged |
| DynamoDB `workshop-govease-records` | **missing** (cannot be created by the participant) |
| Lambda `workshop-govease-tools` | original workshop code (1,421 bytes); the GovEase backend is not deployed |
| Lambda role `workshop-lambda-role` | DynamoDB Get/Put/Update/Query/Scan/Batch on `workshop-*`; SSM Get; S3 Get/Put/List on `workshop-*`; Textract, Translate, SNS Publish |
| SSM `/app/workshop/govease/` | `applications-table`, `citizens-table`, `services-table`, `documents-bucket`, `data-source-id`, `knowledge-base-id`, `status-topic-arn`; **missing** `records-table`, `cognito-user-pool-id`, `web-client-id` |
| Cognito pool `workshop-gateway-auth` (`us-west-2_Hs6OT2JMD`) | public sign-up allowed, strong password policy, **email auto-verification off**; client `workshop-web` (`5m9tl3laeabmesk8curauujr74`, no secret, `USER_PASSWORD_AUTH`) |
| AgentCore runtimes | `GovEaseProject_default_GovEaseAgent`, `AgentCoreProject_default_GovEaseAgent` (and one of another project) |

## Blockers (organizer action needed)
| # | Needed | Why | Probe result | Organizer action |
|---|---|---|---|---|
| 1 | DynamoDB table `workshop-govease-records`: key `pk` (S, hash) + `sk` (S, range); GSIs `gsi1`, `gsi2`, `gsi3` with keys `gsiNpk` / `gsiNsk` (S), projection ALL; on-demand; PITR on | Stores user profiles and roles, citizens, documents, renewals, tasks, payments, tickets, appointments, notifications, audit | `dynamodb:CreateTable` **denied** (any name, including `workshop-govease-users`) | Create the table (command below) or allow `dynamodb:CreateTable` on `table/workshop-govease-records` |
| 2 | Lambda role `workshop-lambda-role`: `dynamodb:DeleteItem`, `dynamodb:ConditionCheckItem` on the GovEase tables; `s3:DeleteObject` on the documents bucket; `ssm:PutParameter` on `renewal-settings` and `departments` | The backend's transactions delete uniqueness locks and check conditions; rejected uploads are deleted; administrators save settings | `iam:PutRolePolicy` **denied** | Attach `iam/govease-tools-lambda-policy.json` (fill in REGION, ACCOUNT_ID, DOCUMENTS_BUCKET) as an inline policy |
| 3 | SSM parameters `records-table`, `cognito-user-pool-id`, `web-client-id` under `/app/workshop/govease/` | The backend reads its configuration there | `ssm:PutParameter` **denied** | Create them, or allow `ssm:PutParameter` under `/app/workshop/govease/*`. (Workaround available to participants: Lambda environment variables `RECORDS_TABLE`, `COGNITO_USER_POOL_ID`, `COGNITO_WEB_CLIENT_ID`, because `lambda:UpdateFunctionConfiguration` is allowed.) |
| 4 | Cognito email auto-verification on `workshop-gateway-auth` | Without it, citizens who register in the portal get no code and stay unconfirmed, so public registration cannot complete | `cognito-idp:UpdateUserPool` **denied**; `AdminConfirmSignUp` **denied** | Add `email` to the pool's auto-verified attributes |
| 5 | Cognito `AdminDisableUser`, `AdminEnableUser`, `AdminUserGlobalSignOut`, `AdminUpdateUserAttributes` for the web server's credentials | Disabling a staff account should also block sign-in and end sessions in Cognito (GovEase already blocks disabled profiles in the backend) | **denied** (`AdminCreateUser` and `AdminSetUserPassword` are allowed) | Allow these on the pool, or accept that disabling is enforced by GovEase only |
| 6 | Read access to the documents bucket configuration (`s3:GetBucketPublicAccessBlock`, `s3:GetEncryptionConfiguration`) | To confirm the bucket is private and encrypted | **denied** | Confirm Block Public Access and default encryption on `workshop-govease-documents-349194017780-us-west-2` |
| 7 | (Optional) IAM role for EventBridge Scheduler, SES identity, SNS SMS | Scheduled reminders and email/SMS delivery (`scripts/configure_notifications.sh`) | not probed (needs `iam:CreateRole`; participant IAM writes are denied) | Create the scheduler role or run the script as an administrator |

## Permitted for the participant (verified)
DynamoDB read and item writes on the existing tables; Cognito `ListUsers`, `DescribeUserPool`,
`AdminCreateUser`, `AdminSetUserPassword`; Lambda `UpdateFunctionCode`, `UpdateFunctionConfiguration`;
SSM `GetParameter(s)`; S3 `HeadBucket`, `GetObject`; Textract `AnalyzeDocument`; Translate `TranslateText`;
AgentCore `ListAgentRuntimes`.

## Commands for the organizer (administrator credentials)
```bash
REGION=us-west-2
aws dynamodb create-table --region $REGION --table-name workshop-govease-records --billing-mode PAY_PER_REQUEST \
  --attribute-definitions AttributeName=pk,AttributeType=S AttributeName=sk,AttributeType=S \
    AttributeName=gsi1pk,AttributeType=S AttributeName=gsi1sk,AttributeType=S \
    AttributeName=gsi2pk,AttributeType=S AttributeName=gsi2sk,AttributeType=S \
    AttributeName=gsi3pk,AttributeType=S AttributeName=gsi3sk,AttributeType=S \
  --key-schema AttributeName=pk,KeyType=HASH AttributeName=sk,KeyType=RANGE \
  --global-secondary-indexes \
    '[{"IndexName":"gsi1","KeySchema":[{"AttributeName":"gsi1pk","KeyType":"HASH"},{"AttributeName":"gsi1sk","KeyType":"RANGE"}],"Projection":{"ProjectionType":"ALL"}},
      {"IndexName":"gsi2","KeySchema":[{"AttributeName":"gsi2pk","KeyType":"HASH"},{"AttributeName":"gsi2sk","KeyType":"RANGE"}],"Projection":{"ProjectionType":"ALL"}},
      {"IndexName":"gsi3","KeySchema":[{"AttributeName":"gsi3pk","KeyType":"HASH"},{"AttributeName":"gsi3sk","KeyType":"RANGE"}],"Projection":{"ProjectionType":"ALL"}}]'
aws dynamodb update-continuous-backups --region $REGION --table-name workshop-govease-records \
  --point-in-time-recovery-specification PointInTimeRecoveryEnabled=true
aws ssm put-parameter --region $REGION --type String --name /app/workshop/govease/records-table --value workshop-govease-records
aws ssm put-parameter --region $REGION --type String --name /app/workshop/govease/cognito-user-pool-id --value us-west-2_Hs6OT2JMD
aws ssm put-parameter --region $REGION --type String --name /app/workshop/govease/web-client-id --value 5m9tl3laeabmesk8curauujr74
# Lambda role policy: fill in the placeholders first
sed -e "s/REGION/$REGION/g" -e "s/ACCOUNT_ID/349194017780/g" \
    -e "s/DOCUMENTS_BUCKET/workshop-govease-documents-349194017780-us-west-2/g" iam/govease-tools-lambda-policy.json > /tmp/govease-policy.json
aws iam put-role-policy --role-name workshop-lambda-role --policy-name govease-backend-access \
  --policy-document file:///tmp/govease-policy.json
# Email verification: UpdateUserPool resets settings it is not given; use the participant's
# scripts/setup_auth_module.py --apply --enable-email-verification with administrator credentials, which
# copies every current setting and adds only email auto-verification (it saves a backup first).
```

## After the organizer has done this
```bash
python scripts/setup_auth_module.py            # every line should be OK
python scripts/deploy_lambda.py --apply        # saves the original code to govease-tools.zip.previous
python scripts/link_existing_citizens.py --apply
python scripts/create_demo_staff.py --apply
python scripts/grant_admin.py --email <your email> --apply
python scripts/list_users.py
agentcore deploy                               # agent prompts and the Gateway tool schema
```
