-- 4-hourly wellness snapshots (design §25). Daily rows are overwritten as Garmin updates the day
-- (Body Battery, readiness and stress change after an activity), so once per local 4-hour slot the
-- sync records the day's state as it was then. Insert-only: a row is never updated.
-- slot_hour 4, 8, 12, 16, 20 = that local time; 24 = the day's final state, taken just after midnight.

create table garmin.wellness_snapshots (
    account_id              uuid not null references garmin.accounts (id) on delete cascade,
    calendar_date           date not null,
    slot_hour               smallint not null check (slot_hour between 1 and 24),
    slot_local              timestamp not null,     -- wall time of the slot boundary
    slot_start_utc          timestamptz not null,
    captured_at             timestamptz not null default now(),
    utc_offset_min          integer,
    body_battery            smallint,               -- most recent value when captured
    body_battery_high       smallint,
    body_battery_low        smallint,
    body_battery_charged    smallint,
    body_battery_drained    smallint,
    readiness_score         smallint,               -- latest reading of the day when captured
    readiness_level         text,
    readiness_reading_utc   timestamptz,
    readiness_morning_score smallint,
    sleep_score             smallint,
    hrv_overnight           real,
    resting_hr              smallint,
    avg_stress              smallint,
    steps                   integer,
    active_kcal             real,
    intensity_min           integer,
    acute_load              real,
    stale_domains           text[] not null default '{}',  -- wellness domains that failed to refresh in this slot
    wellness                jsonb,                  -- the v_daily_wellness row
    summary                 jsonb,                  -- the daily_summary row
    readiness               jsonb,                  -- the latest training_readiness row
    primary key (account_id, calendar_date, slot_hour)
);

alter table garmin.wellness_snapshots enable row level security;
grant select on garmin.wellness_snapshots to gds_reader;
create policy gds_reader_select on garmin.wellness_snapshots for select to gds_reader using (true);
