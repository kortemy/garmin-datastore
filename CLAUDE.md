# garmin-datastore — notes for Claude sessions

Syncs **all** Garmin Connect data into Supabase from a Vercel worker, and exposes it to Claude
through an OAuth MCP connector. Read `docs/requirements.md` (what/why) and `docs/design.md`
(how, plus per-milestone results in §15–§26) before changing anything.

## Status (2026-12-03)

| Milestone | State |
|---|---|
| M0 spike, M1 daily sync, M2 activities + FIT, M3 all other domains, M4 connector read tools + OAuth | **done, live** |
| Full history backfill (from 2025-01-01) | **complete** (100%); pg_cron keeps it current |
| **M5 writes to Garmin** (W-1..W-8) | **live** (design §21); scheduled workout confirmed on the watch. Gear create/retire/delete + `set_activity_gear` live-tested (§25); gear defaults not run live |
| M5b Strava titles & descriptions (W-9) | **live** (design §8.4, §22). Strava app 288893, authorized with `gds strava-auth`; re-run it if Strava access is revoked |
| M6 ops & publish-readiness | **done, live** (design §23): `gds_worker` login on Vercel, `gds migrate` / `doctor`, CI + gitleaks, backup tick, README guide, forced-failure alert passed. Open: literal fresh-fork rehearsal (criterion 6) |
| 4-hourly wellness snapshots | **live** (design §25): incremental pass per local 4 h slot → `garmin.wellness_snapshots` (insert-only, going forward) |
| Several accounts, one deployment | **live** (design §26): per-account connector sign-in, tokens bound to the account, DB-enforced isolation via per-account reader logins. Only `default` exists so far; adding a person = README step 11 (they type their own Garmin login and password) |
| M7 cut-over from Notion | **partial**: local scheduled task + Notion sync off (design §20); Notion DB still to archive |

## Where things run

- **App:** Vercel project `garmin-datastore` (team `kortemy`), production at **https://gds.lilic.dev**
  (custom domain; `*.vercel.app` alias still answers). Python 3.12, FastAPI, entrypoint `gds.app:app`.
- **DB:** Supabase project `hupprxfroepnapexzwef` (eu-west-1), schema **`garmin`** (not exposed via REST).
- **Scheduler:** Supabase `pg_cron` job `gds_tick` every 10 min → one `POST /api/tick` per account with a Garmin
  token, body `{"account": label}` (URL + secret in Vault: `gds_tick_url`, `gds_tick_secret`); `gds_watchdog`
  daily 06:00 UTC emails via Resend if sync is stale or failing. Backup: GitHub Actions `backup-tick.yml` daily
  04:17 UTC (repo secrets `GDS_BASE_URL`, `TICK_SECRET`; lists `/api/accounts`, ticks each).
- **DB logins:** Vercel's `DATABASE_URL` is the `gds_worker` role (`.env` `WORKER_DATABASE_URL`); `.env`
  `DATABASE_URL` is `postgres`, local only. New tables get worker DML via default privileges. Read tools log in
  as the account's own reader login `gds_r_<12 hex of account id>` (member of `gds_reader`; password = HMAC of
  the role name with `TOKEN_ENC_KEY`, nothing stored). `gds_worker` is **not** a member of `gds_reader`.
- **CI:** `.github/workflows/ci.yml`: ruff + pytest, gitleaks (full history, `.gitleaks.toml`), migrations on a
  fresh `supabase/postgres` container. Check with `gh run list`.
- **Alerts:** Resend domain `mail.lilic.dev` (EU), sender `alerts@mail.lilic.dev`.
- **Connector:** `https://gds.lilic.dev/mcp` (OAuth 2.1; sign in with account name + that account's password,
  `accounts.login_hash`; blank name = `default`). Used by the Claude Fitness project
  (prompts in `docs/claude/`). The legacy secret-path connector is disabled (`LEGACY_SECRET_CONNECTOR=0`).

## Commands (Windows, PowerShell 5.1)

`uv` is not on PATH; use its full path. Git and the Vercel CLI need a PATH refresh in the agent's shell.

```powershell
$uv = "C:\Users\korte\AppData\Local\Programs\Python\Python310\Scripts\uv.exe"
& $uv run --python 3.12 pytest -q                 # 224 tests, no network/DB
& $uv run --python 3.12 python -m gds.cli doctor   # checks the whole deployment (DB, Vault, cron, app, GitHub)
& $uv run --python 3.12 python -m gds.cli migrate --dry-run   # pending migrations (matched by version or name)
& $uv run --python 3.12 ruff check gds tests scripts
& $uv run --python 3.12 python -m gds.cli tick     # one sync tick locally against the real DB
& $uv run --python 3.12 python -m gds.cli call tick                 # tick on Vercel (reads secret from .env)
& $uv run --python 3.12 python -m gds.cli sync-now                  # newest activities + today, right away (= sync_now tool)
& $uv run --python 3.12 python -m gds.cli renormalize <domain> ...  # rebuild typed rows from stored raw
& $uv run --python 3.12 python -m gds.cli account list              # accounts; also: account add <label> [--alert-email], account readers
& $uv run --python 3.12 python -m gds.cli --account <label> <cmd>   # any command for another account (default: GDS_ACCOUNT_LABEL)
& $uv run --python 3.12 python scripts/oauth_e2e.py  # 24 checks: OAuth flow + isolation of 2 throwaway accounts, real DB, self-cleaning
$env:Path = [Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [Environment]::GetEnvironmentVariable('Path','User')
```

- **Deploy:** run `& 'C:\Users\korte\AppData\Roaming\npm\vercel.cmd' deploy --prod --yes` **in the user's
  terminal tab** (`run_in_terminal`). The Vercel login lives there, not in the agent's sandboxed shell.
  Use `vercel.cmd`: PowerShell blocks `vercel.ps1`. No Git integration yet; deploys are CLI only.
- **Migrations:** write the SQL to `supabase/migrations/<timestamp>_<name>.sql` **and** apply it with the
  Supabase MCP `apply_migration` (same SQL, same `<name>`, so `gds migrate` sees it as applied). Use `execute_sql` for reads/one-off checks. Run `get_advisors`
  after DDL. RLS is on everywhere; reader tables need a grant to `gds_reader` plus a `gds_reader_select` policy
  **`using (account_id = (select garmin.reader_account()))`**. A policy without that condition leaks across accounts.
- PowerShell 5.1 reads files as ANSI: don't rewrite UTF-8 files with `Get-Content`/`Set-Content` (it garbled
  `§` once). Use the Edit tool. `vercel link` re-appends `.vercel` / `.env*` to `.gitignore`; that's harmless.

## Secrets — rules

- All secrets live in **`.env`** (git-ignored) → `gds setup` pushes them to Vercel (and the tick/alert ones to
  Supabase Vault). **Never read `.env` contents, print secrets, or ask the user to paste them in chat.**
  Append non-secret lines with `Add-Content`; secrets go in through hidden prompts the user types in their
  own terminal (`gds auth`, `gds owner-password`) or are generated by `gds setup`. Another person's Garmin
  login and connector password are typed by that person (`gds --account <label> auth` / `owner-password`).
- `gds auth` = one-time Garmin login (asks for a two-step code if needed) → encrypted token row `garmin.garmin_tokens`. Garmin often 429s
  the first login strategies; the library falls back. **The cloud never does password logins.**
- Resend key is a **sending-only key restricted to mail.lilic.dev**. Resend's API (behind Cloudflare) rejects
  urllib's default User-Agent (error 1010), so always send one.

## Architecture in one screen

- `gds/engine.py`: `run_tick`: lease (`garmin.leases`) → `plan` → process `work_units` by priority within a
  240 s budget → `sync_runs` row. Units are `(domain, scope_key)`; outcomes `done/empty/failed`;
  backoff 5 min→6 h, `failed` after 6 attempts. **Unknown domains are skipped, not failed** (a tick on an
  older deployment can see units created by a newer one). The planner only re-creates units when
  `accounts.planned_signature` (day | backfill start | registry) changes.
- `gds/domains/`: **registry of 179 domains** (`daily`, `range` = YYYY-MM, `snapshot` = "latest", `entity`,
  `index`, `activity`). Each is `fetch(src, key)` + optional `normalize(raw, key) -> Rows`. Rows may include
  `work_units` (create child units) and `_replace` (delete rows absent from a full snapshot). Raw JSON is
  always stored gzipped in `raw_objects`; FIT zips in `activity_files`. A changed payload hash re-normalises.
  Adding a mapping later = write the normaliser + `gds renormalize <domain>`.
- `gds/source.py` maps library errors → `RateLimited` (account cooldown 15 min), `Blocked` (403, 1 h + alert),
  `AuthFailed` (needs_reauth + email), `Transient` (unit retry).
- `gds/broker.py`: **Garmin rotates refresh tokens**, so refresh only under a `FOR UPDATE` row lock with
  <20 min left. Never create a second Garmin client from a stored token outside the broker.
- `gds/tools.py` + `gds/app.py`: MCP tools (read-only, as the account's reader login, 5 s, 500 rows). `gds/oauth.py`:
  Postgres-backed OAuth provider for the MCP SDK 2.x (`MCPServer`, not 1.x `FastMCP`).
- `gds/accounts.py`: **which account a call works on.** The OAuth token's subject is the account label; every MCP
  tool is wrapped (`_scoped`) to run inside `accounts.use(label)`, and fails closed without a token. Code below
  reads `accounts.current_label()`, never `settings().account_label` directly. The CLI, `/api/tick` and
  `/api/sync` take an explicit `account`. The DB enforces the rest: reader policies key on `session_user`
  through `garmin.reader_account()`, so even `query_sql` can't reach another account's rows.
- Time: daily rows keyed by Garmin's local `calendarDate`; per-day `utc_offset_min` from the payload (travel-safe).

## Garmin data quirks (already handled; don't "fix" them back)

Weights in **grams**; weather in **°F/mph** (`temp_c` is generated); calendar activities in **ms + cm**, naps in
seconds and **without ids** (`nap:<start>`); FIT running cadence is per leg (×2 → steps/min); lactate
threshold speed is in an undocumented unit (stored as `_raw`); five `get_daily_*_stats` endpoints reject a
month (fetched in 7-day chunks); the scheduled-workouts calendar takes 1-based months (the library converts).

## Writes to Garmin (M5)

- `gds/writes.py`: one plan builder per tool; `execute()` does dry run → idempotency claim in `garmin.write_log`
  → `Source.write` on a broker client → log → resync inline + requeue. Tools in `gds/app.py` default to
  `dry_run=True`. New write = a plan function returning `Plan(preview, run)`; `run` returns an `Outcome`
  (entity, `created_by_system`, `undo`, `resync` units). Anything removing/changing must go through `_owned()`.
- `gds/workout_builder.py`: spec → Garmin JSON. Pace targets: **faster limit first** (Garmin's own convention,
  not the library's). Strength weights in grams.
- Live-test with `scripts/m5_live_test.py <function> '<json kwargs>'` (real account, same code path), label
  items `GDS TEST`, clean up with `undo_write` (test gear: undo the create, which deletes it).
- Deletions in Garmin don't flow through the activity index or per-id workout details; the undo/delete hooks
  drop those rows explicitly (`_forget_activity`, `_forget_workout_detail`).

## Before calling something done

`pytest` + `ruff` green → commit + push (`git push` works; GitHub CLI is logged in) → deploy from the user's
terminal → verify on production (`gds call tick`, the connector's `get_sync_status`, SQL via Supabase MCP) →
update `docs/design.md` with a results section for the milestone.
