-- Multi-account, step 1 of 2 (design §26). Additive: the previous app version keeps working.
-- One deployment serves several Garmin accounts:
--   * each account has its own connector login (scrypt hash; `gds owner-password --account`),
--     and every OAuth code and token is bound to the account that signed in;
--   * each account gets its own database login for the read tools (role gds_r_<id prefix>,
--     created by `gds account readers`, recorded in accounts.reader_role);
--   * pg_cron starts one tick per account (each its own Vercel invocation and time budget).
-- Step 2 (20261203130000_reader_rls_per_account) keys the reader policies on that login.

alter table garmin.accounts
    add column login_hash  text,
    add column alert_email text,
    add column reader_role text unique;

comment on column garmin.accounts.login_hash is
    'scrypt hash of the connector password (gds owner-password); OWNER_PASSWORD_HASH is the fallback for the deployment''s own account';
comment on column garmin.accounts.alert_email is 'Extra alert recipient for this account (ALERT_EMAIL always gets alerts)';
comment on column garmin.accounts.reader_role is 'Database login the read tools use for this account (gds account readers)';

-- Labels are typed at the connector sign-in and appear in CLI flags and tick requests.
alter table garmin.accounts add constraint accounts_label_format check (label ~ '^[a-z][a-z0-9_]{0,39}$');

-- ---------------------------------------------------------------- OAuth bound to an account
alter table garmin.oauth_codes add column account_id uuid references garmin.accounts (id) on delete cascade;
alter table garmin.oauth_tokens add column account_id uuid references garmin.accounts (id) on delete cascade;
create index oauth_tokens_account on garmin.oauth_tokens (account_id);

-- Tokens issued so far belong to the only account there is.
update garmin.oauth_tokens set account_id = (select id from garmin.accounts)
where account_id is null and (select count(*) from garmin.accounts) = 1;
delete from garmin.oauth_codes;  -- single-use, 5-minute codes from before accounts existed

-- Failed sign-ins are limited per account label (plus a global cap against scrypt load).
alter table garmin.oauth_login_failures add column account_label text;
create index oauth_login_failures_at on garmin.oauth_login_failures (at);

-- ---------------------------------------------------------------- per-account Strava app (optional)
-- A new Strava API app connects one athlete only, so another account may bring its own app.
-- Without a row here the deployment's STRAVA_CLIENT_ID / STRAVA_CLIENT_SECRET are used.
create table garmin.strava_apps (
    account_id  uuid primary key references garmin.accounts (id) on delete cascade,
    client_id   text not null,
    ciphertext  bytea not null,           -- client secret, AES-256-GCM with TOKEN_ENC_KEY
    nonce       bytea not null,
    updated_at  timestamptz not null default now()
);
alter table garmin.strava_apps enable row level security;  -- app-only: no reader policy

-- ---------------------------------------------------------------- reader login -> account
-- The account whose reader login this session is. session_user, unlike current_user, can't be
-- changed from SQL (set_config('role', ...) changes only current_user), so a query can't pose
-- as another account.
create function garmin.reader_account()
returns uuid
language sql
stable
security definer
set search_path = ''
as $$
    select id from garmin.accounts where reader_role = session_user::text
$$;
revoke all on function garmin.reader_account() from public, anon, authenticated;
grant execute on function garmin.reader_account() to gds_reader;

-- ---------------------------------------------------------------- one tick per account
select cron.unschedule('gds_tick') where exists (select 1 from cron.job where jobname = 'gds_tick');

select cron.schedule(
    'gds_tick',
    '*/10 * * * *',
    $$
    select net.http_post(
        url := (select decrypted_secret from vault.decrypted_secrets where name = 'gds_tick_url'),
        headers := jsonb_build_object(
            'Content-Type', 'application/json',
            'X-GDS-Secret', (select decrypted_secret from vault.decrypted_secrets where name = 'gds_tick_secret')
        ),
        body := jsonb_build_object('source', 'pg_cron', 'account', a.label),
        timeout_milliseconds := 5000
    )
    from garmin.accounts a
    where exists (select 1 from garmin.garmin_tokens t where t.account_id = a.id);
    $$
);

-- ---------------------------------------------------------------- watchdog names the account in its hint
create or replace function garmin.watchdog(p_test boolean default false)
returns text
language plpgsql
security definer
set search_path = ''
as $$
declare
    h         record;
    api_key   text;
    recipient text;
    sender    text;
    problems  text[] := '{}';
    message   text;
    subject   text := '[garmin-datastore] watchdog';
begin
    select decrypted_secret into api_key from vault.decrypted_secrets where name = 'gds_resend_api_key';
    select decrypted_secret into recipient from vault.decrypted_secrets where name = 'gds_alert_email';
    select coalesce((select decrypted_secret from vault.decrypted_secrets where name = 'gds_alert_from'),
                    'Garmin Datastore <onboarding@resend.dev>') into sender;

    for h in select * from garmin.v_sync_health loop
        if h.status = 'needs_reauth' then
            problems := problems || format('%s: Garmin needs re-authentication (%s). On your PC run: '
                                           'uv run python -m gds.cli --account %s auth',
                                           h.label, coalesce(h.status_reason, 'token rejected'), h.label);
        end if;
        if h.last_success_at is null or h.last_success_at < now() - interval '24 hours' then
            problems := problems || format('%s: no successful sync since %s.', h.label,
                                           coalesce(to_char(h.last_success_at, 'YYYY-MM-DD HH24:MI "UTC"'), 'ever'));
        end if;
        if h.units_failed > 0 then
            problems := problems || format('%s: %s work unit(s) failed permanently. See get_sync_status.',
                                           h.label, h.units_failed);
        end if;
    end loop;

    if cardinality(problems) = 0 and not p_test then
        return 'ok';
    end if;

    if p_test then
        subject := '[garmin-datastore] test alert (database watchdog)';
        message := 'This is a test of garmin-datastore''s in-database watchdog (pg_cron -> pg_net -> Resend).'
                   || E'\nCurrent problems: ' || coalesce(nullif(array_to_string(problems, '; '), ''), 'none');
    else
        message := array_to_string(problems, E'\n');
        insert into garmin.alerts (account_id, condition, message, delivered)
        values (null, 'watchdog', message, api_key is not null and recipient is not null);
    end if;

    if api_key is null or recipient is null then
        return 'problems recorded (email not configured)';
    end if;

    perform net.http_post(
        url := 'https://api.resend.com/emails',
        headers := jsonb_build_object('Authorization', 'Bearer ' || api_key, 'Content-Type', 'application/json',
                                      'Idempotency-Key', 'watchdog-' || to_char(now(), 'YYYYMMDDHH24MISS')),
        body := jsonb_build_object('from', sender, 'to', jsonb_build_array(recipient),
                                   'subject', subject, 'text', message),
        timeout_milliseconds := 10000
    );
    return case when p_test then 'test sent' else 'alerted' end;
end
$$;

revoke all on function garmin.watchdog(boolean) from public, anon, authenticated;
