#!/bin/bash
# Usage: set-key.sh NAME   Saves a secret typed at a hidden prompt; never prints it.
set -eu; cd /opt/nidahai; umask 077
case "$1" in GEMINI_API_KEY|TWILIO_ACCOUNT_SID|TWILIO_AUTH_TOKEN|TWILIO_API_KEY_SID|TWILIO_API_KEY_SECRET|TWILIO_PHONE_NUMBER) ;; *) echo "unknown setting"; exit 1;; esac
read -rsp "Paste $1, then press Return (it stays hidden): " v; echo; v="$(printf %s "$v" | tr -d '[:space:]')"
[ -n "$v" ] || { echo "Nothing entered; no change."; exit 1; }
{ grep -v "^$1=" bot.env; printf '%s=%s\n' "$1" "$v"; } > bot.env.new; mv bot.env.new bot.env
echo "Saved $1 (${#v} characters)."
