#!/bin/bash
# CALL_HOST=your.domain ./make-web-env.sh also lets Twilio calls reach the bot.
# Gives the website a login that can only add demo requests, and writes web.env.
set -euo pipefail
cd "$(dirname "$0")"
umask 077
touch web.env  # docker compose needs the file to exist
CLINIC=$(sed -n 's/^CLINIC_ID=//p' bot.env)
[[ "$CLINIC" =~ ^[0-9a-f-]{36}$ ]] || { echo "CLINIC_ID missing in bot.env"; exit 1; }
docker compose exec -T db psql -q -v ON_ERROR_STOP=1 -U postgres -d nidahai <<SQL
do \$\$ begin create role web_form nologin; exception when duplicate_object then null; end \$\$;
grant web_form to authenticator;
grant usage on schema public to web_form;
grant insert (clinic_id, name, phone, source, notes, custom) on leads to web_form;
drop policy if exists website_demo_requests on leads;
create policy website_demo_requests on leads for insert to web_form
  with check (clinic_id = '$CLINIC' and source = 'website_demo');
SQL
CLINIC="$CLINIC" python3 - <<'PY' > web.env
import base64, hashlib, hmac, json, os
secret = next(l.split("=", 1)[1].strip() for l in open(".env") if l.startswith("JWT_SECRET="))
b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
body = b64(b'{"alg":"HS256","typ":"JWT"}') + "." + b64(json.dumps({"role": "web_form"}).encode())
token = body + "." + b64(hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest())
print(f"LEADS_URL=http://rest:3000\nLEADS_TOKEN={token}\nLEADS_CLINIC_ID={os.environ['CLINIC']}")
if os.environ.get("CALL_HOST"):
    print(f"PIPECAT_STREAM_URL=wss://{os.environ['CALL_HOST']}/twilio-ws")
PY
echo "web.env written"
