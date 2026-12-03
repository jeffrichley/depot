#!/usr/bin/env bash
# Mint a Claude Code OAuth token and store it in depot's gitignored .env.
# Run it yourself in a terminal (it needs a browser sign-in): scripts/setup-token.sh
set -euo pipefail
cd "$(dirname "$0")/.."
env_file=.env

git check-ignore -q "$env_file" || { echo "refusing: $env_file is not gitignored" >&2; exit 1; }

echo "Step 1/2: signing in. Copy the token it prints at the end."
claude setup-token

echo
echo "Step 2/2: paste the token (input hidden), then press Enter."
read -rs token
echo
token="${token//[[:space:]]/}"
[[ "$token" == sk-ant-* ]] || { echo "that doesn't look like a token (expected sk-ant-...)" >&2; exit 1; }

touch "$env_file" && chmod 600 "$env_file"
grep -v '^CLAUDE_CODE_OAUTH_TOKEN=' "$env_file" > "$env_file.tmp" || true
printf 'CLAUDE_CODE_OAUTH_TOKEN=%s\n' "$token" >> "$env_file.tmp"
mv "$env_file.tmp" "$env_file" && chmod 600 "$env_file"
echo "saved to $(pwd)/$env_file (mode 600). Tell Claude it's done."
