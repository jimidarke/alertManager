"""
Alert Manager - gateway.alert_query

Client scoping and row serialization shared by everything in the gateway that
reads the `alerts` table (`dashboard/routes.py`, `api/feed.py`). This is the
one place to audit for cross-client leaks.

`principal.visible_clients("logs:read")` (Task 15's scoping
primitive -- see `userstore/store.py`'s `PrincipalData.visible_clients()`
docstring for its full contract) returns either the `ALL_CLIENTS` sentinel
("this principal holds a client='*' scope for this permission -- do not
filter at all") or a `frozenset` of the exact client names visible for
this permission (which may be EMPTY -- "see nothing", never "see
everything").

`scope_clause(visible, is_master_admin)` converts that into a SQL fragment
+ bound params -- a THREE-way branch, not two, gated on BOTH `visible` AND
`is_master_admin` (`principal.is_master_admin()`, `userstore/store.py`
`PrincipalData.is_master_admin()`):

  - `is_master_admin` True -> `("", [])`: no filter appended at all. This
    is the ONLY branch that may ever see a row with `client IS NULL` or
    `client = ''`.
  - `is_master_admin` False and `visible is ALL_CLIENTS` -> `" AND client
    IS NOT NULL AND client != ''"` (no `client = ANY(...)` -- there is no
    enumerable list to filter to; every NAMED client is legitimately
    visible), but null/empty rows are still excluded exactly like any
    other non-master-admin principal.
  - Otherwise (a concrete frozenset, including empty) ->
    `" AND client = ANY(%s) AND client IS NOT NULL AND client != ''"`,
    bound to `[sorted(visible)]`.

**Security review finding, fixed here (do not regress this):** an earlier
version of this function branched on `visible is ALL_CLIENTS` ALONE,
treating it as a safe proxy for "this is master_admin, show everything
including null/empty". That is wrong, and was caught in review by
constructing `PrincipalData` directly (not through a role-bundling test
fixture): `visible_clients(permission)` (`userstore/store.py`) computes its
`ALL_CLIENTS` return value ENTIRELY from `self.scopes.get("*")` -- it never
reads `self.roles` at all. `is_master_admin()` computes ENTIRELY from
`self.roles` (`MASTER_ADMIN_ROLE in self.roles`) -- it never reads
`self.scopes`. These are two independent computations over disjoint
fields of the same dataclass; nothing enforces that only the seeded
`master_admin` role can hold a `client='*'` scope. This is not a
contrived hypothetical: `role_scopes.client` is unconstrained free-form
TEXT (no CHECK, no code-level guard), and `tools/user-manager.py`'s
already-shipped `add-scope` subcommand explicitly documents `client` as
accepting `'*'` for ANY role -- an operator running
`user-manager.py add-scope some-non-admin-role '*' logs:read` (a
plausible "grant cross-client read access without granting full admin"
request) produces a `PrincipalData` with `visible_clients('logs:read') is
ALL_CLIENTS` and `is_master_admin() is False` simultaneously. The old
code would have shown that principal every row in the table, including
clientless/system alerts -- a direct violation of this blueprint's
"master_admin-only visibility for null/empty client" rule. The fix is to
call and check BOTH `visible_clients(...)` and `is_master_admin()`
explicitly, never inferring one from the other.

Whether that explicit `client IS NOT NULL AND client != ''` half is
redundant with `client = ANY(%s)` alone -- verified against Postgres NULL-
comparison semantics, not assumed, per this task's explicit instruction:

  * The NULL half IS implied already. `NULL = ANY(ARRAY[...])` always
    evaluates to NULL (never TRUE) in Postgres -- `ANY` is defined in
    terms of `=` applied element-wise and OR'd together, and `NULL = x` is
    NULL for every `x`, so the whole `ANY(...)` expression is NULL, and a
    `WHERE` clause treats a NULL condition exactly like FALSE. A
    `client IS NULL` row can therefore never match `client = ANY(%s)` no
    matter what the array contains, for any principal. Keeping
    `client IS NOT NULL` in the SQL anyway is cheap, self-documenting
    defense-in-depth (readable proof of the invariant at the query site,
    and future-proof against a hypothetical future rewrite of this clause
    that stops using `= ANY`) -- not a gap this task needed to close.
  * The empty-string half is NOT implied, and IS the one genuinely
    load-bearing half of this exclusion. `'' = ANY(%s)` is an ordinary
    string comparison, not a NULL comparison -- if a principal's
    `visible_clients()` set happens to literally CONTAIN `''` (a role
    with an explicit `add_scope(role, client='', permission='logs:read')`
    -- exactly the same "clientless scope" misconfiguration
    `gateway/api/routes.py`'s `_require_alert_permission` already has to
    guard against explicitly for `POST /alert`, by requiring
    `is_master_admin()` in addition to `has_permission()` for the
    clientless case), `client = ANY(%s)` WOULD match a `client = ''` row
    for that principal -- `''` is a perfectly ordinary array element as
    far as `=` is concerned. Without the explicit `client != ''` clause, a
    non-master_admin role holding such a scope could see clientless
    alerts through this blueprint, directly contradicting this task's
    brief ("`client IS NULL/''` rows visible to master_admin only" /
    "exclude rows with null/empty client from both endpoints' results
    even if their scope would otherwise seem to match"). This clause is
    what actually closes that gap.

Net conclusion: keep BOTH halves. The NULL half is provably redundant but
harmless and clarifying; the `''` half is NOT redundant and is required
for correctness. Removing either would either lose defense-in-depth
documentation (NULL half) or open a real cross-tenant data leak for a
plausible role-scope misconfiguration (`''` half).

Every gateway query that returns alerts to a caller must include
`scope_clause` -- there is exactly one place a reviewer needs to look to
audit the cross-client leak surface. The scope is ALWAYS server-derived from
`g.principal.visible_clients(...)`, never from anything request-supplied. The
dashboard reads no `client` parameter at all; the feed's `client` parameter
is ANDed onto this clause, so it can only narrow the scope.
"""

from typing import Any, Dict, List, Tuple

from userstore import ALL_CLIENTS

# Canonical values, in severity order. Mirrors chk_level / chk_category in
# sql/init/01-schema.sql.
LEVELS: Tuple[str, ...] = ("critical", "warning", "notice", "info", "debug")
CATEGORIES: Tuple[str, ...] = (
    "security",
    "system",
    "weather",
    "automation",
    "personal",
    "network",
    "application",
    "news",
    "business",
    "hardware",
    "environmental",
)


def scope_clause(visible: Any, is_master_admin: bool) -> Tuple[str, List[Any]]:
    """
    `visible` is `principal.visible_clients("logs:read")`;
    `is_master_admin` is `principal.is_master_admin()` -- BOTH must be
    passed in and BOTH are consulted, independently. See the module
    docstring ("Security review finding") for why `visible is ALL_CLIENTS`
    is NOT, on its own, a safe proxy for "this is master_admin, show
    everything including null/empty" -- `visible_clients()` and
    `is_master_admin()` are computed from disjoint fields (`scopes` vs.
    `roles`) of the same `PrincipalData`, and nothing ties a `client='*'`
    scope to the master_admin role.

    Returns `(sql_fragment, params)` to append to an existing WHERE clause:

      - `is_master_admin` -> `("", [])`: no filter at all. The ONLY branch
        that may ever see `client IS NULL` / `client = ''` rows.
      - not `is_master_admin` and `visible is ALL_CLIENTS` -> every named
        client visible, null/empty excluded, no `client = ANY(...)` (no
        enumerable list exists to filter to).
      - otherwise -> `client = ANY(%s)` bound to `sorted(visible)`, plus
        the same null/empty exclusion.
    """
    if is_master_admin:
        return "", []
    if visible is ALL_CLIENTS:
        return " AND client IS NOT NULL AND client != ''", []
    clients = sorted(visible)
    return " AND client = ANY(%s) AND client IS NOT NULL AND client != ''", [clients]


def scope_repr(visible: Any) -> Any:
    """Human/frontend-facing representation of what was queried, for the response's `scope` field."""
    if visible is ALL_CLIENTS:
        return "all"
    return sorted(visible)


def to_epoch(ts: Any) -> int:
    """`alerts.timestamp` is `TIMESTAMPTZ`; psycopg2 returns an aware `datetime` -- epoch int per CLAUDE.md."""
    return int(ts.timestamp()) if hasattr(ts, "timestamp") else int(ts)


def serialize_alert_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """`message` is passed through FULL/untruncated -- truncation is the frontend's job."""
    return {
        "id": row["id"],
        "timestamp": to_epoch(row["timestamp"]),
        "level": row["level"],
        "category": row["category"],
        "title": row["title"],
        "message": row["message"],
        "source": row["source"],
        "client": row["client"],
        "metadata": row["metadata"],
        "ingestion_source": row["ingestion_source"],
    }
