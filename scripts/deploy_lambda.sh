#!/usr/bin/env bash
# Package lambda_functions/govease and update the existing tool Lambda's code,
# the same way setup.sh does. Configuration and the role are not changed.
# Run from the project root: bash scripts/deploy_lambda.sh
set -euo pipefail
export AWS_REGION="${AWS_REGION:-us-west-2}" AWS_DEFAULT_REGION="${AWS_REGION:-us-west-2}"
export MSYS_NO_PATHCONV=1
FUNCTION="${TOOL_LAMBDA:-workshop-govease-tools}"
ZIP="govease-tools.zip"

PY=""
for c in python3 python; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >/dev/null 2>&1; then
    PY="$c"; break
  fi
done
[ -n "$PY" ] || { echo "ERROR: Python 3.10+ is required." >&2; exit 1; }

# Keep the previous package so a rollback is one command away.
[ -f "$ZIP" ] && cp "$ZIP" "$ZIP.previous"

"$PY" - lambda_functions/govease "$ZIP" <<'PYZIP'
import os, sys, zipfile
src, out = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for f in files:
            p = os.path.join(root, f)
            z.write(p, os.path.relpath(p, src))
print("packaged", out)
PYZIP

aws lambda update-function-code --function-name "$FUNCTION" --zip-file "fileb://$ZIP" >/dev/null
aws lambda wait function-updated-v2 --function-name "$FUNCTION"
echo "Updated $FUNCTION."
echo "Rollback: aws lambda update-function-code --function-name $FUNCTION --zip-file fileb://$ZIP.previous"
