# Tasks: GovEase Document Renewal and Issuance System

Status: `[x]` done in this phase, `[ ]` to do. Tasks marked **(you)** need the
AWS CLI with your workshop credentials in the UCRT64 shell.

## Phase 1: Foundation (this change)

- [x] 1. Analyze the current frontend, agent, Gateway, Lambda, data stores and
  SSM parameters, and record the findings (design §1).
- [x] 2. Write requirements, design and this task list.
- [x] 3. Lambda configuration: lazy env → SSM lookup, optional records table,
  region from `AWS_REGION` (R2).
- [x] 4. Common utilities: prefixed ids, UTC timestamps, domain errors, `Decimal`
  conversion (R15).
- [x] 5. Validation for names, emails, phones, dates, languages, amounts,
  enumerations and time slots (R4, R5, R8, R9).
- [x] 6. Roles and actor resolution, permission checks (R3).
- [x] 7. Repository: key builders, uniqueness locks, counters, transactions for
  the records table and applications table (R15, design §3).
- [x] 8. Services: citizens, users, documents, services, applications with the
  state machine, payments, appointments, renewals, tasks, walk-in tickets,
  notifications and audit logging (R4–R14).
- [x] 9. Lambda handler: keep the six legacy tools, fix the overwrite in
  `submit_application`, add ownership checks for registered users, persist
  appointments for citizens, route new tools (R1).
- [x] 10. Extend `tool_specs/govease.json` with the new tools and an optional
  `actor_id` on every tool. Legacy required fields are unchanged.
- [x] 11. Agent: add `ActorContextHook` so tool calls carry the verified
  `actor_id` (R3.7).
- [x] 12. Operations scripts: discover, provision records table, deploy Lambda,
  bootstrap admin, backfill application index (design §9).
- [x] 13. Automated tests with moto for legacy tools, validation, roles, state
  machine, uniqueness, ticket numbering, renewals and audit (R16).

## Phase 1 rollout (you)

- [ ] 14. **(you)** Run `scripts/discover.sh` and check that the services and
  applications tables have the key schemas in design §1.
- [ ] 15. **(you)** Run `scripts/provision_records_table.sh`.
- [ ] 16. **(you)** Run `scripts/deploy_lambda.sh`, then call `lookup_service`
  through the agent to confirm the legacy tools still work.
- [ ] 17. **(you)** Run `agentcore deploy` from the project root to publish the
  new tool schema and the agent hook.
- [ ] 18. **(you)** Run `python scripts/bootstrap_admin.py` to make your web user
  an `ADMIN`.
- [ ] 19. **(you)** Run `python scripts/backfill_application_index.py` so legacy
  applications appear in `list_applications`.
- [ ] 20. **(you)** If a new tool returns `INTERNAL_ERROR`, check the Lambda's
  CloudWatch logs for `AccessDenied` on the records table (design §11).

## Phase 2: Later

- [ ] 21. Web UI: role-aware pages for staff queues, tasks and the admin audit
  view, next to the chat.
- [ ] 22. Notification delivery by email or SMS (SES or SNS).
- [ ] 23. Payment provider integration with signed webhooks.
- [ ] 24. Scheduled job (EventBridge) to flag `EXPIRING_SOON` and `EXPIRED`
  documents and notify citizens.
- [ ] 25. Link Textract output to `add_document` so extracted fields prefill
  document records.
- [ ] 26. Set `LEGACY_OPEN_ACCESS=false` once every web user has a user record.

## Phase 2a: Authentication and role-based access (this change)

- [x] 27. Requirements R17 to R20 and design §12.
- [x] 28. Lambda: verify Cognito access tokens (issuer, client, token use,
  `GetUser`); the token identity overrides `actor_id`; fail closed when web auth
  is not configured.
- [x] 29. Lambda: `complete_registration` (verified email only, `CITIZEN` only),
  `resolve_login`, `list_payments`, `list_users`, `list_citizens` and
  `update_document_status`; payments indexed by citizen.
- [x] 30. Agent hook strips `access_token`; web-only tools left out of the Gateway
  schema.
- [x] 31. Web app: registration, email verification, sign-in by email or citizen
  ID, forgot password, new-password challenge, sign-out with token revocation,
  idle and absolute timeouts, sign-in lockout.
- [x] 32. Role dashboards for CITIZEN, STAFF_AGENT and ADMIN, profile completion,
  assistant chat, English and Arabic (RTL), small-screen layout.
- [x] 33. Tests: registration, login, logout, sessions, unauthorized access and
  role routing (backend and UI).

## Phase 2a rollout (you)

- [ ] 34. **(you)** `bash scripts/configure_web_auth.sh` to create the SSM
  parameters and see the pool settings. Add `--apply` to enable self sign-up and
  email verification.
- [ ] 35. **(you)** `bash scripts/deploy_lambda.sh`, then
  `agentcore deploy` for the updated tool schema and hook.
- [ ] 36. **(you)** Restart the web UI: `streamlit run app.py` from `web-ui`.

## Phase 2b: My Documents (this change)

- [x] 37. Requirements R21 and design §13.
- [x] 38. Lambda: configurable document types, upload slots (presigned POST),
  file verification, Textract FORMS + QUERIES extraction, review and save,
  cancel, temporary view and download links, duplicate locks, display statuses,
  ownership check on `extract_document`.
- [x] 39. Agent prompt: review uploaded documents and answer in the citizen's language.
- [x] 40. Web: My Documents page with one upload button, review form, status
  cards, secure links, renewal buttons; upload and agent reply in the same chat;
  5 MB upload limit; English and Arabic.
- [x] 41. Synthetic documents: `scripts/make_synthetic_documents.py` and
  `samples/synthetic/`.
- [x] 42. Tests: extraction, upload verification, duplicates, statuses, links,
  access control and the UI flow.

## Phase 2b rollout (you)

- [ ] 43. **(you)** `bash scripts/deploy_lambda.sh`, then `agentcore deploy`
  (tool schema and agent prompt).
- [ ] 44. **(you)** Run `python scripts/make_synthetic_documents.py --name "<your profile name>"`
  and upload the files from My Documents.
- [ ] 45. **(you)** If uploads fail with `INTERNAL_ERROR` or extraction always
  shows "could not read", check the Lambda logs for `AccessDenied` on S3 or
  Textract (design §13).

## Phase 2c: Document Renewal Planner (this change)

- [x] 46. Requirements R22 and design §14.
- [x] 47. Configurable expiring-soon threshold (default 90) and reminder points.
- [x] 48. `get_renewal_plan`: days remaining, classification, masked numbers,
  reminders, fees, requirements and processing time from the services table,
  demonstration labels, eligibility, cost totals; same eligibility enforced in
  `start_renewal`.
- [x] 49. Planner page: list and calendar views, metrics, Renew Now, assistant
  questions in the shared chat; English and Arabic.
- [x] 50. Agent: `get_renewal_plan` in the Gateway schema; prompt rules against
  inventing fees or eligibility.
- [x] 51. Tests: boundaries, configuration, fees, eligibility rules, masking,
  access control and UI.

## Phase 2c rollout (you)

- [ ] 52. **(you)** `bash scripts/deploy_lambda.sh`, then `agentcore deploy`.
- [ ] 53. **(you)** Optional: set thresholds with
  `aws ssm put-parameter --name /app/workshop/govease/renewal-settings --type String --value '{"expiring_soon_days":90,"reminder_days":[90,60,30,7]}'`.
- [ ] 54. **(you)** Optional: add `renewal_window_days`, `currency` and
  `required_documents` to services, or a "Passport Renewal" service, through the
  admin page or the services table. Leave `SERVICE_DATA_IS_DEMO` as true until
  the values are official.

## Phase 2d: Renewal request submission (this change)

- [x] 55. Requirements R23 and design §15.
- [x] 56. `prepare_renewal` and supporting uploads (`purpose=SUPPORTING`,
  `verify_supporting_upload`).
- [x] 57. `submit_application` extended: renewal path with confirmation,
  verified prefill, attachments, duplicate prevention, full application record,
  `payment_status`; `start_renewal` uses the same path.
- [x] 58. Payment status `DUE` on approval and `PAID` on confirmed payment.
- [x] 59. Renewal request page and My Applications page (English and Arabic);
  Renew buttons in My Documents and the planner open the request page.
- [x] 60. Agent prompt and Gateway schema for the new `submit_application`
  inputs and `check_status` output.
- [x] 61. Tests: prepare, confirmation, prefill tampering, attachments,
  duplicates, eligibility, payment status, owner-only tracking and the UI flow.

## Phase 2d rollout (you)

- [ ] 62. **(you)** `bash scripts/deploy_lambda.sh`, then `agentcore deploy`.
- [ ] 63. **(you)** Optional: add `department`, `requirements` and
  `required_documents` to services in the services table. They are shown as
  "Not configured" until you do.

## Phase 3: Renewal Administration Portal (this change)

- [x] 64. Requirements R24 and design §16.
- [x] 65. Backend: staff profile fields and staff IDs, department scope for
  staff agents on every citizen and application access, VIEW auditing, assignment
  warnings, services editing, tasks list, dashboard, reports, settings.
- [x] 66. `admin_app.py` with the eleven sections, sign-in without
  registration, citizen refusal, shared styling, English and Arabic.
- [x] 67. Citizen Portal: staff and administrators are directed to the
  Administration Portal; old staff and admin dashboards removed.
- [x] 68. Tests: staff management, department scope, services, settings,
  dashboard, reports and the portal UI for both roles.

## Phase 3 rollout (you)

- [ ] 69. **(you)** `bash scripts/deploy_lambda.sh` (no agent changes in this phase).
- [ ] 70. **(you)** Create the departments parameter, for example
  `aws ssm put-parameter --name /app/workshop/govease/departments --type String --value '["Civil Registry","Licensing"]'`,
  and set `department` on each service (portal Services page).
- [ ] 71. **(you)** From `web-ui`: `streamlit run admin_app.py --server.address 127.0.0.1 --server.port 8502`.
  Sign in with the account you made ADMIN with `scripts/bootstrap_admin.py`.
- [ ] 72. **(you)** Existing staff accounts have no department yet. Edit them
  in Staff Management, or they will see only requests assigned to them.

## Phase 3b: Request management (this change)

- [x] 73. Requirements R25 and design ?17.
- [x] 74. Channel-aware authorization: decisions, assignments and payment
  confirmations only from people in the portal; agent prompt and tool description.
- [x] 75. Queues and counts; `decide_application` with mandatory reasons,
  `last_decision`, task sync and status notifications.
- [x] 76. Manual assignment to eligible staff, reassignment with reason, and
  automatic assignment (per request, bulk, on submission) by department and workload.
- [x] 77. Supporting-document links for reviewers and the advisory AI check.
- [x] 78. Payment enabled on approval; citizen correction resubmission and payment
  recording in My Applications.
- [x] 79. Tests: lifecycle through every queue, assignment rules, human-only
  decisions, notifications, audit and the portal and citizen UI.

## Phase 3b rollout (you)

- [ ] 80. **(you)** `bash scripts/deploy_lambda.sh`, then `agentcore deploy`
  (updated agent prompt and tool description).
- [ ] 81. **(you)** Optional: turn on "auto-assign on submission" in Settings.

## Phase 3c: Payments (this change)

- [x] 82. Requirements R26 and design ?18.
- [x] 83. Simulated test gateway with signed, verified results and server-side secrets.
- [x] 84. `start_payment`, `complete_simulated_payment`, receipts, `payment_overview`;
  fee from the application; one successful payment per application; refunds.
- [x] 85. Citizen checkout (test outcomes only, no card fields), payments due on
  the dashboard, receipt downloads; admin Payments views and dashboard totals.
- [x] 86. Tests: approval gate, fee source, record fields, no card data, verification,
  duplicates, retries, refunds, receipts, overview and UI.

## Phase 3c rollout (you)

- [ ] 87. **(you)** `bash scripts/deploy_lambda.sh`, then `agentcore deploy`
  (record_payment description changed).
- [ ] 88. **(you)** Set `currency` on each service in the portal (Services page),
  or receipts will say the currency is not configured.

## Phase 3d: Issuance and completion (this change)

- [x] 89. Requirements R27 and design ?19.
- [x] 90. COMPLETED status reached only through document registration; SUPERSEDED and VALID document statuses.
- [x] 91. `register_issued_document` (staff) and external issuance with staff
  verification (`submit_external_document`, `verify_external_document`, `get_upload_url`).
- [x] 92. Portal: registration form on paid or free approved requests, external
  verification panel and queue. Citizen: document history, demonstration and
  renewal badges, external upload, completion notice.
- [x] 93. Demonstration issuance records in the synthetic documents script.
- [x] 94. Tests: gates, atomic completion, superseding, notifications, access,
  required fields, duplicates, external flow and UI.

## Phase 3d rollout (you)

- [ ] 95. **(you)** `bash scripts/deploy_lambda.sh`, then `agentcore deploy` (agent prompt).
- [ ] 96. **(you)** `python scripts/make_synthetic_documents.py --name "<citizen name>"` and use
  `samples/synthetic/demo-issued-*.pdf` when registering issued documents.

## Phase 3e: Administration dashboard (this change)

- [x] 97. Requirements R28 and design ?20.
- [x] 98. `dashboard_analytics` with KPIs, revenue split, chart series, recent applications and filters.
- [x] 99. Dashboard page: filters, KPI cards, received vs not-yet-received panels,
  five charts, recent applications with quick access, CSV exports (English and Arabic).
- [x] 100. Tests: KPI values from records, revenue split, charts, every filter,
  access, audit, CSV, quick access, staff dashboard unchanged.

## Phase 3e rollout (you)

- [ ] 101. **(you)** `bash scripts/deploy_lambda.sh`. No agent changes.

## Phase 3f: Renewal process management (this change)

- [x] 102. Requirements R29 and design ?21.
- [x] 103. `processes.py` validation and stage rules; versioned publish with optimistic checks and audit.
- [x] 104. `create_process`, `update_process`, `set_process_status`, `list_processes`, `get_process`,
  `list_service_catalog`; legacy service edits versioned.
- [x] 105. Application snapshots; enforcement of activation, eligibility, stages, approver, note and validity.
- [x] 106. Admin process UI with history; citizen Services page and new issuance applications; agent integration.
- [x] 107. Tests: validation cases, versioning and snapshots, activation, catalog, enforcement, authorization and UI.

## Phase 3f rollout (you)

- [ ] 108. **(you)** `bash scripts/deploy_lambda.sh`, then `agentcore deploy` (new catalog tool and prompt).
- [ ] 109. **(you)** In Services & processes, open each existing service and publish it once with a
  type, Arabic name, document type, validity and workflow, so it becomes a configured process.

## Phase 3g: walk-in queue
- [x] 110. Ticket model: staff-only issuing, required service, national-ID lookup, arrival time, IN_SERVICE and CANCELLED.
- [x] 111. Actions: call next, recall, start, complete, cancel, no-show; history, audit, wait and service seconds.
- [x] 112. Queue dashboard with estimates from real service times; public queue without citizen data.
- [x] 113. Visit links (automatic and manual) and staff access to the citizen being served.
- [x] 114. Administrative walk-in report with CSV; Admin Portal pages; public queue screen; English and Arabic.
- [x] 115. Tests: tests/test_walkin_queue.py; updated walk-in workflow and portal i18n tests.
## Phase 3g rollout (you)
- [ ] 116. **(you)** `bash scripts/deploy_lambda.sh`, then `agentcore deploy` (walk-in tool descriptions changed).
- [ ] 117. **(you)** Optional: run `streamlit run queue_screen.py --server.port 8503` from web-ui on the waiting-room display.

## Phase 3h: staff-assisted submission
- [x] 118. Citizen search (masked, audited) and verified registration with the staff setting; account linking later.
- [x] 119. Assisted sessions: consent, identity or representative check, expiry, binding, citizen notification, audit.
- [x] 120. Submission context: application_channel, submitted_by, ticket link, notifications and audit for both paths.
- [x] 121. Approval by a different employee: auto-assignment preference, assignment warning, audit flag.
- [x] 122. Admin Portal Assisted Submission page, channel in request details and queues, setting; English and Arabic.
- [x] 123. Tests: tests/test_assisted_submission.py; updated walk-in, settings and portal tests.
## Phase 3h rollout (you)
- [ ] 124. **(you)** `bash scripts/deploy_lambda.sh`, then `agentcore deploy` (submit_application description changed).

## Phase 3i: new civil ID and passport issuance
- [x] 125. Staff-only rule, department authorization, verified issuance form and required supporting documents.
- [x] 126. NEW_ISSUANCE application type in records, index, queues, dashboard, analytics, reports and portals.
- [x] 127. prepare_issuance; catalog flags; document type check and wording at registration.
- [x] 128. Citizen Services: requirements, apply in person, appointment booking; Admin issuance form; agent prompt.
- [x] 129. Seed script, synthetic supporting documents; tests/test_new_issuance.py; updated process and analytics tests.
## Phase 3i rollout (you)
- [ ] 130. **(you)** `bash scripts/deploy_lambda.sh`, then `agentcore deploy` (prompt and tool descriptions changed).
- [ ] 131. **(you)** `python scripts/seed_issuance_demo.py --department "Civil Registry" --synthetic-citizen`.
- [ ] 132. **(you)** Optional: `python scripts/make_synthetic_documents.py` for the demonstration files.

## Phase 3j: citizen lifecycle
- [x] 133. Citizen statuses, suspension and reactivation; lifecycle authority and operator script.
- [x] 134. DECEASED request with evidence, reason, confirmation; second authorized review; one pending case.
- [x] 135. Effects: configured invalidation, stopped reminders, held requests, refused new requests; closing held requests.
- [x] 136. Reviewed correction restoring exactly what the case changed; agent excluded; document status tool human-only.
- [x] 137. Admin Citizen Status page, citizen notice, settings, queues; synthetic demo seed; tests/test_citizen_lifecycle.py.
## Phase 3j rollout (you)
- [ ] 138. **(you)** `bash scripts/deploy_lambda.sh`, then `agentcore deploy` (prompt changed).
- [ ] 139. **(you)** `python scripts/grant_lifecycle_authority.py <admin1-email> <admin2-email>`.
- [ ] 140. **(you)** `python scripts/seed_lifecycle_demo.py`, then review Settings -> documents invalidated on death.

## Phase 3k: AI agent and Gateway upgrade
- [x] 141. Agent tools (agent_tools.py) with ownership and role checks; handler TOOLS and CONFIRM_TOOLS.
- [x] 142. Pending actions with confirmation by the person in the portal; agent cannot confirm.
- [x] 143. Curated Gateway schema (23 tools); official-decision and admin-write tools removed from the agent.
- [x] 144. Runtime prompts for citizen and admin modes, Arabic and English; payload mode and language.
- [x] 145. Shared chat with one upload button and confirmation cards; Admin Portal AI Assistant.
- [x] 146. Tests: tests/test_agent_tools.py; updated chat, schema and prompt tests.
## Phase 3k rollout (you)
- [ ] 147. **(you)** `bash scripts/deploy_lambda.sh`, then `agentcore deploy` (new tool schema, prompts and
  runtime files). Restart both Streamlit portals.

## Phase 3l: notifications and reminders
- [x] 148. Notification events with Arabic text and delivery records; counter payments notify too.
- [x] 149. Expiry reminders (90, 60, 30, 7, 1 by default) with reminder locks; preferences and status checks.
- [x] 150. Dispatcher: SES email and SNS SMS when configured, generic texts, retries, in-app fallback.
- [x] 151. Scheduler entry in the handler; scripts/configure_notifications.sh (EventBridge Scheduler, IAM, SES, SNS).
- [x] 152. Notification centre and preferences in both portals; admin delivery view and run-now.
- [x] 153. Tests: tests/test_notifications.py.
## Phase 3l rollout (you)
- [ ] 154. **(you)** `bash scripts/deploy_lambda.sh`.
- [ ] 155. **(you)** `bash scripts/configure_notifications.sh` (add `EMAIL_FROM=...` and/or `SMS_ENABLED=true`
  only if SES/SNS are allowed in your account).
## Phase 4: integration testing and documentation
- [x] 156. tests/test_integration_e2e.py: 15 end-to-end scenarios plus validation, IAM policy, S3 privacy,
  DynamoDB consistency and audit checks (mocked AWS).
- [x] 157. Fix: renewal submissions return application_channel like other submissions.
- [x] 158. iam/govease-tools-lambda-policy.json, requirements files, README.md.
- [ ] 159. **(you)** Run the deployment steps in README.md on the real account and test both portals,
  the agent and the schedules there (not possible in this environment).

