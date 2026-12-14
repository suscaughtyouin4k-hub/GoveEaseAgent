"""Assistant chat with the deployed GovEase AgentCore Runtime.

Only the prompt, the verified user id (actor_id), the session id, the portal (mode: citizen or admin)
and the interface language are sent. The mode only chooses the assistant's instructions; the backend
decides what the user may see or do.
Tokens and passwords never enter the agent payload or the model context.
"""
import json

import boto3


class AgentClient:
    def __init__(self, runtime_arn: str, region: str):
        self.runtime_arn = runtime_arn
        self.region = region

    def invoke(self, prompt: str, actor_id: str, session_id: str, document_key: str | None = None,
               mode: str = "citizen", language: str = "en"):
        client = boto3.client("bedrock-agentcore", region_name=self.region)
        body = {"prompt": prompt, "actor_id": actor_id, "session_id": session_id,
                "mode": "admin" if mode == "admin" else "citizen", "language": "ar" if language == "ar" else "en"}
        if document_key:
            body["document_key"] = document_key  # the agent adds it to the prompt and calls extract_document
        payload = json.dumps(body).encode("utf-8")
        resp = client.invoke_agent_runtime(agentRuntimeArn=self.runtime_arn, runtimeSessionId=session_id,
                                           payload=payload)
        body = resp["response"].read().decode("utf-8")
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            return body
