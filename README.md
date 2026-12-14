# GovEase Document Renewal and Issuance System

GovEase is an AWS workshop project: citizens manage their identity documents, plan and request renewals,
pay (simulated) and receive renewed documents; renewal-centre staff review, approve and issue them; an AI
assistant on Amazon Bedrock AgentCore helps both. All people, documents, fees and payments in this
repository are synthetic or demonstration values. Nothing here is an official government service.

## Contents
- [Architecture](#architecture)
- [Repository layout](#repository-layout)
- [Deployment status](#deployment-status)
- [Installation (local)](#installation-local)
- [LOCAL development mode (SQLite)](#local-development-mode-sqlite)
- [Configuration](#configuration)
- [AWS resources](#aws-resources)
- [AWS permission requirements](#aws-permission-requirements)
- [Deployment steps](#deployment-steps)
- [Test accounts](#test-accounts)
- [Running the tests](#running-the-tests)
- [Security model](#security-model)
- [Known limitations](#known-limitations)

## Architecture
```
Citizen Portal (web-ui/app.py)          Administration Portal (web-ui/admin_app.py)   Queue screen (queue_screen.py)
        |  Cognito sign-in (USER_PASSWORD_AUTH, workshop-web client)          |                    | no sign-in
        |  access token on every call                                          |                    |
        +---------------------- AWS Lambda workshop-govease-tools (lambda_functions/govease) ------+
        |                         handler.py -> govease_core (service, agent_tools, notifications, lifecycle, ...)
        |                         DynamoDB: workshop-govease-records (single table), -services, -applications
        |                         S3 (private documents bucket), Textract, Translate, SSM, SES/SNS (optional)
        |
        +-- Bedrock AgentCore Runtime GovEaseAgent (app/GovEaseAgent) -- AgentCore Gateway workshop-gateway (MCP)
                                   prompts.py, ActorContextHook                    target "govease" -> same Lambda,
                                                                                  schema tool_specs/govease.json
EventBridge Scheduler: govease-expiry-reminders (daily) and govease-notification-dispatch (5 min) -> same Lambda
```
Web calls carry the user's Cognito access token; the Lambda verifies it (issuer, client, token use,
Cognito GetUser) and derives the user. Agent calls come through the Gateway with the user id set by the
runtime from the verified web session. Every tool checks role, status and ownership in the backend.

## Repository layout
| Path | What it is |
|---|---|
| `lambda_functions/govease/handler.py` | Lambda entry: tool routing, `TOOLS` (agent tools), confirmation gate, scheduler entry |
| `lambda_functions/govease/govease_core/` | Backend: `service.py` (citizens, documents, renewals, applications, payments, tasks, walk-ins, dashboards), `agent_tools.py`, `notifications.py`, `lifecycle.py`, `processes.py`, `payments_sim.py`, `documents.py` (S3/Textract), `auth.py`, `identity.py`, `config.py`, `repository.py`, `validation.py` |
| `tool_specs/govease.json` | Gateway tool schema (exactly the tools in `handler.TOOLS`) |
| `app/GovEaseAgent/` | AgentCore runtime: `main.py`, `prompts.py`, `actor_context.py` |
| `agentcore/agentcore.json` | AgentCore project: runtime, memory, OAuth credential, Gateway and Lambda target |
| `web-ui/` | Streamlit portals and `govease_web/` modules (views, admin views, chat, notifications, i18n) |
| `scripts/` | Provisioning, deployment, seeding and operator scripts (see below) |
| `iam/govease-tools-lambda-policy.json` | Recommended least-privilege policy for the Lambda role |
| `samples/synthetic/` | Synthetic, clearly labelled document PDFs |
| `tests/` | 433 automated tests (moto, fake Textract, fake agent, Streamlit AppTest) |
| `.kiro/specs/govease-document-renewal/` | Requirements, design and task list |

## Deployment status
The AWS deployment is **not complete**. The workshop participant role cannot create the records table
`workshop-govease-records`, write SSM parameters, attach the Lambda role policy or change the Cognito user
pool, so the new backend has not been deployed to the Lambda. Details and the exact actions an account
administrator must take are in [AWS_PERMISSION_BLOCKERS.md](AWS_PERMISSION_BLOCKERS.md). Until then, run
GovEase in [LOCAL development mode](#local-development-mode-sqlite).

## Installation (local)
Python 3.12. On Windows use the full path to `python.exe` if it is not on PATH.
```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements-dev.txt     # Linux/macOS: .venv/bin/python
```
Run the portals against your deployed backend (AWS credentials of the web server in the environment):
```bash
cd web-ui
streamlit run app.py --server.address 127.0.0.1 --server.port 8501          # Citizen Portal
streamlit run admin_app.py --server.address 127.0.0.1 --server.port 8502    # Administration Portal
streamlit run queue_screen.py --server.port 8503                            # public walk-in queue (?branch=MAIN&lang=ar)
```
Your existing `web-ui/web_config.json` holds `client_id` and `runtime_arn`. A clean source distribution
includes `web_config.example.json` instead; keep your original configuration when upgrading. The LOCAL
portals work without the AWS client/runtime identifiers.

## LOCAL development mode (SQLite)
LOCAL mode runs the same backend code (`govease_core`) inside the portal process against a SQLite file
instead of DynamoDB. The SQLite store implements the DynamoDB operations the backend uses (conditions,
updates, GSIs, transactions), so validation, authorization, uniqueness locks and audit behave the same in
both modes. The mode is chosen explicitly. GovEase never switches modes on its own when AWS returns an
error, and both portals show the selected mode in a banner. An invalid combination stops the portal with
an error message.

| Env var | Values | Default | Notes |
|---|---|---|---|
| `GOVEASE_STORAGE_MODE` | `aws` \| `local` | `aws` | `local` uses SQLite for all records, users, roles, documents, applications, payments, staff, tasks, processes, walk-ins, appointments, notifications, settings and audit |
| `GOVEASE_AUTH_MODE` | `cognito` \| `local` | `cognito` | `local` requires `GOVEASE_STORAGE_MODE=local` |
| `GOVEASE_FILE_STORE` | `s3` \| `local` | `local` when storage is local, else `s3` | uploaded files are stored under the local directory |
| `GOVEASE_LOCAL_DIR` | path | `.govease-local` in the project root | database, files, outbox and demo password file |
| `GOVEASE_LOCAL_DB` | path | `<GOVEASE_LOCAL_DIR>/govease.db` | SQLite database file |

`.govease-local/` is in `.gitignore`. In LOCAL mode the portal settings (renewal settings, departments,
notification settings) are stored in the SQLite database instead of SSM.

Local authentication (`GOVEASE_AUTH_MODE=local`) is for development only. Passwords are hashed with scrypt.
Sessions, verification codes and reset codes are stored only as hashes. Five failed sign-ins lock the
account for 15 minutes. Disabled accounts cannot sign in. New staff accounts get a temporary password that
must be changed at first sign-in and expires after 7 days. Roles are `CITIZEN`, `STAFF_AGENT` and `ADMIN`,
and every request is authorized in the backend as in AWS mode. No email is sent: verification codes,
reset codes and temporary-password notices are written to `.govease-local/outbox.log`.

Setup (PowerShell, from the project root):
```powershell
$env:GOVEASE_STORAGE_MODE = "local"
$env:GOVEASE_AUTH_MODE = "local"
.\.venv\Scripts\python.exe scripts\init_local_db.py              # creates the database and demo processes (idempotent)
.\.venv\Scripts\python.exe scripts\init_local_db.py --import-aws # optional: also copies services, applications and
                                                                 # citizens CIT-01..04 from the AWS tables (read only)
.\.venv\Scripts\python.exe scripts\init_local_demo_accounts.py   # 1 ADMIN, 3 STAFF_AGENT, 4 CITIZEN (synthetic)
.\.venv\Scripts\python.exe scripts\list_users.py                 # user ID, username, role, status; no secrets
.\.venv\Scripts\python.exe scripts\grant_admin.py --email <email> --apply   # make an existing local user ADMIN
```
Bash: `export GOVEASE_STORAGE_MODE=local GOVEASE_AUTH_MODE=local` and run the same scripts.

The demo accounts are `demo.admin@example.com`, `demo.staff1@example.com` to `demo.staff3@example.com` and
`demo.citizen1@example.com` to `demo.citizen4@example.com`, with random temporary passwords. The passwords
are never printed; they are written to `.govease-local/demo-temporary-passwords.txt`. Read that file, then
delete it. Each account must set a new password at first sign-in. Re-running the script does not change
existing accounts.

Start the portals in the same shell (the environment variables must be set):
```powershell
cd web-ui
..\.venv\Scripts\python.exe -m streamlit run app.py --server.address 127.0.0.1 --server.port 8501        # Citizen Portal
..\.venv\Scripts\python.exe -m streamlit run admin_app.py --server.address 127.0.0.1 --server.port 8502  # Administration Portal
```

What works in LOCAL mode: registration with email verification (code in the outbox), sign-in, password
change and reset, My Documents and uploads, the Renewal Planner, renewal submission, queues and assignment,
review and approval, simulated payment, issuance, notifications (in-app), walk-ins, appointments, process
management, staff management, lifecycle cases, analytics and the audit log.

What is unavailable or limited in LOCAL mode, and labelled in the portals:
- The interactive local assistant calls the same backend with the signed-in identity. By default it
  supports common chat commands, guided tools and rule-based recommendations without a language model.
  To enable natural-language tool calling, set `GOVEASE_ASSISTANT_MODEL_ID` to an authorized
  Bedrock Converse-compatible model ID. That mode requires AWS credentials and model access, and should
  be used only with synthetic workshop data. The deployed AgentCore runtime remains separate.
- Textract extraction needs AWS credentials (the file bytes are sent directly, not through S3). Without
  them the upload continues with manual entry and an `EXTRACTION_FAILED` warning.
- Translate needs AWS credentials. Email and SMS are not sent; messages go to the outbox file.

## Configuration
### Lambda (environment variable, or SSM parameter under `/app/workshop/govease/`)
| Setting | Env var | SSM parameter | Required | Notes |
|---|---|---|---|---|
| Services table | `SERVICES_TABLE` | `services-table` | yes | existing workshop table, never overwritten |
| Applications table | `APPLICATIONS_TABLE` | `applications-table` | yes | existing workshop table |
| Documents bucket | `DOCUMENTS_BUCKET` | `documents-bucket` | yes | private bucket; keys `citizens/<id>/...` |
| Records table | `RECORDS_TABLE` | `records-table` | for all new features | created by `provision_records_table.sh` |
| Cognito user pool | `COGNITO_USER_POOL_ID` | `cognito-user-pool-id` | for web sign-in | |
| Web client id(s) | `COGNITO_WEB_CLIENT_ID` | `web-client-id` | for web sign-in | comma-separated |
| Document types | `DOCUMENT_TYPES_JSON` | `document-types` | no | extra or relabelled types |
| Renewal settings | `RENEWAL_SETTINGS_JSON` | `renewal-settings` | no | expiring-soon days, reminder days (default 90,60,30,7,1), demo flag, auto-assign, staff registration, invalidate-on-death types; editable in Settings |
| Departments | `DEPARTMENTS_JSON` | `departments` | no | editable in Settings |
| Notification channels | `NOTIFICATION_SETTINGS_JSON` | `notification-settings` | no | `{"email_from", "sms_enabled", "max_attempts"}`; without it notifications are in-app only |

Other Lambda environment variables: `LEGACY_OPEN_ACCESS` (default `true`; set `false` to stop anonymous use of
the original workshop tools), `AUTO_ASSIGN_ON_SUBMIT`, `STAFF_CAN_REGISTER_CITIZENS`, `INVALIDATE_ON_DEATH`,
`RENEWAL_REMINDER_DAYS`, `EXPIRING_SOON_DAYS`, `EXPIRY_WARNING_DAYS`, `SERVICE_DATA_IS_DEMO`, `MAX_UPLOAD_BYTES`
(default 5 MB), `AWS_REGION`.

### Web portals
`WEB_CONFIG` (path to web_config.json), `COGNITO_WEB_CLIENT_ID`, `COGNITO_USER_POOL_ID` (admin portal staff
management), `AGENT_RUNTIME_ARN`, `GOVEASE_TOOLS_FUNCTION` (default `workshop-govease-tools`),
`GOVEASE_ADMIN_PORTAL_URL`, `AWS_REGION`.

### Agent runtime
`BEDROCK_MODEL_ID`, `GATEWAY_SCOPE` (set in `agentcore/agentcore.json`); `AGENTCORE_GATEWAY_WORKSHOP_GATEWAY_URL`,
`CREDENTIAL_WORKSHOP_GATEWAY_OAUTH_NAME`, `MEMORY_GOVEASE_MEMORY_ID` (injected by the AgentCore CLI).
The Gateway token comes from AgentCore Identity (M2M); no client secret is stored in code or environment.

## AWS resources
| Resource | Name | Created by |
|---|---|---|
| Lambda | `workshop-govease-tools` | workshop; code updated by `scripts/deploy_lambda.sh` |
| DynamoDB | `workshop-govease-services`, `workshop-govease-applications` | workshop |
| DynamoDB | `workshop-govease-records` (pk/sk, gsi1-gsi3, PITR) | `scripts/provision_records_table.sh` |
| S3 | documents bucket (private) | workshop |
| Cognito | user pool `workshop-gateway-auth`, app client `workshop-web` | workshop; configured by `scripts/configure_web_auth.sh` |
| AgentCore | runtime `GovEaseAgent`, memory `govease_memory`, Gateway `workshop-gateway`, OAuth provider `workshop-gateway-oauth` | `agentcore deploy` from `agentcore/agentcore.json` |
| EventBridge Scheduler | `govease-expiry-reminders`, `govease-notification-dispatch`, role `govease-scheduler-invoke` | `scripts/configure_notifications.sh` |
| SES / SNS (optional) | verified sender, SMS | `scripts/configure_notifications.sh` with `EMAIL_FROM` / `SMS_ENABLED=true` |
| SSM parameters | `/app/workshop/govease/*` | scripts and the Settings page |
| Bedrock, Textract, Translate | managed services | used through IAM |

The Lambda role needs the permissions in `iam/govease-tools-lambda-policy.json` (replace `REGION`,
`ACCOUNT_ID`, `DOCUMENTS_BUCKET`) plus `AWSLambdaBasicExecutionRole`. Compare with the deployed role using
`bash scripts/discover.sh`.

## AWS permission requirements
The deployment needs these permissions, which the workshop participant role does not have (checked on
the account; see [AWS_PERMISSION_BLOCKERS.md](AWS_PERMISSION_BLOCKERS.md) for the probes and errors):
- `dynamodb:CreateTable` for `workshop-govease-records`, or an administrator creates the table
  (keys `pk`/`sk`, GSIs `gsi1`-`gsi3`, see `scripts/provision_records_table.sh`).
- `ssm:PutParameter` under `/app/workshop/govease/`, or an administrator creates the parameters.
- `iam:PutRolePolicy` on `workshop-lambda-role`, or an administrator adds
  `iam/govease-tools-lambda-policy.json`. The current role lacks `dynamodb:DeleteItem`,
  `dynamodb:ConditionCheckItem` and `s3:DeleteObject`, which the backend uses.
- `cognito-idp:UpdateUserPool` to turn on email auto-verification for citizen registration.

The participant role can already update the Lambda code and configuration, read and write items in the
existing tables, use Textract, Translate and S3 reads, and create Cognito users and set their passwords.

## Deployment steps
These steps work only after the permissions above are granted. Run in a shell with the AWS CLI and
credentials (the workshop uses a UCRT64 bash shell). `python scripts/setup_auth_module.py` reports what
is still missing without changing anything.
1. `bash scripts/discover.sh` - check the existing resources and roles.
2. `bash scripts/provision_records_table.sh` - records table and its SSM parameter (idempotent).
3. `bash scripts/configure_web_auth.sh` - Cognito web client and the backend's pool/client parameters.
4. `bash scripts/deploy_lambda.sh` - package and update the Lambda code (keeps `govease-tools.zip.previous` for rollback).
5. `agentcore deploy` - runtime, prompts and the Gateway target schema `tool_specs/govease.json`.
   Check that `web-ui/web_config.json` `runtime_arn` is the deployed runtime (see known limitations).
6. `python scripts/bootstrap_admin.py` - make your own sign-in an ADMIN.
7. `python scripts/grant_lifecycle_authority.py <admin1> <admin2>` - two administrators for verified-death reviews.
8. `python scripts/seed_issuance_demo.py --department "Civil Registry" --synthetic-citizen` - demo civil ID and passport issuance processes.
9. `python scripts/seed_lifecycle_demo.py` - synthetic citizen for the lifecycle demonstration.
10. `bash scripts/configure_notifications.sh` (optionally `EMAIL_FROM=... SMS_ENABLED=true`) - schedules and channels.
11. `python scripts/make_synthetic_documents.py` - synthetic document PDFs in `samples/synthetic/`.
12. Start the portals (see Installation).
Rollback of the Lambda code: `aws lambda update-function-code --function-name workshop-govease-tools --zip-file fileb://govease-tools.zip.previous`.

## Authentication and user module: operator scripts
Run from the project root with the operator's AWS credentials. Each script only reports unless given
`--apply`, never deletes or overwrites, and can be re-run safely.
| Script | What it does |
|---|---|
| `python scripts/setup_auth_module.py [--apply] [--enable-email-verification]` | Checks identity, tables, Cognito pool and client, SSM, the Lambda and its role; creates the records table, SSM parameters and the Lambda role policy when permitted |
| `python scripts/deploy_lambda.py [--apply \| --rollback]` | Deploys the backend; saves the original code to `govease-tools.zip.previous` first |
| `python scripts/link_existing_citizens.py [--apply]` | Copies CIT-01..CIT-04 from `workshop-govease-citizens` (read only) and links each to the one confirmed Cognito account with the same verified email |
| `python scripts/create_demo_staff.py [--apply]` | One demo ADMIN and three demo STAFF_AGENT accounts with random temporary passwords (FORCE_CHANGE_PASSWORD), saved to `~/.govease/demo-temporary-passwords.txt`, never printed |
| `python scripts/grant_admin.py --email <email> [--apply]` | Gives an existing, confirmed Cognito user an audited ADMIN profile; never changes passwords or creates accounts |
| `python scripts/list_users.py [--json]` | User ID, username, role, GovEase status and sign-in status; no passwords, hashes or tokens; audited. Uses the selected `GOVEASE_STORAGE_MODE` |
| `python scripts/init_local_db.py [--import-aws]` | LOCAL mode only: creates the SQLite database and demo processes; `--import-aws` copies existing AWS data read only |
| `python scripts/init_local_demo_accounts.py` | LOCAL mode only: 1 ADMIN, 3 STAFF_AGENT, 4 CITIZEN synthetic accounts with temporary passwords in `.govease-local/demo-temporary-passwords.txt` |

Permissions found in the workshop account (role `WSParticipantRole`, checked with side-effect-free probes):
allowed - DynamoDB reads/writes on existing tables, Cognito `ListUsers`, `AdminCreateUser`,
`AdminSetUserPassword`, Lambda `UpdateFunctionCode`/`UpdateFunctionConfiguration`; denied - DynamoDB
`CreateTable`, SSM `PutParameter`, IAM `PutRolePolicy`, Cognito `UpdateUserPool`, `AdminGetUser`,
`AdminUpdateUserAttributes`, `AdminConfirmSignUp`, `AdminDisableUser`, `CreateGroup`. The Lambda role
`workshop-lambda-role` lacks `dynamodb:DeleteItem` and `dynamodb:ConditionCheckItem`, which some backend
transactions use. An account administrator must create `workshop-govease-records` (or allow
`dynamodb:CreateTable` for it), add `iam/govease-tools-lambda-policy.json` to the Lambda role, create the SSM
parameters (or allow `ssm:PutParameter` under `/app/workshop/govease/`) and turn on email auto-verification
in the user pool before the module can run live.

## Test accounts
- Automated tests create their own synthetic accounts in moto (for example `alice@example.com`,
  `ada@example.com`, `cara@example.com` with the test password in `tests/conftest.py`). They exist only in
  the mocked services.
- For the workshop, create accounts yourself: citizens register in the Citizen Portal (email verification);
  administrators and staff are created in the Administration Portal (Staff Management) after
  `bootstrap_admin.py`. Cognito requires passwords with upper and lower case letters, a number and a symbol.
  Do not store real passwords in this repository.
- Synthetic records: "Sara Synthetic (demo)" (`seed_issuance_demo.py --synthetic-citizen`) and
  "Omar Synthetic (demo)" (`seed_lifecycle_demo.py`). Synthetic PDFs are marked SYNTHETIC SPECIMEN or
  DEMONSTRATION; use only these, never real identity documents.

## Running the tests
```bash
.venv/Scripts/python -m pytest tests -q -p no:cacheprovider
```
`tests/test_integration_e2e.py` runs the 15 end-to-end scenarios and the cross-cutting checks (validation,
IAM policy, private S3 storage, authentication, DynamoDB consistency, duplicates, payment verification,
audit). Tests use moto for AWS, a fake Textract that reads the synthetic PDFs, a fake agent runtime, and
Streamlit AppTest; they do not call real AWS.

To run the whole suite against the SQLite store instead of moto DynamoDB:
```powershell
$env:GOVEASE_TEST_STORAGE = "local"
.\.venv\Scripts\python.exe -m pytest tests -q -p no:cacheprovider
```
`tests/test_local_store.py` runs the same DynamoDB operations against moto and SQLite and compares the
results; `tests/test_local_mode.py` covers mode selection, local authentication and the portals in LOCAL mode.

Results of the last run (Windows, Python 3.12):
| Run | Result |
|---|---|
| AWS mode (moto) | 433 passed |
| LOCAL storage (SQLite) | 431 passed, 2 skipped (two tests of the "records table missing" message, which applies only to AWS mode) |

Manual check: the local database and demo accounts were initialized on this machine, and both portals
started in LOCAL mode and answered their health checks. Nothing was deployed to AWS.

## Security model
- Identity: web calls are authenticated by Cognito access tokens verified in the Lambda; an `actor_id` sent
  with a token is ignored. Agent calls get the user id from the runtime hook; tokens never reach the agent.
- Authorization in the backend for every tool: citizens see only their own records; staff agents their
  department or assigned work; administrators everything; verified-death decisions need lifecycle
  authority and a second administrator.
- Official decisions (review, approval, rejection, corrections, assignment, payment confirmation, issuance,
  lifecycle) are accepted only from people signed in to the Administration Portal, never from the AI agent.
  Consequential agent writes wait for the person's confirmation in the portal.
- Documents: private S3 keys per citizen, presigned uploads limited to one key, type and size for 5
  minutes, content checks (size, SHA-256, file signature), presigned downloads for 5 minutes after access
  checks; links to saved documents are audited.
- Payments: simulated gateway with HMAC-signed results and one-time secrets; one PAID payment per
  application; amounts only from the approved application; no card data stored.
- Data integrity: DynamoDB transactions with optimistic versions and uniqueness locks (national ID, email,
  document number, file, open renewal, paid application, pending lifecycle case, reminder).
- Audit: creation, decisions, assignments, payments, file access, lifecycle and agent actions are written
  to the audit log (ADMIN-only query); tokens and passwords are never logged.
- Email and SMS contain no document numbers, IDs or names.

## Known limitations
- Not deployed to AWS: the participant role lacks the permissions listed in
  [AWS permission requirements](#aws-permission-requirements). The deployed Lambda still runs the original
  workshop code. The new backend, IAM policy, AgentCore runtime and Gateway changes, SES, SNS and
  EventBridge Scheduler were tested only with mocks.
- LOCAL mode is for development. Local authentication, the outbox file and the SQLite store are not meant
  for production. The offline assistant is rule-based; optional Bedrock inference and live deployment
  require authorization and have not been verified in this source upgrade.
- Keep your machine's existing `web-ui/web_config.json` for AWS mode and confirm its `runtime_arn`
  after an authorized AgentCore deployment.
- The deployed Lambda role and the documents bucket (Block Public Access, encryption) were created outside
  this repository and were not inspected; compare with `iam/govease-tools-lambda-policy.json` and
  `aws s3api get-public-access-block`.
- `LEGACY_OPEN_ACCESS` defaults to `true` so the original workshop tools keep working for anonymous Gateway
  calls; set it to `false` outside the workshop.
- The agent runtime trusts the user id sent by the web server (which verified the token and is the only
  caller allowed by IAM); the runtime does not verify the token itself.
- Textract synchronous AnalyzeDocument handles single-page documents; other files fall back to manual entry.
- Payments, receipts and fees are demonstrations. SES and SNS start in their sandboxes.
- Some administrative reads scan tables (citizen name search up to 2,000 records, analytics, reports), which
  suits a workshop, not a large production dataset. A verified-death registration is one DynamoDB
  transaction (100-item limit): 2 x current documents + 3 x open requests must stay under 95, otherwise it
  is refused.
- Streamlit AppTest cannot upload files through the chat input; that path is tested through the shared
  upload flow instead.
- The repository has no git commits yet.


## Interactive assistant upgrade

See [INTERACTIVE_AGENT_GUIDE.md](INTERACTIVE_AGENT_GUIDE.md) for the two launch commands, example
conversations, guided tools, optional Bedrock model configuration and validation results.

A clean source upgrade intentionally excludes the original `.govease-local/` folder, `.venv/`,
machine-specific configuration, temporary passwords and build artifacts. Copy the source files into
your existing project without deleting those existing local directories. New installations can run
the local database and account initialization scripts above.

Run the independent local smoke check (creates an isolated temporary SQLite database):
```bash
source .venv/Scripts/activate
python scripts/smoke_interactive_agent.py
```
