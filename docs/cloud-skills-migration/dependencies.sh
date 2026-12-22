#!/usr/bin/env bash
set -euo pipefail
for tool in bash python3 git jq sha256sum; do command -v "$tool" >/dev/null 2>&1 || { echo "Missing required tool: $tool" >&2; exit 1; }; done
bash --version | head -n 1
python3 --version
git --version
jq --version
sha256sum --version | head -n 1
codex --version 2>/dev/null || echo "Codex CLI absent from PATH"
echo "Preflight complete; no dependencies installed."
