"""Deploy the GovEase backend to the workshop-govease-tools Lambda (Python version of deploy_lambda.sh).

    python scripts/deploy_lambda.py            # build govease-tools.zip and show what would change
    python scripts/deploy_lambda.py --apply    # also save the current code for rollback and update it

Rollback: python scripts/deploy_lambda.py --rollback   (restores govease-tools.zip.previous)
The first saved previous version is kept, so the original workshop code can always be restored.
"""
import argparse
import hashlib
import base64
import io
import sys
import urllib.request
import zipfile
from pathlib import Path

import boto3

REGION, FUNCTION = "us-west-2", "workshop-govease-tools"
ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "lambda_functions" / "govease"
ZIP, PREVIOUS = ROOT / "govease-tools.zip", ROOT / "govease-tools.zip.previous"


def build() -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for path in sorted(SOURCE.rglob("*.py")):
            if "__pycache__" not in path.parts:
                z.write(path, path.relative_to(SOURCE).as_posix())
    return out.getvalue()


def sha(data: bytes) -> str:
    return base64.b64encode(hashlib.sha256(data).digest()).decode()


def main(apply: bool, rollback: bool) -> int:
    lam = boto3.client("lambda", region_name=REGION)
    current = lam.get_function(FunctionName=FUNCTION)
    print(f"{FUNCTION}: deployed {current['Configuration']['CodeSize']} bytes, sha {current['Configuration']['CodeSha256']}")
    if rollback:
        data = PREVIOUS.read_bytes()
        print(f"Restoring {PREVIOUS.name} ({len(data)} bytes)")
    else:
        data = build()
        ZIP.write_bytes(data)
        print(f"Built {ZIP.name}: {len(data)} bytes, sha {sha(data)}")
        if sha(data) == current["Configuration"]["CodeSha256"]:
            print("Already deployed. Nothing to do.")
            return 0
    if not apply and not rollback:
        print("Check only. Re-run with --apply to deploy.")
        return 0
    if not PREVIOUS.exists() and not rollback:
        with urllib.request.urlopen(current["Code"]["Location"], timeout=60) as resp:  # presigned URL from Lambda
            PREVIOUS.write_bytes(resp.read())
        print(f"Saved the current code to {PREVIOUS.name} for rollback")
    lam.update_function_code(FunctionName=FUNCTION, ZipFile=data)
    lam.get_waiter("function_updated_v2").wait(FunctionName=FUNCTION)
    cfg = lam.get_function_configuration(FunctionName=FUNCTION)
    print(f"Deployed: {cfg['CodeSize']} bytes, sha {cfg['CodeSha256']}, handler {cfg['Handler']}, "
          f"last modified {cfg['LastModified']}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--rollback", action="store_true")
    args = parser.parse_args()
    sys.exit(main(args.apply, args.rollback))
