"""
Read-only audit of dashboard JobData rows linked to TemplateMetadata.

Reports COUNTS only, intended to be run before and after the one-shot
``repair_dashboard_template_metadata_links`` task to measure what it fixed and
what it cannot fix. It never writes to the database, never schedules tasks and never
matches rows by name: matching touches only stored positive ``template_id`` values and the
synthetic (negative) placeholder IDs the collector assigns to metadata created without a
Controller ID. The default invocation never connects to any Controller/AWX database; only
the opt-in ``--verify-controller`` flag reads it (still read-only).

JobData rows are partitioned into mutually exclusive categories that sum to the
total row count:

- ``missing_job_template_id``: no Controller template ID stored on the job.
- ``null_template_metadata``: job carries a template ID but no metadata link.
- ``synthetic_metadata``: linked metadata has a synthetic (``template_id <= 0``)
  placeholder ID.
- ``positive_mismatch``: linked metadata has a positive template ID different
  from the job's own (the only category the repair task re-links).
- ``matched``: linked metadata has a positive template ID equal to the job's own.

With ``--verify-controller`` (opt-in, off by default) the command additionally verifies
each job against the live Controller database and reports job-level COUNTS. Shared org
identity is compared via the ``main.organization`` content type and the Controller
resource registry — never by name or local numeric ID alone. Missing/purged Controller
rows, inconsistent organization mappings and unverifiable org identities are declined and
counted separately from verified rows; nothing is written or repaired. Controller-verified
ownership proves identity only, NOT provenance of stored estimates or metadata.

``matched`` and the shared-reference counts below do NOT prove provenance: a job
whose IDs match may still have been re-linked by name, and a shared metadata row
may aggregate costs and estimates from several templates (time savings cannot be
split back out). The counts are diagnostics, not evidence of correct linkage.
"""

import json
from typing import Any

from django.core.management.base import BaseCommand
from django.db.models import Count, F

from apps.dashboard_reports.models import JobData, TemplateMetadata

_NOTES = [
    "Matching positive template IDs do not prove provenance; IDs only show the rows were linked by ID or promoted by name.",
    "repair_dashboard_template_metadata_links only re-links positive_mismatch rows; missing_job_template_id, "
    "null_template_metadata and synthetic_metadata rows are not handled by it.",
]

_VERIFY_NOTES = [
    "Controller verification proves current ownership/identity only, NOT provenance of stored estimates or metadata.",
    "Repairable counts are diagnostics only; nothing was re-linked, overwritten or repaired.",
    "Org identity is compared via the main.organization content type and the Controller resource registry, "
    "not by name or local numeric organization ID alone.",
]


def _audit_counts() -> dict[str, Any]:
    """Return the audit as a plain dict of counters (aggregate queries only, no writes)."""
    jobs = JobData.objects.all()
    total_jobs = jobs.count()
    missing_job_template_id = jobs.filter(template_id__isnull=True).count()
    null_template_metadata = jobs.filter(template_id__isnull=False, template_metadata__isnull=True).count()
    synthetic_metadata = jobs.filter(template_id__isnull=False, template_metadata__template_id__lte=0).count()
    positive_mismatch = (
        jobs.filter(template_id__isnull=False, template_metadata__template_id__gt=0)
        .exclude(template_id=F("template_metadata__template_id"))
        .count()
    )
    matched = jobs.filter(
        template_id__isnull=False,
        template_metadata__template_id__gt=0,
        template_metadata__template_id=F("template_id"),
    ).count()
    categorized_total = (
        missing_job_template_id + null_template_metadata + synthetic_metadata + positive_mismatch + matched
    )

    def _shared(field: str) -> tuple[int, int]:
        """Count metadata rows linked by jobs with >1 distinct non-null ``field``, and the jobs on them."""
        unordered = jobs.order_by()
        competing = (
            unordered.filter(template_metadata__isnull=False, **{f"{field}__isnull": False})
            .values("template_metadata_id")
            .annotate(distinct_values=Count(field, distinct=True))
            .filter(distinct_values__gt=1)
        )
        metadata_rows = competing.count()
        shared_jobs = unordered.filter(template_metadata_id__in=competing.values("template_metadata_id")).count()
        return metadata_rows, shared_jobs

    metadata_shared_across_template_ids, jobs_on_metadata_shared_across_template_ids = _shared("template_id")
    metadata_shared_across_organization_ids, jobs_on_metadata_shared_across_organization_ids = _shared(
        "organization_id"
    )

    return {
        "total_jobs": total_jobs,
        "missing_job_template_id": missing_job_template_id,
        "null_template_metadata": null_template_metadata,
        "synthetic_metadata": synthetic_metadata,
        "positive_mismatch": positive_mismatch,
        "matched": matched,
        "categorized_total": categorized_total,
        "categories_sum_to_total": categorized_total == total_jobs,
        "metadata_shared_across_template_ids": metadata_shared_across_template_ids,
        "jobs_on_metadata_shared_across_template_ids": jobs_on_metadata_shared_across_template_ids,
        "metadata_shared_across_organization_ids": metadata_shared_across_organization_ids,
        "jobs_on_metadata_shared_across_organization_ids": jobs_on_metadata_shared_across_organization_ids,
        "template_metadata_rows": TemplateMetadata.objects.count(),
        "synthetic_template_metadata_rows": TemplateMetadata.objects.filter(template_id__lte=0).count(),
        "notes": list(_NOTES),
    }


def _controller_connection():
    from apps.tasks.utils import get_db_connection

    return get_db_connection("awx")


def _verify_controller_counts() -> dict[str, Any]:
    """Verify JobData rows against the live Controller; counts only, no writes."""
    from apps.dashboard_reports.controller_verification import verify_controller_ownership

    jobs = (
        JobData.objects.order_by("pk")
        .values("pk", "job_id", "template_id", "organization_ansible_id")
        .iterator(chunk_size=500)
    )
    return verify_controller_ownership(_controller_connection(), jobs)


class Command(BaseCommand):
    """Print read-only COUNTS of dashboard template-metadata linkage categories."""

    help = (
        "Read-only COUNTS of dashboard JobData/TemplateMetadata linkage (safe vs unresolved rows). "
        "Intended to be run before and after repair_dashboard_template_metadata_links. "
        "Writes nothing, schedules nothing and does not match by name. "
        "Default invocation is local only; --verify-controller additionally reads the Controller database."
    )

    def add_arguments(self, parser):
        """Add command line arguments."""
        parser.add_argument(
            "--json",
            action="store_true",
            help="Emit the counts as a single JSON object instead of human-readable lines.",
        )
        parser.add_argument(
            "--verify-controller",
            action="store_true",
            help="Additionally verify jobs against the live Controller database (read-only; "
            "counts only, never repairs). Off by default: default invocation stays local only.",
        )

    def handle(self, *args: Any, **options: Any):
        """Run the audit and print the counts."""
        counts = _audit_counts()
        if options["verify_controller"]:
            counts.update(_verify_controller_counts())
            counts["notes"] = [*counts["notes"], *_VERIFY_NOTES]
        if options["json"]:
            self.stdout.write(json.dumps(counts, indent=2, sort_keys=False))
            return
        for key, value in counts.items():
            if key == "notes":
                continue
            self.stdout.write(f"{key}: {value}")
        self.stdout.write("notes:")
        for note in counts["notes"]:
            self.stdout.write(f"- {note}")
