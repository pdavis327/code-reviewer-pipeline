#!/usr/bin/env bash
# Build a throwaway local git repo that simulates a pull request which ADDS the
# buggy sample/payment_service.py. Prints the clone URL + base/head SHAs you can
# feed straight into the worker or the webhook payload.
#
# Usage:
#   ./scripts/create-sample-pr.sh [target_dir]
#
# Then, to run the worker against it locally (needs opencode + a model configured):
#   REPO_URL=file:///tmp/sample-pr-repo HEAD_SHA=<head> BASE_SHA=<base> \
#   LLM_BASE_URL=http://localhost:8000/v1 LLM_MODEL_ID=your-model \
#   python -m src.worker
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
TARGET="${1:-/tmp/sample-pr-repo}"

rm -rf "$TARGET"
mkdir -p "$TARGET"
cd "$TARGET"

git init -q
git config user.email "demo@example.com"
git config user.name "Demo User"

# Base commit: a clean repo without the payment service.
cat > README.md <<'EOF'
# Storefront API

A small demo service.
EOF
git add README.md
git commit -q -m "Initial commit"
BASE_SHA="$(git rev-parse HEAD)"

# Head commit: the "PR" that adds the (buggy) payment service.
mkdir -p src
cp "$REPO_ROOT/sample/payment_service.py" src/payment_service.py
git add src/payment_service.py
git commit -q -m "Add payment service with card charging and refunds"
HEAD_SHA="$(git rev-parse HEAD)"

echo "Sample PR repo created at: $TARGET"
echo
echo "  REPO_URL=file://$TARGET"
echo "  BASE_SHA=$BASE_SHA"
echo "  HEAD_SHA=$HEAD_SHA"
echo
echo "Tip: paste these into scripts/sample-pr-event.json (clone_url + head/base sha)"
echo "to drive the listener via scripts/test-webhook.sh."
