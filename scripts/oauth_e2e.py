"""End-to-end OAuth + account isolation check against the real database, run locally
(no deployment involved). Design §19 (OAuth) and §26 (several accounts).

Creates two throwaway accounts (labels e2e_a_<hex>, e2e_b_<hex>) with their own connector
passwords and reader logins, and one synthetic daily_summary row for A. Then runs the full
client flow Claude uses (dynamic registration -> /authorize -> account sign-in -> /token with
PKCE -> MCP tool calls -> refresh rotation -> revoke) and checks that:
  * each token only ever reads its own account, through every path (tools and query_sql);
  * query_sql can't switch roles to get out of its account (set_config('role', ...));
  * one account's password doesn't open another.
Deletes everything it created at the end (accounts cascade; reader roles dropped).

    uv run python scripts/oauth_e2e.py
"""

import base64
import hashlib
import os
import secrets
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from gds.cli import load_env_into_process  # noqa: E402

load_env_into_process()
os.environ["GDS_BASE_URL"] = "https://testserver"  # the SDK requires an HTTPS issuer

from fastapi.testclient import TestClient  # noqa: E402
from psycopg import sql  # noqa: E402

from gds import accounts, oauth, tokens  # noqa: E402
from gds.app import app  # noqa: E402
from gds.db import connect  # noqa: E402

MCP = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
REDIRECT = "http://localhost:9999/callback"
RUN = secrets.token_hex(3)
A, B = f"e2e_a_{RUN}", f"e2e_b_{RUN}"
PASSWORDS = {A: secrets.token_urlsafe(18), B: secrets.token_urlsafe(18)}  # throwaway, never stored
MARK_STEPS = 4242  # synthetic row of A, on a date no real account has


def check(cond: bool, label: str) -> None:
    print(("PASS " if cond else "FAIL ") + label)
    if not cond:
        raise SystemExit(1)


def mcp_call(c: TestClient, token: str, method: str, params: dict | None = None):
    return c.post("/mcp", headers={**MCP, "Authorization": f"Bearer {token}"},
                  json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})


def tool(c: TestClient, token: str, name: str, args: dict | None = None) -> dict:
    r = mcp_call(c, token, "tools/call", {"name": name, "arguments": args or {}})
    return r.json()["result"] if r.status_code == 200 else {"isError": True, "status": r.status_code}


def rows(result: dict) -> list:
    return (result.get("structuredContent") or {}).get("rows", [])


def sign_in(c: TestClient, client_id: str, account: str, password: str) -> tuple[int, dict]:
    """/authorize -> account sign-in -> /token. Returns (sign-in status, tokens or {})."""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    auth = c.get("/authorize", params={"response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
                                       "code_challenge": challenge, "code_challenge_method": "S256",
                                       "state": "st4te"})
    request_id = parse_qs(urlparse(auth.headers["location"]).query)["request"][0]
    ok = c.post("/oauth/login", data={"request": request_id, "account": account, "password": password})
    if ok.status_code != 302:
        return ok.status_code, {}
    code = parse_qs(urlparse(ok.headers["location"]).query)["code"][0]
    tok = c.post("/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                                 "client_id": client_id, "code_verifier": verifier})
    return ok.status_code, tok.json()


def setup_accounts() -> dict[str, object]:
    ids = {}
    with connect() as conn:
        for label in (A, B):
            acct = tokens.ensure_account(conn, label)
            conn.execute("update garmin.accounts set login_hash = %s where id = %s",
                         (oauth.hash_password(PASSWORDS[label], n=2**12), acct))
            accounts.ensure_reader(conn, acct)
            ids[label] = acct
        conn.execute("insert into garmin.daily_summary (account_id, calendar_date, total_steps) values (%s, %s, %s)",
                     (ids[A], "2000-01-01", MARK_STEPS))
    return ids


def cleanup(ids: dict, client_id: str | None) -> None:
    with connect() as conn:
        if client_id:
            conn.execute("delete from garmin.oauth_clients where client_id = %s", (client_id,))
        conn.execute("delete from garmin.oauth_login_failures where account_label like %s", (f"e2e_%_{RUN}",))
        for acct in ids.values():
            conn.execute("delete from garmin.accounts where id = %s", (acct,))  # cascades to its rows and tokens
            role = accounts.reader_role(acct)
            if conn.execute("select 1 from pg_roles where rolname = %s", (role,)).fetchone():
                conn.execute(sql.SQL("drop role {}").format(sql.Identifier(role)))
    print("cleaned up the test accounts, their reader logins, the test client and login-failure rows")


def main() -> None:
    client_id, ids = None, {}
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as c:
        try:
            ids = setup_accounts()
            reg = c.post("/register", json={"redirect_uris": [REDIRECT], "client_name": "oauth e2e test",
                                            "token_endpoint_auth_method": "none",
                                            "grant_types": ["authorization_code", "refresh_token"],
                                            "response_types": ["code"]})
            check(reg.status_code == 201, f"dynamic client registration ({reg.status_code})")
            client_id = reg.json()["client_id"]

            # ---- sign-in: the page, wrong passwords, another account's password
            auth = c.get("/authorize", params={"response_type": "code", "client_id": client_id,
                                               "redirect_uri": REDIRECT, "code_challenge": "x" * 43,
                                               "code_challenge_method": "S256", "state": "s"})
            check(auth.status_code == 302 and "/oauth/login?request=" in auth.headers["location"],
                  "authorize redirects to the sign-in page")
            request_id = parse_qs(urlparse(auth.headers["location"]).query)["request"][0]
            page = c.get("/oauth/login", params={"request": request_id})
            check(page.status_code == 200 and "oauth e2e test" in page.text and 'name="account"' in page.text,
                  "sign-in page shows the client name and asks for the account")
            bad = c.post("/oauth/login", data={"request": request_id, "account": A, "password": "not-it"})
            check(bad.status_code == 400 and "Wrong account or password" in bad.text, "wrong password is refused")
            cross = c.post("/oauth/login", data={"request": request_id, "account": B, "password": PASSWORDS[A]})
            check(cross.status_code == 400, "A's password doesn't open account B")

            # ---- A: full flow
            status, ta = sign_in(c, client_id, A, PASSWORDS[A])
            check(status == 302 and ta.get("token_type") == "Bearer" and ta.get("expires_in") == 3600,
                  "A signs in and gets a 1 h bearer token (PKCE)")
            listed = mcp_call(c, ta["access_token"], "tools/list")
            n_tools = len(listed.json()["result"]["tools"]) if listed.status_code == 200 else 0
            check(n_tools >= 16, f"MCP tools/list with bearer ({n_tools} tools)")
            st = tool(c, ta["access_token"], "get_sync_status")
            health = (st.get("structuredContent") or {}).get("health") or {}
            check(not st.get("isError") and health.get("label") == A, "get_sync_status reports account A")
            w = tool(c, ta["access_token"], "get_daily_wellness", {"start": "2000-01-01", "end": "2000-01-01"})
            days = (w.get("structuredContent") or {}).get("days") or (w.get("structuredContent") or {}).get("rows")
            check(not w.get("isError"), "get_daily_wellness via OAuth (reader login)")
            print("     ", str(days)[:160])
            mine = rows(tool(c, ta["access_token"], "query_sql", {"sql":
                       "select count(*) as n, count(distinct account_id) as accounts, max(total_steps) as steps "
                       "from garmin.daily_summary"}))
            check(mine == [{"n": 1, "accounts": 1, "steps": MARK_STEPS}],
                  f"query_sql as A sees only A's rows ({mine})")
            seen = rows(tool(c, ta["access_token"], "query_sql", {"sql": "select label from garmin.accounts"}))
            check(seen == [{"label": A}], "A sees only its own account row")
            check(tool(c, ta["access_token"], "query_sql",
                       {"sql": "select * from garmin.garmin_tokens"}).get("isError") is True,
                  "reader login cannot read the Garmin token table")
            escape = tool(c, ta["access_token"], "query_sql", {"sql":
                          "select set_config('role', 'gds_worker', true) as r, "
                          "query_to_xml('select count(*) as n from garmin.daily_summary', false, false, '')::text"})
            check(escape.get("isError") is True, "query_sql cannot switch to the worker role")
            # gds_reader is the one role the login may switch to; its policies key on the login too
            via_group = rows(tool(c, ta["access_token"], "query_sql", {"sql":
                             "select set_config('role', 'gds_reader', true) as r, "
                             "(xpath('/row/n/text()', query_to_xml('select count(*) as n from garmin.daily_summary "
                             "where account_id <> (select garmin.reader_account())', false, false, '')))[1]::text "
                             "as other_rows"}))
            check(via_group and via_group[0].get("other_rows") == "0",
                  f"after switching to gds_reader, still no other account's rows ({via_group})")

            # ---- B: its own token sees none of A's data
            status, tb = sign_in(c, client_id, B, PASSWORDS[B])
            check(status == 302 and "access_token" in tb, "B signs in with its own password")
            theirs = rows(tool(c, tb["access_token"], "query_sql", {"sql":
                         f"select count(*) as n from garmin.daily_summary where total_steps = {MARK_STEPS} "
                         "and calendar_date = '2000-01-01'"}))
            check(theirs == [{"n": 0}], "B can't see A's row through query_sql")
            wb = tool(c, tb["access_token"], "get_daily_wellness", {"start": "2000-01-01", "end": "2000-01-01"})
            check(not wb.get("isError") and str(MARK_STEPS) not in str(wb), "B can't see A's row through the tools")
            stb = (tool(c, tb["access_token"], "get_sync_status").get("structuredContent") or {}).get("health") or {}
            check(stb.get("label") == B, "get_sync_status as B reports account B")

            # ---- token lifecycle (A)
            ref = c.post("/token", data={"grant_type": "refresh_token", "refresh_token": ta["refresh_token"],
                                         "client_id": client_id})
            check(ref.status_code == 200, "refresh token exchange")
            new = ref.json()
            st2 = (tool(c, new["access_token"], "get_sync_status").get("structuredContent") or {}).get("health") or {}
            check(st2.get("label") == A, "the refreshed token stays bound to account A")
            reuse = c.post("/token", data={"grant_type": "refresh_token", "refresh_token": ta["refresh_token"],
                                           "client_id": client_id})
            check(reuse.status_code == 400, "old refresh token is rotated out")
            check(mcp_call(c, ta["access_token"], "tools/list").status_code == 401, "old access token revoked")
            # The SDK's RevocationRequest needs the client_secret field present, even empty.
            rev = c.post("/revoke", data={"token": new["access_token"], "client_id": client_id, "client_secret": ""})
            check(rev.status_code == 200, "revocation endpoint")
            check(mcp_call(c, new["access_token"], "tools/list").status_code == 401, "revoked token no longer works")
        finally:
            cleanup(ids, client_id)


if __name__ == "__main__":
    main()
