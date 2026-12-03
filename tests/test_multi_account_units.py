"""Multi-account (design §26): account context, reader logins, per-account sign-in, alerts, Strava apps.
No database: connections are fakes that record the SQL."""

import uuid
from contextlib import contextmanager

import anyio
import pytest
from fastapi.testclient import TestClient
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken

from gds import accounts, alerts, oauth, strava
from gds.tools import ToolError

ACCT = uuid.UUID("12345678-9abc-def0-1234-56789abcdef0")


class Res:
    def __init__(self, value=None):
        self.value = value

    def fetchone(self):
        return self.value[0] if isinstance(self.value, list) and self.value else self.value

    def fetchall(self):
        return self.value or []


class FakeConn:
    """execute() answers from `answers` (first matching substring wins) and records the SQL."""

    def __init__(self, answers=None):
        self.answers, self.sql = answers or {}, []

    def execute(self, query, params=()):
        text = query.as_string(None) if hasattr(query, "as_string") else str(query)
        self.sql.append((" ".join(text.split()), params))
        for needle, value in self.answers.items():
            if needle in text:
                return Res(value(params) if callable(value) else value)
        return Res()

    @contextmanager
    def transaction(self):
        yield


def fake_connect(conn):
    @contextmanager
    def connect(*a, **k):
        yield conn
    return connect


# ---------------------------------------------------------------- labels and context


@pytest.mark.parametrize("label", ["default", "anna", "a", "dusan_2", "x" * 40])
def test_valid_labels(label):
    assert accounts.valid_label(label.upper() if label == "anna" else label) == label


@pytest.mark.parametrize("label", ["", "2anna", "an-na", "anna smith", "x" * 41, "ännа", "a;drop"])
def test_invalid_labels(label):
    with pytest.raises(ValueError):
        accounts.valid_label(label)


def test_current_label_defaults_to_the_deployment_and_nests():
    assert accounts.current_label() == "default"
    with accounts.use("anna"):
        assert accounts.current_label() == "anna"
        with accounts.use("bob"):
            assert accounts.current_label() == "bob"
        assert accounts.current_label() == "anna"
    assert accounts.current_label() == "default"


def _with_token(subject):
    user = AuthenticatedUser(AccessToken(token="t", client_id="c", scopes=[], subject=subject))
    return auth_context_var.set(user)


def test_label_from_token_fails_closed_without_a_token():
    with pytest.raises(ToolError, match="isn't signed in"):
        accounts.label_from_token()
    reset = _with_token(None)
    try:
        with pytest.raises(ToolError):
            accounts.label_from_token()
    finally:
        auth_context_var.reset(reset)


def test_label_from_token_returns_the_tokens_account():
    reset = _with_token("anna")
    try:
        assert accounts.label_from_token() == "anna"
    finally:
        auth_context_var.reset(reset)


def test_scoped_tools_run_inside_the_callers_account():
    from gds.app import _scoped

    seen = []
    tool = _scoped(lambda **kw: (lambda fn: fn), accounts.label_from_token)

    @tool(annotations=None)
    def probe(x: int, dry_run: bool = True) -> str:
        """doc"""
        seen.append(accounts.current_label())
        return f"{x}"

    import inspect
    assert list(inspect.signature(probe).parameters) == ["x", "dry_run"]  # the SDK builds the schema from it
    assert probe.__doc__ == "doc"
    with pytest.raises(ToolError):  # no token: no account, never the default one
        probe(1)
    reset = _with_token("anna")
    try:
        assert probe(2) == "2"
    finally:
        auth_context_var.reset(reset)
    assert seen == ["anna"] and accounts.current_label() == "default"


def test_scoped_tool_context_survives_a_worker_thread():
    """The SDK runs sync tools with anyio.to_thread.run_sync; the token must still be visible."""
    from gds.app import _scoped

    tool = _scoped(lambda **kw: (lambda fn: fn), accounts.label_from_token)

    @tool()
    def probe() -> str:
        return accounts.current_label()

    async def main():
        reset = _with_token("bob")
        try:
            return await anyio.to_thread.run_sync(probe)
        finally:
            auth_context_var.reset(reset)

    assert anyio.run(main) == "bob"


# ---------------------------------------------------------------- reader logins


def test_reader_role_is_opaque_and_password_deterministic():
    role = accounts.reader_role(ACCT)
    assert role == "gds_r_123456789abc" and "default" not in role
    assert accounts.reader_password(role) == accounts.reader_password(role)
    assert accounts.reader_password(role) != accounts.reader_password("gds_r_other")
    assert accounts.reader_password(role, "B" * 43 + "=") != accounts.reader_password(role)
    assert len(accounts.reader_password(role)) >= 40


def test_reader_url_swaps_user_and_password():
    base = "postgresql://gds_worker.abcref:workerpw@aws-0-eu-west-1.pooler.supabase.com:6543/postgres"
    url = accounts.reader_url("gds_r_123456789abc", base)
    assert url.startswith("postgresql://gds_r_123456789abc.abcref:")
    assert "workerpw" not in url and url.endswith("@aws-0-eu-west-1.pooler.supabase.com:6543/postgres")


@pytest.mark.parametrize("exists", [False, True])
def test_ensure_reader_sets_a_verifier_never_the_password(exists):
    conn = FakeConn({"from pg_roles": (1,) if exists else None})
    role = accounts.ensure_reader(conn, ACCT)
    statements = [q for q, _ in conn.sql]
    password = accounts.reader_password(role)
    assert not any(password in q for q in statements)
    first = next(q for q in statements if " role " in q and "login" in q)
    assert first.startswith("alter role" if exists else "create role")
    assert "noinherit" in first and "SCRAM-SHA-256$" in first and "connection limit 20" in first
    assert any(q == f'grant gds_reader to "{role}" with inherit true' for q in statements)
    assert any("default_transaction_read_only = on" in q for q in statements)
    assert ("update garmin.accounts set reader_role = %s where id = %s", (role, ACCT)) in conn.sql


# ---------------------------------------------------------------- connector sign-in per account


ANNA = uuid.uuid4()
ANNA_HASH = oauth.hash_password("anna's password", n=2**12)
OWNER_HASH = oauth.hash_password("owner password", n=2**12)


def _login_db(failures=0, failures_all=0):
    accounts_by_label = {
        "default": {"id": ACCT, "label": "default", "login_hash": None},
        "anna": {"id": ANNA, "label": "anna", "login_hash": ANNA_HASH},
    }
    request = {"client_id": "cid", "params": {"code_challenge": "cc", "redirect_uri": "https://claude.ai/cb",
                                              "redirect_uri_provided_explicitly": True, "state": "s"}}
    return FakeConn({
        "from garmin.oauth_login_failures": {"n": failures, "n_all": failures_all},
        "from garmin.accounts where label": lambda p: accounts_by_label.get(p[0]),
        "delete from garmin.oauth_requests": request,
    })


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr(oauth.time, "sleep", lambda s: None)
    monkeypatch.setattr(oauth, "_dummy_hash", lambda: OWNER_HASH)


def _codes(db):
    return [p for q, p in db.sql if q.startswith("insert into garmin.oauth_codes")]


def test_sign_in_binds_the_code_to_the_account(monkeypatch, no_sleep):
    db = _login_db()
    monkeypatch.setattr(oauth, "connect", fake_connect(db))
    redirect, error = oauth.complete_login("req", " Anna ", "anna's password", "default", OWNER_HASH)
    assert error is None and redirect.startswith("https://claude.ai/cb?code=")
    (params,) = _codes(db)
    assert params[-1] == ANNA and params[2].obj["subject"] == "anna"


def test_another_accounts_password_or_the_owner_env_hash_is_refused(monkeypatch, no_sleep):
    db = _login_db()
    monkeypatch.setattr(oauth, "connect", fake_connect(db))
    # the deployment's OWNER_PASSWORD_HASH only ever opens the deployment's own account
    assert oauth.complete_login("req", "anna", "owner password", "default", OWNER_HASH) == (None, oauth.WRONG)
    assert oauth.complete_login("req", "default", "anna's password", "default", OWNER_HASH) == (None, oauth.WRONG)
    assert oauth.complete_login("req", "nobody", "owner password", "default", OWNER_HASH) == (None, oauth.WRONG)
    assert not _codes(db)
    failures = [p for q, p in db.sql if q.startswith("insert into garmin.oauth_login_failures")]
    assert failures == [("anna",), ("default",), ("nobody",)]


def test_blank_account_is_the_deployments_own_with_the_env_fallback(monkeypatch, no_sleep):
    db = _login_db()
    monkeypatch.setattr(oauth, "connect", fake_connect(db))
    redirect, error = oauth.complete_login("req", "", "owner password", "default", OWNER_HASH)
    assert error is None and _codes(db)[0][-1] == ACCT
    db2 = _login_db()
    monkeypatch.setattr(oauth, "connect", fake_connect(db2))
    assert oauth.complete_login("req", "", "owner password", "default", "") == (None, oauth.WRONG)  # no hash at all


@pytest.mark.parametrize("failures, failures_all", [(10, 10), (0, 50)])
def test_sign_in_is_rate_limited_per_account_and_overall(monkeypatch, no_sleep, failures, failures_all):
    db = _login_db(failures, failures_all)
    monkeypatch.setattr(oauth, "connect", fake_connect(db))
    _, error = oauth.complete_login("req", "anna", "anna's password", "default", OWNER_HASH)
    assert "Too many" in error and not _codes(db)


def test_login_page_asks_for_the_account():
    page = oauth.login_page("r", "Claude", "Wrong account or password.", account='an"na')
    assert 'name="account"' in page and 'value="an&quot;na"' in page and 'name="password"' in page


def test_access_token_subject_is_the_accounts_label(monkeypatch):
    from datetime import UTC, datetime, timedelta

    row = {"client_id": "cid", "scopes": [], "resource": None, "label": "anna",
           "expires_at": datetime.now(UTC) + timedelta(hours=1)}
    db = FakeConn({"from garmin.oauth_tokens t join garmin.accounts": row})
    monkeypatch.setattr(oauth, "connect", fake_connect(db))
    token = anyio.run(oauth.DbOAuthProvider("https://x").load_access_token, "tok")
    assert token.subject == "anna"
    assert "join garmin.accounts a on a.id = t.account_id" in db.sql[0][0]  # no account, no token


def test_tokens_are_issued_for_an_account_only():
    with pytest.raises(oauth.TokenError):
        oauth._issue(FakeConn(), "cid", [], None, None)
    db = FakeConn()
    oauth._issue(db, "cid", ["s"], None, ANNA)
    inserts = [p for q, p in db.sql if q.startswith("insert into garmin.oauth_tokens")]
    assert len(inserts) == 2 and all(p[-1] == ANNA for p in inserts)


# ---------------------------------------------------------------- tick endpoint


def test_tick_endpoint_takes_an_account(monkeypatch):
    from gds import app as app_module

    ticks = []
    monkeypatch.setattr(app_module.engine, "run_tick", lambda trigger, label: ticks.append((trigger, label)) or {})
    c = TestClient(app_module.app)
    h = {"X-GDS-Secret": "tick-secret"}
    assert c.post("/api/tick", json={"source": "pg_cron", "account": "anna"}, headers=h).status_code == 200
    assert c.post("/api/tick", json={"source": "pg_cron"}, headers=h).status_code == 200
    assert c.post("/api/tick", json={"account": "x; drop"}, headers=h).status_code == 400
    assert ticks == [("pg_cron", "anna"), ("pg_cron", "default")]
    assert c.post("/api/accounts").status_code == 401


# ---------------------------------------------------------------- alerts and Strava apps


def test_alert_recipients(monkeypatch):
    monkeypatch.setattr(alerts, "settings", lambda: type("S", (), {"alert_email": "ops@example.com"})())
    assert alerts.recipients(None) == ["ops@example.com"]
    assert alerts.recipients("Anna@Example.com ") == ["ops@example.com", "anna@example.com"]
    assert alerts.recipients("OPS@example.com") == ["ops@example.com"]


def test_raise_alert_names_the_account_and_copies_its_email(monkeypatch):
    sent = []
    monkeypatch.setattr(alerts, "send_email", lambda subject, text, idempotency_key, account_email:
                        sent.append((subject, account_email)) or "id1")
    db = FakeConn({"from garmin.accounts where id": {"label": "anna", "alert_email": "anna@example.com"}})
    alerts.raise_alert(db, ANNA, "needs_reauth", "msg")
    assert sent == [("[garmin-datastore] needs_reauth (anna)", "anna@example.com")]


def test_strava_app_prefers_the_accounts_own(monkeypatch):
    secret_ct, nonce = strava.crypto.encrypt("anna-secret", strava.settings().token_enc_key, strava._APP_AAD)
    db = FakeConn({"from garmin.strava_apps": {"client_id": "999", "ciphertext": secret_ct, "nonce": nonce}})
    assert strava.app_credentials(db, ANNA) == ("999", "anna-secret")
    monkeypatch.setattr(strava, "configured", lambda: False)
    assert strava.app_credentials(FakeConn(), ANNA) is None
    monkeypatch.setattr(strava, "configured", lambda: True)
    monkeypatch.setattr(strava, "settings", lambda: type("S", (), {"strava_client_id": "1",
                                                                     "strava_client_secret": "env"})())
    assert strava.app_credentials(FakeConn(), ANNA) == ("1", "env")
