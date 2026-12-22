# Running NidahAI on one AWS server

Website, voice bot, and database run together with Docker behind Caddy (HTTPS).
Browser calls go straight to the bot over `/ws`; no phone provider is needed.

1. Copy this folder to `/opt/nidahai` and the repo's `clinic/` to `/opt/nidahai/src/clinic`.
2. `python3 make-env.py` creates the database secrets in `.env`.
3. Create `bot.env` from `clinic/.env.example`. Use `SUPABASE_URL=http://gateway:8000` and the
   `SERVICE_ROLE_KEY` from `.env`. Run `./set-key.sh GEMINI_API_KEY` to add a key without showing it.
4. `docker build -t nidahai-voice:latest src/clinic`
5. Build the website with `NITRO_PRESET=node-server npm run build` and copy `.output/` to `/opt/nidahai/web`.
6. `touch web.env && docker compose up -d`, then load `clinic/supabase/migrations/*.sql` in order.
   Then run `./make-web-env.sh` and `docker compose up -d web`, so "Book a Demo" requests are
   saved in the `leads` table (source `website_demo`).
7. Set your domain in `Caddyfile` and install it as `/etc/caddy/Caddyfile`.
8. Run `backup.sh` nightly from cron.

Never commit `.env`, `bot.env`, or `web.env`.

`test_call.py` is a simulated caller: it speaks real audio to the bot and is useful after any change.

The opening line is a recorded clip in `clinic/bot/greetings/`, so callers hear it at once.
After changing `WELCOME` or `GEMINI_VOICE`, run `python greeting_audio.py` in `clinic/bot` to
record it again. Without a matching clip the bot still greets, about two seconds later.

## Call records

Every call is saved in `calls/` on the server: open `calls/index.html` for the list, then a
call for its transcript, lookups, problems, estimated voice cost, and audio. The folder is
private (never served on the web) and calls older than 30 days are removed
(`CALL_RECORD_DAYS` in `bot.env`). Run `mkdir -p calls && chmod 700 calls` before the first start.

## Texts through AWS

`SMS_VIA_AWS=true` in `bot.env` sends booking texts with AWS End User Messaging in
`AWS_REGION`, and falls back to Twilio when AWS refuses one. The bot's AWS user needs
`sms-voice:SendTextMessage`. AWS is used only for `SMS_AWS_COUNTRIES` (such as `FR`): add a
country after requesting the sender name `SMS_AWS_SENDER` for it in AWS and receiving a test
text there. Others always use Twilio. `CLINIC_ADDRESS`,
`CLINIC_MAP_URL` and `CLINIC_CONTACT` add the address, a map link and a phone number; `/map` in the Caddyfile is where it leads.
