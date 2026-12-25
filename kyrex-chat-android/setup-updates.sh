#!/usr/bin/env bash
# Run once from the owner's trusted workstation after reviewing the release workflow.
set -euo pipefail
umask 077
repo=kp84-hub/kyrex
secret=KYREX_CHAT_ANDROID_KEYSTORE_B64
file=${1:-"$HOME/.kyrex/android/chat.keystore"}
gh auth status --hostname github.com >/dev/null
names=$(gh secret list --repo "$repo" --json name --jq '.[].name')
if grep -Fxq "$secret" <<<"$names"; then
  echo "Signing secret already configured. Leaving it unchanged."
  exit 0
fi
if [[ ! -f "$file" ]]; then
  if [[ $# -gt 0 ]]; then echo "Supplied keystore does not exist." >&2; exit 1; fi
  mkdir -p "$(dirname "$file")"
  keytool -genkeypair -keystore "$file" -alias androiddebugkey -keyalg RSA -keysize 3072 \
    -validity 10000 -storepass android -keypass android -dname "CN=Kyrex Android"
fi
keytool -list -keystore "$file" -storepass android -alias androiddebugkey >/dev/null
base64 <"$file" | tr -d '\n' | gh secret set "$secret" --repo "$repo"
echo "Keep a private backup of $file. Do not commit or share it."
gh workflow run check-android-chat.yml --repo "$repo" --ref main
