"""Integration tests for read scope enforcement in the dashboard report read pipeline.

Rows are seeded for two organizations (A and B) and for no organization (NULL). The
requests go through the real view pipeline with an authenticated organization user;
``permission_classes`` is patched out on the viewset so the request reaches the view
without org users holding a report permission (``IsSystemAdminOrAuditorReadQuery`` is
intentionally left untouched). The scope is resolved from the authenticated user only,
so every read path — report list, details, and all CSV exports — must see exactly the
caller's organizations, regardless of the report's request filters.

Global reads (superuser) run with the permission classes intact and must be unchanged.
"""

import csv
import io
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from ansible_base.rbac import permission_registry
from ansible_base.rbac.models import RoleDefinition
from ansible_base.resource_registry.models import Resource
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.urls import reverse
from rest_framework.test import APIClient

from apps.core.models import Organization
from apps.dashboard_reports.models import JobData, JobStatusChoices, SubscriptionCost, TemplateMetadata
from apps.dashboard_reports.read_scope import ReadScope, ReadScopeKind, resolve_read_scope
from apps.dashboard_reports.viewsets.dashboard_report import DashboardReportViewSet

User = get_user_model()

BASE_JOB_KWARGS = {
    "template_id": 1,
    "template_name": "Scope Template",
    "job_type": "job",
    "launch_type": "manual",
    "status": JobStatusChoices.SUCCESSFUL,
}


@pytest.fixture(autouse=True)
def managed_roles(db):
    permission_registry.create_managed_roles(apps)


@pytest.fixture
def org_a(db):
    return Organization.objects.create(name="ReadScope Report Org A")


@pytest.fixture
def org_b(db):
    return Organization.objects.create(name="ReadScope Report Org B")


@pytest.fixture
def template_metadata(db):
    return TemplateMetadata.objects.create(
        template_id=1,
        template_name="Scope Template",
        time_taken_manually_execute_minutes=30,
        time_taken_create_automation_minutes=10,
    )


def org_resource(org):
    return Resource.objects.get(content_type=ContentType.objects.get_for_model(Organization), object_id=str(org.pk))


def make_job(job_id, organization_id, organization_ansible_id, elapsed, hosts, template_metadata):
    now = datetime.now(UTC)
    return JobData.objects.create(
        job_id=job_id,
        template_metadata=template_metadata,
        organization_id=organization_id,
        organization_ansible_id=organization_ansible_id,
        started=now - timedelta(hours=2),
        finished=now - timedelta(hours=1),
        elapsed=Decimal(elapsed),
        num_hosts=hosts,
        **BASE_JOB_KWARGS,
    )


@pytest.fixture
def seed_jobs(org_a, org_b, template_metadata):
    org_a_uuid = org_resource(org_a).ansible_id
    org_b_uuid = org_resource(org_b).ansible_id
    make_job(101, org_a.id, org_a_uuid, 100, 3, template_metadata)
    make_job(102, org_b.id, org_b_uuid, 400, 7, template_metadata)
    make_job(103, None, None, 500, 11, template_metadata)


@pytest.fixture
def org_user(org_a):
    user = User.objects.create_user(
        username="readscope-report-org-user",
        email="readscope-report-org-user@example.com",
        password="pw",  # noqa: S106
    )
    RoleDefinition.objects.get(name="Organization Admin").give_permission(user, org_a)
    return user


@pytest.fixture
def unassigned_user(db):
    return User.objects.create_user(
        username="readscope-report-unassigned",
        email="readscope-report-unassigned@example.com",
        password="pw",  # noqa: S106
    )


@pytest.fixture
def org_client(org_user):
    """Authenticated org-scoped user, with permission dispatch bypassed.

    Uses a private APIClient: the shared ``api_client`` fixture is also wrapped by
    ``admin_client``/``authenticated_client``, which would make the authentication
    order-dependent when a test uses two of them.
    """
    client = APIClient()
    client.force_authenticate(user=org_user)
    with patch.object(DashboardReportViewSet, "permission_classes", []):
        yield client


@pytest.fixture
def unassigned_client(unassigned_user):
    """Authenticated user with no roles: reaches the view, scope denies everything."""
    client = APIClient()
    client.force_authenticate(user=unassigned_user)
    with patch.object(DashboardReportViewSet, "permission_classes", []):
        yield client


def list_rows(response):
    assert response.status_code == 200
    return response.json()


def report_params(**extra):
    params = {"period": "last_30_days", "tz": "UTC"}
    params.update(extra)
    return params


@pytest.mark.integration
@pytest.mark.django_db
class TestReportListScope:
    url = reverse("v1:report-list")

    def test_global_unchanged(self, admin_client, seed_jobs):
        data = list_rows(admin_client.get(self.url, report_params()))
        assert data["count"] == 1
        row = data["results"][0]
        assert row["runs"] == 3
        assert Decimal(row["elapsed"]) == Decimal("1000.00")
        assert row["successful_runs"] == 3

    def test_org_scope_limits_to_org_rows(self, org_client, seed_jobs):
        data = list_rows(org_client.get(self.url, report_params()))
        assert data["count"] == 1
        row = data["results"][0]
        assert row["runs"] == 1
        assert Decimal(row["elapsed"]) == Decimal("100.00")

    def test_org_scope_ignores_other_org_filter_target(self, org_client, org_b, seed_jobs):
        # The report's organization filter may only narrow the scope, never widen it:
        # asking for org B (or its OR filter) still yields nothing for an org A user.
        data = list_rows(org_client.get(self.url, report_params(organization=org_b.id)))
        assert data["count"] == 0
        data = list_rows(org_client.get(self.url, report_params(or__organization=org_b.id)))
        assert data["count"] == 0

    def test_org_scope_intersection_with_matching_filter(self, org_client, org_a, seed_jobs):
        data = list_rows(org_client.get(self.url, report_params(organization=org_a.id)))
        assert data["count"] == 1
        assert data["results"][0]["runs"] == 1

    def test_unassigned_user_gets_no_rows(self, unassigned_client, seed_jobs):
        data = list_rows(unassigned_client.get(self.url, report_params()))
        assert data["count"] == 0
        assert data["results"] == []


@pytest.mark.integration
@pytest.mark.django_db
class TestReportDetailsScope:
    url = reverse("v1:report-details")

    def test_global_unchanged(self, admin_client, seed_jobs):
        data = list_rows(admin_client.get(self.url, report_params()))
        assert data["total_number_of_job_runs"] == 3
        assert data["total_number_of_successful_jobs"] == 3
        assert data["total_number_of_host_job_runs"] == 21
        assert data["total_hours_of_automation"] == pytest.approx(round(1000 / 3600, 2), abs=0.01)

    def test_org_scope_totals(self, org_client, seed_jobs):
        data = list_rows(org_client.get(self.url, report_params()))
        assert data["total_number_of_job_runs"] == 1
        assert data["total_number_of_successful_jobs"] == 1
        assert data["total_number_of_host_job_runs"] == 3
        assert data["total_hours_of_automation"] == pytest.approx(round(100 / 3600, 2), abs=0.01)

    def test_org_scope_automation_cost_excludes_other_orgs_from_denominator(self, org_client, admin_client, seed_jobs):
        # The automation cost rate is period_cost / elapsed_seconds. Scoping the denominator
        # to org A means the org's jobs are not diluted by org B / NULL rows: the org's
        # automation cost equals the global one (both cover the whole period cost), and is
        # 10x what the org would pay with the global denominator (1000 vs 100 elapsed).
        scoped = list_rows(org_client.get(self.url, report_params()))
        global_data = list_rows(admin_client.get(self.url, report_params()))
        assert scoped["cost_of_automated_execution"] == pytest.approx(
            global_data["cost_of_automated_execution"], abs=0.01
        )

    def test_unassigned_user_details_are_zero(self, unassigned_client, seed_jobs):
        data = list_rows(unassigned_client.get(self.url, report_params()))
        assert data["total_number_of_job_runs"] == 0
        assert data["total_number_of_host_job_runs"] == 0
        assert data["cost_of_automated_execution"] == 0


@pytest.mark.integration
@pytest.mark.django_db
class TestPerSecondSubscriptionCostScope:
    """Focused checks of the elapsed-seconds denominator."""

    def test_global_denominator_unchanged_with_explicit_global_scope(self, db, seed_jobs):
        cost = SubscriptionCost.get()
        start = datetime.now(UTC) - timedelta(days=30)
        end = datetime.now(UTC)
        assert cost.per_second_subscription_cost(start, end) == cost.per_second_subscription_cost(
            start, end, scope=ReadScope(ReadScopeKind.GLOBAL)
        )

    def test_org_denominator_uses_only_org_elapsed(self, db, org_a, org_b, org_user, seed_jobs):
        cost = SubscriptionCost.get()
        start = datetime.now(UTC) - timedelta(days=30)
        end = datetime.now(UTC)
        scope = resolve_read_scope(org_user)
        org_a_uuid = org_resource(org_a).ansible_id
        assert scope.kind is ReadScopeKind.ORGANIZATIONS
        assert scope.organization_ansible_ids == (org_a_uuid,)
        org_rate = cost.per_second_subscription_cost(start, end, scope=scope)
        global_rate = cost.per_second_subscription_cost(start, end)
        other_org_scope = ReadScope(ReadScopeKind.ORGANIZATIONS, (org_resource(org_b).ansible_id,))
        org_b_rate = cost.per_second_subscription_cost(start, end, scope=other_org_scope)
        deny_rate = cost.per_second_subscription_cost(start, end, scope=ReadScope())
        assert abs(org_rate - global_rate * 10) <= Decimal("1e-9")
        assert abs(org_b_rate - global_rate * Decimal("2.5")) <= Decimal("1e-9")
        assert deny_rate == Decimal("0")


def parse_csv(response):
    assert response.status_code == 200
    assert "text/csv" in response["Content-Type"]
    return list(csv.DictReader(io.StringIO(response.content.decode("utf-8"))))


@pytest.mark.integration
@pytest.mark.django_db
class TestCsvExportScope:
    url = reverse("v1:report-export")

    def _export(self, client, report_type, **extra):
        return client.get(self.url, report_params(report_type=report_type, export_format="csv", **extra))

    def test_summary_csv_global_unchanged(self, admin_client, seed_jobs):
        rows = parse_csv(self._export(admin_client, "summary"))
        assert len(rows) == 1
        assert rows[0]["Number of job executions"] == "3"
        assert Decimal(rows[0]["Running time (seconds)"]) == Decimal("1000")

    def test_summary_csv_org_scoped(self, org_client, seed_jobs):
        rows = parse_csv(self._export(org_client, "summary"))
        assert len(rows) == 1
        assert rows[0]["Number of job executions"] == "1"
        assert Decimal(rows[0]["Running time (seconds)"]) == Decimal("100")

    def test_roi_csv_global_unchanged(self, admin_client, seed_jobs):
        rows = parse_csv(self._export(admin_client, "roi"))
        assert len(rows) == 1
        assert "Automation Cost" in rows[0]

    @pytest.mark.parametrize("report_type", ["summary", "roi", "trends"])
    def test_csv_export_org_scoped_returns_one_row(self, org_client, report_type, seed_jobs):
        rows = parse_csv(self._export(org_client, report_type))
        assert len(rows) == 1

    def test_trends_csv_org_scoped_vs_global(self, org_client, admin_client, seed_jobs):
        org_rows = parse_csv(self._export(org_client, "trends"))
        global_rows = parse_csv(self._export(admin_client, "trends"))
        org_total = sum(int(row["Number of Job Executions"]) for row in org_rows)
        global_total = sum(int(row["Number of Job Executions"]) for row in global_rows)
        assert org_total == 1
        assert global_total == 3
        org_hosts = sum(int(row["Total Hosts"]) for row in org_rows)
        global_hosts = sum(int(row["Total Hosts"]) for row in global_rows)
        assert org_hosts == 3
        assert global_hosts == 21

    def test_roi_csv_automation_cost_excludes_other_orgs_from_denominator(
        self, org_client, org_user, template_metadata, seed_jobs
    ):
        # With the global denominator the org's automation cost would be 100 * global_rate
        # (a tenth of the period cost); the org scope must give the org's rows the full
        # period rate instead. The expected value includes the per-group template creation
        # cost (include_template_creation_time_in_costs defaults to True).
        cost = SubscriptionCost.get()
        start = datetime.now(UTC) - timedelta(days=30)
        end = datetime.now(UTC)
        rate = cost.per_second_subscription_cost(start, end, scope=resolve_read_scope(org_user))
        create_cost = Decimal(template_metadata.time_taken_create_automation_minutes) * cost.cost_employee_per_minute
        expected = create_cost + Decimal("100") * rate
        org_rows = parse_csv(self._export(org_client, "roi"))
        org_cost = Decimal(org_rows[0]["Automation Cost"].replace("$", "").replace(",", ""))
        assert org_cost == pytest.approx(expected, abs=Decimal("0.01"))

    def test_roi_csv_unassigned_user_gets_zero_cost(self, unassigned_client, seed_jobs):
        rows = parse_csv(self._export(unassigned_client, "roi"))
        assert len(rows) == 1
        assert Decimal(rows[0]["Automation Cost"].replace("$", "").replace(",", "")) == 0

    def test_summary_csv_unassigned_user_has_no_job_rows(self, unassigned_client, seed_jobs):
        rows = parse_csv(self._export(unassigned_client, "summary"))
        assert rows == []

    def test_trends_csv_unassigned_user_has_no_rows(self, unassigned_client, seed_jobs):
        rows = parse_csv(self._export(unassigned_client, "trends"))
        assert rows == []
