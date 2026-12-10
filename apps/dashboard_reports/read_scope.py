"""Default-deny read scope for dashboard report querysets.

Resolves which rows of org-scoped data (JobData and friends) a user may read:

- ``GLOBAL`` — the user passes the same check DAB's ``IsSystemAdminOrAuditor``
  applies to safe methods (``has_super_permission(user, 'view')``: system
  admin, platform auditor, or a global role granting ``view``). Querysets are
  returned unfiltered, preserving existing global read semantics.
- ``ORGANIZATIONS`` — the user holds ``view_automation_dashboard`` on one or
  more organizations (``Organization.access_qs``). The scope carries those
  organizations' shared ``ansible_id`` UUIDs, which is what collected rows
  store in ``organization_ansible_id``.
- ``NONE`` — everyone else. This is the default and the fallback for any
  uncertainty, so reads are denied unless explicitly granted.

Holding only ``change_automation_dashboard`` grants no read access; there is
no view fallback to the change permission until a policy says otherwise.

Resolution joins through the Resource Registry (``Resource`` rows for the
organization content type, matched on ``str(org.pk)``) rather than the
``Organization.resource`` reverse accessor, to avoid depending on its
generated related name and to fetch all ids in one query.
"""

import enum
import uuid
from dataclasses import dataclass
from typing import Any

from ansible_base.rbac.evaluations import has_super_permission
from ansible_base.resource_registry.models import Resource
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.db.models import QuerySet

from apps.core.models import Organization
from apps.dashboard_reports.awx_queries import fetch_allowed_organization_ids

GLOBAL_VIEW_CODENAME = "view"
ORG_VIEW_CODENAME = "view_automation_dashboard"
DEFAULT_ORG_ANSIBLE_ID_FIELD = "organization_ansible_id"


class ReadScopeKind(enum.StrEnum):
    """Kind of read scope. ``NONE`` is the default-deny value."""

    GLOBAL = "global"
    ORGANIZATIONS = "organizations"
    NONE = "none"


@dataclass(frozen=True)
class ReadScope:
    """Resolved read scope. Constructing one without arguments is default-deny."""

    kind: ReadScopeKind = ReadScopeKind.NONE
    organization_ansible_ids: tuple[uuid.UUID, ...] = ()


def resolve_read_scope(user) -> ReadScope:
    """Resolve the read scope for ``user``, defaulting to deny."""
    if user is None or isinstance(user, AnonymousUser) or not getattr(user, "is_authenticated", False):
        return ReadScope()
    # Mirror IsSystemAdminOrAuditor's safe-method check so global reads keep their semantics.
    if has_super_permission(user, GLOBAL_VIEW_CODENAME):
        return ReadScope(ReadScopeKind.GLOBAL)
    org_ids = list(Organization.access_qs(user, ORG_VIEW_CODENAME).values_list("id", flat=True))
    if not org_ids:
        return ReadScope()
    content_type = ContentType.objects.get_for_model(Organization)
    ansible_ids = tuple(
        Resource.objects.filter(
            content_type=content_type, object_id__in=[str(org_id) for org_id in org_ids]
        ).values_list("ansible_id", flat=True)
    )
    if not ansible_ids:
        # Orgs are visible but have no shared ansible_id yet; rows store the shared id, so deny.
        return ReadScope()
    return ReadScope(ReadScopeKind.ORGANIZATIONS, ansible_ids)


_UNSET = object()


def request_read_scope(request: Any) -> ReadScope:
    """Return the caller's read scope, resolving and caching it on the request once.

    Reuses the scope DashboardReportViewSet caches as ``request._read_scope`` so every part of the
    pipeline (report, options endpoints, search resolution) sees the same scope.
    """
    cached = getattr(request, "_read_scope", None)
    if isinstance(cached, ReadScope):
        return cached
    scope = resolve_read_scope(getattr(request, "user", None))
    request._read_scope = scope
    return scope


def allowed_organization_ids_for_request(request: Any, db_connection: Any) -> list[int] | None:
    """Return the Controller organization IDs the caller may see, resolved once per request.

    ``None`` preserves unscoped (global) behavior; an empty list denies every row without querying.
    For organization scopes the shared organization UUIDs are mapped to Controller organization
    primary keys via the resource registry (read-only, parameterized) and cached on the request.
    """
    cached = getattr(request, "_allowed_organization_ids", _UNSET)
    if cached is None or isinstance(cached, list):
        return cached
    scope = request_read_scope(request)
    if scope.kind is ReadScopeKind.GLOBAL:
        ids: list[int] | None = None
    elif scope.kind is ReadScopeKind.NONE:
        ids = []
    else:
        ids = fetch_allowed_organization_ids(db_connection, scope.organization_ansible_ids)
    request._allowed_organization_ids = ids
    return ids


def apply_read_scope[QS: QuerySet](queryset: QS, scope: ReadScope, *, field: str = DEFAULT_ORG_ANSIBLE_ID_FIELD) -> QS:
    """Apply ``scope`` to ``queryset``, returning an empty queryset when access is denied."""
    if scope.kind is ReadScopeKind.GLOBAL:
        return queryset
    if scope.kind is ReadScopeKind.ORGANIZATIONS and scope.organization_ansible_ids:
        return queryset.filter(**{f"{field}__in": scope.organization_ansible_ids})
    return queryset.none()
