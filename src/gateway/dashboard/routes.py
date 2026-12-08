"""
Alert Manager - gateway.dashboard.routes

`dashboard_bp`: `GET /dashboard` (renders `templates/dashboard.html`, built
in Task 25 atop Task 24's `layout.html`), `GET /api/dashboard/summary`
(Task 22, docs/OVERHAUL_PLAN.md section 4.6), `GET /api/dashboard/groups`
(the client -> source grouped view; replaced the flat critical-only
`/api/dashboard/critical` table).

--------------------------------------------------------------------------
1. Auth decorator decision: `require_auth(methods=SESSION_ONLY)`, NOT
   `require_permission`
--------------------------------------------------------------------------
Every other permission-gated route built so far (`POST /alert` in Task 20,
`gateway/logs/files.py`'s `file/{client}/**` tier in Task 21) checks
authorization against exactly ONE client, resolved from the route/body via
`require_permission(permission, get_client=...)`. Both endpoints in this
blueprint are structurally different: they are inherently multi-client --
"give me the alert counts/critical alerts across every client I'm allowed
to see", not "am I allowed to act on client X". There is no single
`client` string to hand `require_permission`/`has_permission()`; the
*authorization itself* is expressed as a SQL WHERE-clause scope, not a
single boolean gate in front of the whole route.

So: `require_auth(methods=SESSION_ONLY)` (authentication only -- any
active session-authenticated principal may reach the view body) plus a
direct call to `principal.visible_clients(DASHBOARD_PERMISSION)` inside
each view, used to build the query's scope predicate (`_scope_clause`
below). This means a session-authenticated user holding ZERO `logs:read`
scopes for any client is not rejected with a 403 -- they simply get back
an all-zero summary / an empty group list (`visible_clients()` returns
an empty frozenset, `_scope_clause` turns that into `client = ANY(%s)`
with an empty array, which matches no rows in Postgres). This is
deliberate, not an oversight: the "authorization decision" for this
blueprint IS the scoping predicate, enforced identically for every
principal via the exact same code path (there is no separate all-or-
nothing gate to get wrong or forget) -- an empty result set is exactly as
safe as a 403 here, and considerably simpler than threading a synthetic
"any client at all" check through `require_permission` the way
`gateway/logs/files.py`'s own module docstring describes rejecting for
its `ops/**`/flat-file tiers (see `gateway/principal.py`'s "route-based
vs. body-based client resolution" section, and that file's note on why it
also bypassed `require_permission`, for the same class of problem: a
built-for-one-client-per-request decorator doesn't fit a request that is
inherently about a SET of clients).

`SESSION_ONLY` already exists exactly as needed (`gateway/principal.py`'s
per-blueprint auth policy table lists `dashboard` as one of its two
designed consumers, alongside `admin`/Task 23) -- no change to
`gateway/principal.py` was needed for this task. `/api/dashboard/*`
requests get the correct 401-not-redirect treatment for anonymous JSON
callers "for free", via `principal.py`'s existing path-based
`_prefers_json()` check (any `/api/*` path never gets the HTML-redirect
treatment) -- see that module's own docstring. `/dashboard` (not under
`/api/`) DOES redirect an anonymous browser request to `/login`, which is
the desired page-auth UX.

--------------------------------------------------------------------------
2. `_scope_clause`: THE security-critical predicate, and the NULL/''
   exclusion analysis
--------------------------------------------------------------------------
Moved to `gateway/alert_query.py`, which the alert feed
(`gateway/api/feed.py`) shares. Every query below must route client scoping
through `_scope_clause`, and no route here reads a request-supplied client.


--------------------------------------------------------------------------
3. Window enum, `/groups` level filter, and DB-pool-down 503 shape
--------------------------------------------------------------------------
`window` is validated against the exact 8-value enum the brief specifies
(`_WINDOW_SECONDS`); anything else, including a missing/malformed value
that doesn't match a key, is a 400 (`window` itself missing entirely
defaults to `"24h"` -- a friendly default, not a 400, matching this
codebase's general convention of defaulting optional query params rather
than demanding every one be spelled out, e.g. `logs/routes.py`'s
`position`/`lines` defaults).

`/api/dashboard/groups`'s `levels` is a comma-separated subset of the five
canonical levels (trimmed, lowercased, deduped, returned in canonical
order); an unknown level is a 400. A missing `levels` defaults to
`critical` (the page's default selection); an EMPTY `levels=` is valid and
means "group headers/counts only" -- the per-group rows query is skipped
entirely. The per-group row cap (`PER_GROUP_LIMIT`, 30) is a server
constant, not a request parameter: there is no pagination on this
endpoint -- deep history is the log viewer's job. The counts query is
deliberately NOT level-filtered, so every group header shows its full
per-level picture regardless of which levels are selected.

DB pool down: `gateway.db.pooled_cursor()` (hoisted there in the final
whole-branch cleanup pass -- this module originally carried its own copy,
named `_pooled_cursor`, which was the most complete of several
near-identical implementations that had accumulated across blueprints; see
that module's docstring) wraps `pool.getconn()` AND the query
execution/fetch in one exception boundary, normalizing ANY failure there
(pool exhaustion, connection refused, a query erroring out mid-flight) to
`gateway.db.DBUnavailable`, which every route below turns into the SAME
503 shape: `{"status": "error", "error": "database unavailable", "message":
"...", "detail": str(exc)}`. `error` is a fixed, machine-checkable string
Task 25's frontend can key its warning-banner logic off; `detail` is
included because these routes are already session-authenticated (unlike
`gateway/api/routes.py`'s unauthenticated `/health`, which sets the same
precedent of including `str(exc)` in its DB-status detail field even
without auth) -- there's no meaningfully more sensitive audience to
protect it from. `GET /dashboard` uses the SAME probe pattern (a cheap
`SELECT 1` via the same shared `pooled_cursor()`, matching
`gateway/api/routes.py`'s `_check_db_health`) to decide whether to render
`dashboard.html` (Task 25) with a 200 or a warning-banner paragraph with a
503.
"""

import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from flask import Blueprint, Response, current_app, g, jsonify, render_template, request

from gateway.alert_query import LEVELS as _LEVELS
from gateway.alert_query import scope_clause as _scope_clause
from gateway.alert_query import scope_repr as _scope_repr
from gateway.alert_query import serialize_alert_row as _serialize_alert_row
from gateway.alert_query import to_epoch as _to_epoch
from gateway.db import DBUnavailable, iso_now, pooled_cursor
from gateway.principal import SESSION_ONLY, require_auth
from userstore import ALL_CLIENTS  # noqa: F401 -- the scoping tests read it from this module

logger = logging.getLogger("gateway.dashboard")

dashboard_bp = Blueprint("dashboard", __name__)

# The one permission this whole blueprint scopes against -- matches the
# brief's own worked example (`principal.visible_clients('logs:read')`):
# the dashboard is a read-only view over the same alert data the log
# viewer (Task 21) already gates behind `logs:read`, so it reuses that
# permission rather than inventing a new one.
DASHBOARD_PERMISSION = "logs:read"

# Exact window enum -> seconds, per the brief. "all" is a 90-day cap
# (7,776,000s), not literally unbounded -- matching CLAUDE.md's "no
# failsafes, but also no unbounded full-table scans" spirit and the
# brief's explicit value.
_WINDOW_SECONDS: Dict[str, int] = {
    "1h": 3600,
    "6h": 21600,
    "12h": 43200,
    "24h": 86400,
    "7d": 604800,
    "14d": 1209600,
    "30d": 2592000,
    "all": 7776000,
}
DEFAULT_WINDOW = "24h"

# Latest-N alerts returned per (client, source) group by /api/dashboard/groups.
PER_GROUP_LIMIT = 30
DEFAULT_LEVELS = "critical,warning,notice"


def _db_pool():
    return current_app.extensions["db_pool"]


# ---------------------------------------------------------------------------
# DB access: one exception boundary, normalized to gateway.db.DBUnavailable.
# See module docstring section 3. The pooled-cursor plumbing itself
# (`pooled_cursor`/`DBUnavailable`) lives in gateway/db.py, shared with
# `api/routes.py` and `admin/routes.py` -- this module used to carry its
# own copy (`_pooled_cursor`/`DashboardDBUnavailable`), hoisted out in the
# final whole-branch cleanup pass.
# ---------------------------------------------------------------------------

def _db_unavailable_response(exc: Exception) -> Tuple[Response, int]:
    logger.error("Dashboard DB query failed: %s", exc)
    return (
        jsonify(
            {
                "status": "error",
                "error": "database unavailable",
                "message": "Dashboard data is temporarily unavailable; please try again shortly.",
                "detail": str(exc),
                "timestamp": iso_now(),
            }
        ),
        503,
    )


def _bad_request(message: str) -> Tuple[Response, int]:
    return jsonify({"status": "error", "message": message}), 400


# ---------------------------------------------------------------------------
# SQL construction -- centralized here, and ONLY here. See module docstring
# section 2 for the full NULL/''-exclusion analysis. Every query in this
# blueprint is built by one of the three functions below, all of which
# route client scoping through `_scope_clause`.
# ---------------------------------------------------------------------------

def _summary_query(since: int, visible: Any, is_master_admin: bool) -> Tuple[str, List[Any]]:
    clause, clause_params = _scope_clause(visible, is_master_admin)
    sql = "SELECT level, COUNT(*) AS count FROM alerts WHERE timestamp >= to_timestamp(%s)" + clause + " GROUP BY level"
    return sql, [since] + clause_params


def _group_counts_query(since: int, visible: Any, is_master_admin: bool) -> Tuple[str, List[Any]]:
    """Per-(client, source, level) counts + last-seen over the whole window -- NOT level-filtered (see module docstring section 3)."""
    clause, clause_params = _scope_clause(visible, is_master_admin)
    sql = (
        "SELECT COALESCE(client, '') AS client, source, level, COUNT(*) AS count, MAX(timestamp) AS last_seen "
        "FROM alerts WHERE timestamp >= to_timestamp(%s)" + clause + " GROUP BY 1, 2, 3"
    )
    return sql, [since] + clause_params


def _group_rows_query(
    since: int, visible: Any, is_master_admin: bool, levels: List[str], per_group: int
) -> Tuple[str, List[Any]]:
    """Latest `per_group` alerts per (client, source) among the selected `levels`."""
    clause, clause_params = _scope_clause(visible, is_master_admin)
    sql = (
        "SELECT id, timestamp, level, category, title, message, source, client, metadata, ingestion_source "
        "FROM (SELECT id, timestamp, level, category, title, message, source, client, metadata, ingestion_source, "
        "ROW_NUMBER() OVER (PARTITION BY COALESCE(client, ''), source ORDER BY timestamp DESC, id DESC) AS rn "
        "FROM alerts WHERE timestamp >= to_timestamp(%s) AND level = ANY(%s)" + clause + ") ranked "
        "WHERE rn <= %s ORDER BY timestamp DESC, id DESC"
    )
    return sql, [since, levels] + clause_params + [per_group]


def _sort_key(name: str) -> Tuple[bool, str, str]:
    """Alphabetical, case-insensitive, with the clientless/empty group always last."""
    return (name == "", name.lower(), name)


def _build_group_tree(
    count_rows: List[Dict[str, Any]], alert_rows: List[Dict[str, Any]], levels: List[str]
) -> List[Dict[str, Any]]:
    """
    Assembles `/api/dashboard/groups`'s `clients` list from the two queries'
    rows. Every (client, source) with ANY activity in the window appears,
    with zero-filled per-level `counts`, `last_seen` (epoch), `matched` (the
    count summed over the selected `levels` -- may exceed `len(alerts)`,
    which is capped at PER_GROUP_LIMIT), and its `alerts` (newest first).
    Clients aggregate their sources' counts/matched/last_seen.
    """
    clients: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for row in count_rows:
        level = row["level"]
        if level not in _LEVELS:
            continue  # same silent exclusion as dashboard_summary()
        sources = clients.setdefault(row["client"], {})
        group = sources.setdefault(
            row["source"],
            {"source": row["source"], "counts": {lvl: 0 for lvl in _LEVELS}, "last_seen": 0, "alerts": []},
        )
        group["counts"][level] += row["count"]
        group["last_seen"] = max(group["last_seen"], _to_epoch(row["last_seen"]))

    for row in alert_rows:
        group = clients.get(row["client"] or "", {}).get(row["source"])
        if group is not None:
            group["alerts"].append(_serialize_alert_row(row))

    result = []
    for client_name in sorted(clients, key=_sort_key):
        sources = [clients[client_name][name] for name in sorted(clients[client_name], key=_sort_key)]
        client_counts = {lvl: 0 for lvl in _LEVELS}
        for group in sources:
            group["matched"] = sum(group["counts"][lvl] for lvl in levels)
            for lvl in _LEVELS:
                client_counts[lvl] += group["counts"][lvl]
        result.append(
            {
                "client": client_name,
                "counts": client_counts,
                "last_seen": max(group["last_seen"] for group in sources),
                "matched": sum(group["matched"] for group in sources),
                "sources": sources,
            }
        )
    return result


# ---------------------------------------------------------------------------
# Query-param parsing/validation
# ---------------------------------------------------------------------------

def _parse_window_seconds(raw: str) -> Tuple[Optional[int], Optional[Tuple[Response, int]]]:
    if raw not in _WINDOW_SECONDS:
        return None, _bad_request(f"invalid window {raw!r}; must be one of {sorted(_WINDOW_SECONDS)}")
    return _WINDOW_SECONDS[raw], None


def _parse_levels(raw: str) -> Tuple[Optional[List[str]], Optional[Tuple[Response, int]]]:
    """Comma-separated level subset -> canonical-order list; '' -> []; unknown level -> 400. See module docstring section 3."""
    requested = {part.strip().lower() for part in raw.split(",") if part.strip()}
    unknown = requested - set(_LEVELS)
    if unknown:
        return None, _bad_request(f"invalid levels {sorted(unknown)}; must be a subset of {list(_LEVELS)}")
    return [level for level in _LEVELS if level in requested], None


# ---------------------------------------------------------------------------
# GET /dashboard -- renders templates/dashboard.html (Task 25)
# ---------------------------------------------------------------------------

def _probe_db(pool) -> bool:
    """Cheap `SELECT 1` liveness probe via the shared `pooled_cursor`, mirroring `gateway/api/routes.py`'s `_check_db_health` -- fail-open shape (bool), not raising."""
    try:
        with pooled_cursor(pool) as cur:
            cur.execute("SELECT 1")
        return True
    except DBUnavailable as exc:
        logger.warning("Dashboard page DB probe failed: %s", exc)
        return False


@dashboard_bp.route("/dashboard", methods=["GET"])
@require_auth(methods=SESSION_ONLY)
def view_dashboard():
    """
    Renders `templates/dashboard.html` (Task 25), extending `layout.html`
    (Task 24). Probes the pool up front (the same cheap `SELECT 1` this
    function has always used) purely to decide the initial HTTP status
    code (200 vs. 503) and whether to render a server-side "DB down"
    banner on first paint -- `dashboard.html`'s own JS independently
    fetches `/api/dashboard/summary` and `/api/dashboard/groups` on load
    (and on every subsequent timeframe change / auto-refresh tick) and
    handles a 503 from THOSE calls with its own client-side banner
    (`_db_unavailable_response`'s JSON shape); the two paths are
    independent defense, not a hand-off -- a DB that comes back up between
    this probe and the page's first fetch() self-heals via the client-side
    path with no extra plumbing here.
    """
    db_ok = _probe_db(_db_pool())
    html = render_template("dashboard.html", db_ok=db_ok)
    return html, (200 if db_ok else 503)


# ---------------------------------------------------------------------------
# GET /api/dashboard/summary
# ---------------------------------------------------------------------------

@dashboard_bp.route("/api/dashboard/summary", methods=["GET"])
@require_auth(methods=SESSION_ONLY)
def dashboard_summary():
    """`{counts: {critical..debug}, total, since, scope, generated_at}`. See module docstring sections 1-3."""
    window = request.args.get("window", DEFAULT_WINDOW)
    seconds, error = _parse_window_seconds(window)
    if error is not None:
        return error

    now = int(time.time())
    since = now - seconds
    visible = g.principal.visible_clients(DASHBOARD_PERMISSION)
    is_master_admin = g.principal.is_master_admin()

    sql, params = _summary_query(since, visible, is_master_admin)
    try:
        with pooled_cursor(_db_pool()) as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
    except DBUnavailable as exc:
        return _db_unavailable_response(exc)

    counts = {level: 0 for level in _LEVELS}
    for row in rows:
        level = row["level"]
        if level in counts:
            counts[level] = row["count"]
        # else: a level outside the canonical five somehow made it into the
        # table (shouldn't happen given chk_level) -- silently excluded
        # from `counts`, but still counted in nothing else, so `total`
        # stays an exact sum of the zero-filled dict rather than drifting
        # from it.

    return jsonify(
        {
            "counts": counts,
            "total": sum(counts.values()),
            "since": since,
            "scope": _scope_repr(visible),
            "generated_at": now,
        }
    )


# ---------------------------------------------------------------------------
# GET /api/dashboard/groups
# ---------------------------------------------------------------------------

@dashboard_bp.route("/api/dashboard/groups", methods=["GET"])
@require_auth(methods=SESSION_ONLY)
def dashboard_groups():
    """`{clients: [{client, counts, last_seen, matched, sources: [{source, counts, last_seen, matched, alerts}]}], levels, per_group, ...}`."""
    window = request.args.get("window", DEFAULT_WINDOW)
    seconds, error = _parse_window_seconds(window)
    if error is not None:
        return error

    levels, error = _parse_levels(request.args.get("levels", DEFAULT_LEVELS))
    if error is not None:
        return error

    now = int(time.time())
    since = now - seconds
    visible = g.principal.visible_clients(DASHBOARD_PERMISSION)
    is_master_admin = g.principal.is_master_admin()

    counts_sql, counts_params = _group_counts_query(since, visible, is_master_admin)

    try:
        with pooled_cursor(_db_pool()) as cur:
            cur.execute(counts_sql, counts_params)
            count_rows = cur.fetchall()
            alert_rows = []
            if levels:
                rows_sql, rows_params = _group_rows_query(since, visible, is_master_admin, levels, PER_GROUP_LIMIT)
                cur.execute(rows_sql, rows_params)
                alert_rows = cur.fetchall()
    except DBUnavailable as exc:
        return _db_unavailable_response(exc)

    return jsonify(
        {
            "clients": _build_group_tree(count_rows, alert_rows, levels),
            "levels": levels,
            "per_group": PER_GROUP_LIMIT,
            "since": since,
            "scope": _scope_repr(visible),
            "generated_at": now,
        }
    )
