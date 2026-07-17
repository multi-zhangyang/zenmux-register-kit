#!/usr/bin/env bash
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
echo "Scanning $root ..."
# Generic high-risk patterns only (no project-specific secret literals).
if grep -RInE \
  'sk-ai-v1-[0-9a-fA-F]{16,}|mk_[A-Za-z0-9]{16,}|gho_[A-Za-z0-9]{16,}|socks5://[^:\s]+:[^@\s]+@|http://[^:\s]+:[^@\s]+@[^/\s]+|/home/[^/\s]+|/Users/[^/\s]+' \
  --exclude-dir=.git --exclude-dir=out --exclude-dir=.venv --exclude='secret-scan.sh' --exclude='*.example' \
  "$root"; then
  echo "Potential secrets found" >&2
  exit 1
fi
echo "OK: no obvious secrets"
