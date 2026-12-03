-- Multi-account, step 2 of 2 (design §26). Apply once the app reads through the per-account
-- reader logins (`gds account readers` + deploy). Until then the reader saw every account's rows
-- (`using (true)`), which was fine with one account per database and is not with several.
--
-- Every reader policy now admits only the rows of the account whose reader login is connected.
-- garmin.reader_account() resolves it from session_user, which SQL can't change, so query_sql
-- stays inside its account even after set_config('role', ...) (that only reaches roles the
-- reader login is a member of: gds_reader, which has the same policies).

do $$
declare t text;
begin
    for t in select tablename from pg_policies where schemaname = 'garmin' and policyname = 'gds_reader_select'
    loop
        execute format('drop policy gds_reader_select on garmin.%I', t);
        execute format(
            'create policy gds_reader_select on garmin.%I for select to gds_reader using (%I = (select garmin.reader_account()))',
            t, case when t = 'accounts' then 'id' else 'account_id' end);
    end loop;
end $$;

-- OAuth rows written by the previous app version between the two steps carry no account.
update garmin.oauth_tokens set account_id = (select id from garmin.accounts)
where account_id is null and (select count(*) from garmin.accounts) = 1;
delete from garmin.oauth_tokens where account_id is null;
alter table garmin.oauth_tokens alter column account_id set not null;
delete from garmin.oauth_codes where account_id is null;
alter table garmin.oauth_codes alter column account_id set not null;

-- The worker used to enter gds_reader with SET LOCAL ROLE. Read tools now connect as the
-- account's own reader login, so the worker (BYPASSRLS) no longer needs the role.
revoke gds_reader from gds_worker;
