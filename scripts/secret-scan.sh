#!/usr/bin/env bash
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
echo "Scanning $root ..."
# Patterns are for detection only; this script itself is excluded.
if grep -RInE 'sk-ai-v1-[0-9a-fA-F]{10,}|mk_[A-Za-z0-9]{16,}|gho_[A-Za-z0-9]{10,}|3cf0852649e4d5df|YMQK7NVSH9l0|IgerlSXOmbn2|Vg2026gate|/root/' \
  --exclude-dir=.git --exclude-dir=out --exclude-dir=.venv --exclude='secret-scan.sh' --exclude='*.example' "$root"; then
  echo "Potential secrets found" >&2
  exit 1
fi
echo "OK: no obvious secrets"
