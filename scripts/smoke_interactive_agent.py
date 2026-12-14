"""Run an isolated local assistant integration smoke test (no AWS calls).

From project root: python scripts/smoke_interactive_agent.py
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

def main():
    with tempfile.TemporaryDirectory(prefix="govease-assistant-smoke-") as tmp:
        env = {**os.environ, "GOVEASE_STORAGE_MODE": "local", "GOVEASE_AUTH_MODE": "local",
               "GOVEASE_LOCAL_DIR": tmp, "GOVEASE_LOCAL_DB": str(Path(tmp)/"govease.db"),
               "GOVEASE_FILE_STORE": "local", "GOVEASE_LOCAL_SSM": "off",
               "AWS_EC2_METADATA_DISABLED": "true", "GOVEASE_ASSISTANT_MODEL_ID": ""}
        for name in ("init_local_db.py", "init_local_demo_accounts.py"):
            subprocess.run([sys.executable, str(ROOT/"scripts"/name)], cwd=ROOT, env=env,
                           check=True, stdout=subprocess.DEVNULL)
        subprocess.run([sys.executable, "-c", CHECKS], cwd=ROOT, env=env, check=True)

CHECKS = 'import sys, os\nfrom pathlib import Path\nroot=Path.cwd()\nsys.path[:0]=[str(root/"lambda_functions/govease"),str(root/"web-ui")]\nfrom govease_core import local_auth,identity\nfrom govease_web.local_assistant import LocalAgent\nfrom types import SimpleNamespace\nimport handler\nlines=(Path(os.environ["GOVEASE_LOCAL_DIR"])/"demo-temporary-passwords.txt").read_text().splitlines()\ntokens={}\nfor line in lines:\n    _,role,email,pw,_=line.split("\\t")\n    challenge=local_auth.sign_in(email,pw)\n    tok=local_auth.respond_new_password(email,challenge["session"],"TestingOnly-39!Pass")["AccessToken"]\n    tokens[email]=tok\nagent=LocalAgent({}, "us-west-2")\nt=tokens["demo.citizen1@example.com"]\nb=tokens["demo.citizen2@example.com"]\na=tokens["demo.admin@example.com"]\nassert agent._actor(t).role=="CITIZEN"\nassert len(agent.tools(t))==20\ndocs=agent.call(t,"get_my_documents",{})\nassert len(docs["documents"])==2\nprint("PASS citizen document lookup")\nd=next(x for x in docs["documents"] if x["document_type"]=="NATIONAL_ID")\nother=agent.call(b,"get_my_documents",{})["documents"][0]\nassert agent.call(t,"get_document_status",{"document_id":other["document_id"]})["error"]=="FORBIDDEN"\nassert agent.call(t,"get_my_documents",{"actor_id":agent._actor(b).actor_id})["error"]=="VALIDATION_ERROR"\nassert agent.call(t,"get_staff_workload",{})["error"]=="FORBIDDEN"\nprint("PASS ownership and role checks")\nprint("PASS recommendations" if "Recommended next steps" in agent.recommend(t,"CITIZEN","en") else "FAIL recommendations")\nproposed=agent.call(t,"submit_renewal",{"document_id":d["document_id"]})\nassert proposed.get("confirmation_required"),proposed\nassert agent.call(t,"confirm_agent_action",{"action_id":proposed["action_id"]})["error"]=="FORBIDDEN"\nassert agent.call(t,"get_my_applications",{})["applications"]==[]\nctx=SimpleNamespace(client_context=SimpleNamespace(custom={"bedrockAgentCoreToolName":"govease___confirm_agent_action"}))\nforeign=handler.handler({"access_token":b,"action_id":proposed["action_id"]},ctx)\nassert foreign["error"]=="FORBIDDEN"\nconfirmed=handler.handler({"access_token":t,"action_id":proposed["action_id"]},ctx)\nassert confirmed["status"]=="SUBMITTED",confirmed\nprint("PASS renewal confirmation and ownership")\nassert agent.call(a,"get_admin_statistics",{}).get("kpis") is not None\nassert "Recommended centre priorities" in agent.recommend(a,"ADMIN","en")\nassert agent.call(a,"assign_task",{})["error"]=="FORBIDDEN"\nprint("PASS admin data, recommendations, human-only action restrictions")\nassert "error" in agent.call("invalid","get_my_documents",{})\nprint("PASS invalid token rejection")'

if __name__ == "__main__":
    main()
