"""Sync engine (design §6): lease → plan → run work units within a time budget → log.

A tick is safe to run at any moment: a held lease makes it exit at once, every unit
commits on its own, and anything unfinished is picked up by the next tick.
"""

import datetime as dt
import hashlib
import logging
import os
import socket
import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb

from gds import accounts, broker, store
from gds.alerts import raise_alert
from gds.config import settings
from gds.db import connect
from gds.domains import REGISTRY, activity_domains, daily_domains, domains_in
from gds.source import AuthFailed, Blocked, RateLimited, Source, SourceError, Transient

log = logging.getLogger(__name__)

PRIORITY_MANUAL = 200
PRIORITY_INCREMENTAL = 100
MAX_ATTEMPTS = 6
SAFETY_MARGIN_S = 20  # stop picking new units this close to the budget


@dataclass
class TickStats:
    done: int = 0
    unchanged: int = 0
    empty: int = 0
    failed: int = 0
    skipped: int = 0
    per_domain: dict[str, int] = field(default_factory=dict)


def backoff(attempts: int) -> dt.timedelta:
    """5 min, 10, 20, 40, 80 … capped at 6 h."""
    return dt.timedelta(minutes=min(5 * 2 ** max(attempts - 1, 0), 360))


# ---------------------------------------------------------------- lease


def acquire_lease(conn: psycopg.Connection, name: str, holder: str, ttl_s: float) -> bool:
    row = conn.execute(
        """insert into garmin.leases (name, holder, expires_at)
           values (%s, %s, now() + make_interval(secs => %s))
           on conflict (name) do update set holder = excluded.holder, expires_at = excluded.expires_at
             where garmin.leases.expires_at < now()
           returning holder""",
        (name, holder, ttl_s),
    ).fetchone()
    return bool(row and row["holder"] == holder)


def release_lease(conn: psycopg.Connection, name: str, holder: str) -> None:
    conn.execute("delete from garmin.leases where name = %s and holder = %s", (name, holder))


# ---------------------------------------------------------------- planning


def account_today(acct: dict[str, Any]) -> dt.date:
    return dt.datetime.now(ZoneInfo(acct["home_timezone"] or "UTC")).date()


@dataclass(frozen=True)
class Slot:
    """A 4-hour (GDS_INCREMENTAL_EVERY_H) block of the athlete's local day. The incremental pass runs
    once per slot, right after it starts, and the snapshot taken then describes `day` as of `hour`
    o'clock: 4, 8, …, 20, and 24 for the day's final state (taken just after the next midnight)."""

    day: dt.date
    hour: int
    start_utc: dt.datetime
    local: dt.datetime  # wall time of the slot boundary
    offset_min: int

    @property
    def label(self) -> str:
        return f"{self.day} {self.hour:02d}:00"


def slot_hours() -> int:
    h = int(settings().incremental_every_h)
    return h if 0 < h <= 24 and 24 % h == 0 else 4


def slot_at(now_utc: dt.datetime, tz: dt.tzinfo, every_h: int) -> Slot:
    local = now_utc.astimezone(tz)
    start = local.replace(hour=local.hour // every_h * every_h, minute=0, second=0, microsecond=0)
    offset = start.utcoffset() or dt.timedelta(0)
    day, hour = (start.date() - dt.timedelta(days=1), 24) if start.hour == 0 else (start.date(), start.hour)
    return Slot(day, hour, start.astimezone(dt.UTC), start.replace(tzinfo=None), int(offset.total_seconds() // 60))


def local_zone(conn: psycopg.Connection, acct: dict[str, Any]) -> dt.tzinfo:
    """The athlete's local time: Garmin's timezone setting (else the configured one), or, while
    travelling, the UTC offset of the latest synced day when it differs from that zone (NFR-5)."""
    home: dt.tzinfo = dt.UTC
    for name in (store.load_raw(conn, acct["id"], "s_user_timezone", "latest"), acct.get("home_timezone")):
        if isinstance(name, str) and name:
            try:
                home = ZoneInfo(name)
                break
            except (KeyError, ValueError):
                continue
    row = conn.execute(
        """select calendar_date, utc_offset_min from garmin.daily_summary
           where account_id = %s and utc_offset_min is not null and calendar_date >= current_date - 3
           order by calendar_date desc limit 1""",
        (acct["id"],),
    ).fetchone()
    if row is None:
        return home
    seen = dt.timedelta(minutes=row["utc_offset_min"])
    if dt.datetime.combine(row["calendar_date"], dt.time(0), tzinfo=home).utcoffset() == seen:
        return home  # at home: keep the zone so DST changes apply mid-day
    return dt.timezone(seen)


def current_slot(conn: psycopg.Connection, acct: dict[str, Any]) -> Slot:
    return slot_at(dt.datetime.now(dt.UTC), local_zone(conn, acct), slot_hours())


def month_key(d: dt.date, shift: int = 0) -> str:
    y, m = divmod(d.year * 12 + d.month - 1 + shift, 12)
    return f"{y:04d}-{m + 1:02d}"


def months_between(start: dt.date, end_key: str) -> list[str]:
    keys, i = [], 0
    while (k := month_key(start, i)) <= end_key:
        keys.append(k)
        i += 1
    return keys


def _registry_signature() -> str:
    return hashlib.sha1("|".join(sorted(f"{d.name}:{d.scope}:{d.months_ahead}" for d in REGISTRY.values()))
                        .encode()).hexdigest()[:12]


def _create_units(conn: psycopg.Connection, acct: dict[str, Any], start: dt.date, today: dt.date) -> int:
    """Insert every unit that should exist (idempotent). Only runs when the day, the
    backfill start or the domain registry changed, so ordinary ticks skip it."""
    acct_id = acct["id"]
    daily = daily_domains()
    created = conn.execute(
        """insert into garmin.work_units (account_id, domain, scope_key, priority)
           select %s, d.name, to_char(day, 'YYYY-MM-DD'), d.priority
           from generate_series(%s::date, %s::date, interval '1 day') as day
           cross join unnest(%s::text[], %s::int[]) as d(name, priority)
           on conflict do nothing""",
        (acct_id, start, today, [d.name for d in daily], [d.priority for d in daily]),
    ).rowcount
    keyed: list[tuple[str, str, int]] = []
    for d in domains_in("range"):
        keyed += [(d.name, m, d.priority) for m in months_between(start, month_key(today, d.months_ahead))]
    keyed += [(d.name, "latest", d.priority) for d in domains_in("snapshot")]
    # Activity index: "all" walks the full history (first run, then weekly to pick up
    # edits), "recent" checks the newest page on every incremental pass.
    keyed += [("activity_index", "all", REGISTRY["activity_index"].priority),
              ("activity_index", "recent", PRIORITY_INCREMENTAL)]
    created += conn.execute(
        """insert into garmin.work_units (account_id, domain, scope_key, priority)
           select %s, u.domain, u.scope_key, u.priority
           from unnest(%s::text[], %s::text[], %s::int[]) as u(domain, scope_key, priority)
           on conflict do nothing""",
        (acct_id, [k[0] for k in keyed], [k[1] for k in keyed], [k[2] for k in keyed]),
    ).rowcount
    return created


def plan(conn: psycopg.Connection, acct: dict[str, Any], slot: Slot | None = None) -> dict[str, Any]:
    """Make sure every unit exists, re-queue snapshot/range units that are due for a
    refresh, and queue the recent window once per local 4-hour slot (00:00, 04:00, …)."""
    s = settings()
    slot = slot or current_slot(conn, acct)
    today = account_today(acct)
    window_start = today - dt.timedelta(days=s.recent_window_days)
    start = min(acct["backfill_start"] or window_start, window_start)
    names = [d.name for d in daily_domains()]
    signature = f"{today}|{start}|{_registry_signature()}"
    with conn.transaction():
        created = 0
        if acct.get("planned_signature") != signature:
            created = _create_units(conn, acct, start, today)
            conn.execute("update garmin.accounts set planned_signature = %s where id = %s", (signature, acct["id"]))
        # Snapshots and the live months of range domains are re-fetched every refresh_hours.
        refreshing = [d for d in REGISTRY.values() if d.refresh_hours and d.scope in ("snapshot", "range")]
        live = ["latest"] + [month_key(today, i) for i in (-1, 0, 1, 2)]
        refreshed = conn.execute(
            """update garmin.work_units w
               set status = 'pending', attempts = 0, next_attempt_at = now(), updated_at = now()
               from unnest(%s::text[], %s::float8[]) as r(domain, hours)
               where w.account_id = %s and w.domain = r.domain and w.scope_key = any(%s)
                 and w.status <> 'pending'
                 and (w.last_fetched_at is null or w.last_fetched_at < now() - r.hours * interval '1 hour')""",
            ([d.name for d in refreshing], [d.refresh_hours for d in refreshing], acct["id"], live),
        ).rowcount
        conn.execute(
            """update garmin.work_units
               set status = 'pending', priority = %s, attempts = 0, next_attempt_at = now(), updated_at = now()
               where account_id = %s and domain = 'activity_index' and scope_key = 'all' and status <> 'pending'
                 and (last_fetched_at is null or last_fetched_at < now() - interval '7 days')""",
            (REGISTRY["activity_index"].priority, acct["id"]),
        )
        due = acct["last_incremental_at"] is None or acct["last_incremental_at"] < slot.start_utc
        queued = 0
        if due:
            queued = conn.execute(
                """update garmin.work_units
                   set status = 'pending', priority = %s, attempts = 0, next_attempt_at = now(), updated_at = now()
                   where account_id = %s
                     and ((domain = any(%s) and scope_key >= %s)
                          or (domain = 'activity_index' and scope_key = 'recent'))""",
                (PRIORITY_INCREMENTAL, acct["id"], names, window_start.isoformat()),
            ).rowcount
            conn.execute("update garmin.accounts set last_incremental_at = now() where id = %s", (acct["id"],))
    return {"units_created": created, "incremental": due, "units_requeued": queued, "units_refreshed": refreshed,
            "slot": slot.label}


# ---------------------------------------------------------------- 4-hourly wellness snapshots

# Domains behind v_daily_wellness; a slot's snapshot waits until each was fetched in that slot.
SNAPSHOT_DOMAINS = ("summary", "sleep", "hrv", "readiness", "training_status")


def snapshot_ready(units: list[dict[str, Any]], since: dt.datetime) -> tuple[bool, list[str]]:
    """Whether a slot's snapshot can be taken: every wellness unit of the day was fetched since the
    slot began, or at least tried and failed (then it's listed as stale, rather than holding the
    snapshot back until the slot is over)."""
    by_domain = {u["domain"]: u for u in units}
    stale = []
    for name in SNAPSHOT_DOMAINS:
        u = by_domain.get(name)
        if u and u["last_fetched_at"] and u["last_fetched_at"] >= since:
            continue
        if u and u["status"] == "pending" and not (u["attempts"] and u["updated_at"] >= since):
            return False, []  # still waiting for its first try in this slot
        stale.append(name)
    return True, stale


def _plain(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    out = {}
    for k, v in row.items():
        if k in ("account_id", "updated_at") or v is None:
            continue
        if isinstance(v, Decimal):
            v = float(v)
        elif isinstance(v, dt.date | dt.datetime):
            v = v.isoformat()
        out[k] = v
    return out


def capture_snapshot(conn: psycopg.Connection, acct_id: uuid.UUID, slot: Slot) -> str | None:
    """Record the day's wellness state once per slot (insert-only), after the slot's incremental
    pass fetched it: what Body Battery, readiness, stress, steps … were at 08:00, 20:00, etc.
    Returns the slot label when a snapshot was written."""
    day = slot.day.isoformat()
    if conn.execute("""select 1 from garmin.wellness_snapshots
                       where account_id = %s and calendar_date = %s and slot_hour = %s""",
                    (acct_id, slot.day, slot.hour)).fetchone():
        return None
    passed = conn.execute("select last_incremental_at from garmin.accounts where id = %s", (acct_id,)).fetchone()
    if not passed or not passed["last_incremental_at"] or passed["last_incremental_at"] < slot.start_utc:
        return None
    units = conn.execute(
        """select domain, status, attempts, last_fetched_at, updated_at from garmin.work_units
           where account_id = %s and domain = any(%s) and scope_key = %s""",
        (acct_id, list(SNAPSHOT_DOMAINS), day),
    ).fetchall()
    ready, stale = snapshot_ready(units, slot.start_utc)
    if not ready:
        return None
    wellness = conn.execute("select * from garmin.v_daily_wellness where account_id = %s and date = %s",
                            (acct_id, slot.day)).fetchone()
    if not wellness:
        return None  # nothing synced for that day yet (e.g. the watch hasn't synced since midnight)
    summary = conn.execute("select * from garmin.daily_summary where account_id = %s and calendar_date = %s",
                           (acct_id, slot.day)).fetchone() or {}
    readiness = conn.execute(
        """select * from garmin.training_readiness where account_id = %s and calendar_date = %s
           order by reading_utc desc limit 1""",
        (acct_id, slot.day),
    ).fetchone() or {}
    written = conn.execute(
        """insert into garmin.wellness_snapshots (
               account_id, calendar_date, slot_hour, slot_local, slot_start_utc, utc_offset_min,
               body_battery, body_battery_high, body_battery_low, body_battery_charged, body_battery_drained,
               readiness_score, readiness_level, readiness_reading_utc, readiness_morning_score,
               sleep_score, hrv_overnight, resting_hr, avg_stress, steps, active_kcal, intensity_min, acute_load,
               stale_domains, wellness, summary, readiness)
           values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                   %s, %s, %s, %s)
           on conflict do nothing""",
        (acct_id, slot.day, slot.hour, slot.local, slot.start_utc, slot.offset_min,
         summary.get("bb_most_recent"), summary.get("bb_high"), summary.get("bb_low"), summary.get("bb_charged"),
         summary.get("bb_drained"), readiness.get("score"), readiness.get("level"), readiness.get("reading_utc"),
         wellness.get("readiness_morning_score"), wellness.get("sleep_score"), wellness.get("avg_overnight_hrv"),
         wellness.get("resting_hr"), summary.get("avg_stress"), summary.get("total_steps"),
         summary.get("active_kcal"), wellness.get("intensity_min"), wellness.get("acute_load"), stale,
         Jsonb(_plain(wellness)), Jsonb(_plain(summary)) if summary else None,
         Jsonb(_plain(readiness)) if readiness else None),
    ).rowcount
    return slot.label if written else None


def request_resync(
    conn: psycopg.Connection, acct_id: uuid.UUID, domain: str | None, start: str | None, end: str | None
) -> int:
    """FR-9: queue matching units at top priority; the next tick processes them."""
    return conn.execute(
        """update garmin.work_units
           set status = 'pending', priority = %s, attempts = 0, next_attempt_at = now(), updated_at = now()
           where account_id = %s
             and (%s::text is null or domain = %s)
             and (%s::text is null or scope_key >= %s)
             and (%s::text is null or scope_key <= %s)""",
        (PRIORITY_MANUAL, acct_id, domain, domain, start, start, end, end),
    ).rowcount


def queue_fresh(conn: psycopg.Connection, acct: dict[str, Any], days: int = 1) -> int:
    """Queue what changes when the athlete just finished something: the newest activity page
    (new activities then get their details at the same priority), details of recent activities
    still waiting from an earlier tick, and the daily data of the last `days` days."""
    today = account_today(acct)
    keys = [(today - dt.timedelta(days=i)).isoformat() for i in range(days)]
    return conn.execute(
        """update garmin.work_units
           set status = 'pending', priority = %s, attempts = 0, next_attempt_at = now(), updated_at = now()
           where account_id = %s
             and ((domain = any(%s) and scope_key = any(%s))
                  or (domain = 'activity_index' and scope_key = 'recent')
                  or (domain = any(%s) and status = 'pending' and scope_key in (
                        select activity_id::text from garmin.activities
                        where account_id = %s and start_utc > now() - interval '2 days')))""",
        (PRIORITY_MANUAL, acct["id"], [d.name for d in daily_domains()], keys,
         [d.name for d in activity_domains()], acct["id"]),
    ).rowcount


# ---------------------------------------------------------------- units


def _next_units(conn: psycopg.Connection, acct_id: uuid.UUID, limit: int = 25) -> list[dict[str, Any]]:
    return conn.execute(
        """select domain, scope_key, attempts, content_hash, priority from garmin.work_units
           where account_id = %s and status = 'pending' and next_attempt_at <= now()
           order by priority desc, scope_key desc
           limit %s""",
        (acct_id, limit),
    ).fetchall()


def _mark(conn: psycopg.Connection, acct_id: uuid.UUID, unit: dict[str, Any], status: str, **extra: Any) -> None:
    conn.execute(
        """update garmin.work_units
           set status = %s, priority = least(priority, 10), attempts = %s, last_error = %s,
               content_hash = coalesce(%s, content_hash), last_fetched_at = coalesce(%s, last_fetched_at),
               next_attempt_at = %s, updated_at = now()
           where account_id = %s and domain = %s and scope_key = %s""",
        (
            status,
            extra.get("attempts", 0),
            extra.get("error"),
            extra.get("content_hash"),
            extra.get("fetched_at"),
            extra.get("next_attempt_at", dt.datetime.now(dt.UTC)),
            acct_id,
            unit["domain"],
            unit["scope_key"],
        ),
    )


def apply_rows(conn: psycopg.Connection, acct_id: uuid.UUID, rows: dict[str, Any], boost: int | None = None) -> int:
    """Write a normaliser's output: upserts, requested work units, then replace-scopes."""
    written = 0
    for table, table_rows in rows.items():
        if table == "work_units":
            store.ensure_units(conn, acct_id, table_rows, boost)
        elif table != "_replace":
            written += store.upsert_rows(conn, acct_id, table, table_rows)
    for spec in rows.get("_replace", []):
        scope = spec.get("scope", {})
        keep = [r for r in rows.get(spec["table"], []) if all(r.get(c) == v for c, v in scope.items())]
        between = tuple(spec["between"]) if spec.get("between") else None
        store.replace_missing(conn, acct_id, spec["table"], scope, keep, between)
    return written


def process_unit(conn: psycopg.Connection, src: Source, acct_id: uuid.UUID, unit: dict[str, Any]) -> str:
    """Fetch → hash → (if changed) store raw + normalised rows atomically. Returns the outcome."""
    domain = REGISTRY.get(unit["domain"])
    if domain is None:
        # Usually version skew: an older deployment picked up a unit created by a newer one.
        # Leave it pending for a later tick instead of failing it.
        with conn.transaction():
            conn.execute(
                """update garmin.work_units set next_attempt_at = now() + interval '10 minutes', updated_at = now()
                   where account_id = %s and domain = %s and scope_key = %s""",
                (acct_id, unit["domain"], unit["scope_key"]),
            )
        return "skipped"

    now = dt.datetime.now(dt.UTC)
    try:
        raw = domain.fetch(src, unit["scope_key"])
    except (RateLimited, Blocked, AuthFailed):
        raise  # account-level: the tick stops
    except SourceError as e:
        return _fail(conn, acct_id, unit, str(e))

    if raw in (None, [], {}) or raw == b"":
        with conn.transaction():
            _mark(conn, acct_id, unit, "empty", fetched_at=now)
            if domain.on_empty and unit["content_hash"] is not None:  # it had data before: clear it
                apply_rows(conn, acct_id, domain.on_empty(unit["scope_key"]))
                conn.execute("""update garmin.work_units set content_hash = null
                                where account_id = %s and domain = %s and scope_key = %s""",
                             (acct_id, unit["domain"], unit["scope_key"]))
        return "empty"

    data, digest = store.encode_raw(raw)
    if digest == unit["content_hash"]:
        with conn.transaction():
            _mark(conn, acct_id, unit, "done", fetched_at=now)
        return "unchanged"

    try:
        rows = domain.normalize(raw, unit["scope_key"]) if domain.normalize else {}
        normalize_error = None
    except Exception as e:  # noqa: BLE001 - a mapping bug must not lose the raw payload
        rows, normalize_error = {}, f"normalize: {type(e).__name__}: {e}"[:300]

    with conn.transaction():
        if not domain.binary:  # binary payloads (FIT zips) are stored by their own table
            store.save_raw(conn, acct_id, unit["domain"], unit["scope_key"], data, digest)
        # Units found by a manual sync (e.g. a new activity's details) run at manual priority too.
        manual = unit.get("priority", 0) >= PRIORITY_MANUAL
        apply_rows(conn, acct_id, rows, PRIORITY_MANUAL if manual else None)
        if normalize_error:
            # Raw is saved; keep the hash empty so a fixed normaliser reprocesses it.
            attempts = unit["attempts"] + 1
            _mark(
                conn, acct_id, unit, "failed" if attempts >= MAX_ATTEMPTS else "pending",
                attempts=attempts, error=normalize_error, fetched_at=now,
                next_attempt_at=now + backoff(attempts),
            )
            return "failed"
        typed = {t: r for t, r in rows.items() if t not in ("work_units", "_replace") and r}
        status = "empty" if domain.normalize and not typed else "done"
        _mark(conn, acct_id, unit, status, content_hash=digest, fetched_at=now)
    return status


def _fail(conn: psycopg.Connection, acct_id: uuid.UUID, unit: dict[str, Any], error: str) -> str:
    attempts = unit["attempts"] + 1
    with conn.transaction():
        _mark(
            conn, acct_id, unit, "failed" if attempts >= MAX_ATTEMPTS else "pending",
            attempts=attempts, error=error[:300],
            next_attempt_at=dt.datetime.now(dt.UTC) + backoff(attempts),
        )
    return "failed"


def renormalize(conn: psycopg.Connection, acct_id: uuid.UUID, domain_name: str) -> dict[str, int]:
    """Rebuild typed rows for one domain from stored raw payloads (no Garmin calls).
    Use after adding or fixing a normaliser."""
    domain = REGISTRY[domain_name]
    if domain.normalize is None or domain.binary:
        return {"units": 0, "rows": 0}
    keys = [r["scope_key"] for r in conn.execute(
        "select scope_key from garmin.raw_objects where account_id = %s and domain = %s", (acct_id, domain_name)
    ).fetchall()]
    total_rows = 0
    for key in keys:
        raw = store.load_raw(conn, acct_id, domain_name, key)
        with conn.transaction():
            total_rows += apply_rows(conn, acct_id, domain.normalize(raw, key))
    return {"units": len(keys), "rows": total_rows}


# ---------------------------------------------------------------- tick


def _load_account(conn: psycopg.Connection, label: str) -> dict[str, Any] | None:
    return conn.execute("select * from garmin.accounts where label = %s", (label,)).fetchone()


def _set_account_status(
    conn: psycopg.Connection, acct_id: uuid.UUID, status: str, reason: str | None, cooldown: dt.timedelta | None = None
) -> None:
    conn.execute(
        """update garmin.accounts set status = %s, status_reason = %s,
               cooldown_until = case when %s::interval is null then null else now() + %s::interval end
           where id = %s""",
        (status, reason, cooldown, cooldown, acct_id),
    )


def run_tick(trigger: str, budget_s: float | None = None, label: str | None = None) -> dict[str, Any]:
    """One sync tick for one account (`label`, default: the current account). pg_cron starts
    one per account, each in its own invocation with its own time budget and lease."""
    s = settings()
    label = label or accounts.current_label()
    budget_s = budget_s or s.tick_budget_s
    started = time.monotonic()
    deadline = started + budget_s - SAFETY_MARGIN_S
    holder = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    stats = TickStats()

    with connect(autocommit=True) as conn:
        acct = _load_account(conn, label)
        if acct is None:
            return {"status": "skipped", "reason": f"no account '{label}'"}
        lease = f"tick:{acct['id']}"
        if not acquire_lease(conn, lease, holder, budget_s + 60):
            return {"status": "skipped", "reason": "another tick is running"}

        run_id = conn.execute(
            "insert into garmin.sync_runs (account_id, trigger) values (%s, %s) returning id", (acct["id"], trigger)
        ).fetchone()["id"]
        status, error, details, src = "ok", None, {}, None
        try:
            if acct["status"] == "needs_reauth":
                status, error = "skipped", "account needs re-auth (run `gds auth`)"
            elif acct["cooldown_until"] and acct["cooldown_until"] > dt.datetime.now(dt.UTC):
                status, error = "skipped", f"cooling down until {acct['cooldown_until']:%H:%M} UTC"
            else:
                if acct["status"] == "cooldown":
                    _set_account_status(conn, acct["id"], "active", None)
                slot = current_slot(conn, acct)
                details["plan"] = plan(conn, acct, slot)
                client, token = broker.open_client(conn, acct["id"])
                src = Source(client, s.request_interval_s)
                try:
                    while time.monotonic() < deadline:
                        units = _next_units(conn, acct["id"])
                        if not units:
                            break
                        for unit in units:
                            if time.monotonic() >= deadline:
                                break
                            outcome = process_unit(conn, src, acct["id"], unit)
                            setattr(stats, outcome, getattr(stats, outcome) + 1)
                            stats.per_domain[unit["domain"]] = stats.per_domain.get(unit["domain"], 0) + 1
                finally:
                    broker.persist_if_changed(conn, acct["id"], client, token)
                try:
                    if taken := capture_snapshot(conn, acct["id"], slot):
                        details["snapshot"] = taken
                except Exception as e:  # noqa: BLE001 - a snapshot problem must not fail the sync
                    log.exception("snapshot failed")
                    details["snapshot_error"] = f"{type(e).__name__}: {e}"[:300]
                if stats.failed:
                    status = "partial"
        except AuthFailed as e:
            status, error = "failed", f"auth: {e}"
            _set_account_status(conn, acct["id"], "needs_reauth", str(e)[:200])
            raise_alert(conn, acct["id"], "needs_reauth",
                        "Garmin no longer accepts the stored token, so the sync has stopped.\n\n"
                        "To fix it, on your computer in the garmin-datastore folder run:\n"
                        f"  uv run python -m gds.cli --account {label} auth\n"
                        "and log in with the Garmin email and password. The next scheduled tick "
                        "(within 10 minutes) resumes the sync and catches up; nothing is lost.\n\n"
                        f"Detail: {e}")
        except RateLimited as e:
            status, error = "partial", f"rate limited: {e}"
            _set_account_status(conn, acct["id"], "cooldown", "429 from Garmin", dt.timedelta(minutes=15))
        except Blocked as e:
            status, error = "partial", f"blocked: {e}"
            _set_account_status(conn, acct["id"], "cooldown", "403 from Garmin", dt.timedelta(hours=1))
            recent_blocks = conn.execute(
                """select count(*) as n from garmin.sync_runs
                   where account_id = %s and error like 'blocked:%%' and started_at > now() - interval '6 hours'""",
                (acct["id"],),
            ).fetchone()["n"]
            if recent_blocks >= 2:
                raise_alert(conn, acct["id"], "garmin_blocking",
                            f"Garmin has blocked requests from the worker {recent_blocks + 1} times in 6 hours.")
        except Transient as e:
            status, error = "failed", f"transient: {e}"
        except Exception as e:  # noqa: BLE001
            log.exception("tick failed")
            status, error = "failed", f"{type(e).__name__}: {e}"[:500]
        finally:
            details["per_domain"] = stats.per_domain
            details["unchanged"] = stats.unchanged
            details["skipped"] = stats.skipped
            details["seconds"] = round(time.monotonic() - started, 1)
            conn.execute(
                """update garmin.sync_runs set finished_at = now(), status = %s, error = %s,
                       units_done = %s, units_empty = %s, units_failed = %s, requests = %s, details = %s
                   where id = %s""",
                (status, error, stats.done + stats.unchanged, stats.empty, stats.failed,
                 src.requests if src else 0, Jsonb(details), run_id),
            )
            release_lease(conn, lease, holder)

    return {
        "status": status,
        "error": error,
        "run_id": run_id,
        "done": stats.done,
        "unchanged": stats.unchanged,
        "empty": stats.empty,
        "failed": stats.failed,
        "requests": src.requests if src else 0,
        **details,
    }


# ---------------------------------------------------------------- sync now

SYNC_NOW_TRIGGER = "mcp_sync_now"
SYNC_NOW_BUDGET_S = 75  # short enough for a tool call; leftovers wait for the next scheduled tick
SYNC_NOW_COOLDOWN_S = 60  # Claude retrying in a loop must not hammer Garmin


def sync_now(days: int = 1, label: str | None = None) -> dict[str, Any]:
    """Pull the newest activities and today's data from Garmin right away (the `sync_now` tool)."""
    label = label or accounts.current_label()
    days = max(1, min(int(days), 7))
    with connect() as conn:
        acct = _load_account(conn, label)
        if acct is None:
            return {"status": "skipped", "reason": f"no account '{label}'"}
        last = conn.execute(
            """select extract(epoch from now() - started_at)::int as ago_s from garmin.sync_runs
               where account_id = %s and trigger = %s and started_at > now() - make_interval(secs => %s)
               order by started_at desc limit 1""",
            (acct["id"], SYNC_NOW_TRIGGER, SYNC_NOW_COOLDOWN_S),
        ).fetchone()
        if last:
            return {"status": "skipped",
                    "reason": f"a sync_now ran {last['ago_s']} s ago; wait a minute before asking again"}
        queued = queue_fresh(conn, acct, days)
    tick = run_tick(SYNC_NOW_TRIGGER, SYNC_NOW_BUDGET_S, label)
    with connect() as conn:
        waiting = conn.execute(
            """select count(*) as n from garmin.work_units
               where account_id = %s and status = 'pending' and priority >= %s""",
            (acct["id"], PRIORITY_MANUAL),
        ).fetchone()["n"]
        latest = conn.execute(
            """select activity_id, name, type_key, start_local, round(duration_s / 60.0) as duration_min,
                      round((distance_m / 1000.0)::numeric, 2)::float8 as distance_km
               from garmin.activities where account_id = %s order by start_utc desc nulls last limit 3""",
            (acct["id"],),
        ).fetchall()
    result: dict[str, Any] = {
        "status": tick["status"],
        "queued_units": queued,
        "fetched_units": tick.get("done", 0) + tick.get("unchanged", 0) + tick.get("empty", 0),
        "failed_units": tick.get("failed", 0),
        "still_queued": waiting,
        "latest_activities": latest,
    }
    if tick.get("reason"):  # another tick holds the lease
        result["note"] = (f"{tick['reason']}: it, or the next scheduled tick (within 10 min), fetches the "
                          "queued units first. Check list_activities in a minute or two.")
    elif tick.get("error"):
        result["error"] = tick["error"]
    elif waiting:
        result["note"] = "Not everything fit in this call; the next scheduled tick (within 10 min) fetches the rest."
    return result
