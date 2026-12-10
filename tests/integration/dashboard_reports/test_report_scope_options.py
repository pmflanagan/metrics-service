"""Integration tests for org-scoped AWX filter options and report search.

The AWX option tables (``main_organization``, ``main_unifiedjobtemplate``, the template/project
parent tables and ``main_label``) are temporary copies created in the test database, so the real
SQL — including organization scoping and label duplicate detection — runs against them. The
registry table is shadowed by a constraint-free temporary copy (real rows included) holding extra
``main.organization`` rows that map the metrics organizations' shared UUIDs to the AWX organization
primary keys; the content type is a real ``main.organization`` row rolled back with the test.

JobData rows live in the real table with ``organization_ansible_id`` set to the shared UUIDs, so
the report's read scope (Organization Admin on org A) applies exactly as in production.
``permission_classes`` is patched out on the filter-option viewsets so the request reaches the
view; ``IsSystemAdminOrAuditor`` itself is intentionally left untouched.
"""

import uuid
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
from django.db import connection
from django.urls import reverse
from rest_framework.test import APIClient

from apps.core.models import Organization
from apps.dashboard_reports.models import JobData, JobStatusChoices, TemplateMetadata
from apps.dashboard_reports.viewsets.dashboard_report import DashboardReportViewSet
from apps.dashboard_reports.viewsets.filter_options import FilterOptionsViewSet

User = get_user_model()

# AWX organization ids used in the temporary AWX tables.
AWX_ORG_A, AWX_ORG_B, AWX_ORG_C = 1, 2, 3

SCOPED_TEMP_TABLES = [
    "CREATE TEMP TABLE IF NOT EXISTS main_organization (id integer PRIMARY KEY, name text NOT NULL)",
    "CREATE TEMP TABLE IF NOT EXISTS main_unifiedjobtemplate (id integer PRIMARY KEY, name text NOT NULL, organization_id integer NULL)",
    "CREATE TEMP TABLE IF NOT EXISTS main_jobtemplate (unifiedjobtemplate_ptr_id integer PRIMARY KEY)",
    "CREATE TEMP TABLE IF NOT EXISTS main_project (unifiedjobtemplate_ptr_id integer PRIMARY KEY)",
    "CREATE TEMP TABLE IF NOT EXISTS main_label (id integer PRIMARY KEY, name text NOT NULL, organization_id integer NOT NULL)",
]
SCOPED_TEMP_TABLE_NAMES = [
    "main_organization",
    "main_unifiedjobtemplate",
    "main_jobtemplate",
    "main_project",
    "main_label",
]


@pytest.fixture(autouse=True)
def managed_roles(db):
    permission_registry.create_managed_roles(apps)


@pytest.fixture
def org_a(db):
    return Organization.objects.create(name="Scope Options Org A")


@pytest.fixture
def org_b(db):
    return Organization.objects.create(name="Scope Options Org B")


def shared_uuid(org):
    return Resource.objects.get(
        content_type=ContentType.objects.get_for_model(Organization), object_id=str(org.pk)
    ).ansible_id


@pytest.fixture
def awx_tables(db, org_a, org_b):
    uuid_a, uuid_b = shared_uuid(org_a), shared_uuid(org_b)
    # Registry rows resolve shared UUIDs to Controller organization primary keys (AWX side).
    # The main.organization content type is created for real (rolled back with the test); the
    # resource table is shadowed by a constraint-free temporary copy so both ORM reads of the
    # real rows and the AWX-side registry join work, without touching shared state.
    main_ct, _ = ContentType.objects.get_or_create(app_label="main", model="organization")
    with connection.cursor() as cursor:
        for statement in SCOPED_TEMP_TABLES:
            cursor.execute(statement)
        for table in SCOPED_TEMP_TABLE_NAMES:
            cursor.execute(f"DELETE FROM {table}")  # noqa: S608 table names from the hardcoded list above
        cursor.execute(
            "SELECT table_schema FROM information_schema.tables "
            "WHERE table_name = 'dab_resource_registry_resource' "
            "AND table_schema NOT IN ('pg_catalog', 'information_schema') ORDER BY 1 LIMIT 1"
        )
        schema = cursor.fetchone()[0]
        cursor.execute(
            f"CREATE TEMP TABLE dab_resource_registry_resource "
            f'(LIKE "{schema}".dab_resource_registry_resource INCLUDING IDENTITY INCLUDING DEFAULTS EXCLUDING CONSTRAINTS)'
        )
        cursor.execute(
            f'INSERT INTO dab_resource_registry_resource SELECT * FROM "{schema}".dab_resource_registry_resource'  # noqa: S608 schema discovered from information_schema
        )
        cursor.execute(
            "INSERT INTO dab_resource_registry_resource (object_id, service_id, ansible_id, content_type_id, is_partially_migrated) "
            "VALUES (%s, %s, %s, %s, false), (%s, %s, %s, %s, false)",
            [str(AWX_ORG_A), uuid.uuid4(), uuid_a, main_ct.id, str(AWX_ORG_B), uuid.uuid4(), uuid_b, main_ct.id],
        )
        cursor.execute(
            "INSERT INTO main_organization VALUES (%s, 'AWX Org A'), (%s, 'AWX Org B'), (%s, 'AWX Org C')",
            [AWX_ORG_A, AWX_ORG_B, AWX_ORG_C],
        )
        cursor.execute(
            "INSERT INTO main_unifiedjobtemplate VALUES "
            "(1, 'Alpha Template', 1), (2, 'Beta Template', 2), (3, 'Gamma Unowned', NULL), "
            "(101, 'AWX Project Alpha', 1), (102, 'AWX Project Beta', 2)"
        )
        cursor.execute("INSERT INTO main_jobtemplate VALUES (1), (2), (3)")
        cursor.execute("INSERT INTO main_project VALUES (101), (102)")
        cursor.execute("INSERT INTO main_label VALUES (11, 'production', 1), (12, 'production', 3), (13, 'staging', 2)")
    return connection


@pytest.fixture
def template_metadata(db):
    return {
        template_id: TemplateMetadata.objects.create(template_id=template_id, template_name=name)
        for template_id, name in ((1, "Alpha Template"), (2, "Beta Template"), (3, "Gamma Unowned"))
    }


@pytest.fixture
def seed_jobs(db, org_a, org_b, template_metadata):
    uuid_a, uuid_b = shared_uuid(org_a), shared_uuid(org_b)
    now = datetime.now(UTC)
    for job_id, template_id, name, org, shared_id, project_id in [
        (201, 1, "Alpha Template", org_a, uuid_a, 101),
        (202, 2, "Beta Template", org_b, uuid_b, 102),
        (203, 3, "Gamma Unowned", org_a, uuid_a, None),
    ]:
        JobData.objects.create(
            job_id=job_id,
            template_id=template_id,
            template_name=name,
            template_metadata=template_metadata[template_id],
            job_type="job",
            launch_type="manual",
            status=JobStatusChoices.SUCCESSFUL,
            organization_id=org.pk,
            organization_ansible_id=shared_id,
            project_id=project_id,
            started=now - timedelta(hours=2),
            finished=now - timedelta(hours=1),
            elapsed=Decimal("60"),
            num_hosts=1,
        )


@pytest.fixture
def org_user(org_a):
    user = User.objects.create_user(username="options-scope-org-user", email="options-org@example.com", password="pw")  # noqa: S106
    RoleDefinition.objects.get(name="Organization Admin").give_permission(user, org_a)
    return user


@pytest.fixture
def unassigned_user(db):
    return User.objects.create_user(
        username="options-scope-unassigned",
        email="options-unassigned@example.com",
        password="pw",  # noqa: S106
    )


@pytest.fixture
def org_client(org_user):
    client = APIClient()
    client.force_authenticate(user=org_user)
    with patch.object(FilterOptionsViewSet, "permission_classes", []):
        yield client


@pytest.fixture
def unassigned_client(unassigned_user):
    client = APIClient()
    client.force_authenticate(user=unassigned_user)
    with patch.object(FilterOptionsViewSet, "permission_classes", []):
        yield client


@pytest.fixture
def org_report_client(org_user):
    client = APIClient()
    client.force_authenticate(user=org_user)
    with patch.object(DashboardReportViewSet, "permission_classes", []):
        yield client


def report_params(**extra):
    params = {"period": "last_30_days", "tz": "UTC"}
    params.update(extra)
    return params


@pytest.fixture
def unassigned_org_report_client(unassigned_user):
    client = APIClient()
    client.force_authenticate(user=unassigned_user)
    with patch.object(DashboardReportViewSet, "permission_classes", []):
        yield client


@pytest.fixture
def awx_connection(awx_tables):
    with patch("apps.dashboard_reports.viewsets.filter_options.get_db_connection", return_value=awx_tables):
        yield awx_tables


@pytest.mark.integration
@pytest.mark.django_db
class TestScopedFilterOptions:
    def test_organizations_list_scoped_to_authorized_orgs(self, org_client, awx_connection):
        response = org_client.get(reverse("v1:organizations-list"))
        assert response.status_code == 200
        assert response.json()["count"] == 1
        assert response.json()["results"] == [{"id": 1, "name": "AWX Org A"}]

    def test_organizations_retrieve_other_org_is_not_found(self, org_client, awx_connection):
        assert org_client.get(reverse("v1:organizations-detail", kwargs={"pk": 1})).status_code == 200
        assert org_client.get(reverse("v1:organizations-detail", kwargs={"pk": 2})).status_code == 404

    def test_templates_list_excludes_other_and_unowned_rows(self, org_client, awx_connection):
        response = org_client.get(reverse("v1:templates-list"))
        assert response.status_code == 200
        assert response.json()["results"] == [{"id": 1, "name": "Alpha Template"}]

    def test_projects_list_excludes_other_org_rows(self, org_client, awx_connection):
        response = org_client.get(reverse("v1:projects-list"))
        assert response.status_code == 200
        assert response.json()["results"] == [{"id": 101, "name": "AWX Project Alpha"}]

    def test_labels_list_has_no_suffix_for_duplicates_outside_scope(self, org_client, awx_connection):
        # 'production' also exists in AWX Org C; only org A's label is visible, so no suffix.
        response = org_client.get(reverse("v1:labels-list"))
        assert response.status_code == 200
        assert response.json()["results"] == [{"id": 11, "name": "production"}]

    def test_labels_list_disambiguates_duplicates_within_scope(self, admin_client, awx_connection):
        response = admin_client.get(reverse("v1:labels-list"))
        assert response.status_code == 200
        names = {item["name"] for item in response.json()["results"]}
        assert names == {"production (AWX Org A)", "production (AWX Org C)", "staging"}

    def test_global_admin_sees_everything(self, admin_client, awx_connection):
        response = admin_client.get(reverse("v1:organizations-list"))
        assert response.status_code == 200
        assert response.json()["count"] == 3

    def test_unassigned_user_gets_empty_page_without_querying_awx(self, unassigned_client):
        with patch(
            "apps.dashboard_reports.viewsets.filter_options.get_db_connection",
            side_effect=AssertionError("unscoped AWX connection must not be opened"),
        ):
            response = unassigned_client.get(reverse("v1:organizations-list"))
        assert response.status_code == 200
        assert response.json()["count"] == 0
        assert response.json()["results"] == []

    def test_unassigned_user_retrieve_is_not_found_without_querying_awx(self, unassigned_client):
        with patch(
            "apps.dashboard_reports.viewsets.filter_options.get_db_connection",
            side_effect=AssertionError("unscoped AWX connection must not be opened"),
        ):
            response = unassigned_client.get(reverse("v1:organizations-detail", kwargs={"pk": 1}))
        assert response.status_code == 404

    def test_unassigned_user_templates_and_labels_are_empty(self, unassigned_client):
        for name in ("templates-list", "projects-list", "labels-list"):
            response = unassigned_client.get(reverse(f"v1:{name}"))
            assert response.status_code == 200
            assert response.json()["count"] == 0


@pytest.mark.integration
@pytest.mark.django_db
class TestScopedReportSearch:
    url = reverse("v1:report-list")

    def _rows(self, response):
        assert response.status_code == 200
        return response.json()

    def test_search_only_resolves_authorized_templates(self, org_report_client, awx_tables, seed_jobs):
        with patch("apps.dashboard_reports.filters.get_db_connection", return_value=awx_tables):
            data = self._rows(org_report_client.get(self.url, report_params(search_template="Template")))
        assert [row["template_name"] for row in data["results"]] == ["Alpha Template"]

    def test_superuser_search_is_unscoped(self, admin_client, awx_tables, seed_jobs):
        with patch("apps.dashboard_reports.filters.get_db_connection", return_value=awx_tables):
            data = self._rows(admin_client.get(self.url, report_params(search_template="Template")))
        assert sorted(row["template_name"] for row in data["results"]) == ["Alpha Template", "Beta Template"]

    def test_search_ignores_unowned_template_matches(self, org_report_client, awx_tables, seed_jobs):
        with patch("apps.dashboard_reports.filters.get_db_connection", return_value=awx_tables):
            data = self._rows(org_report_client.get(self.url, report_params(search_template="Gamma")))
        assert data["count"] == 0

    def test_superuser_search_finds_unowned_template(self, admin_client, awx_tables, seed_jobs):
        with patch("apps.dashboard_reports.filters.get_db_connection", return_value=awx_tables):
            data = self._rows(admin_client.get(self.url, report_params(search_template="Gamma")))
        assert [row["template_name"] for row in data["results"]] == ["Gamma Unowned"]

    def test_zero_search_matches_match_nothing(self, org_report_client, awx_tables, seed_jobs):
        with patch("apps.dashboard_reports.filters.get_db_connection", return_value=awx_tables):
            data = self._rows(org_report_client.get(self.url, report_params(search_template="zzz")))
        assert data["count"] == 0

    def test_explicit_id_survives_zero_search_matches(self, org_report_client, awx_tables, seed_jobs):
        # An explicit template filter is honored even when the search below it matches nothing.
        with patch("apps.dashboard_reports.filters.get_db_connection", return_value=awx_tables):
            data = self._rows(org_report_client.get(self.url, report_params(search_template="zzz", template="1")))
        assert data["count"] == 1

    def test_explicit_id_for_unowned_template_intersects_scoped_base(self, org_report_client, awx_tables, seed_jobs):
        # Explicit IDs are not AWX-resolved; they intersect the report's already-scoped base.
        with patch("apps.dashboard_reports.filters.get_db_connection", return_value=awx_tables):
            data = self._rows(org_report_client.get(self.url, report_params(template="3")))
        assert [row["template_name"] for row in data["results"]] == ["Gamma Unowned"]

    def test_excluded_search_beyond_scope_changes_nothing(self, org_report_client, awx_tables, seed_jobs):
        # 'Beta' matches only outside the caller's scope, so nothing is excluded.
        with patch("apps.dashboard_reports.filters.get_db_connection", return_value=awx_tables):
            data = self._rows(org_report_client.get(self.url, report_params(excluded_search_template="Beta")))
        assert sorted(row["template_name"] for row in data["results"]) == ["Alpha Template", "Gamma Unowned"]

    def test_excluded_search_removes_authorized_match(self, org_report_client, awx_tables, seed_jobs):
        with patch("apps.dashboard_reports.filters.get_db_connection", return_value=awx_tables):
            data = self._rows(org_report_client.get(self.url, report_params(excluded_search_template="Alpha")))
        assert [row["template_name"] for row in data["results"]] == ["Gamma Unowned"]

    def test_select_all_with_scoped_exclusion(self, org_report_client, awx_tables, seed_jobs):
        with patch("apps.dashboard_reports.filters.get_db_connection", return_value=awx_tables):
            data = self._rows(
                org_report_client.get(
                    self.url, report_params(select_all_template="true", excluded_search_template="Alpha")
                )
            )
        assert [row["template_name"] for row in data["results"]] == ["Gamma Unowned"]

    def test_superuser_exclusion_removes_authorized_match(self, admin_client, awx_tables, seed_jobs):
        with patch("apps.dashboard_reports.filters.get_db_connection", return_value=awx_tables):
            data = self._rows(admin_client.get(self.url, report_params(excluded_search_template="Alpha")))
        assert sorted(row["template_name"] for row in data["results"]) == ["Beta Template", "Gamma Unowned"]

    def test_unassigned_user_report_is_empty(self, unassigned_org_report_client, awx_tables, seed_jobs):
        with patch(
            "apps.dashboard_reports.filters.get_db_connection",
            side_effect=AssertionError("search must not run for a denied scope"),
        ):
            data = self._rows(
                unassigned_org_report_client.get(reverse("v1:report-list"), report_params(search_template="Template"))
            )
        assert data["count"] == 0
