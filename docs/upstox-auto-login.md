# Upstox TOTP Auto-Login (multi-user)

Fully automatic weekday login for each opted-in user's Upstox daily
access token, using Upstox's TOTP token endpoint
(`POST /v2/totp-login/authorization/token` with the app API key in the
`x-api-key` header and PIN + TOTP in the JSON body). The issued token is
stored exactly like the manual OAuth flow: Fernet-encrypted in
`BrokerAuth`, `LoginAttempt` audit row, cached broker context
invalidated, master contracts refreshed once per run.

**No orders are ever placed by this job.** Verification is a read-only
profile call.

## Multi-user model

This terminal serves multiple people, so there are **no per-user env
vars**. Each user:

1. Enables TOTP on their own Upstox account (Profile → Time-based OTP).
   During setup, copy the setup key ("Unable to scan? Copy the key") —
   that key, not the 6-digit code, is the TOTP secret. Save it in a
   password manager; never screenshot it or send it in chat/email.
2. Opens **Broker Configuration → Upstox**, saves API key/secret as
   usual, then in the auto-login section enters their **Upstox PIN** and
   **TOTP secret/setup key** and turns on **Daily auto-login**.

PIN and TOTP secret are stored Fernet-encrypted on that
user's `broker_configs` row (`encrypted_pin`, `encrypted_totp_secret`,
`auto_login_enabled`). The API only ever returns
status flags (`auto_login_enabled`, `has_pin`, `has_totp_secret`)
— secrets are write-only, blank-on-update means "keep
existing", and the remove checkboxes clear them (clearing PIN/TOTP also
turns auto-login off).

The admin controls only the **master kill switch**
`UPSTOX_AUTO_LOGIN_ENABLED` (default `false`). Both must be on: master
switch + the user's own toggle.

### Active-broker behaviour

Auto-login refreshes the Upstox token but **does not switch a user away
from another active broker**. Upstox is marked active only if it already
was, or if no broker was active for that user.

## How it runs

- In-process APScheduler job, **Mon–Fri 08:50 Asia/Kolkata**, registered
  at startup only when `UPSTOX_AUTO_LOGIN_ENABLED=true`. It iterates
  every Upstox config with `auto_login_enabled=true`, sequentially with
  a short pause between users. One user's failure never stops the rest.
- CLI equivalent (Render Cron / manual):
  - `python -m backend.jobs.upstox_login --dry-run [--user-id N]`
    validates stored config for all enabled users (or one), no Upstox
    call, no secrets printed.
  - `python -m backend.jobs.upstox_login --login-only [--user-id N]`
    logs in all enabled users (or one). Exit code 0 = all ok/skipped,
    1 = at least one failed (including partial failure), 2 = no mode.
- Idempotent per user: if today's token (stored at/after 03:30 IST, not
  revoked) already exists, that user is skipped. `--force` overrides;
  issuing a new token **revokes that user's previous token**.
- Postgres advisory locks (one global run lock + one per user) prevent
  web/cron overlap double-logins.
- Retries per user: at most 3 attempts, only for network errors /
  HTTP 429 / 5xx, waiting for the next TOTP window so a code is never
  reused. Credential rejections (other 4xx) are **never retried** —
  repeated wrong PIN/TOTP attempts can lock the account.
- Alerts: optional `ALERT_WEBHOOK_URL` receives a redacted per-user JSON
  summary (`user_id`, `username`, `status`, `attempts`,
  `error_category`, `verified`, time). No PIN/TOTP/token ever.

## Proxy

Auto-login and profile verification use the existing shared QuotaGuard
proxied client (`QUOTAGUARDSTATIC_URL`), exactly as manual login and
orders do. If `UPSTOX_AUTO_LOGIN_REQUIRE_PROXY=true` (default) and the
shared proxy is not configured, auto-login is refused (fail closed)
rather than logging in from a non-whitelisted IP.

## Free-tier sleep caveat (important)

The Render web service is on the **free** plan and can spin down when
idle. An in-process scheduler cannot fire while the instance is asleep,
so the 08:50 job alone is **not reliable** on the free plan. Pick one:

1. **Render Cron Job (recommended)** — separate cron service running
   `python -m backend.jobs.upstox_login --login-only` on schedule
   `20 3 * * 1-5` (08:50 IST = 03:20 UTC, Mon–Fri), with the same
   `DATABASE_URL`, `ENCRYPTION_PEPPER`, `APP_SECRET_KEY`,
   `QUOTAGUARDSTATIC_URL`, `UPSTOX_AUTO_LOGIN_ENABLED` env vars
   (per-user credentials come from the DB). A commented example is in
   `render.yaml`; it is intentionally not declared because a cron
   service is a separate, potentially paid resource.
2. **Paid/always-on web instance** so the in-process scheduler fires.
3. **External trigger** that wakes the service before 08:50 IST
   (least reliable; 15-minute misfire grace applies).

## Admin setup & testing

1. Deploy with `UPSTOX_AUTO_LOGIN_ENABLED=false`. The new
   `broker_configs` columns are added by the Alembic migration
   `20261217_broker_auto_login` and idempotently by the startup
   micro-migrations.
2. Each user opts in via Broker Configuration (above).
3. Test: `python -m backend.jobs.upstox_login --dry-run` (all enabled
   users), then set `UPSTOX_AUTO_LOGIN_ENABLED=true`, restart, and run
   `--login-only --user-id <your id>` once for yourself first. Confirm
   `status=success verified=True`. This revokes your manual-login token
   from earlier that day — expected.
4. Next weekday, confirm the 08:50 run in logs
   (`Scheduled Upstox auto-login finished status=... users=N failed=M`)
   and/or the alert webhook.

## Kill switch, consent, rotation, removal

- **Master kill switch:** `UPSTOX_AUTO_LOGIN_ENABLED=false` + restart
  stops scheduler and CLI login for everyone (dry-run still works).
  Manual OAuth login keeps working.
- **Per-user off:** user toggles auto-login off in Broker Configuration,
  or removes PIN/TOTP (which forces it off).
- Storing PIN + TOTP secret on the server removes the human second
  factor: anyone with server/DB + `ENCRYPTION_PEPPER` access can log in
  as that user. Get each user's informed consent, restrict
  Render/GitHub/DB access, keep 2FA on those accounts.
- **Rotate** immediately on suspected exposure: user re-enrols TOTP in
  Upstox and/or changes PIN, then updates Broker Configuration.
- If a user reports `credential_rejected`, do **not** keep retrying:
  check their saved PIN/TOTP secret, confirm TOTP is still enabled, and
  have them log in manually once to confirm the account is not locked.

## Production config validation

With `APP_ENV=production` (set in `render.yaml`), startup fails fast if
`APP_SECRET_KEY` / `ENCRYPTION_PEPPER` are missing, placeholders, or too
short, or if `DATABASE_URL` is missing, a placeholder, or points at a
local/default database. Error messages name the setting, never its value.
