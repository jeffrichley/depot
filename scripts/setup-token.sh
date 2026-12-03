#!/usr/bin/env bash
# Mint a Claude Code OAuth token and store it in depot's gitignored .env.
# Run it yourself in a terminal (it needs a browser sign-in): scripts/setup-token.sh
# No copy-paste: the sign-in is recorded, the token is pulled out of the recording,
# tested with a one-line claude call, then saved. The recording is deleted on exit.
set -euo pipefail
cd "$(dirname "$0")/.."
env_file=.env

git check-ignore -q "$env_file" || { echo "refusing: $env_file is not gitignored" >&2; exit 1; }

log=$(mktemp)
trap 'rm -f "$log" "$env_file.tmp"' EXIT

echo "Signing in. Finish the browser flow; the token is captured for you."
# A wide terminal keeps the token on one line, so it isn't wrapped mid-string.
if [[ "$(uname)" == Darwin ]]; then
  script -q "$log" sh -c 'stty cols 1000 2>/dev/null; claude setup-token'
else
  script -q -c 'stty cols 1000 2>/dev/null; claude setup-token' "$log"
fi

token=$(perl -pe 's/\e\[[0-9;?]*[ -\/]*[@-~]//g; s/\e\][^\a]*\a//g' "$log" \
  | grep -o 'sk-ant-oat[0-9A-Za-z_-]*' | tail -1 || true)

if [[ -z "$token" ]]; then
  echo "couldn't find the token in the output. Paste it instead (input hidden):"
  read -rs token; echo
  token="${token//[[:space:]]/}"
fi
[[ "$token" == sk-ant-* ]] || { echo "no valid token (expected sk-ant-...)" >&2; exit 1; }

echo "Testing the token (${#token} chars)..."
if ! reply=$(env -u ANTHROPIC_API_KEY CLAUDE_CODE_OAUTH_TOKEN="$token" claude -p "Reply with exactly: ok" 2>&1); then
  echo "token test failed, nothing saved:" >&2; echo "$reply" | tail -3 >&2; exit 1
fi

touch "$env_file" && chmod 600 "$env_file"
grep -v '^CLAUDE_CODE_OAUTH_TOKEN=' "$env_file" > "$env_file.tmp" || true
printf 'CLAUDE_CODE_OAUTH_TOKEN=%s\n' "$token" >> "$env_file.tmp"
mv "$env_file.tmp" "$env_file" && chmod 600 "$env_file"
echo "token works; saved to $(pwd)/$env_file (mode 600). Tell Claude it's done."
