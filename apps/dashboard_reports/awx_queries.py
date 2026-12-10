"""
AWX database query helpers for dashboard reports filter dropdowns.

Provides low-level SQL helpers and higher-level fetch functions for retrieving
organizations, job templates, projects, and labels directly from the AWX database.

All filter-option list/retrieve/count queries and the filter search-ID query accept an optional
``allowed_organization_ids`` argument with the Controller organization primary keys the caller is
authorized to see. ``None`` (the default) preserves unscoped, global SQL behavior; an empty
sequence fails closed — no query is run and no results are returned. The IDs are expected to be
resolved server-side from shared organization UUIDs with ``fetch_allowed_organization_ids`` (a
read-only, parameterized resource-registry lookup); user-requested organization identifiers must
never be used to widen the scope.
"""

import enum
import logging
import uuid
from collections.abc import Sequence
from typing import Any

from apps.tasks.retention import RETENTION_SETTINGS_QUERY

logger = logging.getLogger(__name__)


class AWXQuery(enum.Enum):
    """Enumeration of allowed AWX read-only SELECT queries."""

    ORGANIZATIONS = "SELECT id, name FROM main_organization"
    TEMPLATES = (
        "SELECT ujt.id, ujt.name "
        "FROM main_unifiedjobtemplate ujt "
        "JOIN main_jobtemplate jt on jt.unifiedjobtemplate_ptr_id = ujt.id"
    )
    JOB_TYPES_FOR_IDS = (
        "SELECT uj.id, dct.model "
        "FROM main_unifiedjob uj "
        "JOIN django_content_type dct ON dct.id = uj.polymorphic_ctype_id "
        "WHERE uj.id = ANY(%s)"
    )
    PROJECTS = (
        "SELECT ujt.id, ujt.name "
        "FROM main_unifiedjobtemplate ujt "
        "JOIN main_project pj on pj.unifiedjobtemplate_ptr_id = ujt.id"
    )
    # Labels are organization-scoped in AWX: unique_together = (name, organization), so the same
    # name can exist as distinct labels (different ids) across organizations. Join organization so
    # duplicate names can be disambiguated in Python (see format_label_rows / AAP-85133).
    LABELS = (
        "SELECT l.id, l.name, o.name AS organization_name "
        "FROM main_label l "
        "JOIN main_organization o ON o.id = l.organization_id"
    )

    RETENTION_SETTINGS = RETENTION_SETTINGS_QUERY
    # Resolve the Controller organization primary keys that back the requested shared organization
    # UUIDs. Read-only and parameterized. dab_resource_registry_resource.object_id is stored as
    # text, so compare against o.id::text. UUIDs without a matching registry row yield no result
    # (fail closed). Never interpolate the UUIDs; they are bound as a single ANY(%s) parameter.
    ORGANIZATIONS_FOR_UUIDS = (
        "SELECT o.id "
        "FROM main_organization o "
        "JOIN django_content_type dct ON dct.app_label = 'main' AND dct.model = 'organization' "
        "JOIN dab_resource_registry_resource r ON r.content_type_id = dct.id AND r.object_id = o.id::text "
        "WHERE r.ansible_id = ANY(%s)"
    )


# Column that owns each filter-option query's organization, used to scope results to a set of
# authorized organizations ("allowed_organization_ids"). Job templates and projects inherit
# ownership from their unifiedjobtemplate parent (organization_id, nullable there); rows with no
# confirmed owner never match "= ANY(%s)" and are excluded (fail closed). Labels carry
# organization_id directly. Organization rows are scoped by their own primary key. RETENTION_SETTINGS
# is not a filter-option query and has no authorized scope column.
_ORG_SCOPE_COLUMNS: dict[AWXQuery, str] = {
    AWXQuery.ORGANIZATIONS: "id",
    AWXQuery.TEMPLATES: "ujt.organization_id",
    AWXQuery.PROJECTS: "ujt.organization_id",
    AWXQuery.LABELS: "l.organization_id",
}


def _normalize_allowed_organization_ids(value: Any) -> list[int] | None:
    """Normalize an allowed-organization-ID sequence to a deduplicated list of ints.

    ``None`` passes through unchanged (unscoped behavior). Anything that cannot be coerced to ints
    raises ``ValueError`` — callers must fail closed, never fall back to unscoped queries.
    """
    if value is None:
        return None
    try:
        ids = [int(item) for item in value]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"allowed_organization_ids must be a sequence of integers, got {value!r}") from exc
    return list(dict.fromkeys(ids))


def _normalize_allowed_organization_uuids(value: Sequence[Any]) -> list[uuid.UUID]:
    """Normalize shared-organization UUID values to a deduplicated list of UUIDs.

    Accepts UUID instances and UUID strings; anything else raises ``ValueError`` (fail closed).
    """
    uuids: list[uuid.UUID] = []
    for item in value:
        if isinstance(item, uuid.UUID):
            parsed = item
        else:
            try:
                parsed = uuid.UUID(str(item))
            except (ValueError, TypeError, AttributeError) as exc:
                raise ValueError(f"allowed_organization_uuids must contain UUID values, got {item!r}") from exc
        uuids.append(parsed)
    return list(dict.fromkeys(uuids))


def _org_scope_column(awx_query: AWXQuery, allowed_organization_ids: list[int] | None) -> str | None:
    """Return the authorized-scope column for ``awx_query``, or ``None`` when unscoped.

    Raises ``ValueError`` when scoping is requested for a query with no known owner column —
    never silently runs unscoped SQL.
    """
    if allowed_organization_ids is None:
        return None
    column = _ORG_SCOPE_COLUMNS.get(awx_query)
    if column is None:
        raise ValueError(f"Organization scoping is not supported for {awx_query.name}")
    return column


def _ilike_contains_pattern(search_str: str) -> str:
    """Return an ILIKE pattern matching names that contain search_str, with backslash as the escape character."""
    # Escape backslash first, then ILIKE wildcards, so user-supplied % and _ are treated literally.
    escaped = search_str.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return "%" + escaped + "%"


def _build_where_clause(
    join_alias: str,
    search_str: str | None,
    pk: Any,
    org_column: str | None = None,
    allowed_organization_ids: list[int] | None = None,
) -> tuple[str, list[Any]]:
    """Build WHERE clause and parameters for SQL query.

    When ``allowed_organization_ids`` is set, rows are restricted to the owning organizations via
    ``<org_column> = ANY(%s)``. Rows whose owner is NULL cannot match (fail closed). ``org_column``
    is required whenever the IDs are provided — never build scoped SQL without it.
    """
    where_clauses: list[str] = []
    params: list[Any] = []
    if search_str:
        where_clauses.append(f"{join_alias}name ilike %s ESCAPE E'\\\\'")
        params.append(_ilike_contains_pattern(search_str))
    if pk is not None:
        where_clauses.append(f"{join_alias}id = %s")
        params.append(pk)
    if allowed_organization_ids is not None:
        if not org_column:
            raise ValueError("org_column is required when allowed_organization_ids is set")
        where_clauses.append(f"{org_column} = ANY(%s)")
        params.append(list(allowed_organization_ids))
    clause = " WHERE " + " AND ".join(where_clauses) if where_clauses else ""
    return clause, params


def _execute_db_query(db_connection, query: str, params: list[Any]) -> tuple[list[str], list[Any]]:
    """Execute SQL query and return columns and data."""
    with db_connection.cursor() as cursor:
        cursor.execute(query, params)
        columns = [col[0] for col in cursor.description]
        data = cursor.fetchall()
    return columns, data


def _execute_count_query(db_connection, count_query: str, params: list[Any]) -> int:
    """Execute a COUNT query and return the integer result."""
    with db_connection.cursor() as cursor:
        cursor.execute(count_query, params)
        return cursor.fetchone()[0]


def fetch_allowed_organization_ids(db_connection, allowed_org_uuids: Sequence[Any] | None) -> list[int] | None:
    """
    Resolve server-derived shared organization UUIDs to Controller organization IDs.

    Performs a read-only, parameterized lookup against the Controller's resource registry
    (``main_organization`` joined to ``django_content_type`` for ``main.organization`` and to
    ``dab_resource_registry_resource`` on ``content_type_id``/``object_id``). Returns exactly the
    organization IDs whose registry row carries one of the requested UUIDs; UUIDs with no matching
    registry row — and organizations whose ownership cannot be confirmed — are excluded (fail
    closed). Never trust user-requested organization identifiers here; the UUIDs must be derived
    server-side from the caller's authorized scope.

    ``None`` passes through as ``None`` so callers can forward the result to the option fetchers
    (``None`` preserves unscoped, global SQL behavior). An empty sequence short-circuits to ``[]``
    without querying the Controller (``[]`` means no results, no query). Raises ``ValueError`` on
    malformed UUID values rather than guessing.
    """
    if allowed_org_uuids is None:
        return None
    uuids = _normalize_allowed_organization_uuids(allowed_org_uuids)
    if not uuids:
        return []
    _, rows = _execute_db_query(db_connection, AWXQuery.ORGANIZATIONS_FOR_UUIDS.value, [uuids])
    return [row[0] for row in rows]


def fetch_data_from_db(awx_query: AWXQuery, join_alias: str = "", **kwargs: Any) -> tuple[list[Any], int]:
    """
    Execute a parameterized SQL query against the AWX database with optional search, pk, limit, and offset filters.

    When ``limit`` is provided, runs a COUNT(*) subquery first to obtain the total matching row count,
    then fetches only the requested page via LIMIT/OFFSET — keeping full table scans out of Python memory.
    When ``limit`` is omitted (e.g. single-row retrieve by pk), returns all matching rows and derives
    the total from the result length.

    ``allowed_organization_ids`` restricts rows to the owning organizations (the Controller org
    primary keys, resolved via ``fetch_allowed_organization_ids`` from server-derived shared UUIDs).
    ``None`` (default) preserves unscoped global behavior; an empty list fails closed — no query is
    run and ``([], 0)`` is returned. Rows with no confirmed authorized owner (NULL owner) never match.
    Scoping is only supported for the filter-option queries (organizations, templates, projects,
    labels); anything else raises ``ValueError`` rather than running unscoped SQL.

    Returns ``(rows, total_count)``.
    """
    db_connection = kwargs.get("db_connection")
    search_str = kwargs.get("search_str")
    pk = kwargs.get("pk")
    limit = kwargs.get("limit")
    offset = kwargs.get("offset", 0)
    allowed_organization_ids = _normalize_allowed_organization_ids(kwargs.get("allowed_organization_ids"))
    if allowed_organization_ids is not None and not allowed_organization_ids:
        # No authorized organizations: fail closed without touching the database.
        return [], 0
    org_column = _org_scope_column(awx_query, allowed_organization_ids)

    base_query = awx_query.value
    where_clause, params = _build_where_clause(
        join_alias, search_str, pk, org_column=org_column, allowed_organization_ids=allowed_organization_ids
    )
    order_clause = f" ORDER BY {join_alias}name"

    if limit is not None:
        count_query = f"SELECT COUNT(*) FROM ({base_query}{where_clause}) AS _count_subq"  # noqa: S608 base_query is an AWXQuery enum value (hardcoded literal); where_clause uses %s placeholders
        total = _execute_count_query(db_connection, count_query, params)
        query = base_query + where_clause + order_clause + " LIMIT %s OFFSET %s"
        _, data = _execute_db_query(db_connection, query, params + [limit, offset])
    else:
        query = base_query + where_clause + order_clause
        _, data = _execute_db_query(db_connection, query, params)
        total = len(data)

    return data, total


def format_id_name_rows(rows: list[Any]) -> list[dict[str, Any]]:
    """Format rows as list of dicts with 'id' and 'name' keys."""
    return [{"id": row[0], "name": row[1]} for row in rows]


def format_label_rows(rows: list[Any], duplicate_names: set[str]) -> list[dict[str, Any]]:
    """
    Format label rows ``(id, name, organization_name)`` as list of dicts with 'id' and 'name' keys.

    Labels are organization-scoped in AWX (unique by name + organization), so the same name can
    legitimately belong to distinct labels in different organizations. Names present in
    ``duplicate_names`` are disambiguated by appending the organization name in parentheses
    (e.g. "production (Org A)", "production (Org B)"). ``duplicate_names`` must be computed from the
    complete matching dataset (not just the current page) so that a name split across pages is
    still disambiguated consistently on every page. Labels with a unique name are left unchanged.
    """
    items = []
    for row_id, name, organization_name in rows:
        display_name = f"{name} ({organization_name})" if name in duplicate_names else name
        items.append({"id": row_id, "name": display_name})
    return items


def _fetch_duplicate_label_names(
    db_connection,
    join_alias: str,
    search_str: str | None,
    pk: Any,
    allowed_organization_ids: Any = None,
) -> set[str]:
    """
    Return the set of label names that occur more than once across the *complete* matching dataset.

    Uses the same WHERE filters (search/pk) as the main label query but ignores LIMIT/OFFSET, so
    that duplicate detection is correct even when results are paginated. When
    ``allowed_organization_ids`` is set, duplicate detection is scoped to the authorized
    organizations as well — otherwise the number of same-named labels in unauthorized organizations
    would leak through the disambiguation suffix. An empty list fails closed (no query, no duplicates).
    """
    ids = _normalize_allowed_organization_ids(allowed_organization_ids)
    if ids is not None and not ids:
        return set()
    org_column = _ORG_SCOPE_COLUMNS[AWXQuery.LABELS] if ids is not None else None
    where_clause, params = _build_where_clause(
        join_alias, search_str, pk, org_column=org_column, allowed_organization_ids=ids
    )
    query = (
        f"SELECT name FROM ({AWXQuery.LABELS.value}{where_clause}) AS _dup_subq "  # noqa: S608 AWXQuery enum value is hardcoded; where_clause uses %s placeholders
        "GROUP BY name HAVING COUNT(*) > 1"
    )
    with db_connection.cursor() as cursor:
        cursor.execute(query, params)
        return {row[0] for row in cursor.fetchall()}


def fetch_id_name(
    awx_query: AWXQuery, join_alias: str = "", error_msg: str = "", **kwargs
) -> tuple[list[dict[str, Any]], int]:
    """
    Fetch id/name pairs from the AWX database and return ``(items, total_count)``.

    ``total_count`` is the DB-level COUNT when pagination params (``limit``/``offset``) are supplied,
    or the length of the result set otherwise.  Raises the underlying exception after logging on failure.

    Pass ``allowed_organization_ids`` (server-derived Controller org primary keys, e.g. from
    ``fetch_allowed_organization_ids``) to scope results to the authorized organizations. ``None``
    (default) preserves unscoped behavior; an empty list returns ``([], 0)`` without querying.
    """
    try:
        rows, total = fetch_data_from_db(awx_query, join_alias=join_alias, **kwargs)
    except Exception:
        logger.exception(error_msg)
        raise
    return format_id_name_rows(rows), total


def fetch_organizations(**kwargs) -> tuple[list[dict[str, Any]], int]:
    """Fetch organizations from DB, returning ``(items, total_count)``."""
    return fetch_id_name(AWXQuery.ORGANIZATIONS, error_msg="Error fetching organizations from AWX database", **kwargs)


def fetch_templates(**kwargs) -> tuple[list[dict[str, Any]], int]:
    """Fetch job templates from DB, returning ``(items, total_count)``."""
    return fetch_id_name(
        AWXQuery.TEMPLATES, join_alias="ujt.", error_msg="Error fetching job templates from AWX database", **kwargs
    )


def fetch_job_types_for_ids(db_connection, job_ids: list[int]) -> dict[int, str]:
    """Return the Controller model name for each requested unified-job ID."""
    if not job_ids:
        return {}
    try:
        with db_connection.cursor() as cursor:
            cursor.execute(AWXQuery.JOB_TYPES_FOR_IDS.value, [job_ids])
            return {job_id: model for job_id, model in cursor.fetchall() if model}
    except Exception:
        logger.exception("Error fetching job types from AWX database")
        raise


def fetch_projects(**kwargs) -> tuple[list[dict[str, Any]], int]:
    """Fetch projects from DB, returning ``(items, total_count)``."""
    return fetch_id_name(
        AWXQuery.PROJECTS, join_alias="ujt.", error_msg="Error fetching projects from AWX database", **kwargs
    )


def fetch_labels(**kwargs) -> tuple[list[dict[str, Any]], int]:
    """
    Fetch labels from DB, returning ``(items, total_count)``.

    Labels are organization-scoped in AWX (unique by name + organization), so the same name can
    appear as distinct labels across organizations. Duplicate names are disambiguated by appending
    the organization name, e.g. "production (Org A)", "production (Org B)". Duplicate detection is
    computed against the full matching dataset (ignoring limit/offset) so a name split across pages
    is still disambiguated consistently.

    Pass ``allowed_organization_ids`` (server-derived Controller org primary keys) to scope results —
    including duplicate-name detection — to the authorized organizations. ``None`` (default)
    preserves unscoped behavior; an empty list returns ``([], 0)`` without querying.
    """
    join_alias = "l."
    try:
        rows, total = fetch_data_from_db(AWXQuery.LABELS, join_alias=join_alias, **kwargs)
        duplicate_names = _fetch_duplicate_label_names(
            kwargs.get("db_connection"),
            join_alias,
            kwargs.get("search_str"),
            kwargs.get("pk"),
            allowed_organization_ids=kwargs.get("allowed_organization_ids"),
        )
    except Exception:
        logger.exception("Error fetching labels from AWX database")
        raise
    return format_label_rows(rows, duplicate_names), total


def fetch_retention_settings(**kwargs) -> tuple[list[dict[str, Any]], int]:
    """Fetch retention settings from DB, returning ``(items, total_count)``."""
    rows, total = fetch_data_from_db(
        AWXQuery.RETENTION_SETTINGS,
        join_alias="s.",
        db_connection=kwargs.get("db_connection"),
    )
    items = sorted(
        [
            {
                "job_type": row[0],
                "template_name": row[1],
                "schedule_name": row[2],
                "schedule_enabled": row[3],
                "rrule": row[4],
                "next_run": row[5],
                "retention_days": row[6],
            }
            for row in rows
        ],
        key=lambda r: (r["job_type"] or "", r["schedule_name"] or ""),
    )
    return items, total


# Report filter field -> the query that lists its filter options (id and name columns first).
FILTER_FIELD_OPTION_QUERIES: dict[str, AWXQuery] = {
    "organization": AWXQuery.ORGANIZATIONS,
    "template": AWXQuery.TEMPLATES,
    "project": AWXQuery.PROJECTS,
    "label": AWXQuery.LABELS,
}


def fetch_ids_matching_search(
    field: str,
    search_terms: list[str],
    db_connection: Any,
    allowed_organization_ids: Sequence[int] | None = None,
) -> set[int]:
    """
    Return the AWX IDs of every ``field`` option whose name matches any of the search terms.

    Uses the filter option query of the field and the same name matching as the option endpoints
    (name ILIKE '%term%', with backslash, % and _ escaped), so a search term selects exactly the
    options the user saw in the filter dropdown. All terms are resolved in one query.

    When ``allowed_organization_ids`` is set (server-derived Controller org primary keys), matches
    are additionally restricted to options owned by the authorized organizations. ``None`` (default)
    preserves unscoped behavior; an empty list fails closed and returns an empty set without
    querying. Rows with no confirmed authorized owner never match.
    """
    if not search_terms:
        return set()
    allowed = _normalize_allowed_organization_ids(allowed_organization_ids)
    if allowed is not None and not allowed:
        # No authorized organizations: fail closed without querying.
        return set()
    awx_query = FILTER_FIELD_OPTION_QUERIES[field]
    # ILIKE ANY takes no ESCAPE clause; Postgres' default LIKE escape character is the backslash, the
    # same one the option endpoints set explicitly (ESCAPE E'\\'), so each pattern matches identically.
    patterns = [_ilike_contains_pattern(term) for term in search_terms]
    base_query = awx_query.value
    scope_params: list[Any] = []
    if allowed is not None:
        base_query += f" WHERE {_ORG_SCOPE_COLUMNS[awx_query]} = ANY(%s)"
        scope_params.append(list(allowed))
    query = f"SELECT _options.id FROM ({base_query}) AS _options WHERE _options.name ILIKE ANY(%s)"  # noqa: S608 awx_query is an AWXQuery enum value (hardcoded literal); the patterns are a bound parameter
    _, rows = _execute_db_query(db_connection, query, [*scope_params, patterns])
    return {row[0] for row in rows}
