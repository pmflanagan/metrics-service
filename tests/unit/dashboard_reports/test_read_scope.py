"""Focused tests for apps/dashboard_reports/read_scope.py."""

import uuid
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from ansible_base.rbac import permission_registry
from ansible_base.rbac.models import DABPermission, RoleDefinition
from ansible_base.resource_registry.models import Resource
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import FieldError
from django.db.models import Sum

from apps.core.models import Organization, Team
from apps.dashboard_reports.models import JobData
from apps.dashboard_reports.read_scope import (
    ReadScope,
    ReadScopeKind,
    allowed_organization_ids_for_request,
    apply_read_scope,
    request_read_scope,
    resolve_read_scope,
)

User = get_user_model()


@pytest.fixture(autouse=True)
def managed_roles(db):
    permission_registry.create_managed_roles(apps)


@pytest.fixture
def org(db):
    return Organization.objects.create(name="ReadScope Org")


@pytest.fixture
def other_org(db):
    return Organization.objects.create(name="ReadScope Org Other")


def org_resource(org):
    return Resource.objects.get(content_type=ContentType.objects.get_for_model(Organization), object_id=str(org.pk))


def drop_resource(org):
    Resource.objects.filter(
        content_type=ContentType.objects.get_for_model(Organization), object_id=str(org.pk)
    ).delete()


def make_custom_role(codenames):
    ct = permission_registry.content_type_model.objects.get_for_model(Organization)
    name = f"ReadScope Custom {uuid.uuid4().hex[:8]}"
    rd = RoleDefinition.objects.create(name=name, content_type=ct, managed=False)
    rd.permissions.add(*DABPermission.objects.filter(content_type=ct, codename__in=codenames))
    return rd


def make_job(job_id, organization_ansible_id, elapsed):
    return JobData.objects.create(
        job_id=job_id,
        template_name="ReadScope Template",
        elapsed=Decimal(elapsed),
        organization_ansible_id=organization_ansible_id,
    )


@pytest.mark.unit
def test_read_scope_default_is_deny():
    scope = ReadScope()
    assert scope.kind is ReadScopeKind.NONE
    assert scope.organization_ansible_ids == ()


@pytest.mark.unit
def test_anonymous_user_denied(db):
    assert resolve_read_scope(AnonymousUser()).kind is ReadScopeKind.NONE


@pytest.mark.unit
def test_none_user_denied():
    assert resolve_read_scope(None).kind is ReadScopeKind.NONE


@pytest.mark.unit
def test_user_without_is_authenticated_denied():
    assert resolve_read_scope(object()).kind is ReadScopeKind.NONE


@pytest.mark.unit
def test_unassigned_user_denied(db, org):
    user = User.objects.create_user(username="readscope-unassigned")
    scope = resolve_read_scope(user)
    assert scope.kind is ReadScopeKind.NONE
    assert scope.organization_ansible_ids == ()


@pytest.mark.unit
def test_superuser_global(db, org):
    user = User.objects.create_superuser(username="readscope-root", email="root@example.com", password="pw")
    assert resolve_read_scope(user).kind is ReadScopeKind.GLOBAL


@pytest.mark.unit
def test_platform_auditor_global(db, org):
    user = User.objects.create_user(username="readscope-auditor")
    RoleDefinition.objects.get(name="Platform Auditor").give_global_permission(user)
    assert resolve_read_scope(user).kind is ReadScopeKind.GLOBAL


@pytest.mark.unit
def test_org_admin_grants_scope(db, org):
    user = User.objects.create_user(username="readscope-admin")
    RoleDefinition.objects.get(name="Organization Admin").give_permission(user, org)
    scope = resolve_read_scope(user)
    assert scope.kind is ReadScopeKind.ORGANIZATIONS
    assert scope.organization_ansible_ids == (org_resource(org).ansible_id,)


@pytest.mark.unit
def test_org_admin_revoked_denied(db, org):
    user = User.objects.create_user(username="readscope-revoked")
    rd = RoleDefinition.objects.get(name="Organization Admin")
    rd.give_permission(user, org)
    assert resolve_read_scope(user).kind is ReadScopeKind.ORGANIZATIONS
    rd.remove_permission(user, org)
    assert resolve_read_scope(user).kind is ReadScopeKind.NONE


@pytest.mark.unit
def test_org_member_role_denied(db, org):
    user = User.objects.create_user(username="readscope-member")
    RoleDefinition.objects.get(name="Organization Member").give_permission(user, org)
    assert resolve_read_scope(user).kind is ReadScopeKind.NONE


@pytest.mark.unit
def test_change_only_role_denied(db, org):
    user = User.objects.create_user(username="readscope-change")
    make_custom_role(["change_automation_dashboard"]).give_permission(user, org)
    assert resolve_read_scope(user).kind is ReadScopeKind.NONE


@pytest.mark.unit
def test_view_only_custom_role_allowed(db, org):
    user = User.objects.create_user(username="readscope-customview")
    make_custom_role(["view_automation_dashboard"]).give_permission(user, org)
    scope = resolve_read_scope(user)
    assert scope.kind is ReadScopeKind.ORGANIZATIONS
    assert scope.organization_ansible_ids == (org_resource(org).ansible_id,)


@pytest.mark.unit
def test_two_orgs_both_ids_returned(db, org, other_org):
    user = User.objects.create_user(username="readscope-two-orgs")
    rd = RoleDefinition.objects.get(name="Organization Admin")
    rd.give_permission(user, org)
    rd.give_permission(user, other_org)
    scope = resolve_read_scope(user)
    assert scope.kind is ReadScopeKind.ORGANIZATIONS
    assert set(scope.organization_ansible_ids) == {org_resource(org).ansible_id, org_resource(other_org).ansible_id}


@pytest.mark.unit
def test_org_without_resource_denied(db, org):
    user = User.objects.create_user(username="readscope-noreg")
    RoleDefinition.objects.get(name="Organization Admin").give_permission(user, org)
    drop_resource(org)
    assert resolve_read_scope(user).kind is ReadScopeKind.NONE


@pytest.mark.unit
def test_mixed_registered_and_unregistered_org(db, org, other_org):
    user = User.objects.create_user(username="readscope-mixed")
    rd = RoleDefinition.objects.get(name="Organization Admin")
    rd.give_permission(user, org)
    rd.give_permission(user, other_org)
    drop_resource(other_org)
    scope = resolve_read_scope(user)
    assert scope.kind is ReadScopeKind.ORGANIZATIONS
    assert scope.organization_ansible_ids == (org_resource(org).ansible_id,)


@pytest.mark.unit
def test_team_membership_inherits_org_view_role(db, org):
    user = User.objects.create_user(username="readscope-team-user")
    team = Team.objects.create(name="ReadScope Team", organization=org)
    RoleDefinition.objects.get(name="Team Member").give_permission(user, team)
    # Teams may not hold Organization Admin (it carries member_organization and
    # ANSIBLE_BASE_ALLOW_TEAM_ORG_MEMBER defaults to False), so the view-only grant is the team mechanism.
    make_custom_role(["view_automation_dashboard"]).give_permission(team, org)
    scope = resolve_read_scope(user)
    assert scope.kind is ReadScopeKind.ORGANIZATIONS
    assert scope.organization_ansible_ids == (org_resource(org).ansible_id,)


@pytest.mark.unit
def test_team_org_role_revoked_denied(db, org):
    user = User.objects.create_user(username="readscope-team-revoked")
    team = Team.objects.create(name="ReadScope Team Revoked", organization=org)
    RoleDefinition.objects.get(name="Team Member").give_permission(user, team)
    view_role = make_custom_role(["view_automation_dashboard"])
    view_role.give_permission(team, org)
    assert resolve_read_scope(user).kind is ReadScopeKind.ORGANIZATIONS
    view_role.remove_permission(team, org)
    assert resolve_read_scope(user).kind is ReadScopeKind.NONE


@pytest.mark.unit
def test_team_membership_revoked_denied(db, org):
    user = User.objects.create_user(username="readscope-team-member-revoked")
    team = Team.objects.create(name="ReadScope Team Member Revoked", organization=org)
    team_member = RoleDefinition.objects.get(name="Team Member")
    team_member.give_permission(user, team)
    make_custom_role(["view_automation_dashboard"]).give_permission(team, org)
    assert resolve_read_scope(user).kind is ReadScopeKind.ORGANIZATIONS
    team_member.remove_permission(user, team)
    assert resolve_read_scope(user).kind is ReadScopeKind.NONE


@pytest.mark.unit
def test_team_role_grants_no_access_without_org_role(db, org):
    user = User.objects.create_user(username="readscope-team-norole")
    team = Team.objects.create(name="ReadScope Team No Role", organization=org)
    RoleDefinition.objects.get(name="Team Member").give_permission(user, team)
    assert resolve_read_scope(user).kind is ReadScopeKind.NONE


@pytest.mark.unit
def test_global_scope_returns_all_rows(db, org, other_org):
    org_uuid = org_resource(org).ansible_id
    other_uuid = org_resource(other_org).ansible_id
    make_job(1, org_uuid, 10)
    make_job(2, other_uuid, 100)
    make_job(3, None, 1000)
    rows = apply_read_scope(JobData.objects.all(), ReadScope(ReadScopeKind.GLOBAL))
    assert rows.count() == 3


@pytest.mark.unit
def test_organizations_scope_filters_to_org_rows(db, org, other_org):
    org_uuid = org_resource(org).ansible_id
    other_uuid = org_resource(other_org).ansible_id
    make_job(11, org_uuid, 10)
    make_job(12, org_uuid, 20)
    make_job(13, other_uuid, 100)
    make_job(14, None, 1000)
    scope = ReadScope(ReadScopeKind.ORGANIZATIONS, (org_uuid,))
    rows = apply_read_scope(JobData.objects.all(), scope)
    assert set(rows.values_list("job_id", flat=True)) == {11, 12}
    total = rows.aggregate(total=Sum("elapsed"))["total"]
    assert total == Decimal("30")


@pytest.mark.unit
def test_organizations_scope_excludes_null_and_other_org(db, org, other_org):
    org_uuid = org_resource(org).ansible_id
    make_job(21, org_uuid, 10)
    make_job(22, None, 1000)
    scope = ReadScope(ReadScopeKind.ORGANIZATIONS, (org_uuid,))
    rows = apply_read_scope(JobData.objects.all(), scope)
    assert [job.job_id for job in rows] == [21]


@pytest.mark.unit
def test_none_scope_returns_empty(db, org):
    make_job(31, org_resource(org).ansible_id, 10)
    rows = apply_read_scope(JobData.objects.all(), ReadScope())
    assert rows.count() == 0


@pytest.mark.unit
def test_organizations_scope_with_empty_ids_returns_empty(db, org):
    make_job(32, org_resource(org).ansible_id, 10)
    scope = ReadScope(ReadScopeKind.ORGANIZATIONS, ())
    rows = apply_read_scope(JobData.objects.all(), scope)
    assert rows.count() == 0


@pytest.mark.unit
def test_apply_read_scope_explicit_field(db, org):
    org_uuid = org_resource(org).ansible_id
    make_job(41, org_uuid, 10)
    make_job(42, None, 1000)
    scope = ReadScope(ReadScopeKind.ORGANIZATIONS, (org_uuid,))
    rows = apply_read_scope(JobData.objects.all(), scope, field="organization_ansible_id")
    assert [job.job_id for job in rows] == [41]


@pytest.mark.unit
def test_apply_read_scope_unmatched_field_raises(db, org):
    scope = ReadScope(ReadScopeKind.ORGANIZATIONS, (uuid.uuid4(),))
    with pytest.raises(FieldError):
        list(apply_read_scope(JobData.objects.all(), scope, field="no_such_field"))


def _mock_request(scope=None):
    request = MagicMock()
    if scope is None:
        # A MagicMock attribute is not a ReadScope, so the scope must be resolved (and cached).
        request._read_scope = object()
    else:
        request._read_scope = scope
    return request


@pytest.mark.unit
def test_request_read_scope_reuses_cached_scope():
    scope = ReadScope(ReadScopeKind.GLOBAL)
    request = _mock_request(scope)
    with patch("apps.dashboard_reports.read_scope.resolve_read_scope") as resolve:
        assert request_read_scope(request) is scope
        assert request_read_scope(request) is scope
    resolve.assert_not_called()


@pytest.mark.unit
def test_request_read_scope_resolves_and_caches_on_request():
    request = _mock_request()
    request.user = object()
    resolved = ReadScope(ReadScopeKind.NONE)
    with patch("apps.dashboard_reports.read_scope.resolve_read_scope", return_value=resolved) as resolve:
        assert request_read_scope(request) is resolved
        assert request_read_scope(request) is resolved
    resolve.assert_called_once_with(request.user)
    assert request._read_scope is resolved


@pytest.mark.unit
def test_allowed_organization_ids_global_returns_none_without_querying():
    request = _mock_request(ReadScope(ReadScopeKind.GLOBAL))
    with patch("apps.dashboard_reports.read_scope.fetch_allowed_organization_ids") as fetch:
        assert allowed_organization_ids_for_request(request, MagicMock()) is None
        assert allowed_organization_ids_for_request(request, MagicMock()) is None
    fetch.assert_not_called()


@pytest.mark.unit
def test_allowed_organization_ids_none_scope_denies_without_querying():
    request = _mock_request(ReadScope())
    with patch("apps.dashboard_reports.read_scope.fetch_allowed_organization_ids") as fetch:
        assert allowed_organization_ids_for_request(request, MagicMock()) == []
        assert allowed_organization_ids_for_request(request, MagicMock()) == []
    fetch.assert_not_called()


@pytest.mark.unit
def test_allowed_organization_ids_org_scope_maps_uuids_and_caches():
    org_uuid = uuid.uuid4()
    request = _mock_request(ReadScope(ReadScopeKind.ORGANIZATIONS, (org_uuid,)))
    connection = MagicMock()
    with patch("apps.dashboard_reports.read_scope.fetch_allowed_organization_ids", return_value=[7, 9]) as fetch:
        assert allowed_organization_ids_for_request(request, connection) == [7, 9]
        assert allowed_organization_ids_for_request(request, connection) == [7, 9]
    fetch.assert_called_once_with(connection, (org_uuid,))


@pytest.mark.unit
def test_allowed_organization_ids_empty_resolution_is_cached():
    request = _mock_request(ReadScope(ReadScopeKind.ORGANIZATIONS, (uuid.uuid4(),)))
    with patch("apps.dashboard_reports.read_scope.fetch_allowed_organization_ids", return_value=[]) as fetch:
        assert allowed_organization_ids_for_request(request, MagicMock()) == []
        assert allowed_organization_ids_for_request(request, MagicMock()) == []
    fetch.assert_called_once()
