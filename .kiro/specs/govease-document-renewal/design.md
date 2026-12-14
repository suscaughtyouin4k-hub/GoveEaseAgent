# Design: GovEase Document Renewal and Issuance System

## 1. Current system (as analyzed)

| Layer | Component | Notes |
|---|---|---|
| Frontend | `web-ui/app.py` (Streamlit) | Cognito sign-in (`workshop-web` client, `USER_PASSWORD_AUTH`), verifies the token with `GetUser`, sends `actor_id` = Cognito `sub` and `session_id` to the runtime with SigV4. Chat only. |
| Agent | `app/GovEaseAgent/main.py` | Strands agent on AgentCore Runtime, AgentCore Memory per `actor_id`, tools from the MCP Gateway using an M2M token from AgentCore Identity. |
| Gateway | `workshop-gateway` (MCP, CUSTOM_JWT) | One Lambda target `govease`, schema in `tool_specs/govease.json`. Tool names reach the Lambda as `govease___<tool>`. |
| Backend | Lambda `workshop-govease-tools` | Role from SSM `/app/workshop/lambda/execution-role-arn`. Six tools. Reads SSM at import time. |
| Data | DynamoDB services table (`service_id`), applications table (`application_id`), S3 documents bucket | Names in SSM `/app/workshop/govease/{services-table,applications-table,documents-bucket}`. |
| AI services | Textract `AnalyzeDocument` (FORMS), Translate | Called from the Lambda. |

Issues found in the current code that the design fixes without changing tool
contracts:

- `submit_application` builds the id `APP-<citizen>-<service>` and calls
  `put_item` without a condition, so a second application for the same service
  silently overwrites the first.
- `book_appointment` returns a confirmation without storing anything.
- `check_status` returns any application to any caller. Ownership checks are
  added for registered citizens; unregistered callers keep legacy behavior behind
  `LEGACY_OPEN_ACCESS` (see Risks).
- SSM is read at import, so a missing parameter breaks every tool. Config becomes
  lazy, and a missing records table disables only the new features.

## 2. Architecture

```
Streamlit UI ──SigV4──> AgentCore Runtime (GovEaseAgent)
  actor_id = Cognito sub      │  ActorContextHook overwrites tool input "actor_id"
                              │  with the payload actor_id before every Gateway call
                              ▼
                     workshop-gateway (MCP, JWT)
                              ▼
                Lambda workshop-govease-tools
                handler.py ─ legacy tools (unchanged contracts)
                           └ govease_core/ (auth, validation, service, repository)
                              │
       ┌──────────────────────┼─────────────────────────┬───────────┐
 services table      applications table        records table (NEW)   S3 / Textract / Translate
 (read, admin add)   (canonical applications)  all new entities + application index
```

### Decision: one new single-table store, existing tables untouched

Options considered:

1. **One table per entity (12 tables).** Clear, but needs many new resources and
   IAM grants in a restricted workshop account.
2. **Add GSIs and new entity items to the existing applications table.** Changes
   an existing resource and mixes unrelated items under the `application_id` key.
3. **One new table `workshop-govease-records` with a single-table design.**
   One new resource and one new SSM parameter, no change to existing tables.

Chosen: option 3. Applications stay canonical in the existing applications table
so `check_status` and existing items keep working. For each application the
records table holds an *application index item* (citizen, status, assignee) that
the GSIs use. Both are written in one `TransactWriteItems` call, which DynamoDB
supports across tables.

The `workshop-` prefix is used so the name matches the naming pattern of the
existing workshop resources and any wildcard grants on the Lambda role.

## 3. Records table

- Name: `workshop-govease-records` (SSM `/app/workshop/govease/records-table`,
  env `RECORDS_TABLE`).
- Keys: `pk` (S), `sk` (S). Billing: on-demand. Point-in-time recovery enabled
  when permitted.
- GSIs (all projection `ALL`):

| Index | Keys | Purpose |
|---|---|---|
| `gsi1` | `gsi1pk`, `gsi1sk` | children by owner (citizen, application) |
| `gsi2` | `gsi2pk`, `gsi2sk` | by status, queue, role, expiry, slot |
| `gsi3` | `gsi3pk`, `gsi3sk` | by assignee or actor |

### Item layouts

| Entity | pk | sk | gsi1pk / gsi1sk | gsi2pk / gsi2sk | gsi3pk / gsi3sk |
|---|---|---|---|---|---|
| Citizen | `CITIZEN#<id>` | `META` | – | `CITIZEN#STATUS#<status>` / `<created_at>` | – |
| User | `USER#<sub>` | `META` | `CITIZEN#<cid>` / `USER#<sub>` (if linked) | `ROLE#<role>` / `<email>` | – |
| Document | `DOCUMENT#<id>` | `META` | `CITIZEN#<cid>` / `DOCUMENT#<created_at>` | `DOCUMENT_EXPIRY` / `<expiry_date>#<id>` | – |
| Application index | `APPLICATION#<id>` | `META` | `CITIZEN#<cid>` / `APPLICATION#<created_at>` | `APPLICATION#STATUS#<status>` / `<updated_at>` | `USER#<assignee>` / `APPLICATION#<updated_at>` (if assigned) |
| Payment | `PAYMENT#<id>` | `META` | `APPLICATION#<aid>` / `PAYMENT#<created_at>` | `PAYMENT#STATUS#<status>` / `<created_at>` | – |
| Appointment | `APPOINTMENT#<id>` | `META` | `CITIZEN#<cid>` / `APPOINTMENT#<date>T<slot>` | `BRANCH#<b>#DATE#<d>` / `<slot>#<id>` | – |
| Renewal | `RENEWAL#<id>` | `META` | `CITIZEN#<cid>` / `RENEWAL#<created_at>` | `RENEWAL#STATUS#<status>` / `<created_at>` | – |
| Task | `TASK#<id>` | `META` | `APPLICATION#<aid>` / `TASK#<created_at>` | `TASK#STATUS#<status>` / `<created_at>` | `USER#<assignee>` / `TASK#<status>#<created_at>` |
| Walk-in ticket | `TICKET#<id>` | `META` | `CITIZEN#<cid>` / `TICKET#<created_at>` (if known) | `QUEUE#<b>#<d>#<status>` / `<seq:05d>` | – |
| Notification | `NOTIFICATION#<id>` | `META` | `<recipient>` / `NOTIFICATION#<created_at>` | `<recipient>#<status>` / `<created_at>` | – |
| Audit entry | `AUDIT#<entity_type>#<entity_id>` | `<ts>#<audit_id>` | – | – | `ACTOR#<actor>` / `<ts>` |
| Uniqueness lock | `UNIQUE#<kind>#<value>` | `META` | – | – | – |
| Counter | `COUNTER#TICKET#<b>#<d>` | `META` | – | – | – |

`<recipient>` is `CITIZEN#<cid>` or `USER#<sub>`.

Uniqueness locks (written in the same transaction as the entity with
`attribute_not_exists(pk)`):

- `UNIQUE#NATIONAL_ID#<number>` → one citizen per national id; also gives a
  direct get for "citizen by national id".
- `UNIQUE#USER_EMAIL#<email>` → one user per email.
- `UNIQUE#SLOT#<branch>#<date>#<slot>` → one active appointment per slot; deleted
  when the appointment is cancelled.
- `UNIQUE#OPEN_RENEWAL#<document_id>` → one open renewal per document; deleted
  when the renewal closes.

Walk-in numbers use an atomic `ADD seq :1` on the counter item, so concurrent
requests get distinct numbers.

### Applications table additions

New and updated application items gain: `form_data`, `created_at`,
`updated_at`, `version`, `status_history` (list of `{status, at, by}`),
`renewal_id`, `assignee`, `fee`. Legacy items are not rewritten. A status update
on a legacy item uses the condition
`attribute_not_exists(version) OR version = :v` and then starts versioning it.

## 4. Identifiers and timestamps

- Format `<PREFIX>-<yyyymmdd>-<10 hex>` from `secrets.token_hex(5)`, for example
  `APP-20261212-3F9A0C21BE`. Prefixes: `CIT`, `DOC`, `APP`, `PAY`, `APT`, `RNW`,
  `TSK`, `TKT`, `NTF`, `AUD`.
- Every create uses `attribute_not_exists(pk)`, so a collision fails safe.
- Timestamps are ISO-8601 UTC with seconds and a `Z` suffix. Dates are
  `YYYY-MM-DD`.

## 5. Status models

Application:

```
DRAFT ──> SUBMITTED ──> UNDER_REVIEW ──> APPROVED ──> ISSUED
  │           │            │   ▲  │
  │           │            ▼   │  └──> REJECTED
  │           │   ADDITIONAL_INFO_REQUIRED
  └───────────┴────────────────┴──> CANCELLED
```

Allowed: `DRAFT→{SUBMITTED,CANCELLED}`, `SUBMITTED→{UNDER_REVIEW,CANCELLED}`,
`UNDER_REVIEW→{ADDITIONAL_INFO_REQUIRED,APPROVED,REJECTED}`,
`ADDITIONAL_INFO_REQUIRED→{UNDER_REVIEW,CANCELLED}`, `APPROVED→{ISSUED}`.
`ISSUED`, `REJECTED` and `CANCELLED` are terminal. `APPROVED→ISSUED` needs a
`PAID` payment when the service fee is above zero.

Who may move which edge:

| Transition | CITIZEN (own) | STAFF_AGENT | ADMIN |
|---|---|---|---|
| `→CANCELLED` | yes | yes | yes |
| `DRAFT→SUBMITTED`, `ADDITIONAL_INFO_REQUIRED→UNDER_REVIEW` | yes | yes | yes |
| all others | no | if assigned to them | yes |

Side effects in the same transaction: status history entry, application index
update, audit entry, citizen notification. When the application has a
`renewal_id`: `ISSUED` completes the renewal, marks the old document `REPLACED`
and releases the renewal lock; `REJECTED`/`CANCELLED` closes the renewal with
that outcome, restores the document's previous status and releases the lock.

Other status sets are listed in requirements R5, R8, R9, R11, R12 and R13.

## 6. Authorization

`ActorContextHook` in the agent (a Strands `BeforeToolCallEvent` hook) sets
`tool_use["input"]["actor_id"]` to the `actor_id` in the runtime payload for
every tool call, replacing any value the model produced. The Lambda removes
`actor_id` from the arguments and resolves `USER#<actor_id>`:

- no record → `GUEST` (legacy tools only, plus `register_citizen`);
- `DISABLED` → denied for new tools;
- otherwise the stored role.

Trust boundary: only principals with `bedrock-agentcore:InvokeAgentRuntime` on
the runtime can set `actor_id`. The web UI sets it from a Cognito-verified token.
Gateway callers need the M2M token. Neither path lets the model choose the
identity.

Permission matrix (new tools):

| Tool | GUEST | CITIZEN | STAFF_AGENT | ADMIN |
|---|---|---|---|---|
| `register_citizen` | self | – | for walk-in citizen | any |
| `get_my_profile` | yes | yes | yes | yes |
| `create_user`, `update_user` | – | – | – | yes |
| `get_citizen`, `find_citizen_by_national_id` | – | own | yes | yes |
| `add_document`, `list_documents` | – | own | yes | yes |
| `list_expiring_documents` | – | – | yes | yes |
| `create_service` | – | – | – | yes |
| `start_renewal` | – | own | yes | yes |
| `list_applications` | – | own | yes | yes |
| `update_application_status` | – | see §5 | see §5 | yes |
| `record_payment` | – | own, `PENDING` only | yes | yes |
| `update_payment_status` | – | – | yes | yes |
| `update_appointment_status` | – | own, `CANCELLED` only | yes | yes |
| `list_appointments` | – | own | yes (also by branch and date) | yes |
| `assign_task` | – | – | – | yes |
| `list_my_tasks`, `update_task_status` | – | – | own tasks | yes |
| `issue_walkin_ticket` | – | yes | yes | yes |
| `list_walkin_queue`, `update_walkin_ticket` | – | – | yes | yes |
| `list_notifications`, `mark_notification_read` | – | own | own | own |
| `query_audit_log` | – | – | – | yes |

Legacy tools for registered users: `submit_application` and `check_status`
enforce citizen ownership; `book_appointment` persists an appointment for
citizens. Everything else in legacy tools is unchanged.

## 7. Lambda code layout

```
lambda_functions/govease/
  handler.py            entry point, tool routing, legacy tools
  govease_core/
    config.py           env → SSM lookup, cached, optional records table
    common.py           ids, clock, errors, JSON conversion
    validation.py       field validators
    auth.py             roles, actor resolution, permission checks
    repository.py       key builders, DynamoDB reads/writes, transactions
    service.py          business operations and side effects (one method per tool)
```

`handler.py` maps each tool name to a `GovEase` method, removes `actor_id` from
the arguments, resolves the actor and checks the arguments against the method
signature before calling it.

Errors: domain errors return `{"error": <code>, "message": <text>}` with codes
`VALIDATION_ERROR`, `FORBIDDEN`, `NOT_FOUND`, `CONFLICT`, `INVALID_TRANSITION`,
`NOT_CONFIGURED`. Unexpected exceptions are logged with the tool name and return
`INTERNAL_ERROR` without internal details. Unknown tool names return
`UNKNOWN_TOOL`.

Responses convert `Decimal` to `int` or `float`. Amounts are stored as
`Decimal` and validated to two decimal places.

## 8. Configuration

| Setting | Env var | SSM fallback | Default |
|---|---|---|---|
| Services table | `SERVICES_TABLE` | `/app/workshop/govease/services-table` | required |
| Applications table | `APPLICATIONS_TABLE` | `/app/workshop/govease/applications-table` | required |
| Documents bucket | `DOCUMENTS_BUCKET` | `/app/workshop/govease/documents-bucket` | required |
| Records table | `RECORDS_TABLE` | `/app/workshop/govease/records-table` | unset → new tools return `NOT_CONFIGURED` |
| Legacy open access | `LEGACY_OPEN_ACCESS` | – | `true` |
| Expiry warning days | `EXPIRY_WARNING_DAYS` | – | `30` |
| Region | `AWS_REGION` | – | set by Lambda |

## 9. Operations scripts (`scripts/`)

- `discover.sh`: read-only. Prints SSM parameters, table key schemas and GSIs,
  item counts and the Lambda configuration.
- `provision_records_table.sh`: idempotent. Creates the records table if it is
  missing, waits, enables PITR (best effort) and creates the SSM parameter
  without `--overwrite`.
- `deploy_lambda.sh`: zips `lambda_functions/govease` and runs
  `update-function-code`, the same way `setup.sh` does.
- `bootstrap_admin.py`: signs in with the `workshop-web` client, reads the `sub`
  with `GetUser` (no admin IAM needed) and creates an `ADMIN` user record with
  `attribute_not_exists`.
- `backfill_application_index.py`: reads the applications table and writes
  missing index items to the records table with `attribute_not_exists`. Never
  writes to the applications table.

Gateway tool schema changes and the agent hook take effect after
`agentcore deploy`.

## 10. Testing

`pytest` with `moto` mocks DynamoDB and SSM. Tests create the existing tables with
their real key schemas, seed legacy items and call `handler.handler` with a fake
Lambda context carrying `bedrockAgentCoreToolName`. Textract and Translate are
patched. The agent hook is tested as a pure function.

## 11. Risks and open points

- **Lambda role permissions.** The workshop role may not allow the new table. If
  the first call returns `INTERNAL_ERROR` and the logs show `AccessDenied`, the
  role needs `dynamodb:*Item`, `Query`, `TransactWriteItems` and
  `ConditionCheckItem` on the records table and its indexes. Event accounts may
  not allow changing it.
- **Legacy open access.** While `LEGACY_OPEN_ACCESS=true`, unregistered callers
  can read any application by id, as they can today. Set it to `false` after all
  web users are registered.
- **Hot partitions.** `DOCUMENT_EXPIRY` and per-day queue keys are single
  partitions. That is fine at workshop scale. Shard by month or branch later.
- **Payments** are records only. There is no provider integration.
- **Notifications** are in-app only. SNS or SES delivery is a later phase.

## 12. Authentication and web dashboards

### Choice: Amazon Cognito

The workshop already has the `workshop-gateway-auth` pool and the public
`workshop-web` client, and `SignUp`, `ConfirmSignUp`, `ForgotPassword`,
`InitiateAuth`, `GetUser` and `GlobalSignOut` need no IAM permissions. Cognito
hashes and stores passwords, sends verification and reset codes, and locks out
repeated failures, so no password handling is built here.

Pool settings are not changed by default. `scripts/configure_web_auth.sh --apply`
turns on self sign-up and email auto-verification. Without it, sign-up returns no
code delivery and the page says verification is not available yet.

### Registration flow

1. The page validates the form, then calls `SignUp` with username = email and
   attributes `email`, `name`, `phone_number`, `locale` and
   `preferred_username` (the citizen ID, held until the profile exists).
2. The user enters the emailed code (`ConfirmSignUp`).
3. On the first sign-in the role is `GUEST`, so the app calls
   `complete_registration` with the token. The Lambda reads the verified
   attributes from Cognito, requires `email_verified`, and creates the citizen,
   the `CITIZEN` user and the citizen-ID lock in one transaction. A taken citizen
   ID fails the transaction, and the user can correct it on the same page.

Roles live only in the records table. Cognito attributes can be edited by the
user, so they are never used for authorization.

### Sign-in with citizen ID

`resolve_login` (web-only) maps `UNIQUE#NATIONAL_ID#<id>` → citizen → linked
active user → email, which is the Cognito username. The web server uses the
result to call `InitiateAuth` and never displays it. Unknown IDs return
`null` and get the same "incorrect details" message as a wrong password.

### Token verification in the Lambda

`govease_core/identity.py` decodes the token claims, checks `iss`,
`client_id` and `token_use`, then calls `GetUser`. `GetUser` rejects expired,
forged and signed-out tokens. Configuration comes from `COGNITO_USER_POOL_ID`
and `COGNITO_WEB_CLIENT_ID`, or from SSM `/app/workshop/govease/cognito-user-pool-id`
and `/app/workshop/govease/web-client-id`. Several web client IDs may be given,
comma-separated.

Two caller channels reach the same authorization code:

| Channel | Identity source | Trust boundary |
|---|---|---|
| Web app → `lambda:Invoke` | verified access token | Cognito |
| Agent → Gateway → Lambda | `actor_id` set by `ActorContextHook` | IAM on `InvokeAgentRuntime` and the Gateway M2M token |

### Web app structure (`web-ui/`)

| Module | Responsibility |
|---|---|
| `app.py` | page setup, language, session check, role routing |
| `govease_web/auth.py` | validation, Cognito calls, session timers, sign-in lockout |
| `govease_web/flows.py` | sign-in, profile loading, refresh, sign-out (no widgets) |
| `govease_web/backend.py` | direct Lambda invoke with the token and a Gateway-style tool name |
| `govease_web/views.py` | sign-in, register, verify, reset, profile completion, dashboards |
| `govease_web/admin_ops.py` | Cognito `AdminCreateUser`/disable for staff, with the server's AWS credentials |
| `govease_web/chat.py` | assistant: sends only prompt, verified `actor_id` and session id |
| `govease_web/i18n.py` | English and Arabic text |

Staff accounts: the admin page re-reads the caller's role from the backend,
calls `AdminCreateUser` (Cognito emails a temporary password), then calls
`create_user` with the new `sub` and role `STAFF_AGENT`. The backend checks
`ADMIN` again. A Cognito user without a user record has no role.

### Risks

- If the pool keeps `AutoVerifiedAttributes` empty, self-registered users stay
  unconfirmed. Run `configure_web_auth.sh --apply`, or confirm them as an operator.
- The Cognito default email sender is limited to about 50 emails a day.
- `AdminCreateUser` needs IAM permissions on the web server's credentials. The
  page shows the AWS error code if they are missing.
- Anyone who can call `lambda:InvokeFunction` on the tool Lambda directly can
  still use the agent channel's `actor_id`. Keep that permission to the web
  server and the Gateway.

## 13. My Documents

### Upload sequence

```
Browser ─file─> Streamlit server (checks type, size, signature; computes SHA-256)
  1. create_document_upload(file_name, content_type, size, sha256)  ──> Lambda
       ownership + duplicate check (UNIQUE#DOC_FILE#<cid>#<sha256>)
       UPLOAD#<id> = PENDING, key citizens/<cid>/documents/<UPL-id>.<ext>
       presigned POST: exact key, exact Content-Type, exact size, 5 minutes
  2. POST file to S3 with that policy (fallback: server PutObject to the same key on 403)
  3. extract_upload(upload_id) ──> Lambda
       re-read object: size, SHA-256, file signature → else REJECTED + delete
       Textract AnalyzeDocument FORMS + QUERIES → parsed fields, warnings
       UPLOAD = VERIFIED with the extracted values
  4. agent.invoke(prompt, actor_id, session_id, document_key) → reply in chat history
  5. citizen reviews/corrects → save_uploaded_document(...) ──> Lambda
       DOCUMENT#<id> + UNIQUE#DOC_FILE + UNIQUE#DOCUMENT_NUMBER#<type>#<number>
       UPLOAD = SAVED, audit with corrected_fields   (one transaction)
```

`create_document_upload`, `extract_upload`, `save_uploaded_document`,
`cancel_upload` and `get_document_url` are web-only: they are not in the Gateway
schema, so the agent cannot issue upload slots or file links. The agent reads
uploads through `extract_document`, which now checks ownership: citizens may
read `citizens/<own id>/…` and `samples/…`, staff may read any key, and
unregistered callers may not read `citizens/…`.

### Extraction

`govease_core/documents.py` asks six Textract queries (type, number, name, issue
date, expiry date, issuing authority). Answers under 40% confidence are dropped,
and the FORMS key/value pairs are used as a fallback with a synonym list.
Document type comes from keywords (English and Arabic). Dates are normalized to
`YYYY-MM-DD`, day-first for `dd/mm/yyyy`. Warnings: `MISSING_FIELDS`,
`EXPIRY_BEFORE_ISSUE`, `NAME_MISMATCH` (compared with the citizen profile) and
`EXTRACTION_FAILED` (for example multi-page PDFs). Then the citizen enters the
details by hand.

### Status mapping

| Stored status | Shown |
|---|---|
| `REVOKED`, `REPLACED` | INVALID |
| `RENEWAL_IN_PROGRESS` | UNDER_RENEWAL |
| otherwise, expiry before today | EXPIRED |
| otherwise, expiry within `EXPIRY_WARNING_DAYS` (30) | EXPIRING_SOON |
| otherwise | VALID |

### New items and attributes

- `UPLOAD#<UPL-id>`: citizen, uploader, key, safe file name, content type, size,
  SHA-256, status (`PENDING`, `VERIFIED`, `SAVED`, `CANCELLED`, `REJECTED`),
  extracted values, confidence and warnings. `gsi1` = `CITIZEN#<cid>` / `UPLOAD#<ts>`.
- `DOCUMENT` gains `holder_name`, `issuing_authority`, `file_name`,
  `content_type`, `size_bytes`, `sha256`, `upload_id`, `source`,
  `confirmed_by_citizen` and `corrected_fields`.
- Locks: `UNIQUE#DOC_FILE#<cid>#<sha256>` and
  `UNIQUE#DOCUMENT_NUMBER#<type>#<number>`. Manual and renewal-issued documents
  also take the number lock.

### Document types

The built-in list lives in `config.DEFAULT_DOCUMENT_TYPES`. Extra types come from
`DOCUMENT_TYPES_JSON` or SSM `/app/workshop/govease/document-types`, as
`[{"code": "RESIDENCE_PERMIT", "en": "Residence permit", "ar": "تصريح الإقامة"}]`.
Renewal finds a service by `DEFAULT_RENEWAL_SERVICE` or by the catalog name
"<type> renewal".

### Permissions needed

The Lambda role needs `s3:PutObject` (to sign uploads), `s3:GetObject`,
`s3:DeleteObject` and `textract:AnalyzeDocument` on the documents bucket. Without
`PutObject`, the web server writes the upload with its own credentials to the
same backend-chosen key, and the backend still verifies it.

## 14. Document Renewal Planner

`get_renewal_plan(within_days?)` is available to both the web app and the agent.
For each document it returns the following:

| Field | Source |
|---|---|
| `days_remaining` | `expiry_date - today` (UTC) |
| `status` | `display_status` (§13), threshold `expiring_soon_days` |
| `masked_number` | last 4 characters (2 for short numbers); the full number is never returned |
| `reminder_threshold_days`, `next_reminder_date` | `reminder_days` |
| `renewal.fee`, `currency`, `processing_days`, `required_documents`, `renewal_window_days` | the renewal service in the services table |
| `renewal.demonstration` | service `demonstration` flag, otherwise `data_source == "OFFICIAL"`, otherwise `service_data_is_demo` |
| `eligible`, `eligibility_reason`, `eligibility_basis` | see below |

The renewal service for a type comes from `DEFAULT_RENEWAL_SERVICE`, or from a
catalog name like "Passport Renewal". If neither exists, the renewal is `null` and
the document is not eligible. Currency comes from a `currency` attribute, from
`fee_aed`, or from text like "AED 500"; otherwise it is reported as not configured.

Eligibility order: INVALID → no; UNDER_RENEWAL → no; no service → no; service
`renewal_window_days` → `days_remaining <= window` (`SERVICE_RULE`); otherwise
EXPIRING_SOON or EXPIRED (`PLANNER_DEFAULT`, labelled as not official).
`start_renewal` applies the same rule.

The summary has counts per status, and `upcoming` lists documents due within
`within_days` (default: the threshold) with fee totals per currency. Fees that are
not configured are counted but left out of the totals. The plan also returns
`demonstration_data` and a `notice` the UI and agent show.

### Configuration

| Setting | Env | SSM `/app/workshop/govease/renewal-settings` (JSON) | Default |
|---|---|---|---|
| Expiring-soon threshold | `EXPIRING_SOON_DAYS` (or `EXPIRY_WARNING_DAYS`) | `expiring_soon_days` | 90 |
| Reminder points | `RENEWAL_REMINDER_DAYS` (comma list) | `reminder_days` | 90, 60, 30, 7 |
| Services table is demonstration data | `SERVICE_DATA_IS_DEMO` | `service_data_is_demo` | true |

### UI

The citizen's **Renewal planner** page shows a demonstration notice, the thresholds,
four metrics (expiring soon, expired, under renewal, cost of renewals due) and a
List / Calendar switch. The list shows one card per document with a Renew Now
button when eligible. The calendar shows one Sunday-first month grid per expiry
month, with status dots and the documents listed below. Two "Ask the assistant"
buttons send fixed questions through the shared conversation.

The agent prompt requires `get_renewal_plan` for these questions, allows only
the values it returns, and requires the demonstration label.

## 15. Renewal request submission

```
My Documents / Planner "Renew" ──> Renewal request page (document preselected)
  prepare_renewal(document_id)            web-only, owner-checked
    service from services table (DEFAULT_RENEWAL_SERVICE or "<type> renewal")
    eligibility (§14), open request (UNIQUE#OPEN_RENEWAL lock), prefilled form,
    supporting documents: required_documents → on file | missing
  missing item → create_document_upload(purpose=SUPPORTING, requirement)
                → S3 → verify_supporting_upload (size, SHA-256, signature; no Textract)
  review + "I confirm" checkbox
  submit_application(service_type, form_data{contact_phone, preferred_language, notes},
                     citizen_id, document_id, application_type=RENEWAL,
                     attachments=[{requirement_index, upload_id}], confirmed=true)
```

`submit_application` with `document_id` runs `_submit_renewal`, and so does
`start_renewal`, which the agent still uses after the citizen confirms. In order:
an open request gives `CONFLICT` (with its application ID), a non-renewable
status gives `INVALID_TRANSITION`, no service or a missing requirement gives
`VALIDATION_ERROR`, and an ineligible document gives `INVALID_TRANSITION`. One
transaction then writes the renewal lock, the renewal, the application
(applications table), its index item, the document status `RENEWAL_IN_PROGRESS`,
each upload as `ATTACHED`, an audit entry and a notification.

Requirement matching: a requirement whose text names a document type (keyword
detection, §13) and is not a photo, form, letter, certificate, proof, receipt,
bill or contract is satisfied by the renewed document, or by another current
document of that type. All other requirements need an upload.

### Application record (applications table)

`application_id` (`APP-<yyyymmdd>-<10 hex>`), `citizen_id`, `document_id`,
`service_id`, `service_name`, `department`, `application_type`
(`GENERAL` | `RENEWAL`), `submitted_date`, `submitted_at`, `fee`, `currency`,
`fee_demonstration`, `status`, `payment_status` (`NOT_DUE` → `DUE` on approval
with a fee → `PAID`), `form_data` (verified fields + editable fields),
`attachments` ([{requirement, source DOCUMENT|UPLOAD, document_id|upload_id,
file_name|label}]), `renewal_id`, `confirmed_by_citizen`, `confirmed_at`,
`status_history`, `version`. The index item copies `application_type`,
`service_name`, `department`, `submitted_date`, `payment_status`, `document_id`,
`fee` and `currency` for listing.

### Pages

- **Renewal request:** document selector (eligible and under-renewal documents);
  service panel; supporting-document checklist with one uploader per missing
  item; read-only prefilled fields with editable contact fields; review panel;
  confirmation checkbox. The Submit button stays disabled until everything is
  attached and confirmed. After submission the page goes to My Applications.
- **My Applications:** "track by ID" form, the detail of the tracked application
  (status, progress, payment status, fee, department, masked document number,
  attachments, status history), and one card per application.

## 16. Renewal Administration Portal

Run: `streamlit run admin_app.py --server.address 127.0.0.1 --server.port 8502`.
It uses the same Cognito client, backend Lambda (with the access token) and
`govease_web` modules as the Citizen Portal, but has no AI assistant. The Citizen
Portal shows staff a link instead of a dashboard (`admin_portal_url`, default
`http://127.0.0.1:8502`). The old staff and admin dashboards in `views.py` were
removed.

### Authorization (backend)

`Actor.department` comes from the user record. All citizen checks go through
`GovEase._require_citizen` and all application checks through
`_require_application`:

| Role | Citizens | Applications |
|---|---|---|
| CITIZEN | self | own |
| STAFF_AGENT | citizens with an application in their department or assigned to them, or walk-ins they registered | department (case-insensitive) or `assignee == self`; status changes beyond the citizen edges only as assignee |
| ADMIN | all | all |

These rules apply to documents, file links, Textract reads of `citizens/…` keys,
payments, expiring-document lists, citizen lists and dashboard counts.
`find_citizen_by_national_id` returns NOT_FOUND to staff outside their scope.
Department-filtered lists read the status partitions of `gsi2` and filter, which
is fine at workshop scale; a department index is the next step if volume grows.

### Staff accounts

`create_user` / `update_user` (ADMIN) take `full_name`, `department` (must be
one of the configured departments or service departments, when any exist) and
`workload_capacity`. A staff ID comes from the atomic counter `COUNTER#STAFF`,
locked by `UNIQUE#STAFF_ID#…`. Activation is the backend `status`
(ACTIVE/DISABLED); the portal also enables or disables the Cognito user (best
effort). `list_staff` adds `open_tasks` and `over_capacity`. `assign_task` warns
(`DEPARTMENT_MISMATCH`, `OVER_CAPACITY`) without blocking.

### New web-only tools

`list_staff`, `list_departments`, `list_services`, `update_service`,
`list_tasks`, `admin_dashboard`, `admin_report`, `get_settings`,
`update_settings`. Extended: `list_applications(application_type, department)`
and `list_payments(status)`. None of these is in the Gateway schema.

### Settings

`update_settings` writes only `/app/workshop/govease/renewal-settings` and
`/app/workshop/govease/departments` (allow-list in `config.WRITABLE_SETTINGS`).
Values set by Lambda environment variables cannot be changed from the portal.
SSM values are cached for 60 seconds per Lambda container, so changes take
effect within a minute. If the Lambda role may not write SSM, the portal shows
the parameter names to set with the AWS CLI.

## 17. Request management and decisions

### Channels

`Actor.channel` is `WEB` when the Lambda verified a Cognito access token (a person
in a portal) and `AGENT` otherwise (the AI agent through the Gateway).
`auth.require_human_staff` requires an active ADMIN or STAFF_AGENT on `WEB`. It
guards every application transition outside the citizen edges, plus
`assign_task`, `auto_assign*`, `update_payment_status`, staff `record_payment`
with a non-PENDING status, and `update_settings`. The agent prompt and the
Gateway description of `update_application_status` say so too.

### Queues (`list_request_queue`, `request_queue_counts`)

| Queue | Statuses | Extra filter |
|---|---|---|
| UNASSIGNED | SUBMITTED, UNDER_REVIEW, ADDITIONAL_INFO_REQUIRED, APPROVED | no assignee |
| ASSIGNED | SUBMITTED | has assignee |
| UNDER_REVIEW | UNDER_REVIEW | |
| CORRECTION_REQUIRED | ADDITIONAL_INFO_REQUIRED | |
| APPROVED | APPROVED | |
| AWAITING_PAYMENT | APPROVED | payment_status DUE |
| PAID | APPROVED | payment_status PAID |
| REJECTED | REJECTED | |
| COMPLETED | ISSUED | |

Results are scoped by `_scoped_applications` and sorted oldest first.

### Decisions (`decide_application`)

`START_REVIEW` ? UNDER_REVIEW, `APPROVE` ? APPROVED, `REJECT` ? REJECTED
(reason), `REQUEST_CORRECTION` ? ADDITIONAL_INFO_REQUIRED (reason),
`ISSUE` ? ISSUED (renewals need `issued_document`; a fee needs a PAID payment).
Each runs `update_application_status`, which:

- writes `last_decision` {status, reason, by, by_role, at} for decision statuses;
- adds `by_role` to the status history;
- sets `payment_status = DUE` on approval with a fee;
- moves the linked task to IN_PROGRESS on review, and to DONE when the request is
  issued, rejected or cancelled;
- audits `DECISION` (or `STATUS_CHANGE`) with from/to, reason, payment status and
  channel;
- notifies the citizen with a status-specific message that includes the reason
  and any amount due.

### Assignment

`assign_task(application_id, assignee_id, priority, due_date, note, reason,
allow_other_department)` refuses closed requests and inactive or non-staff
assignees. It refuses other-department staff agents unless overridden (then it
warns), and requires a reason to reassign. On reassignment, old tasks become
REASSIGNED with `reassign_reason`, and their assignees are notified.
Audit: `ASSIGN` / `REASSIGN` on the application, with task, assignee, previous
assignees, method (MANUAL / AUTO), reason and warnings.

`_auto_candidate` picks an active STAFF_AGENT of the request's department (any
department if the request has none) below `workload_capacity`, ordered by open
tasks and then staff ID. `auto_assign` handles one request,
`auto_assign_unassigned` up to 50. With `auto_assign_on_submit` in the renewal
settings, the system actor `AUTO_ASSIGN` (role SYSTEM) assigns after each
submission, best effort.

### Supporting documents

`get_attachment_url(application_id, index)` returns 5-minute view and download
links for the owner or authorized staff, and audits FILE_ACCESS. It also returns
the S3 key to staff only, so the portal's "AI check" can pass it to the agent as
`document_key`. The answer is shown as advisory and changes nothing.

### Payments

Citizen `record_payment` requires `payment_status` DUE (or a legacy application
without one) and the exact fee. My Applications shows the reason for a correction
or rejection, a "send correction for review" form, and a payment form once DUE.
No money moves: staff confirm the recorded payment.

## 18. Payments

### Simulated gateway (`govease_core/payments_sim.py`)

`charge(payment, secret, outcome)` plays the gateway for one of the test outcomes
`TEST_APPROVED`, `TEST_DECLINED`, `TEST_INSUFFICIENT_FUNDS` and
`TEST_GATEWAY_ERROR`. It returns a result signed with HMAC-SHA256 over
`payment_id|amount|currency|status|gateway_reference`. `verify()` recomputes the
signature and checks the payment ID and amount. The per-payment secret is stored
in its own item `PAYMENT_SECRET#<id>`, which no list or tool returns, and is
deleted after use. To go live, replace `charge` with the provider's hosted
checkout and `verify` with its webhook signature check. The rest stays the same.

### Flow

```
APPROVED (payment_status PENDING)
  start_payment(application_id)           web-only; amount = application fee; reuses an open checkout
  complete_simulated_payment(payment_id, test_outcome)
     verify signed result
     PAID   -> payment PAID, paid_at, receipt_number; UNIQUE#PAID_APPLICATION#<aid> lock;
               application payment_status PAID, payment_id, receipt_number; notify; audit PAYMENT_RESULT
     FAILED -> payment FAILED, failure_reason; application payment_status FAILED; notify; audit
```

`record_payment` is kept for compatibility. For citizens it opens the same
checkout and ignores any amount except to refuse a mismatch. For staff in the
portal it records a counter payment (PENDING or PAID, with the lock).
`update_payment_status` (staff in the portal) uses the same lock for PAID,
releases it on REFUNDED, and moves the application's payment status with it.

### Receipts

`get_payment_receipt` (owner or authorized staff; PAID or REFUNDED) returns the
receipt data and audits `RECEIPT`. The web app renders a one-page PDF
(`govease_web/receipts.py`) headed "DEMONSTRATION RECEIPT - SIMULATED TEST
PAYMENT" and "NOT VALID AS PROOF OF PAYMENT".

### Administration

`payment_overview` (ADMIN) returns: received (PAID payments and totals),
refunded totals, outstanding (APPROVED applications with payment status PENDING,
FAILED or DUE and a fee) and expected (SUBMITTED, UNDER_REVIEW or
ADDITIONAL_INFO_REQUIRED applications with a fee), each with totals per currency.
The Payments page shows these views plus all records; the dashboard shows the
three totals.

### Compatibility

Applications approved before this change may have `payment_status = DUE`. It is
treated like PENDING everywhere.

## 19. Issuance and completion

### State machine change

`APPROVED ? COMPLETED` replaces `APPROVED ? ISSUED`. `update_application_status`
refuses COMPLETED and ISSUED, and the `ISSUE` decision was removed. ISSUED
remains a valid final status for older records, and the COMPLETED queue lists
both.

### Staff registration (`register_issued_document`, web-only, human staff)

1. Portal: `create_document_upload(purpose=ISSUED, citizen_id)` (human staff
   only, in their scope) ? S3 `citizens/<cid>/issued/<UPL>.<ext>` ?
   `verify_supporting_upload` (size, SHA-256, signature).
2. `register_issued_document(application_id, upload_id, document_number,
   issue_date, expiry_date, issuing_authority[, document_type])` checks: the
   assignee or an ADMIN on WEB; status APPROVED; payment PAID when the fee is
   above zero; required fields; expiry in the future; number and file not already
   registered.
3. One transaction (`_register`): new DOCUMENT (status VALID, file metadata,
   `source`, `application_id`, `renewal_id`, `previous_document_id`,
   `registered_by`, `demonstration_record`), number and file locks, upload
   REGISTERED, old document SUPERSEDED (`superseded_by`, `superseded_at`),
   renewal COMPLETED with the open-renewal lock released, application COMPLETED
   (`issued_document_id`, `completed_at`, `completion_method`, history,
   `last_decision`) with a version check, index item, tasks DONE, audits (document
   CREATE and application DECISION), and the citizen notification.

### External issuance

- Citizen: `create_document_upload(purpose=EXTERNAL)` ? verify ?
  `submit_external_document(...)` stores `external_issuance` (fields, upload,
  PENDING_VERIFICATION) on the application, sets `external_issuance_status` on
  the index (queue EXTERNAL_VERIFICATION) and notifies the assignee. Nothing else
  changes.
- Staff: `get_upload_url` to open the file, then
  `verify_external_document(approve, reason)`. Rejecting needs a reason, notifies
  the citizen and lets them resubmit. Accepting runs the same `_register` with
  `source = EXTERNAL_VERIFIED` and `completion_method = EXTERNAL`.

### Document statuses

Stored: ACTIVE or VALID, EXPIRING_SOON, EXPIRED, RENEWAL_IN_PROGRESS,
SUPERSEDED (older records: REPLACED), REVOKED. Shown: VALID, EXPIRING_SOON,
EXPIRED, UNDER_RENEWAL, INVALID, SUPERSEDED. Superseded documents are left out of
the planner, expiring lists and requirement matching, and appear under
"Document history" in My Documents.

### Demonstration records

`scripts/make_synthetic_documents.py` also writes
`samples/synthetic/demo-issued-*.pdf`: plain field lists headed "DEMONSTRATION
RECORD - NOT AN OFFICIAL DOCUMENT", with no official layout, emblem or MRZ.
Registered documents carry `demonstration_record` (the workshop flag
`service_data_is_demo`), and My Documents shows a demonstration badge.

## 20. Administration dashboard analytics

`dashboard_analytics(date_from, date_to, department, document_type,
application_type, status)` (ADMIN, portal only) reads:

- documents: `gsi2` `DOCUMENT_EXPIRY`;
- applications: every `APPLICATION#STATUS#*` partition;
- citizens: `CITIZEN#STATUS#ACTIVE`;
- staff: `ROLE#STAFF_AGENT`;
- open tasks: `TASK#STATUS#OPEN` and `IN_PROGRESS`;
- payments: `PAYMENT#STATUS#PAID` and `REFUNDED`.

It computes everything in memory, up to 10,000 items per partition. That is
enough for the workshop; at larger scale, use pre-aggregated daily counters or
an analytics store.

| Filter | Applies to |
|---|---|
| Date range | application submission date, payment date (paid or refunded), citizen registration (the "registered in period" figure; the citizen total is not filtered) |
| Department | applications, tasks and payments (through their application), staff |
| Document type | documents; applications, tasks and payments through the renewed or issued document |
| Application type | applications, tasks, payments |
| Status | applications |

Document KPIs count current documents (not superseded or revoked) and classify
them by expiry date with the configured threshold, also while a renewal is open.
Revenue: `received` (PAID payments) and `refunded` are actual money.
`outstanding_approved` (APPROVED, payment PENDING, FAILED or DUE) and
`expected_pending` (SUBMITTED, UNDER_REVIEW or ADDITIONAL_INFO_REQUIRED, with a
fee) are not revenue, and the UI shows them in a separate "Not yet received" panel.

The result also carries the chart series, the 25 most recent applications and
`demonstration_data`. Each call audits `REPORT_VIEW` with the filters.

UI: an admin's Dashboard is the analytics view (staff keep the scoped
`admin_dashboard`). It has filters in an expander, KPI rows, received and
not-yet-received panels, Streamlit bar and line charts, a recent applications
table, and "Open for review and assignment". That button sets
`rq_jump` ? the Renewal or New Document Requests page, with the matching queue
and the application preselected. Every dataset can be downloaded as CSV
(UTF-8 with BOM for Arabic).

## 21. Renewal process management

A process is a row of the existing services table, so `lookup_service`, renewal
matching, the portals and the agent read one catalog. The row gains `name_ar`,
`service_type`, `document_type`, `description`, `currency`, `validity_months`,
`eligibility_rules`, `approval_requirements`, `workflow_stages`, `status`
(ACTIVE or INACTIVE), `process_version` and `configured`. These existing fields
keep their meaning: `name` (English), `timeline_days` (processing days),
`requirements` (citizen-facing eligibility notes), `required_documents` and
`renewal_window_days` (mirrors the eligibility rule).

`govease_core/processes.py` holds `normalize()` (full validation; all errors in
one message), the stage rules, `snapshot()`, `stage_enabled()` and
`approval_requirements()`.

### Versioning

`_publish` writes in one transaction: `PROCESS#<sid> / VERSION#<n>` (the full
config, reason, changed fields, action, author), the catalog row with a condition
on the expected `process_version` (or not existing, for new rows), and an audit
entry. `create_process`, `update_process` (merges the given fields into the
current config, then re-validates) and `set_process_status` (activation
re-validates configured processes) are ADMIN on WEB only. The older
`create_service` and `update_service` also record versions.

`_application_items` stores `process_version`, `process_type` and
`process_snapshot` on each application. Enforcement reads the snapshot, so a
later edit never changes an open application. The fee was already copied, and
payments use it.

### Enforcement

| Rule | Where |
|---|---|
| Inactive process not offered or requestable | `_match_service`, `lookup_service`, `_renewal_service`, general `submit_application` |
| Renewal processes only through a document | general `submit_application` refuses `service_type = RENEWAL` |
| One valid document per type (new issuance) | general `submit_application` for registered citizens |
| Renewal window, allow expired, grace days | `_plan_entry` (planner, prepare, submit, start_renewal) |
| No CORRECTION stage | `update_application_status` refuses ADDITIONAL_INFO_REQUIRED |
| Approver role ADMIN, approval note | `update_application_status` on APPROVED |
| No EXTERNAL_ISSUANCE stage | `submit_external_document` |
| Validity period | `_register`: expiry ? issue date + validity months (31-day months) |

A configured active RENEWAL process for a document type takes precedence over
`DEFAULT_RENEWAL_SERVICE` and name matching.

### Catalog and agent

`list_service_catalog(service_type?)` returns active processes with public fields,
bilingual names and the demonstration notice. It is in the Gateway schema and
works for any caller. `lookup_service` matches English and Arabic names, and its
description and the agent prompt tell the agent to quote only configured values.
The Citizen Portal **Services** page lists the catalog, applies for NEW_ISSUANCE
processes (with confirmation), and sends renewals to the planner. The renewal
request page shows the Arabic name, description and validity.

### Admin UI

**Services & processes**: a list with type, status and version. The form puts
the process type outside, so the fields follow it. Stages are built from the
checkboxes and the fee, a change reason is required, and saving publishes a new
version with an optimistic version check. Activation needs a reason. The version
history shows each version's configuration.

## 22. Walk-in queue
### Data
Tickets stay `TICKET#<id>` items in the records table. gsi2 `QUEUE#<branch>#<date>#<status>`
/ `<seq:05d>` gives each status list in ticket order; gsi1 `CITIZEN#<cid>` / `TICKET#...`
links the citizen. New fields: `service_id`, `service_name(_ar)`, `arrived_at`,
`issued_by`, `called_at`/`called_by`, `wait_seconds`, `recall_count`, `last_called_at`,
`service_started_at`/`served_by`, `completed_at`, `service_seconds`, `cancel_reason`,
`closed_at`, `application_ids` and `status_history`. Older `SERVING` tickets are read
as `IN_SERVICE`.
### Actions
| Tool | From | To | Who |
|---|---|---|---|
| `issue_walkin_ticket` | ? | WAITING | human staff (WEB) |
| `call_next_ticket(counter)` | WAITING (oldest) | CALLED | human staff |
| `recall_ticket` | CALLED | CALLED (+1 recall) | human staff |
| `start_service` | CALLED | IN_SERVICE | human staff |
| `complete_service(application_id?, note?)` | IN_SERVICE | COMPLETED | human staff |
| `cancel_ticket(reason)` | WAITING, CALLED | CANCELLED | human staff |
| `mark_no_show` | CALLED | NO_SHOW | human staff |
| `link_ticket_application` | any | ? | human staff |
| `update_walkin_ticket` | older generic tool, routes to the actions above | | human staff |
| `queue_dashboard`, `list_walkin_queue` | read | | staff, admin |
| `walkin_report` | read | | admin |
| `public_queue` | read, no citizen data | | anyone |

Each move is one transaction with `version = :v`, so two counters calling at the
same moment get different tickets (call next skips a ticket that lost the race).
### Estimates
Average service seconds from today's COMPLETED tickets, else the last 7 days;
active counters = distinct counters with CALLED or IN_SERVICE tickets (minimum 1).
Estimate for position p = p x average / counters, or none without data.
### UI
Admin Portal **Walk-in Tickets**: Queue (metrics, call next for your counter,
counters table, waiting table, actions for the selected ticket), Issue ticket
(citizen ID or national ID, service, optional arrival time) and, for
administrators, Walk-in report with CSV. `web-ui/queue_screen.py` is the public
screen: it calls `public_queue` without a token every 10 seconds; `?branch=` and
`?lang=ar` select branch and language.

## 23. Staff-assisted submission
### Assisted session
`ASSIST#<id>` in the records table: `citizen_id`, `staff_user_id`, `staff_id`,
`verification_method` (ID_DOCUMENT_CHECKED or AUTHORIZED_REPRESENTATIVE), representative
fields, `citizen_consent`, `consent_recorded_at`, `expires_at` (+120 min), `status`
(ACTIVE, ENDED), `ticket_id`. gsi1 `CITIZEN#<cid>` / `ASSIST#<ts>`; gsi3 `USER#<staff>` /
`ASSIST#<cid>#<ts>`, so the active session of an employee for a citizen is one query.
While a session is active the employee has citizen access (`_staff_can_access_citizen`), so the
existing document upload, extraction, planner and renewal tools work for that citizen.
### Tools (web-only, human staff)
| Tool | Notes |
|---|---|
| `search_citizens(query)` | exact national ID / citizen ID / email, or name contains; masked; audited |
| `register_verified_citizen(...)` | ID number twice + consent; `identity_verified`; starts a session |
| `start_assisted_session(...)` | consent + ID check or representative; mismatch audited (ASSIST_DENIED) |
| `end_assisted_session`, `list_assisted_sessions` | own sessions (admins may end any) |

`complete_registration` links a sign-up to an identity-verified record when the national ID and
the Cognito-verified email match and the record has no account yet.
### Submission
`_submission_context` runs for every registered submitter. Citizens get `ONLINE`. Staff need an
active session and `confirmed=true`; the context adds `application_channel` (WALK_IN when the
citizen has a CALLED or IN_SERVICE ticket today, preferring one this employee serves), `assisted`,
`assistance_id`, `submitted_by_role`, `submitted_by_staff_id`, `verification_method`,
`citizen_confirmation` and the ticket. These are stored on the application (and channel,
submitter and ticket number on the index), in the CREATE audit and in the citizen's notification;
the ticket gets the application ID.
### Approval
`_auto_candidate` sorts the submitter of an assisted request last. `_assign` adds the warning
ASSIGNEE_SUBMITTED; decisions by the submitter carry `decided_by_submitter` in the audit. Approval
is not blocked, following "prefer".
### UI
Admin Portal **Assisted Submission** (admins and staff agents): find the citizen, or register one,
then verify and record consent; then a workspace per active session with Documents (upload,
extraction, review), Renew a document and New document application, each with a confirmation by
the citizen. Request details show the channel, ticket and submitter; the queues show the channel.
Settings has "Staff agents may register verified citizens".

## 24. New civil ID and passport issuance
### Rules
`processes.STAFF_ONLY_ISSUANCE_TYPES = ("NATIONAL_ID", "PASSPORT")`; `processes.staff_only(record)` is
true for a NEW_ISSUANCE process (or an application's snapshot) of those types. In
`submit_application`, a staff-only service calls `_authorize_issuance` (assisted staff session;
STAFF_AGENT department = process department), builds the form with `_issuance_form` (verified record
fields; only contact_phone, preferred_language and notes are accepted) and requires every supporting
document through `_attachments` (shared with renewals). Citizens, the agent channel and legacy guests
get FORBIDDEN with a message pointing to appointments.
### Application types
`APP_TYPES = ("GENERAL", "RENEWAL", "NEW_ISSUANCE")`. `_application_items` sets NEW_ISSUANCE from the
process type and stores the process document type; `process_type` and `document_type` are index
fields. `app_type(a)` also reads older NEW_ISSUANCE records stored as GENERAL. Queues, the dashboard
(`open_new_issuance_requests`), analytics (`new_issuance_requests`, `new_other_requests`, monthly
series per type, filter), the admin report and the portals use it.
### Tools
`prepare_issuance(citizen_id, service_type)` (web-only, human staff with citizen access): service,
fee, requirements, verified citizen details, supporting documents, eligibility, authorization and
`can_submit`. `list_service_catalog` adds `staff_only_submission` and `how_to_apply`.
`_issue_fields` requires the process document type for NEW_ISSUANCE registrations; the citizen is
told "Your new ...".
### UI
Citizen Portal Services: staff-only services show the requirements, "apply in person" and an
appointment form. Admin Portal Assisted Submission -> New document application: the issuance form.
New Document Requests: New issuance / Other selector. Type shown in request details and dashboards.
### Workshop data
`scripts/seed_issuance_demo.py` creates SVC-CIVILID-NEW and SVC-PASSPORT-NEW (demonstration values,
skipped if present) and optionally "Sara Synthetic (demo)". `make_synthetic_documents.py` adds
`demo-supporting-birth-certificate.pdf` and `demo-supporting-personal-photo.pdf`, labelled
DEMONSTRATION SUPPORTING DOCUMENT - NOT AN OFFICIAL DOCUMENT.

## 25. Citizen lifecycle
`govease_core/lifecycle.py` (`LifecycleMixin`, mixed into `GovEase`).
### Records
Citizen: `status`, `gsi2pk CITIZEN#STATUS#<status>`, `status_history`, `status_reason`, and for DECEASED
`date_of_death`, `deceased_case_id`, `previous_status`. Case `LIFECYCLE#<id>`: `case_type` (DECEASED,
CORRECTION), `status` (PENDING_REVIEW, APPLIED, REJECTED, CORRECTED), requester, reviewer, date, evidence
reference, reason, `preview`, `effects`, `original_case_id`; gsi1 `CITIZEN#<cid>` / `LIFECYCLE#<ts>`,
gsi2 `LIFECYCLE#STATUS#<status>`; lock `UNIQUE#LIFECYCLE_PENDING#<cid>`. User: `lifecycle_authority`.
Document: `INVALID` with `invalidated_reason HOLDER_DECEASED`, `invalidated_case_id`,
`status_before_invalidation`; `reminders_stopped`, `reminders_stopped_case_id`. Application:
`admin_hold {reason, case_id, at, by, resolution}`; index `on_hold`, `hold_case_id`.
### Tools (web-only, human administrators)
`set_citizen_status`, `lifecycle_overview` (status, cases, effects preview), `request_deceased_status`,
`request_status_correction`, `review_lifecycle_case`, `list_lifecycle_cases`, `close_held_application`,
`set_lifecycle_authority`. Settings `invalidate_on_death` (SSM renewal settings or env
`INVALIDATE_ON_DEATH`).
### Enforcement elsewhere
`_require_active_citizen` in submissions (general, renewal), tickets and appointments; assisted sessions
already require ACTIVE. `_require_not_held` in status changes, payments and issuance. The planner gives
no eligibility or reminders for a record that is not ACTIVE and none for documents with stopped
reminders; `list_expiring_documents` leaves them out. `ON_HOLD` request queue.
`update_document_status` requires a person in the portal and refuses case-managed invalidations.
### UI
Admin Portal **Citizen Status** (ADMIN): pending second reviews with the effects preview; a citizen's
status, cases, suspend/reactivate, register a verified death, correction, held requests; lifecycle
authority. Citizens page status filter; request details show holds; Settings has the document types.
Citizen Portal shows a notice when the record is not active.
### Scripts
`scripts/grant_lifecycle_authority.py` (operator, audited) and `scripts/seed_lifecycle_demo.py`
(synthetic "Omar Synthetic (demo)" with demonstration civil ID, passport and driving licence).

## 26. AI agent and Gateway
### Tools
`handler.TOOLS` names every tool published through the Gateway with its kind (READ or CONFIRM);
`tool_specs/govease.json` lists exactly these (checked by tests against the method signatures). The
Gateway target in `agentcore/agentcore.json` keeps `toolSchemaFile: tool_specs/govease.json` and the
`workshop-govease-tools` Lambda. New tools live in `govease_core/agent_tools.py` (`AgentToolsMixin`) and
reuse the existing checks (`_citizen_for`, `_require_citizen`, `_require_application`, role checks).
Removed from the agent schema (still web tools): user, service, payment, task, walk-in, document status,
audit and citizen-registration tools.
### Confirmation
For an AGENT-channel call of a CONFIRM tool by a registered user, the handler calls
`propose_agent_action`: it checks what it can (ownership, eligibility, missing documents, staff-only
services, dates) and stores `ACTION#<id>` (tool, args, summary, PENDING, expires in 30 minutes; gsi1
`USER#<actor>` / `ACTION#<ts>`). `confirm_agent_action` (WEB channel, same user) moves PENDING -> CONFIRMED
(conditional, so it runs once), runs the tool with the actor's channel set to AGENT, and records EXECUTED
or FAILED. `cancel_agent_action`, `list_agent_actions`. Guests (legacy open access) are unchanged.
### Runtime
`app/GovEaseAgent/prompts.py`: citizen and admin prompts, shared rules, language instruction. The payload
carries `mode` (citizen or admin) and `language`; `actor_id` is still replaced in every tool call by the
`ActorContextHook`, and tokens never reach the agent.
### Portals
`web-ui/govease_web/assistant_chat.py`: one conversation (history), `st.chat_input` with the single file
upload (accept_file), the document review form under the conversation, and confirmation cards. Citizen
Portal: Assistant tab. Administration Portal: **AI Assistant** section (admin mode, no upload).

## 27. Notifications and reminders
`govease_core/notifications.py` (`NotificationsMixin`).
### Records
Notification (existing fields, unchanged English `message` and `type`) plus `event`, `params`,
`message_ar`, `deliveries {IN_APP, EMAIL, SMS: status, at, reason | provider_message_id | error,
attempts, final}`, `read_at`, `dispatched_at`; gsi3 `NOTIFY#PENDING` until dispatched. Reminder lock
`UNIQUE#REMINDER#<document>#<expiry>#<interval>`. Job record `JOB#<job>` with the last run. Preferences
`notification_preferences {email, sms, expiry_reminders}` and `preferred_language` on the citizen record
(citizens) or user record (staff).
### Jobs
`run_expiry_reminders` (DOCUMENT_EXPIRY index up to the largest interval) and `dispatch_notifications`
(pending index). The Lambda handler accepts `{"source": "govease.scheduler", "job": ...}` from
EventBridge Scheduler (`scripts/configure_notifications.sh`: daily 05:00 UTC and every 5 minutes, a
scheduler role that may only invoke this function). Administrators can run a job from the portal.
### Channels
SSM `notification-settings` `{"email_from", "sms_enabled", "max_attempts"}`. SES `SendEmail` from the
verified sender (IAM condition `ses:FromAddress`), SNS `Publish` to the phone number (transactional).
External texts come from fixed templates whose only parameter is the number of days. Records of deceased
citizens get no external messages.
### UI
Citizen Portal **Notifications** tab and Administration Portal **Notifications** section: unread count,
unread/all, mark read, delivery per channel, preferences; administrators also see delivery status and
run jobs.
