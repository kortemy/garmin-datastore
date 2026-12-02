"""Sync health for consumers (FR-12, `get_sync_status`)."""

from typing import Any

from gds.config import settings
from gds.db import connect


def sync_status() -> dict[str, Any]:
    with connect() as conn:
        health = conn.execute(
            "select * from garmin.v_sync_health where label = %s", (settings().account_label,)
        ).fetchone()
        if not health:
            return {"status": "no account configured"}
        runs = conn.execute(
            """select id, trigger, started_at, finished_at, status, units_done, units_empty, units_failed,
                      requests, error
               from garmin.sync_runs where account_id = %s order by started_at desc limit 5""",
            (health["account_id"],),
        ).fetchall()
        coverage = conn.execute(
            """select min(date) as first_day, max(date) as last_day, count(*) as days
               from garmin.v_daily_wellness where account_id = %s""",
            (health["account_id"],),
        ).fetchone()
        failing = conn.execute(
            """select domain, scope_key, attempts, last_error from garmin.work_units
               where account_id = %s and status = 'failed' order by scope_key desc limit 10""",
            (health["account_id"],),
        ).fetchall()
        domains = conn.execute(
            """select state, count(*) as domains from garmin.v_domain_coverage
               where account_id = %s group by state""",
            (health["account_id"],),
        ).fetchall()
        snapshot = conn.execute(
            """select calendar_date, lpad(slot_hour::text, 2, '0') || ':00' as at, captured_at
               from garmin.wellness_snapshots where account_id = %s
               order by calendar_date desc, slot_hour desc limit 1""",
            (health["account_id"],),
        ).fetchone()
    health.pop("account_id", None)
    return {
        "health": health,
        "coverage": coverage,
        "latest_wellness_snapshot": snapshot,
        "domains_by_state": {d["state"]: d["domains"] for d in domains},
        "recent_runs": runs,
        "failed_units": failing,
    }
