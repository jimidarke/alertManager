"""
Tests for src/gateway/api/feed.py: `GET /api/alerts` and
`GET /api/alerts/status`.

Uses the real create_app() with Postgres/MQTT mocked, like
tests/test_gateway_dashboard_routes.py. The mocked tests pin the SQL scoping
and the HTTP contract. The tests at the bottom run the real queries and need
a disposable database: set AM_TEST_DSN, otherwise they skip.
"""

import base64
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import psycopg2
import pytest
from psycopg2 import pool as psycopg2_pool

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from gateway import create_app  # noqa: E402
from gateway.api import feed  # noqa: E402
from gateway.config import GatewayConfig  # noqa: E402
from userstore import PrincipalData  # noqa: E402

NOW = 1_796_652_131
UNTIL = NOW - feed.SETTLE_SECONDS
READ = frozenset({"logs:read"})
NOT_NULL = "client IS NOT NULL AND client != ''"


class FakeUserStore:
    def __init__(self):
        self.users = {}
        self.registry = []
        self.registry_error = None
        self.list_clients_calls = 0

    def add(self, username, scopes=None, roles=frozenset()):
        self.users[username] = PrincipalData(
            user_id=len(self.users) + 1,
            username=username,
            status="active",
            default_client=None,
            must_change_password=False,
            roles=roles,
            scopes=scopes or {},
        )

    def get_principal(self, username):
        return self.users.get(username)

    def verify_login(self, username, password, *, source_ip=None):
        return self.users.get(username) if password == "pw" else None

    def verify_token(self, token):
        return self.users.get(token.removeprefix("amt_"))

    def list_clients(self, *, active_only=False):
        assert active_only
        self.list_clients_calls += 1
        if self.registry_error:
            raise self.registry_error
        return [{"name": name} for name in self.registry]


class FakeCursor:
    def __init__(self, fetchone=(), fetchall=(), error=None):
        self.fetchone_results = list(fetchone)
        self.fetchall_results = list(fetchall)
        self.error = error
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        if self.error:
            raise self.error

    def fetchone(self):
        return self.fetchone_results.pop(0)

    def fetchall(self):
        return self.fetchall_results.pop(0)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakePool:
    def __init__(self, cursor):
        self._cursor = cursor

    def getconn(self):
        return self

    def putconn(self, conn):
        pass

    def cursor(self, cursor_factory=None):
        return self._cursor

    def rollback(self):
        pass


@pytest.fixture
def app(monkeypatch, mocker):
    monkeypatch.setenv("GATEWAY_SECRET_KEY", "f" * 32)
    monkeypatch.setenv("POSTGRES_HOST", "test-postgres")
    monkeypatch.setenv("MQTT_BROKER", "test-broker")
    mocker.patch("gateway.db.psycopg2_pool.ThreadedConnectionPool", return_value=mocker.MagicMock())
    mocker.patch("gateway.db.UserStore.from_env", return_value=mocker.MagicMock())
    mocker.patch("gateway.mqtt.MqttPublisher.connect_mqtt", return_value=True)
    flask_app = create_app(GatewayConfig.from_env())
    flask_app.config["TESTING"] = True
    return flask_app


@pytest.fixture
def store(app):
    fake = FakeUserStore()
    fake.add("reader", {"home": READ})
    fake.add("multi", {"zeta": READ, "acme-co": READ})
    fake.add("everyone", {"*": READ})
    fake.add("admin", {"*": frozenset({"*"})}, roles=frozenset({"master_admin"}))
    fake.add("clientless", {"": READ})
    fake.add("mixed", {"": READ, "home": READ})
    fake.add("writer", {"home": frozenset({"alerts:write"})})
    app.extensions["user_store"] = fake
    return fake


@pytest.fixture
def client(app, store):
    return app.test_client()


def bearer(username):
    return {"Authorization": f"Bearer amt_{username}"}


def basic(username, password="pw"):
    return {"Authorization": "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()}


def install(app, *, boundary=None, rows=(), counts=None, error=None):
    """Queue results in query order: clock, then (feed) boundary + rows or (status) counts."""
    ones = [{"now": NOW}, None if boundary is None else {"second": boundary}]
    cursor = FakeCursor(ones, [list(counts if counts is not None else rows)], error)
    app.extensions["db_pool"] = FakePool(cursor)
    return cursor


def row(id_=1, received=NOW - 60, **overrides):
    base = {
        "id": id_,
        "timestamp": datetime.fromtimestamp(received - 5, timezone.utc),
        "created_at": datetime.fromtimestamp(received, timezone.utc),
        "level": "critical",
        "category": "system",
        "title": "Disk almost full",
        "message": "/var is at 96%",
        "source": "nserver",
        "client": "home",
        "metadata": {"mount": "/var"},
        "ingestion_source": "mqtt",
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

BOTH = pytest.mark.parametrize("path", ["/api/alerts", "/api/alerts/status"])


@BOTH
def test_anonymous_gets_json_401(client, path):
    resp = client.get(path)
    assert resp.status_code == 401
    assert resp.get_json()["error"] == "authentication required"


@BOTH
def test_session_cookie_is_not_accepted(client, path):
    with client.session_transaction() as sess:
        sess["uid"], sess["u"] = 1, "reader"
    assert client.get(path).status_code == 401


@BOTH
@pytest.mark.parametrize("headers", [basic("reader"), bearer("reader")])
def test_basic_and_bearer_are_accepted(app, client, path, headers):
    install(app, counts=[])
    resp = client.get(path, headers=headers)
    assert resp.status_code == 200
    assert resp.headers["Cache-Control"] == "no-store"


@BOTH
@pytest.mark.parametrize("username", ["writer", "clientless"])
def test_no_readable_client_is_403_not_an_empty_feed(app, client, path, username):
    cursor = install(app)
    resp = client.get(path, headers=bearer(username))
    assert resp.status_code == 403
    assert "logs:read" in resp.get_json()["message"]
    assert cursor.executed == []


# ---------------------------------------------------------------------------
# Scoping: asserted on every query that reads alerts
# ---------------------------------------------------------------------------

@BOTH
@pytest.mark.parametrize(
    "username, has_any, has_not_null, clients",
    [
        ("admin", False, False, None),
        ("everyone", False, True, None),
        ("reader", True, True, ["home"]),
        ("multi", True, True, ["acme-co", "zeta"]),
        ("mixed", True, True, ["", "home"]),
    ],
)
def test_scope_is_applied_to_every_query(app, client, path, username, has_any, has_not_null, clients):
    cursor = install(app, counts=[])
    assert client.get(f"{path}?since=0" if path == "/api/alerts" else path, headers=bearer(username)).status_code == 200
    alert_queries = [(sql, params) for sql, params in cursor.executed if "FROM alerts" in sql]
    assert len(alert_queries) == (2 if path == "/api/alerts" else 1)
    for sql, params in alert_queries:
        assert ("client = ANY(%s)" in sql) is has_any
        assert (NOT_NULL in sql) is has_not_null
        if clients is not None:
            assert clients in params


def test_client_filter_narrows_and_never_replaces_the_scope(app, client):
    cursor = install(app)
    assert client.get("/api/alerts?since=0&client=zeta", headers=bearer("multi")).status_code == 200
    for sql, params in cursor.executed[1:]:
        assert "client = ANY(%s)" in sql and "client = %s" in sql
        assert ["acme-co", "zeta"] in params and "zeta" in params


def test_client_outside_scope_is_403_listing_allowed_clients(app, client):
    cursor = install(app)
    resp = client.get("/api/alerts?since=0&client=other", headers=bearer("multi"))
    assert resp.status_code == 403
    assert "acme-co, zeta" in resp.get_json()["message"]
    assert cursor.executed == []


# ---------------------------------------------------------------------------
# Cursor
# ---------------------------------------------------------------------------

def test_no_since_starts_from_now_without_reading_alerts(app, client):
    cursor = install(app)
    body = client.get("/api/alerts", headers=bearer("reader")).get_json()
    assert body == {"status": "ok", "timestamp": NOW, "alerts": [], "next_cursor": UNTIL, "has_more": False}
    assert len(cursor.executed) == 1


def test_short_page_advances_to_until(app, client):
    cursor = install(app, rows=[row()])
    body = client.get(f"/api/alerts?since={NOW - 3600}", headers=bearer("reader")).get_json()
    assert (body["next_cursor"], body["has_more"]) == (UNTIL, False)
    assert cursor.executed[2][1][:2] == [NOW - 3600, UNTIL]


def test_empty_filtered_page_still_advances(app, client):
    install(app)
    body = client.get("/api/alerts?since=0&levels=critical", headers=bearer("reader")).get_json()
    assert (body["alerts"], body["next_cursor"]) == ([], UNTIL)


def test_full_page_ends_on_a_whole_second(app, client):
    boundary = NOW - 600
    cursor = install(app, boundary=boundary, rows=[row(i, boundary) for i in range(1, 5)])
    body = client.get("/api/alerts?since=0&limit=2", headers=bearer("reader")).get_json()
    assert len(body["alerts"]) == 4  # the burst is returned whole, over `limit`
    assert (body["next_cursor"], body["has_more"]) == (boundary + 1, True)
    assert cursor.executed[1][1][-1] == 1  # OFFSET limit - 1
    assert cursor.executed[2][1][:2] == [0, boundary + 1]


def test_full_page_in_the_last_settled_second_has_no_more(app, client):
    install(app, boundary=UNTIL - 1, rows=[row()])
    body = client.get("/api/alerts?since=0&limit=1", headers=bearer("reader")).get_json()
    assert (body["next_cursor"], body["has_more"]) == (UNTIL, False)


@pytest.mark.parametrize("since", [UNTIL, UNTIL + 1, NOW])
def test_since_inside_settling_window_returns_same_cursor(app, client, since):
    cursor = install(app)
    body = client.get(f"/api/alerts?since={since}", headers=bearer("reader")).get_json()
    assert (body["alerts"], body["next_cursor"], body["has_more"]) == ([], since, False)
    assert len(cursor.executed) == 1


@pytest.mark.parametrize("since", [NOW + 1, NOW * 1000])
def test_future_or_millisecond_since_is_400(app, client, since):
    install(app)
    resp = client.get(f"/api/alerts?since={since}", headers=bearer("reader"))
    assert resp.status_code == 400
    assert "seconds" in resp.get_json()["message"]


def test_paging_uses_created_at_never_the_sender_timestamp(app, client):
    cursor = install(app)
    client.get("/api/alerts?since=0", headers=bearer("reader"))
    for sql, _ in cursor.executed[1:]:
        where = sql.split("WHERE", 1)[1].replace("to_timestamp", "")
        assert "created_at >=" in where and "created_at <" in where and "ORDER BY created_at" in where
        assert "timestamp" not in where


# ---------------------------------------------------------------------------
# Filters, validation, shape, DB failure
# ---------------------------------------------------------------------------

def test_filters_are_bound_parameters_on_both_queries(app, client):
    cursor = install(app)
    source = "x' OR 1=1 --"
    resp = client.get(
        "/api/alerts",
        query_string={"since": 0, "levels": "Warning, critical", "categories": "system,network", "source": source},
        headers=bearer("reader"),
    )
    assert resp.status_code == 200
    for sql, params in cursor.executed[1:]:
        assert "level = ANY(%s)" in sql and "category = ANY(%s)" in sql and "source = %s" in sql
        assert source not in sql
        assert ["critical", "warning"] in params and ["system", "network"] in params and source in params


@pytest.mark.parametrize(
    "query, expected",
    [
        ("level=critical", "levels"),  # typo'd name lists the valid ones
        ("levels=fatal", "critical"),
        ("levels=", "levels"),
        ("levels=,", "levels"),
        ("levels=critical&levels=warning", "levels"),
        ("categories=nope", "security"),
        ("client=", "client"),
        ("source=", "source"),
        ("source=a%00b", "source"),
        ("since=yesterday", "since"),
        ("since=-1", "since"),
        ("since=1.5", "since"),
        ("since=%C2%B2", "since"),  # superscript two: str.isdigit() but not int()
        ("since=" + "9" * 5000, "since"),
        ("limit=0", "limit"),
        ("limit=501", "limit"),
        ("limit=x", "limit"),
    ],
)
def test_bad_input_is_400_naming_the_problem(app, client, query, expected):
    cursor = install(app)
    resp = client.get(f"/api/alerts?{query}", headers=bearer("reader"))
    assert resp.status_code == 400
    assert expected in resp.get_json()["message"]
    assert cursor.executed == []


def test_alert_shape(app, client):
    install(app, rows=[row(7, NOW - 60)])
    body = client.get("/api/alerts?since=0", headers=bearer("reader")).get_json()
    assert body["alerts"] == [
        {
            "id": 7,
            "received_at": NOW - 60,
            "timestamp": NOW - 65,
            "level": "critical",
            "category": "system",
            "title": "Disk almost full",
            "message": "/var is at 96%",
            "source": "nserver",
            "client": "home",
            "metadata": {"mount": "/var"},
            "ingestion_source": "mqtt",
        }
    ]


@BOTH
def test_database_failure_is_503(app, client, path):
    install(app, error=psycopg2.OperationalError("secret-host down"))
    resp = client.get(path, headers=bearer("reader"))
    assert resp.status_code == 503
    assert resp.get_json()["error"] == "database unavailable"
    assert "secret-host" not in resp.get_data(as_text=True)


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------

def count(client="home", source="nserver", level="warning", n=1, last=NOW - 60):
    return {
        "client": client,
        "source": source,
        "level": level,
        "count": n,
        "last_seen": datetime.fromtimestamp(last, timezone.utc),
    }


ZERO = {"critical": 0, "warning": 0, "notice": 0, "info": 0, "debug": 0}


def test_status_describes_the_feed(app, client, store):
    cursor = install(
        app,
        counts=[count(n=4), count(level="critical", last=NOW - 30), count(source="mserver", level="info", n=12)],
    )
    body = client.get("/api/alerts/status", headers=bearer("reader")).get_json()
    assert (body["timestamp"], body["cursor"]) == (NOW, UNTIL)
    assert body["account"] == {"username": "reader", "scope": ["home"]}
    assert body["clients"] == [
        {
            "client": "home",
            "last_seen": NOW - 30,
            "counts": {**ZERO, "critical": 1, "warning": 4, "info": 12},
            "sources": ["mserver", "nserver"],
        }
    ]
    assert body["filters"]["levels"] == list(ZERO)
    assert len(body["filters"]["categories"]) == 11
    assert body["filters"]["limit"] == {"default": 100, "max": 500}
    assert body["usage"]["docs"] == "/docs/ALERT_FEED.md"
    assert "created_at >=" in cursor.executed[1][0]


def test_status_zero_fills_quiet_scoped_clients_without_the_registry(app, client, store):
    store.registry = ["someone-else"]
    install(app, counts=[count("zeta")])
    body = client.get("/api/alerts/status", headers=bearer("multi")).get_json()
    assert [c["client"] for c in body["clients"]] == ["acme-co", "zeta"]
    assert body["clients"][0] == {"client": "acme-co", "last_seen": None, "counts": ZERO, "sources": []}
    assert store.list_clients_calls == 0


def test_status_never_lists_the_clientless_scope_for_non_admin(app, client):
    install(app, counts=[])
    body = client.get("/api/alerts/status", headers=bearer("mixed")).get_json()
    assert body["account"]["scope"] == ["home"]
    assert [c["client"] for c in body["clients"]] == ["home"]


@pytest.mark.parametrize("username", ["everyone", "admin"])
def test_status_lists_registry_for_all_client_accounts(app, client, store, username):
    store.registry = ["acme-co", "home"]
    install(app, counts=[count("home")])
    body = client.get("/api/alerts/status", headers=bearer(username)).get_json()
    assert body["account"]["scope"] == "all"
    assert [c["client"] for c in body["clients"]] == ["acme-co", "home"]


def test_status_registry_failure_is_503(app, client, store):
    store.registry_error = psycopg2.OperationalError("down")
    install(app, counts=[])
    assert client.get("/api/alerts/status", headers=bearer("everyone")).status_code == 503


# ---------------------------------------------------------------------------
# Real SQL (AM_TEST_DSN only). Everything lives in a throwaway schema.
# ---------------------------------------------------------------------------

@pytest.fixture
def live(app):
    dsn = os.environ.get("AM_TEST_DSN")
    if not dsn:
        pytest.skip("AM_TEST_DSN not set")
    root = Path(__file__).resolve().parent.parent
    schema = f"feed_test_{os.getpid()}"
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    cur = admin.cursor()
    cur.execute(f"CREATE SCHEMA {schema}")
    try:
        cur.execute(f"SET search_path TO {schema}")
        table_sql = (root / "sql/init/01-schema.sql").read_text().split("-- Create indexes on main table")[0]
        cur.execute(table_sql[table_sql.index("CREATE TABLE IF NOT EXISTS alerts") :])
        cur.execute("CREATE TABLE alerts_a PARTITION OF alerts FOR VALUES FROM ('2020-01-01') TO ('2025-01-01')")
        cur.execute("CREATE TABLE alerts_b PARTITION OF alerts DEFAULT")
        cur.execute((root / "sql/migrations/0005_alert_feed_index.sql").read_text())
        pool = psycopg2_pool.ThreadedConnectionPool(1, 2, dsn, options=f"-c search_path={schema}")
        app.extensions["db_pool"] = pool
        yield cur
        pool.closeall()
    finally:
        cur.execute(f"DROP SCHEMA {schema} CASCADE")
        admin.close()


def insert(cur, age, client="home", level="info", sent="2024-06-01"):
    """Store a row `age` seconds ago; `sent` (the sender's clock) is deliberately unrelated."""
    cur.execute(
        "INSERT INTO alerts (timestamp, level, category, title, message, source, client, created_at, ingestion_source)"
        " VALUES (%s, %s, 'system', 't', 'm', 's', %s, date_trunc('second', now()) - %s * interval '1 second'"
        " + random() * interval '0.9 second', 'mqtt') RETURNING id",
        (sent, level, client, age),
    )
    return cur.fetchone()[0]


def drain(client, username, since, **params):
    ids, pages = [], 0
    while True:
        query = {"since": since, **params}
        body = client.get("/api/alerts", query_string=query, headers=bearer(username)).get_json()
        ids += [a["id"] for a in body["alerts"]]
        assert body["next_cursor"] >= since
        since, pages = body["next_cursor"], pages + 1
        if not body["has_more"]:
            return ids, since, pages


@pytest.mark.parametrize("limit", [1, 2, 3, 7, 500])
def test_live_paging_returns_each_alert_exactly_once(client, live, limit):
    expected = {
        insert(live, age, sent=sent)
        for age in (900, 900, 900, 899, 500, 500, 60, 59, 58, 58)
        for sent in ("2024-06-01", "2026-06-01")
    }
    insert(live, 500, client="other")
    ids, _, _ = drain(client, "reader", 0, limit=limit)
    assert len(ids) == len(expected) and set(ids) == expected


def test_live_resume_filters_and_settling(client, live):
    insert(live, 100)
    wanted = insert(live, 90, level="critical")
    fresh = insert(live, 0, level="critical")
    ids, cursor, _ = drain(client, "reader", 0, levels="critical")
    assert ids == [wanted] and fresh not in ids
    live.execute("UPDATE alerts SET created_at = to_timestamp(%s) WHERE id = %s", (cursor, fresh))
    live.execute("SELECT pg_sleep(1.5)")
    assert drain(client, "reader", cursor, levels="critical")[0] == [fresh]


def test_live_clientless_rows_only_reach_master_admin(client, live):
    hidden = {insert(live, 100, client=None), insert(live, 100, client="")}
    named = insert(live, 100)
    assert set(drain(client, "admin", 0)[0]) == hidden | {named}
    for username in ("everyone", "mixed", "reader"):
        assert drain(client, username, 0)[0] == [named]


def test_live_status(client, live):
    insert(live, 100, level="critical")
    insert(live, 8 * 86400)
    body = client.get("/api/alerts/status", headers=bearer("reader")).get_json()
    assert body["clients"][0]["counts"] == {**ZERO, "critical": 1}
