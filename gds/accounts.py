"""Which Garmin account a request works on, and that account's database login (design §26).

One deployment serves several accounts. The connector's OAuth token names the account
(`AccessToken.subject` = its label); every MCP tool runs inside `use(label)`, so the code
below it reads `current_label()`. The CLI, the tick endpoint and the legacy secret-path
connector have no token and use an explicit label or `GDS_ACCOUNT_LABEL`.

Read tools connect as the account's own reader login (`gds_r_<id prefix>`, a member of
`gds_reader`), whose row-level policies admit only that account's rows. Its password is
derived from TOKEN_ENC_KEY, so nothing new has to be stored or pushed to Vercel.
"""

import base64
import hashlib
import hmac
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

import psycopg
from psycopg import sql

from gds.config import settings

LABEL_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
READER_STATEMENT_TIMEOUT = "5s"

_label: ContextVar[str | None] = ContextVar("gds_account_label", default=None)
_ids: dict[str, uuid.UUID] = {}


def valid_label(label: str) -> str:
    label = (label or "").strip().lower()
    if not LABEL_RE.match(label):
        raise ValueError(f"Account labels are 1-40 characters: a-z first, then a-z, 0-9 or _ (got {label!r}).")
    return label


def current_label() -> str:
    """The account of the current MCP call, else this deployment's own account."""
    return _label.get() or settings().account_label


@contextmanager
def use(label: str) -> Iterator[None]:
    token = _label.set(label)
    try:
        yield
    finally:
        _label.reset(token)


def label_from_token() -> str:
    """The account the connector's OAuth token was issued for. Fails closed: no token, no account."""
    from mcp.server.auth.middleware.auth_context import get_access_token

    from gds.tools import ToolError

    token = get_access_token()
    if token is None or not token.subject:
        raise ToolError("This connection isn't signed in to a Garmin account. Reconnect the connector.")
    return token.subject


def account_id(label: str | None = None) -> uuid.UUID:
    """The id of an account by label (cached per process: ids never change)."""
    from gds.db import connect
    from gds.tools import ToolError

    label = label or current_label()
    if label not in _ids:
        with connect() as conn:
            row = conn.execute("select id from garmin.accounts where label = %s", (label,)).fetchone()
        if not row:
            raise ToolError(f"No Garmin account '{label}' in this datastore.")
        _ids[label] = row["id"]
    return _ids[label]


# ---------------------------------------------------------------- reader logins


def reader_role(acct: uuid.UUID) -> str:
    """Opaque role name (pg_roles is visible to every login, so it carries no label)."""
    return f"gds_r_{acct.hex[:12]}"


def reader_password(role: str, key: str | None = None) -> str:
    key = key or settings().token_enc_key
    digest = hmac.new(key.encode(), f"gds reader login v1|{role}".encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def reader_url(role: str, base_url: str | None = None, key: str | None = None) -> str:
    """`base_url` (the app's own login) with the user swapped for the reader login."""
    from gds.ops import worker_url

    return worker_url(base_url or settings().database_url, reader_password(role, key), role)


@contextmanager
def reader_connection(label: str | None = None) -> Iterator[psycopg.Connection]:
    """A read-only transaction as the account's reader login."""
    from gds.db import connect

    role = reader_role(account_id(label))
    with connect(reader_url(role)) as conn:
        conn.execute("set transaction read only")
        conn.execute(f"set local statement_timeout = '{READER_STATEMENT_TIMEOUT}'")
        yield conn


def ensure_reader(conn: psycopg.Connection, acct: uuid.UUID, key: str | None = None) -> str:
    """Create or refresh an account's reader login. Needs the admin connection (CREATEROLE and
    ADMIN on gds_reader), so it runs from the CLI: `gds account readers`, `gds auth`, `gds setup`."""
    from gds.ops import scram_verifier

    role = reader_role(acct)
    verifier = sql.Literal(scram_verifier(reader_password(role, key)))  # never the plaintext
    ident = sql.Identifier(role)
    exists = conn.execute("select 1 from pg_roles where rolname = %s", (role,)).fetchone()
    verb = "alter" if exists else "create"
    # NOINHERIT by default; only the gds_reader grant below is inherited (its SELECT grants + policies).
    conn.execute(sql.SQL(verb + " role {} with login noinherit connection limit 20 password {}")
                 .format(ident, verifier))
    conn.execute(sql.SQL("grant gds_reader to {} with inherit true").format(ident))
    conn.execute(sql.SQL("alter role {} set statement_timeout = {}")
                 .format(ident, sql.Literal(READER_STATEMENT_TIMEOUT)))
    conn.execute(sql.SQL("alter role {} set default_transaction_read_only = on").format(ident))
    conn.execute("update garmin.accounts set reader_role = %s where id = %s", (role, acct))
    return role
