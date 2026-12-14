# GovEase Interactive Assistant — upgrade and operation

## What changed
- Citizen and Administration Portal assistants are available in LOCAL storage mode.
- The new local assistant uses the existing 23 AgentCore tool schemas and the same `handler.py`, `GovEase`
  service, SQLite repository and verified actor. It does not introduce a second data model.
- Citizen chat supports common English/Arabic requests, a recommendation report, guided task forms,
  document review in the same conversation and existing approval cards for renewals, applications and appointments.
- Administrator/staff chat offers statistics, workload, queue and unassigned request analysis. It can
  recommend an eligible department staff member based on recorded workload; the authorized administrator
  still assigns the request. Human-only tasks remain in the original portal screens, linked from chat.
- The existing deployed AgentCore prompts have been extended to recommend concrete next steps.
- Optional Bedrock Converse tool calling uses the existing tool schemas, role-restricted calls and the
  local database. No model can choose the actor, confirm a pending action, or invoke an official decision.
  The default mode is offline/rule-based, not an LLM.

## Install into your current project (recommended)
Back up your project and stop both running Streamlit instances. Extract the ZIP, then copy the contents
of its `AgentCoreProject` folder into your existing `~/future-vision-agent/AgentCoreProject` directory,
replacing source files. Do not delete your existing `.govease-local/`, `.venv/`, `web-ui/web_config.json`,
or `agentcore/.env.local`. The ZIP excludes those machine-specific/sensitive files. Keep the SQLite
database and account passwords on your own machine. No AWS resources need to be created for LOCAL mode.

## Launch in UCRT64 Bash
Terminal 1:
```bash
cd ~/future-vision-agent/AgentCoreProject
bash scripts/start_citizen.sh
```
Terminal 2:
```bash
cd ~/future-vision-agent/AgentCoreProject
bash scripts/start_admin.sh
```

Open http://127.0.0.1:8501 and http://127.0.0.1:8502 in your browser. Sign in with the existing demo
accounts. Select Assistant from the sidebar. If using a new installation without a database, activate
the virtual environment, set `GOVEASE_STORAGE_MODE=local` and `GOVEASE_AUTH_MODE=local`, and run
`python scripts/init_local_db.py` and `python scripts/init_local_demo_accounts.py` once.

## Examples
Citizen:
- Recommend next steps
- My documents
- Which documents expire soon?
- Renewal plan
- Calculate renewal fees
- My applications
- Check status APP-... (replace with a real application ID from your own records)
- Submit renewal DOC-... (replace with your own document ID)
- Book appointment SVC-ID-RENEW 2026-12-20 (choose an actual future date)
- Notifications

Use Guided tools to enter structured inputs for all role-authorized agent tools (except document
extraction, which is triggered by the single upload control). Review a prepared application or
appointment under the conversation and click Confirm or Cancel. The agent cannot commit it itself.

Staff/admin:
- Recommend priorities
- Dashboard statistics
- Unassigned requests
- Staff workload
- Walk-in queue
- Check status APP-...
- Use Continue a task in the portal to access existing staff forms for assignment, review, issuance,
  payment tracking, processes, lifecycle and other permitted operations.

The role-specific assistant reuses the existing functions, not mock copies. Backend scope and
permissions apply even to IDs typed in chat. Only an authenticated human can approve/reject, assign
work, register an issued document, confirm payments, or perform other official administrative tasks.

## Optional natural-language AI with Amazon Bedrock
The default local assistant works without model inference. To enable an actual language model, use
a Bedrock model ID that your AWS administrator has authorized for the Converse API with tool use.
For the model configured in the original agent source, the default ID is
`us.anthropic.claude-sonnet-5-5`; this upgrade does not establish whether it is available to your role.
Set the variable in each terminal before launching:

```bash
export GOVEASE_ASSISTANT_MODEL_ID="YOUR_AUTHORIZED_BEDROCK_MODEL_ID"
bash scripts/start_citizen.sh
```

Use the same variable before `bash scripts/start_admin.sh`. This is an explicit opt-in and may incur
AWS charges. Use synthetic demo documents and messages only; model requests are sent to AWS.
The local mode banner distinguishes rule-based assistance from model mode. Credentials and access
tokens are not sent to the model. Tool results are filtered, but arbitrary user-entered text and
service descriptions may contain personal data; never enter real passport or citizen details
into the model chat. Disable inference with `unset GOVEASE_ASSISTANT_MODEL_ID` and restart.

The model's proposed writes use the existing confirmation mechanism. If the model fails, the app
offers the guided tools rather than retrying a possibly already-prepared write.

## Verification performed for this upgrade
- All Python source files parsed successfully.
- Fresh temporary SQLite database and eight synthetic accounts initialized successfully.
- Local smoke checks passed: document lookup, actor and ownership checks, citizen recommendations,
  renewal proposal/confirmation with another user's confirmation rejected, administrative statistics
  and recommendations, restricted official actions, and invalid token rejection.
- No live AWS services were invoked for the smoke checks. Original database and passwords were not
  included in the distribution. The pre-existing automated suite was not rerun; its 433/431 reported
  test counts describe the earlier implementation only.
- Streamlit browser testing and optional live Bedrock/Textract/Translate calls were not performed
  here. Live AWS deployment remains subject to workshop IAM permissions.

To reproduce the local checks:
```bash
source .venv/Scripts/activate
python scripts/smoke_interactive_agent.py
```
