"""
Focused tests for the audit_dashboard_template_metadata management command.

The audit is read-only: it reports COUNTS for the pre/post repair comparison
and must not write rows, match by name, or touch any Controller connection.
The opt-in ``--verify-controller`` flag reads the Controller database; tests shadow
its tables with temporary copies in the test database (no real Controller).
"""

import json
import uuid
from datetime import UTC, datetime
from io import StringIO
from unittest.mock import patch

import pytest
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.db import connection

from apps.dashboard_reports.models import JobData, TemplateMetadata


@pytest.mark.unit
@pytest.mark.django_db
class TestAuditDashboardTemplateMetadata:
    """The command partitions jobs into mutually exclusive categories and reports shared references."""

    def _job(
        self,
        job_id: int,
        template_id: int | None,
        metadata: TemplateMetadata | None,
        organization_id: int | None = None,
        started: datetime | None = None,
    ) -> JobData:
        """Create a minimal dashboard job row."""
        return JobData.objects.create(
            job_id=job_id,
            template_name=f"Job {job_id}",
            template_id=template_id,
            template_metadata=metadata,
            organization_id=organization_id,
            elapsed=1,
            started=started,
        )

    def _run(self, *args: str) -> str:
        out = StringIO()
        call_command("audit_dashboard_template_metadata", *args, stdout=out)
        return out.getvalue()

    def _populated(self) -> None:
        matched_meta = TemplateMetadata.objects.create(template_id=100, template_name="Match")
        other_meta = TemplateMetadata.objects.create(template_id=200, template_name="Other")
        placeholder = TemplateMetadata.objects.create(template_id=-1, template_name="Placeholder")
        # missing_job_template_id: no Controller template ID stored on the job
        self._job(1, None, None)
        self._job(2, None, matched_meta)
        # null_template_metadata: template ID stored but no metadata link
        self._job(3, 100, None)
        # synthetic_metadata: linked to a synthetic placeholder
        self._job(4, 100, placeholder)
        # positive_mismatch: linked to another template's real metadata (repair scope)
        self._job(5, 300, matched_meta)
        # matched: linked metadata ID equals the job's own positive template ID
        self._job(6, 100, matched_meta)
        self._job(7, 200, other_meta)

    def test_empty_database_reports_zeros(self):
        out = self._run()

        payload = dict(line.split(": ", 1) for line in out.splitlines() if ": " in line and not line.startswith("- "))
        assert payload["total_jobs"] == "0"
        assert payload["categorized_total"] == "0"
        assert payload["categories_sum_to_total"] == "True"
        assert payload["matched"] == "0"
        assert payload["positive_mismatch"] == "0"

    def test_categories_are_mutually_exclusive_and_sum_to_total(self):
        self._populated()

        out = self._run("--json")
        counts = json.loads(out)

        assert counts["total_jobs"] == 7
        assert counts["missing_job_template_id"] == 2
        assert counts["null_template_metadata"] == 1
        assert counts["synthetic_metadata"] == 1
        assert counts["positive_mismatch"] == 1
        assert counts["matched"] == 2
        assert counts["categorized_total"] == 7
        assert counts["categories_sum_to_total"] is True
        assert (
            counts["missing_job_template_id"]
            + counts["null_template_metadata"]
            + counts["synthetic_metadata"]
            + counts["positive_mismatch"]
            + counts["matched"]
            == counts["total_jobs"]
        )

    def test_reports_synthetic_and_total_metadata_rows(self):
        self._populated()

        counts = json.loads(self._run("--json"))

        assert counts["template_metadata_rows"] == 3
        assert counts["synthetic_template_metadata_rows"] == 1

    def test_reports_shared_metadata_with_competing_template_ids(self):
        shared = TemplateMetadata.objects.create(template_id=100, template_name="Shared")
        unrelated = TemplateMetadata.objects.create(template_id=999, template_name="Unrelated")
        self._job(1, 100, shared, organization_id=10, started=datetime(2026, 12, 1, tzinfo=UTC))
        self._job(2, 200, shared, organization_id=10, started=datetime(2026, 12, 2, tzinfo=UTC))
        self._job(3, 100, shared, organization_id=10, started=datetime(2026, 12, 3, tzinfo=UTC))
        self._job(4, 999, unrelated, organization_id=10, started=datetime(2026, 12, 4, tzinfo=UTC))

        counts = json.loads(self._run("--json"))

        assert counts["metadata_shared_across_template_ids"] == 1
        assert counts["jobs_on_metadata_shared_across_template_ids"] == 3
        # one organization only: no competing orgs
        assert counts["metadata_shared_across_organization_ids"] == 0
        assert counts["jobs_on_metadata_shared_across_organization_ids"] == 0

    def test_reports_shared_metadata_with_competing_organization_ids(self):
        shared = TemplateMetadata.objects.create(template_id=100, template_name="Shared")
        unrelated = TemplateMetadata.objects.create(template_id=200, template_name="Unrelated")
        self._job(1, 100, shared, organization_id=10, started=datetime(2026, 12, 1, tzinfo=UTC))
        self._job(2, 100, shared, organization_id=20, started=datetime(2026, 12, 2, tzinfo=UTC))
        self._job(3, 200, unrelated, organization_id=30, started=datetime(2026, 12, 3, tzinfo=UTC))

        counts = json.loads(self._run("--json"))

        assert counts["metadata_shared_across_organization_ids"] == 1
        assert counts["jobs_on_metadata_shared_across_organization_ids"] == 2
        assert counts["metadata_shared_across_template_ids"] == 0

    def test_competing_counts_ignore_null_keys(self):
        shared = TemplateMetadata.objects.create(template_id=100, template_name="Shared")
        self._job(1, None, shared, organization_id=None)
        self._job(2, None, shared, organization_id=None)

        counts = json.loads(self._run("--json"))

        assert counts["metadata_shared_across_template_ids"] == 0
        assert counts["metadata_shared_across_organization_ids"] == 0
        assert counts["jobs_on_metadata_shared_across_template_ids"] == 0
        assert counts["jobs_on_metadata_shared_across_organization_ids"] == 0

    def test_command_does_not_modify_any_rows(self):
        self._populated()
        job_count_before = JobData.objects.count()
        metadata_count_before = TemplateMetadata.objects.count()
        links_before = list(JobData.objects.order_by("pk").values_list("pk", "template_metadata_id"))

        self._run()
        self._run("--json")

        assert JobData.objects.count() == job_count_before
        assert TemplateMetadata.objects.count() == metadata_count_before
        assert list(JobData.objects.order_by("pk").values_list("pk", "template_metadata_id")) == links_before

    def test_output_notes_matching_ids_do_not_prove_provenance(self):
        out = self._run()

        assert "do not prove provenance" in out
        assert "repair_dashboard_template_metadata_links" in out

    def test_text_and_json_output_report_the_same_counts(self):
        self._populated()

        text_out = self._run()
        json_counts = json.loads(self._run("--json"))

        text_counts = dict(
            line.split(": ", 1) for line in text_out.splitlines() if ": " in line and not line.startswith("- ")
        )
        for key, value in json_counts.items():
            if key == "notes":
                continue
            assert text_counts[key] == str(value)

    def test_json_output_is_valid_and_reports_notes(self):
        self._populated()

        counts = json.loads(self._run("--json"))

        assert isinstance(counts["notes"], list)
        assert any("provenance" in note for note in counts["notes"])
        assert counts["categories_sum_to_total"] is True

    def test_positive_mismatch_drops_after_repair_task(self):
        """Pre/post style: the audit shows what the one-shot repair task changes and what it leaves alone."""
        from apps.dashboard_reports.tasks import repair_dashboard_template_metadata_links

        matched_meta = TemplateMetadata.objects.create(template_id=100, template_name="Match")
        placeholder = TemplateMetadata.objects.create(template_id=-1, template_name="Placeholder")
        self._job(1, 300, matched_meta)  # positive_mismatch: repair re-links
        self._job(2, 400, placeholder)  # synthetic_metadata: repair leaves alone
        self._job(3, None, None)  # missing_job_template_id: repair leaves alone

        before = json.loads(self._run("--json"))
        assert before["positive_mismatch"] == 1
        assert before["synthetic_metadata"] == 1
        assert before["missing_job_template_id"] == 1

        repair_dashboard_template_metadata_links()

        after = json.loads(self._run("--json"))
        assert after["positive_mismatch"] == 0
        assert after["matched"] == before["matched"] + 1
        assert after["synthetic_metadata"] == 1
        assert after["missing_job_template_id"] == 1
        assert after["categories_sum_to_total"] is True

    def test_repair_splits_shared_metadata_mirroring_observed_jobs(self):
        """Mirror of observed real data: jobs 5/6/7 (orgs 2/3/3, template IDs 11/12/12) shared one metadata row for 11.

        The #571 repair leaves job 5 (already on its own template's metadata) intact, moves jobs 6 and 7 to one
        common metadata row for 12, reports 2 updates, and is a no-op on rerun. The original row and its custom
        estimate are preserved; the custom estimate is not copied into the created row.
        """
        from apps.dashboard_reports.tasks import repair_dashboard_template_metadata_links

        shared = TemplateMetadata.objects.create(
            template_id=11,
            template_name="Deploy",
            time_taken_manually_execute_minutes=42,
        )
        for job_id, template_id, organization_id in [(5, 11, 2), (6, 12, 3), (7, 12, 3)]:
            JobData.objects.create(
                job_id=job_id,
                template_name="Deploy",
                template_id=template_id,
                template_metadata=shared,
                organization_id=organization_id,
                elapsed=1,
            )

        before = json.loads(self._run("--json"))
        assert before["positive_mismatch"] == 2
        assert before["matched"] == 1

        result = repair_dashboard_template_metadata_links(batch_size=1)

        assert result["status"] == "success"
        assert result["updated_records"] == 2
        assert result["created_metadata"] == 1

        job5 = JobData.objects.get(job_id=5)
        jobs67 = JobData.objects.filter(job_id__in=[6, 7])
        new_meta = TemplateMetadata.objects.get(template_id=12)
        assert job5.template_metadata_id == shared.pk
        assert {job.template_metadata_id for job in jobs67} == {new_meta.pk}
        assert new_meta.pk != shared.pk

        shared.refresh_from_db()
        assert shared.template_id == 11
        assert shared.template_name == "Deploy"
        assert shared.time_taken_manually_execute_minutes == 42
        assert new_meta.time_taken_manually_execute_minutes != 42

        after = json.loads(self._run("--json"))
        assert after["positive_mismatch"] == 0
        assert after["matched"] == 3
        assert after["categories_sum_to_total"] is True

        rerun = repair_dashboard_template_metadata_links(batch_size=2)

        assert rerun["status"] == "success"
        assert rerun["updated_records"] == 0
        assert rerun["created_metadata"] == 0
        assert TemplateMetadata.objects.filter(template_id=11).get().pk == shared.pk


AWX_ORG_A, AWX_ORG_B = 1, 2
VERIFY_TEMP_TABLES = [
    "CREATE TEMP TABLE main_organization (id integer PRIMARY KEY, name text NOT NULL)",
    "CREATE TEMP TABLE main_unifiedjob (id integer PRIMARY KEY, unified_job_template_id integer NULL, organization_id integer NULL)",
    "CREATE TEMP TABLE main_unifiedjobtemplate (id integer PRIMARY KEY, organization_id integer NULL)",
]
_CONNECTION_PATCH = (
    "apps.dashboard_reports.management.commands.audit_dashboard_template_metadata._controller_connection"
)


@pytest.mark.unit
@pytest.mark.django_db
class TestAuditVerifyController:
    """The opt-in --verify-controller flag verifies jobs against (temporary) Controller tables."""

    @pytest.fixture
    def controller_tables(self, db):
        """Temporary Controller tables + a shadowed resource registry; rolled back with the test."""
        main_ct, _ = ContentType.objects.get_or_create(app_label="main", model="organization")
        uuid_a, uuid_b = uuid.uuid4(), uuid.uuid4()
        with connection.cursor() as cursor:
            for statement in VERIFY_TEMP_TABLES:
                cursor.execute(statement)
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
                "INSERT INTO dab_resource_registry_resource (object_id, service_id, ansible_id, content_type_id, is_partially_migrated) "
                "VALUES (%s, %s, %s, %s, false), (%s, %s, %s, %s, false)",
                [str(AWX_ORG_A), uuid.uuid4(), uuid_a, main_ct.id, str(AWX_ORG_B), uuid.uuid4(), uuid_b, main_ct.id],
            )
            cursor.execute(
                "INSERT INTO main_organization VALUES (%s, 'AWX Org A'), (%s, 'AWX Org B')", [AWX_ORG_A, AWX_ORG_B]
            )
            cursor.execute(
                "INSERT INTO main_unifiedjobtemplate VALUES (11, %s), (12, %s), (13, %s)",
                [AWX_ORG_A, AWX_ORG_B, AWX_ORG_A],
            )
            cursor.execute(
                "INSERT INTO main_unifiedjob VALUES "
                "(1001, 11, %s), (1002, 11, %s), (1003, 12, %s), "
                "(1004, NULL, %s), (1005, 77, %s), (1006, 11, %s), (1007, 11, %s), (1008, 11, %s)",
                [AWX_ORG_A, AWX_ORG_A, AWX_ORG_B, AWX_ORG_A, AWX_ORG_A, AWX_ORG_B, AWX_ORG_A, AWX_ORG_A],
            )
        return {"uuid_a": uuid_a, "uuid_b": uuid_b, "main_ct_id": main_ct.id}

    def _job(self, job_id, template_id, organization_ansible_id):
        return JobData.objects.create(
            job_id=job_id,
            template_name=f"Job {job_id}",
            template_id=template_id,
            organization_ansible_id=organization_ansible_id,
            elapsed=1,
        )

    def _seed_jobs(self, uuids):
        uuid_a, uuid_b = uuids["uuid_a"], uuids["uuid_b"]
        self._job(1001, 11, uuid_a)  # verified: local template matches authoritative ID
        self._job(1002, None, uuid_a)  # missing locally, repairable from authoritative ID
        self._job(1003, 999, uuid_b)  # suspect mismatch, repairable from authoritative ID
        self._job(1004, 11, uuid_a)  # controller job without a template ID
        self._job(1005, 12, uuid_a)  # controller template row missing
        self._job(1006, 11, uuid_b)  # job org != template org (inconsistent mapping)
        self._job(1007, 11, uuid.uuid4())  # registry UUID does not match local org UUID
        self._job(1008, 11, None)  # local org UUID missing
        self._job(1009, None, uuid_a)  # purged from the Controller (no main_unifiedjob row)

    def _run(self, *args):
        out = StringIO()

        def _fail_connection():
            raise AssertionError("default invocation must not connect to the Controller")

        with patch(_CONNECTION_PATCH, _fail_connection):
            call_command("audit_dashboard_template_metadata", *args, stdout=out)
        return out.getvalue()

    def _run_verify(self, *args):
        out = StringIO()
        with patch(_CONNECTION_PATCH, lambda: connection):
            call_command("audit_dashboard_template_metadata", "--verify-controller", *args, stdout=out)
        return out.getvalue()

    def test_default_invocation_stays_local_and_has_no_verify_counts(self, controller_tables):
        self._seed_jobs(controller_tables)

        counts = json.loads(self._run("--json"))

        assert not any(
            key.startswith(("verify_", "verified_", "declined_", "missing_template_id", "suspect_template_id"))
            for key in counts
        )
        assert counts["total_jobs"] == 9

    def test_verify_controller_partitions_every_job_exactly_once(self, controller_tables):
        self._seed_jobs(controller_tables)

        counts = json.loads(self._run_verify("--json"))

        assert counts["verify_total_jobs"] == 9
        assert counts["verified_template_ownership"] == 1
        assert counts["missing_template_id_repairable"] == 1
        assert counts["suspect_template_id_repairable"] == 1
        assert counts["verify_repairable_total"] == 2
        assert counts["declined_controller_template_missing"] == 2  # uj with NULL template id + missing ujt row
        assert counts["declined_inconsistent_org_mapping"] == 1
        assert counts["declined_org_identity_unverified"] == 2  # UUID mismatch + missing local UUID
        assert counts["declined_controller_job_missing"] == 1
        assert counts["verify_declined_total"] == 6
        assert counts["verify_categorized_total"] == 9
        assert counts["verify_categories_sum_to_total"] is True

    def test_verify_counts_repairable_synthetic_links(self, controller_tables):
        self._job(1001, -5, controller_tables["uuid_a"])  # synthetic local ID vs authoritative ID

        counts = json.loads(self._run_verify("--json"))

        assert counts["suspect_template_id_repairable"] == 1
        assert counts["verified_template_ownership"] == 0

    def test_verify_controller_writes_nothing(self, controller_tables):
        self._seed_jobs(controller_tables)
        rows_before = list(JobData.objects.order_by("pk").values_list("pk", "template_id", "organization_ansible_id"))

        self._run_verify("--json")

        assert (
            list(JobData.objects.order_by("pk").values_list("pk", "template_id", "organization_ansible_id"))
            == rows_before
        )

    def test_verify_controller_notes_cover_identity_and_no_repair(self, controller_tables):
        self._seed_jobs(controller_tables)

        counts = json.loads(self._run_verify("--json"))

        assert any("identity" in note and "NOT provenance" in note for note in counts["notes"])
        assert any("nothing was re-linked" in note for note in counts["notes"])

    def test_verify_controller_declines_org_with_ambiguous_registry_uuids(self, controller_tables):
        """An org with >1 distinct registry UUID is declined regardless of registry row order; duplicate identical UUIDs are allowed."""
        ct_id = controller_tables["main_ct_id"]
        uuid_b = controller_tables["uuid_b"]
        extra_uuid = uuid.uuid4()
        with connection.cursor() as cursor:
            # org A gains a second, *distinct* registry UUID -> ambiguous; org B gains a duplicate identical row -> fine
            cursor.execute(
                "INSERT INTO dab_resource_registry_resource (object_id, service_id, ansible_id, content_type_id, is_partially_migrated) "
                "VALUES (%s, %s, %s, %s, false), (%s, %s, %s, %s, false)",
                [str(AWX_ORG_A), uuid.uuid4(), extra_uuid, ct_id, str(AWX_ORG_B), uuid.uuid4(), uuid_b, ct_id],
            )
            cursor.execute(
                "INSERT INTO main_unifiedjob VALUES (2001, 11, %s), (2002, 12, %s), (2003, 11, %s)",
                [AWX_ORG_A, AWX_ORG_B, AWX_ORG_A],
            )
        self._job(2001, 11, controller_tables["uuid_a"])  # org A ambiguous -> declined
        self._job(2002, 12, uuid_b)  # org B duplicated identical UUID -> verified
        self._job(2003, None, controller_tables["uuid_a"])  # ambiguous -> not repairable either

        counts = json.loads(self._run_verify("--json"))

        assert counts["verify_total_jobs"] == 3
        assert counts["verified_template_ownership"] == 1
        assert counts["declined_org_identity_unverified"] == 2
        assert counts["missing_template_id_repairable"] == 0
        assert counts["verify_categories_sum_to_total"] is True

    def test_verify_controller_declines_org_without_registry_row(self, controller_tables):
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO main_organization VALUES (3, 'AWX Org C')")
            cursor.execute("INSERT INTO main_unifiedjobtemplate VALUES (14, 3)")
            cursor.execute("INSERT INTO main_unifiedjob VALUES (2001, 14, 3)")
        self._job(2001, 14, uuid.uuid4())  # no registry row for org 3

        counts = json.loads(self._run_verify("--json"))

        assert counts["verify_total_jobs"] == 1
        assert counts["declined_org_identity_unverified"] == 1
        assert counts["verified_template_ownership"] == 0

    def test_verify_controller_rejects_nonpositive_authoritative_template_id(self, controller_tables):
        """A nonpositive authoritative template ID is not a real Controller identity, even if the template row exists."""
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO main_unifiedjobtemplate VALUES (-7, %s)", [AWX_ORG_A])
            cursor.execute(
                "INSERT INTO main_unifiedjob VALUES (2001, -7, %s), (2002, -7, %s)",
                [AWX_ORG_A, AWX_ORG_A],
            )
        self._job(2001, -7, controller_tables["uuid_a"])  # equal IDs, but nonpositive -> never verified
        self._job(2002, None, controller_tables["uuid_a"])  # not repairable toward a nonpositive ID either

        counts = json.loads(self._run_verify("--json"))

        assert counts["verify_total_jobs"] == 2
        assert counts["verified_template_ownership"] == 0
        assert counts["missing_template_id_repairable"] == 0
        assert counts["suspect_template_id_repairable"] == 0
        assert counts["declined_controller_template_missing"] == 2
        assert counts["verify_categories_sum_to_total"] is True

    def test_verify_controller_batches_jobs(self, controller_tables, monkeypatch):
        from apps.dashboard_reports import controller_verification

        monkeypatch.setattr(controller_verification, "_BATCH_SIZE", 2)
        self._seed_jobs(controller_tables)

        counts = json.loads(self._run_verify("--json"))

        assert counts["verify_total_jobs"] == 9
        assert counts["verify_categories_sum_to_total"] is True

    def test_verify_controller_text_output_reports_verify_counts(self, controller_tables):
        self._seed_jobs(controller_tables)

        out = self._run_verify()

        assert "verified_template_ownership: 1" in out
        assert "verify_categories_sum_to_total: True" in out
        assert "--verify-controller" not in out  # flag is not echoed
