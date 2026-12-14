# Requirements: GovEase Document Renewal and Issuance System

## Introduction

GovEase today is a Bedrock AgentCore agent (`GovEaseAgent`) that reaches six tools
through the `workshop-gateway` MCP Gateway. The tools run in one Lambda function,
`workshop-govease-tools`, which uses DynamoDB (services and applications tables),
S3 (documents bucket), Amazon Textract and Amazon Translate. Resource names come
from SSM Parameter Store under `/app/workshop/govease/`. A Streamlit web UI signs
users in with Cognito (`workshop-gateway-auth` pool, `workshop-web` client) and
calls the agent runtime.

This feature extends GovEase into a Government Document Renewal and Issuance
System. It adds citizens, users and roles, documents, payments, appointments,
renewal processes, task assignments, walk-in tickets, notifications and audit
logs, while keeping every existing tool, service and application working.

## Glossary

- **Actor**: the signed-in user making a request, identified by the Cognito `sub`
  that the web UI sends to the agent as `actor_id`.
- **Legacy application**: an application written by the original
  `submit_application` tool (id format `APP-<citizen>-<service>`).
- **Records table**: the new DynamoDB table that stores the new entities.
- **Role**: one of `CITIZEN`, `ADMIN`, `STAFF_AGENT`.

## Requirements

### R1. Preserve existing behavior and data

**User story:** As a workshop participant, I want the extension to leave the
working agent and its data intact, so that nothing I built stops working.

1. WHEN the extended Lambda is deployed THEN the six existing tools
   (`extract_document`, `lookup_service`, `submit_application`, `check_status`,
   `book_appointment`, `translate_text`) SHALL keep their names and required
   input fields.
2. The system SHALL NOT delete, overwrite or change the key schema of the existing
   services table, applications table or documents bucket.
3. WHEN `check_status` receives a legacy application id THEN it SHALL return that
   application as before.
4. WHEN `submit_application` is called for a citizen and service that already has
   an application THEN the system SHALL create a new application with a new id
   instead of overwriting the existing item.
5. Writes to existing tables SHALL be additive (new items, or new attributes on
   items the new code created) and SHALL use condition expressions so an
   existing item is never replaced.

### R2. Configuration and secrets

1. The Lambda SHALL read table and bucket names from environment variables first,
   then from SSM parameters under `/app/workshop/govease/`.
2. The system SHALL reuse the existing SSM parameters
   (`services-table`, `applications-table`, `documents-bucket`) and add only
   `/app/workshop/govease/records-table` for the new table.
3. No credentials, client secrets or account-specific ARNs SHALL be hardcoded in
   Lambda or agent code. The region SHALL come from `AWS_REGION`.

### R3. Users and roles

**User story:** As an administrator, I want each user to have a role, so that
citizens, staff agents and administrators see and change only what they should.

1. The system SHALL support the roles `CITIZEN`, `ADMIN` and `STAFF_AGENT`.
2. A user record SHALL be keyed by the Cognito `sub` and hold email, role,
   status (`ACTIVE`, `DISABLED`) and an optional linked `citizen_id`.
3. Only an `ADMIN` SHALL create users with the `ADMIN` or `STAFF_AGENT` role or
   change a user's role. The first admin SHALL be created by an operator script.
4. A `CITIZEN` SHALL read and change only records linked to their own
   `citizen_id`.
5. A `STAFF_AGENT` SHALL read citizen records and applications, update the status
   of applications assigned to them, and serve walk-in tickets.
6. A `DISABLED` user SHALL be denied every new-entity operation.
7. The actor identity used for authorization SHALL come from the agent runtime
   payload, not from model-generated tool arguments.
8. WHEN the actor has no user record THEN the six legacy tools SHALL behave as
   before (controlled by `LEGACY_OPEN_ACCESS`, default `true`) and every new tool
   SHALL be denied, except `register_citizen`, which creates the actor's own
   citizen profile and `CITIZEN` user record.

### R4. Citizens

1. A citizen SHALL have a unique `citizen_id`, full name, national id number,
   date of birth, email, phone, preferred language and address.
2. The national id number SHALL be unique across citizens.
3. Email, phone, date and language values SHALL be validated before storage.
4. The system SHALL support looking up a citizen by national id number.

### R5. Documents

1. A document SHALL belong to one citizen and hold type (`NATIONAL_ID`,
   `PASSPORT`, `DRIVING_LICENSE`, `BUSINESS_LICENSE`, `VEHICLE_REGISTRATION`,
   `OTHER`), document number, issue date, expiry date, optional S3 key and status.
2. The expiry date SHALL be later than the issue date.
3. Document status SHALL be one of `ACTIVE`, `EXPIRING_SOON`, `EXPIRED`,
   `RENEWAL_IN_PROGRESS`, `REPLACED`, `REVOKED`.
4. The system SHALL list a citizen's documents and SHALL list documents that
   expire within a given number of days.

### R6. Services

1. The system SHALL keep using the existing services table as the service catalog.
2. An `ADMIN` SHALL be able to add a service only when no service with the same
   `service_id` exists.

### R7. Applications and status management

1. A new application SHALL receive a unique id `APP-<yyyymmdd>-<random>`, the
   citizen id, service id, form data, status, `created_at`, `updated_at` and a
   `version` number.
2. Application status SHALL follow this state machine:
   `DRAFT → SUBMITTED → UNDER_REVIEW → (ADDITIONAL_INFO_REQUIRED ↔ UNDER_REVIEW)
   → APPROVED → ISSUED`, with `REJECTED` reachable from `UNDER_REVIEW` and
   `CANCELLED` reachable from `DRAFT`, `SUBMITTED` and `ADDITIONAL_INFO_REQUIRED`.
3. WHEN a transition is not allowed THEN the system SHALL reject it and leave the
   application unchanged.
4. Status updates SHALL use optimistic locking on `version` so concurrent updates
   cannot overwrite each other.
5. Each status change SHALL be appended to the application's status history and
   written to the audit log.
6. WHEN the service has a fee greater than zero THEN the move to `ISSUED` SHALL
   require a payment with status `PAID`.
7. The system SHALL list applications by citizen and by status.

### R8. Payments

1. A payment SHALL belong to one application and hold amount, currency, method,
   status (`PENDING`, `PAID`, `FAILED`, `REFUNDED`) and an optional external
   reference.
2. Amounts SHALL be positive decimals with at most two decimal places.
3. This phase SHALL record payments only. It SHALL NOT call a payment provider.

### R9. Appointments

1. An appointment SHALL hold citizen, service, optional application, branch, date,
   time slot and status (`BOOKED`, `CHECKED_IN`, `COMPLETED`, `CANCELLED`,
   `NO_SHOW`).
2. The date SHALL be today or later.
3. Only one active appointment SHALL exist per branch, date and time slot.
4. `book_appointment` SHALL persist an appointment WHEN the actor is a registered
   citizen, and SHALL keep its legacy response otherwise.

### R10. Renewal processes

1. A renewal process SHALL link a citizen, the document being renewed, the
   service and the resulting application.
2. Starting a renewal SHALL create the application in `SUBMITTED` status and mark
   the document `RENEWAL_IN_PROGRESS`.
3. Only one open renewal SHALL exist per document.
4. WHEN the application reaches `ISSUED` THEN the renewal SHALL be `COMPLETED`.
   WHEN it reaches `REJECTED` or `CANCELLED` THEN the renewal SHALL close with the
   same outcome and the document SHALL return to its previous status.

### R11. Task assignments

1. An `ADMIN` SHALL assign an application to a `STAFF_AGENT`.
2. A task SHALL hold application, assignee, assigner, status (`OPEN`,
   `IN_PROGRESS`, `DONE`, `REASSIGNED`), priority and optional due date.
3. A staff agent SHALL list their open tasks.

### R12. Walk-in tickets

1. The system SHALL issue walk-in tickets per branch and day with a sequential,
   human-readable number (for example `A-001`).
2. Ticket numbers SHALL be unique per branch and day under concurrent requests.
3. Ticket status SHALL be one of the statuses in R30 (`SERVING` is the older
   name of `IN_SERVICE`), and staff SHALL list the waiting queue in ticket order.

### R13. Notifications

1. The system SHALL create an in-app notification for the citizen when their
   application status changes, a task is assigned, or an appointment is booked.
2. A notification SHALL hold recipient, channel (`IN_APP` in this phase), type,
   message, status (`UNREAD`, `READ`) and timestamp.
3. A user SHALL list and mark as read only their own notifications.

### R14. Audit logs

1. Every create, update and status change of a new entity SHALL write an audit
   entry with actor, actor role, action, entity type, entity id, timestamp and a
   summary of changed fields.
2. Audit entries SHALL be append-only: the code SHALL write them with a
   condition that the item does not exist and SHALL provide no update or delete.
3. Audit entries SHALL NOT contain full national id numbers or form data.
4. An `ADMIN` SHALL query the audit log by entity and by actor.

### R15. Identifiers, timestamps and indexes

1. Every entity SHALL have a unique, prefixed identifier (for example `CIT-`,
   `DOC-`, `PAY-`) and ISO-8601 UTC `created_at` and `updated_at` timestamps.
2. The records table SHALL provide indexes for: entity by id; children by owner
   (citizen, application, user); entities by status or queue; and work by
   assignee or actor. No access path in this phase SHALL require a table scan,
   except the existing service catalog lookup.

### R16. Testing

1. The foundation SHALL have automated tests that run locally without AWS access.
2. Tests SHALL cover the legacy tools, validation, role checks, the application
   state machine, uniqueness rules, ticket numbering and audit logging.

### R17. Citizen registration and sign-in (web)

1. The registration page SHALL collect full name, citizen ID, email, phone number
   (international format), preferred language (English or Arabic), password and
   password confirmation, and SHALL validate them before calling Cognito.
2. Accounts SHALL be created in the existing Cognito pool `workshop-gateway-auth`
   through the public `workshop-web` client. Cognito stores the password hash;
   the app SHALL never store or log a password.
3. A new account SHALL verify its email with a code before it can sign in, and
   the backend SHALL create the citizen profile only for a verified email.
4. Citizens SHALL sign in with their email or citizen ID and password. Citizen ID
   sign-in works after the first sign-in, which creates the citizen record.
5. Wrong passwords and unknown accounts SHALL get the same message. Five failed
   attempts SHALL lock the sign-in form for 60 seconds, in addition to Cognito's
   own protection.
6. Password reset SHALL use a code sent to the verified email, and SHALL give the
   same answer whether or not the account exists.
7. Public registration SHALL only ever create `CITIZEN` users.

### R18. Sessions

1. Tokens SHALL be kept only in the server-side session, never in the browser,
   URL, logs or agent payload.
2. A session SHALL end after 15 minutes without activity or 8 hours in total.
   The access token SHALL be refreshed before it expires.
3. Sign-out SHALL revoke the user's tokens in Cognito (global sign-out) and clear
   the session.

### R19. Backend authorization for web requests

1. Every web request SHALL carry the user's Cognito access token. The Lambda
   SHALL verify it with Cognito and SHALL check that its issuer, client and token
   use match the configured pool and web client.
2. With a token present, the identity SHALL come from the token and any
   `actor_id` in the request SHALL be ignored.
3. Missing web-auth configuration SHALL fail closed (`NOT_CONFIGURED`).
4. `resolve_login` and `complete_registration` SHALL NOT be published to the
   Gateway, and the agent hook SHALL strip any `access_token` from tool input.

### R20. Role dashboards

1. After sign-in, each role SHALL land on its own dashboard: citizen services,
   staff workspace, or administration. A user without a role SHALL see profile
   completion. Requesting another role's dashboard SHALL show a notice and the
   user's own dashboard.
2. Citizens SHALL see only their own documents, applications, payments,
   appointments and notifications.
3. Administrators SHALL create and disable staff accounts, assign applications,
   view citizens, change document record status and query the audit log.
4. All pages SHALL be available in English and Arabic, with a right-to-left
   layout for Arabic, and SHALL work on small screens.

### R21. My Documents (Citizen Portal)

1. A signed-in citizen SHALL upload an existing document with one upload button.
   Accepted files are PDF, JPG and PNG, single page, up to 5 MB.
2. Document types SHALL include civil ID, passport, driving licence, business
   licence, vehicle registration and other. Administrators SHALL be able to add
   or relabel types through configuration without removing the built-in ones.
3. Files SHALL be stored in the existing private documents bucket under
   `citizens/<citizen_id>/documents/`, at a key chosen by the backend.
4. The backend SHALL verify the stored file's size, SHA-256 and file signature
   before reading it, and reject and delete files that do not match.
5. The backend SHALL read the file with Amazon Textract (FORMS and QUERIES) and
   extract the document type, document number, holder name, issue date, expiry
   date and issuing authority when they are present.
6. The extracted details SHALL be shown for the citizen to confirm or correct.
   No document record SHALL be created until the citizen saves. Corrections
   SHALL be recorded in the document and the audit log.
7. Document cards SHALL show one of VALID, EXPIRING_SOON, EXPIRED, UNDER_RENEWAL
   or INVALID, computed from today's date and the record's status.
8. Owners (and staff) SHALL view and download files only through presigned links
   that expire after 5 minutes. Every link issue SHALL be audited.
9. The same file SHALL NOT be uploaded twice by a citizen, and a document type
   and number SHALL be registered only once across all citizens.
10. The upload SHALL be passed to the GovEase agent as `document_key`, and the
    upload and the agent's reply SHALL be added to the existing chat conversation.
11. Workshop testing SHALL use synthetic documents only.

### R22. Document Renewal Planner

1. For every current document (replaced records excluded) the system SHALL
   calculate the days remaining until expiry (negative once expired).
2. Documents SHALL be classified as VALID (more than the expiring-soon threshold
   remaining), EXPIRING_SOON (the threshold or fewer, including the expiry day),
   EXPIRED (expiry date passed), UNDER_RENEWAL (an open renewal exists) or
   INVALID (officially invalidated or replaced). The threshold SHALL default to
   90 days. This replaces the 30-day window in R5 and R21.
3. The expiring-soon threshold and the reminder points (default 90, 60, 30 and 7
   days before expiry) SHALL be configurable without code changes.
4. The planner SHALL offer list and calendar views showing the document type,
   masked document number, expiry date, days remaining, renewal fee, renewal
   eligibility and estimated processing time.
5. Fees, currencies, requirements and processing times SHALL come only from the
   existing services table. Missing values SHALL be shown as not configured.
   While the services table holds workshop data, these values SHALL be labelled
   as demonstration values.
6. Eligibility SHALL use a service's configured `renewal_window_days` when it
   exists. Otherwise a planner default (expiring soon or expired) SHALL apply and
   SHALL be labelled as not an official rule. The backend SHALL enforce the same
   eligibility when a renewal starts.
7. Eligible documents SHALL have a Renew Now button.
8. The GovEase agent SHALL answer which documents expire soon and what upcoming
   renewals cost using only the planner's data.

### R23. Renewal request submission and My Applications

1. A citizen SHALL start a renewal request from My Documents, the Renewal
   Planner or the Renewal request page by choosing an eligible document.
2. The system SHALL load the document's renewal service from the services table
   and show its department, fee, estimated processing time, renewal requirements
   and required supporting documents. Missing values SHALL show as not configured,
   and demonstration values SHALL be labelled.
3. The application form SHALL be filled from the verified citizen profile and the
   document record. These fields SHALL be read-only, and the backend SHALL reject
   any attempt to change them. Only contact phone, preferred language and notes
   are editable.
4. Each required supporting document SHALL be shown as on file (matched to the
   citizen's existing documents) or missing. Missing ones SHALL be uploaded as
   verified supporting files before submission.
5. The citizen SHALL review the application and tick an explicit confirmation.
   The backend SHALL reject renewal submissions without `confirmed = true`.
6. `submit_application` SHALL save the validated form_data, citizen_id,
   document_id, service_id, department, application_type, submitted_date, fee,
   status `SUBMITTED` and payment_status `NOT_DUE`, under a new unique
   application ID. Its original required inputs SHALL stay unchanged.
7. Only one active renewal request SHALL exist per document. A second request
   SHALL be refused with the open application's ID until that one is closed.
8. Payment status SHALL become `DUE` when an application with a fee is approved,
   and `PAID` when a payment for it is confirmed.
9. My Applications SHALL list the citizen's applications and show each one's
   status, payment status, details, attachments and status history using
   `check_status`. Citizens SHALL only see their own applications, and an unknown
   ID SHALL get the same message as someone else's.

### R24. Renewal Administration Portal

1. A separate web portal (`web-ui/admin_app.py`) SHALL serve ADMIN and
   STAFF_AGENT users. STAFF_AGENT means a human renewal-centre employee, not the
   AI agent. Citizens SHALL be refused, and the portal SHALL offer no public
   registration. Staff and administrators who sign in to the Citizen Portal SHALL
   be pointed to it.
2. Administrators SHALL create, edit, activate and deactivate staff accounts.
   Each staff account SHALL store a staff ID (`STF-0001`…), name, email,
   department, role, account status and workload capacity. The current
   workload (open and in-progress tasks) SHALL be computed from the tasks.
3. The sidebar SHALL offer Dashboard, Citizens, Renewal Requests, New Document
   Requests, Staff Management, Task Assignments, Payments, Services, Walk-in
   Tickets, Reports and Settings. Staff agents SHALL NOT see Staff Management,
   Reports or Settings.
4. A staff agent SHALL see only requests in their department or assigned to them,
   and only citizens with such a request (or walk-in citizens they registered).
   Only the assignee SHALL move a request forward. Lookups outside their scope
   SHALL return "not found". The backend SHALL enforce all of this.
5. Every administrative change (staff, services, settings, assignments, status
   and payment changes) SHALL be audited with actor, role and changed values.
   Staff and administrator reads of citizen profiles SHALL be audited as VIEW.
6. Administrators SHALL edit service fees, currency, processing time,
   department, renewal window, requirements, supporting documents and the
   demonstration flag, and SHALL change the expiring-soon threshold, reminder
   days, demonstration flag and departments from Settings.
7. The portal SHALL use the Citizen Portal's styling and support English and
   Arabic (right to left).

### R25. Request management and decisions

1. The Administration Portal SHALL show renewal and new document requests in
   these queues, with counts: Unassigned, Assigned, Under review, Correction
   required, Approved, Awaiting payment, Paid, Rejected and Completed. Staff
   agents SHALL see only requests in their scope (R24.4).
2. Administrators SHALL assign a request to an eligible staff agent: an active
   STAFF_AGENT in the request's department. Assigning to another department SHALL
   need an explicit override and SHALL be flagged.
3. Automatic assignment SHALL be available per request, for all unassigned
   requests, and (when enabled in Settings) on submission. It SHALL pick the
   eligible staff agent in the department with the fewest open tasks and spare
   capacity, and SHALL leave the request unassigned when nobody is eligible.
4. Reassigning an assigned request SHALL require a reason of at least 5
   characters. The previous assignee SHALL be notified.
5. Authorized staff (the assignee, or an administrator) SHALL review details and
   open supporting documents through temporary links, and SHALL Start review,
   Approve, Reject, Request correction and Mark as issued.
6. Reject and Request correction SHALL require a reason of at least 5
   characters. The citizen SHALL see it and can send a correction back for
   review.
7. Approvals, rejections, correction requests, issuing, assignments and payment
   confirmations SHALL be accepted only from authorized people signed in to the
   portal (verified token), never through the AI agent channel. The AI agent MAY
   summarise supporting documents for a reviewer, and the result SHALL be labelled
   advisory.
8. Approval SHALL set the payment status to DUE when there is a fee. Citizens
   SHALL record a payment only once it is due and only for the exact fee; staff
   confirm it.
9. Every assignment, reassignment, decision and status change SHALL be audited
   with actor, role, channel and reason. Every status change SHALL notify the
   citizen, including the reason and any payment due.

### R26. Renewal payments (simulated gateway)

1. A citizen SHALL be able to pay only after their request is APPROVED, and only
   when it has a fee.
2. The amount and currency SHALL come from the approved application. An amount
   sent by a client SHALL be refused if it differs, and SHALL never be used.
3. A payment record SHALL hold payment ID, application ID, citizen ID, amount,
   currency, payment date, transaction reference and status, plus gateway,
   gateway reference, receipt number and test-mode flag.
4. The application payment status SHALL be NOT_DUE before approval, PENDING once
   approved, PAID after a verified successful payment, FAILED after a failed
   attempt (retry allowed) and REFUNDED after a refund. Payment records use
   PENDING, PAID, FAILED and REFUNDED.
5. The workshop SHALL use a clearly labelled simulated gateway with named test
   outcomes only. No card number, expiry, CVV or cardholder name SHALL be
   requested, accepted or stored.
6. A gateway result SHALL be verified (signature, payment, amount) before it
   changes anything. Only one successful payment SHALL exist per application.
7. A verified success SHALL set the application's payment status to PAID (the
   application stays APPROVED until staff mark it issued), notify the citizen and
   make a demonstration receipt available.
8. Receipts SHALL be downloadable as PDF by the owner and authorized staff, and
   SHALL say that they are demonstrations and not valid as proof of payment.
9. Administrators SHALL see received payments, approved applications awaiting
   payment, and expected payments for requests not yet decided, with totals per
   currency. Payment status SHALL appear on the citizen dashboard (payments due,
   pay now, receipts) and the administrative dashboard (totals).

### R27. Issuance and completion

1. After approval, and after payment when there is a fee, the assigned staff
   agent or an administrator SHALL register the newly issued document in the
   portal. They SHALL provide the document number, issue date, expiry date (in
   the future), issuing authority and the document file.
2. The file SHALL be stored in the private documents bucket under
   `citizens/<citizen_id>/issued/` after the usual size, checksum and file-type
   checks. Its metadata SHALL be stored in DynamoDB, linked to the citizen, the
   application, the renewal and the previous document.
3. The renewed document SHALL be VALID. The previous document SHALL be kept in
   the document history as SUPERSEDED.
4. The application SHALL become COMPLETED only in the same transaction that
   registers the document. A status change alone SHALL NOT complete it.
5. The citizen SHALL be notified, and SHALL view and download the renewed
   document from My Documents. Superseded documents stay viewable in the history.
6. If the renewed document was issued externally, the citizen MAY upload it with
   its details. It SHALL NOT replace the existing document until the assigned
   staff agent or an administrator verifies it. A rejection SHALL need a reason,
   and the citizen MAY submit again.
7. The system SHALL NOT generate documents that imitate passports, civil IDs or
   other official documents. Workshop files SHALL be plain records headed
   "DEMONSTRATION RECORD - NOT AN OFFICIAL DOCUMENT", and registered documents
   SHALL be flagged and shown as demonstration records while the workshop flag is on.

### R28. Renewal Administration Dashboard

1. Administrators SHALL see KPI cards computed from the stored records: registered
   citizens, active staff agents, current documents, expired and expiring-soon
   documents, new renewal requests, new issuance requests, unassigned and assigned
   tasks, approved, rejected and completed applications, total payments received,
   approved payments outstanding, and expected payments from pending requests.
2. Charts SHALL show applications per month, payments received per month, request
   status distribution, documents by type and staff workload.
3. Filters SHALL cover date range, department, document type, application type
   and status.
4. A recent applications table SHALL open a request directly in its queue, where
   it can be reviewed and assigned.
5. Every table and the KPIs SHALL be exportable as CSV, by administrators only.
   Viewing the dashboard SHALL be audited with the filters used.
6. Money actually received SHALL be shown separately from outstanding and expected
   amounts, which SHALL be labelled as not revenue. No statistic SHALL be hardcoded.
7. Staff agents SHALL keep their department-scoped dashboard.

### R29. Renewal process management

1. Administrators SHALL add, edit, activate and deactivate government services and
   renewal processes in the Administration Portal, without code changes.
2. Each process SHALL hold service ID, English name, Arabic name, document type,
   department, description, process type (NEW_ISSUANCE or RENEWAL), fee, currency,
   processing duration, validity period, required documents, eligibility rules and
   notes, approval requirements, workflow stages and a demonstration flag.
3. Renewal eligibility SHALL be configurable: the renewal window before expiry,
   whether expired documents may be renewed, and a maximum number of days after
   expiry. New issuance MAY require that the citizen holds no valid document of
   that type.
4. Workflow stages SHALL follow SUBMISSION > REVIEW > CORRECTION > APPROVAL >
   PAYMENT > ISSUANCE > EXTERNAL_ISSUANCE. Submission, review, approval and
   issuance are mandatory. Payment SHALL be present exactly when there is a fee.
   Correction and external issuance are optional, and external issuance is for
   renewals only. Approval MAY require an administrator and an approval note.
5. Invalid configurations SHALL be refused, with every problem reported.
6. Each change SHALL publish a new immutable version with a reason, and SHALL be
   refused if the process changed since it was loaded. Applications SHALL keep
   a snapshot of the version they were submitted under, including fee,
   requirements, rules, approval requirements, stages and validity, and SHALL be
   handled by that snapshot.
7. Inactive processes SHALL NOT be offered by lookup_service, the catalog, the
   Citizen Portal or the AI agent, and SHALL NOT accept new requests. Open
   applications continue.
8. Only administrators signed in to the portal SHALL change configurations, never
   through the AI agent. Every change SHALL be audited.
9. Citizens SHALL see the active catalog in English or Arabic, apply for new
   issuance processes, and renew through the existing renewal request.

### R30. Walk-in queue and ticket management
**User story:** As renewal-centre staff, I want to issue and serve numbered
tickets for citizens who visit in person, so that the queue is orderly and
waiting and service times can be reported.
1. Only staff and administrators signed in to the Administration Portal SHALL
   issue tickets, never citizens or the AI agent. A ticket SHALL capture the
   citizen (by citizen ID or national ID; the citizen must be registered), the
   requested service from the catalog, the arrival time (now, or HH:MM earlier
   today), the ticket number, the branch and later the service counter.
2. Ticket numbers SHALL be sequential per branch and day (`A-001`, `A-002`, ...)
   and unique under concurrent requests.
3. Ticket status SHALL be `WAITING`, `CALLED`, `IN_SERVICE`, `COMPLETED`,
   `CANCELLED` or `NO_SHOW`. Allowed moves: call next (WAITING to CALLED, oldest
   first, never the same ticket to two counters), recall (CALLED stays CALLED,
   counted), start service (CALLED to IN_SERVICE), complete (IN_SERVICE to
   COMPLETED), cancel with a reason (WAITING or CALLED) and no-show (CALLED).
   Other moves SHALL be refused. Every move SHALL be audited and kept in the
   ticket's history.
4. The queue dashboard SHALL show waiting tickets with position and estimated
   wait, the tickets at the counters, and today's figures. The estimate SHALL be
   position x average service time / active counters, using today's completed
   tickets or else the last 7 days, and SHALL be shown as unavailable when there
   is no data.
5. A ticket SHALL link to its citizen and to applications created during the
   visit: automatically for applications staff create while the ticket is in
   service, and manually (same citizen only).
6. The staff member who called or is serving a citizen's ticket today SHALL be
   able to open that citizen's records.
7. The system SHALL record waiting time (arrival to call) and service duration
   (start to completion). Administrators SHALL get a report per day and counter
   for up to 93 days, with CSV export.
8. Public queue screens SHALL show only ticket numbers, counters and estimated
   waits, without sign-in and without any citizen information.
9. Pages SHALL be available in English and Arabic.

### R31. Staff-assisted application submission
**User story:** As renewal-centre staff, I want to submit applications for a citizen who asks
for help, so that citizens who cannot or prefer not to apply online are served, without anyone
being able to act for a citizen without their consent.
1. Administrators and staff agents signed in to the Administration Portal SHALL search citizens
   by national ID, citizen ID, email or part of the name. Results SHALL show masked identifiers
   only, and every search SHALL be audited. The AI agent SHALL NOT search or act for citizens.
2. Staff SHALL create a citizen record only after checking the original identity document
   (the number is entered twice and must match) and recording consent. Administrators always
   may; staff agents only when the setting allows it (default on). Such records are marked
   identity-verified, and the citizen MAY later open an online account with the same national
   ID and the same verified email.
3. Before acting for a citizen, staff SHALL start an assisted session that records consent and
   either an identity document check matching the citizen's record or an authorized
   representative (name, different ID, authority reference). A mismatch SHALL be refused and
   audited. Sessions SHALL be bound to the employee and citizen, SHALL expire after 2 hours or
   when ended, and SHALL NOT be started by staff for their own citizen record. The citizen
   SHALL be notified when a session starts.
4. During a session staff SHALL upload documents with automatic extraction and review, submit
   renewals of eligible documents and apply for active non-renewal processes, after the citizen
   confirms the details. Unconfigured services SHALL be refused for assisted submissions.
5. Every application SHALL record `application_channel` ONLINE or WALK_IN and `submitted_by`
   (the authenticated user ID). Assisted applications SHALL also record the session,
   verification method, staff ID and how the citizen confirmed. They are WALK_IN when the
   citizen has a ticket being served today, and SHALL be linked to that ticket.
6. Review and approval follow the configured permissions (R18, R28). Automatic assignment SHALL
   prefer an employee other than the submitter; assigning the submitter SHALL warn, and a
   decision by the submitter SHALL be flagged in the audit log.
7. The citizen SHALL be notified of every application submitted on their behalf, and the
   submission SHALL be audited with the channel and session.
8. Pages SHALL be available in English and Arabic.

### R32. New civil ID and passport issuance
**User story:** As a renewal-centre employee, I want to submit a citizen's first civil ID or
passport application from verified records, so that these documents are issued only after an
identity check by a person.
1. NEW_ISSUANCE applications for civil IDs (NATIONAL_ID) and passports SHALL be submitted only by
   ADMIN users, or STAFF_AGENT users of the process's department, signed in to the Administration
   Portal and in an assisted session for the citizen (R31). Citizens SHALL be refused in the
   Citizen Portal, through the AI agent and through direct API requests.
2. Citizens SHALL see these services' requirements, fees and processing times, SHALL be told to apply
   in person, SHALL be able to book an appointment, and SHALL be able to track applications staff
   created for them.
3. The staff issuance form SHALL show the verified citizen information (read-only), the service
   requirements and fee, and every required supporting document as on file, uploaded or missing.
   Submission SHALL require every supporting document, the citizen's confirmation, and the process
   eligibility (no valid document of the same type). Identity fields SHALL come from the citizen
   record only.
4. Review, approval, payment, issuance and document registration SHALL use the existing workflow.
   The registered document SHALL have the process's document type. Official decisions and
   registration SHALL be made only by people in the portal, never by the AI agent.
5. NEW_ISSUANCE requests SHALL be distinguished from RENEWAL (and from GENERAL requests for services
   without a process type) in applications, queues, dashboards, analytics, reports and exports.
6. Workshop data SHALL be synthetic: demonstration processes, an optional synthetic citizen, and
   supporting and issued document files labelled as demonstration documents.

### R33. Citizen lifecycle
**User story:** As an administrator, I want to record that a citizen record is suspended or that
the citizen has died, with safeguards, so that no new requests or reminders are produced for it
while all history is kept.
1. Citizen status SHALL be ACTIVE, SUSPENDED or DECEASED.
2. Administrators in the portal SHALL suspend and reactivate a record with a reason (at least 10
   characters) and explicit confirmation. Documents SHALL NOT change on suspension.
3. Only administrators with lifecycle authority SHALL request a DECEASED status, with the date
   (not in the future, not before birth), an official evidence reference, a reason and explicit
   confirmation. Lifecycle authority SHALL be changed only by a holder for another administrator
   (first holders by an operator script), and is audited.
4. A DECEASED request SHALL take effect only after a different authorized administrator approves it
   with confirmation; a rejection needs a note. One request per citizen may be pending.
5. When applied, in one transaction: documents of the types configured in Settings become INVALID
   (workshop default civil ID and passport; other types keep their status); renewal reminders stop for
   the citizen's current documents; open requests are put on hold for administrative review and
   cannot be decided, paid or completed; and new requests, renewals, assisted sessions, tickets and
   appointments for the citizen are refused.
6. Applications, documents, payments, renewals and audit records SHALL be kept; nothing is deleted.
   Held requests MAY be closed (CANCELLED) by an authorized administrator with a reason; the record is
   kept.
7. A DECEASED status registered in error SHALL be undone only through a correction request reviewed by
   a second authorized administrator. It restores the previous citizen status, the documents and
   reminders changed by the original case, and releases its holds; the original case is marked
   CORRECTED.
8. The AI agent SHALL NOT declare a citizen deceased, change a citizen status or invalidate documents;
   none of these tools are available to it, and update_document_status requires a person in the portal.
9. The feature SHALL be demonstrated with synthetic records, and pages SHALL be in English and Arabic.

### R34. AI agent and Gateway for both portals
**User story:** As a citizen or a renewal-centre employee, I want the GovEase assistant to work with my
records in my portal, so that I get guidance and summaries without the assistant acting for me.
1. The Gateway SHALL keep extract_document, lookup_service, submit_application, check_status,
   book_appointment and translate_text, and SHALL add get_my_documents, get_expiring_documents,
   get_renewal_plan, get_service_requirements, calculate_renewal_fees, submit_renewal,
   get_my_applications, get_payment_status, get_document_status, get_renewal_history,
   get_admin_statistics, get_unassigned_requests, get_staff_workload and get_walk_in_queue. Tools that
   make official decisions or change administrative records SHALL NOT be published to the agent.
2. Every tool SHALL resolve the caller from the backend user record and SHALL check role, status and
   ownership (citizens: own records; staff agents: department or assignment; administrators: all).
3. Consequential writes requested by the agent (submit_application, book_appointment, submit_renewal)
   SHALL only prepare a pending action with a summary. It SHALL be carried out only when the same person
   confirms it in the portal with their own sign-in, once, within 30 minutes, under the agent's rules.
   The agent SHALL NOT be able to confirm. Pending actions MAY be cancelled.
4. The agent SHALL NOT approve or decide applications, issue or register documents, record or confirm
   payments, assign work or declare a citizen deceased.
5. The Citizen Portal assistant SHALL guide document upload, extraction, renewal planning, submission,
   payment guidance and tracking in one conversation with one upload button, showing uploaded files,
   messages, replies and confirmation cards. The Administration Portal SHALL have an assistant for
   authorized statistics, workload and request review.
6. The assistant SHALL answer in Arabic or English.

### R35. Notifications and reminders
**User story:** As a citizen or staff member, I want to be told about my documents and requests in my
language and channel, so that I do not miss an expiry, a decision, a payment or new work.
1. Expiry reminders SHALL be generated daily at configurable intervals (default 90, 60, 30, 7 and 1 day
   before expiry), once per document, expiry date and interval, for the nearest interval reached. No
   reminders SHALL be generated for documents being renewed, invalid, superseded or with stopped
   reminders, for citizen records that are not active, or for citizens who turned reminders off.
2. Citizens SHALL be notified when an application is submitted, under review, needs a correction, is
   approved (with payment due when there is a fee), rejected or cancelled, when a payment is confirmed,
   failed or refunded, and when the document is available. Staff SHALL be notified of assigned and
   reassigned tasks.
3. Every notification SHALL be stored in the app (notification centre with unread and read, mark one or
   all as read, read time) with English text and, for these events, Arabic text.
4. Email (Amazon SES) and SMS (Amazon SNS) SHALL be used only when configured and wanted by the
   recipient; otherwise the in-app notification is the delivery. Jobs SHALL be run by Amazon EventBridge
   Scheduler. Email and SMS SHALL contain no document numbers, application IDs, names or other personal
   details, and SHALL use the recipient's language.
5. Each notification SHALL record the delivery status and time per channel (in-app, email, SMS:
   delivered, sent with provider ID, failed with error and attempts, or not sent with the reason).
   Failed deliveries SHALL be retried up to the configured number of attempts.
6. Citizens and staff SHALL manage their own preferences (email, SMS, expiry reminders, language).
   Administrators SHALL see channel status, last job runs and failures, and run a job now.
