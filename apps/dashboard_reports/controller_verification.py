"""
Read-only Controller verification for dashboard JobData rows.

Live ownership is used only as proof of identity (which template/organization a job
belongs to), never as provenance for stored estimates. Nothing here writes or repairs.
Org identity is compared via the ``main.organization`` content type and the Controller
resource registry — never by name or by local numeric ID alone. Missing, purged or
inconsistent mappings are declined and counted separately from verified rows.
"""

from collections.abc import Iterable
from itertools import batched
from typing import Any

_BATCH_SIZE = 500

_UNIFIED_JOBS_FOR_IDS = "SELECT id, unified_job_template_id, organization_id FROM main_unifiedjob WHERE id = ANY(%s)"
_UNIFIED_TEMPLATES_FOR_IDS = "SELECT id, organization_id FROM main_unifiedjobtemplate WHERE id = ANY(%s)"
# org id -> shared UUID, via main.organization content type + resource registry.
# Rows are collected into sets in Python: an org with >1 distinct registry UUID is
# ambiguous (declined regardless of query order); duplicate identical UUIDs collapse.
_ORG_ANSIBLE_IDS_FOR_IDS = (
    "SELECT o.id, r.ansible_id "
    "FROM main_organization o "
    "JOIN django_content_type dct ON dct.app_label = 'main' AND dct.model = 'organization' "
    "JOIN dab_resource_registry_resource r ON r.content_type_id = dct.id AND r.object_id = o.id::text "
    "WHERE o.id = ANY(%s)"
)


def _rows(db_connection: Any, query: str, params: list[Any]) -> list[tuple]:
    with db_connection.cursor() as cursor:
        cursor.execute(query, params)
        return list(cursor.fetchall())


def verify_controller_ownership(db_connection: Any, jobs: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """
    Verify a stream of JobData rows (``pk``, ``job_id``, ``template_id``,
    ``organization_ansible_id``) against the Controller DB, in batches.

    Returns job-level counters; every job lands in exactly one outcome bucket.
    """
    counts = {
        "verify_total_jobs": 0,
        "verified_template_ownership": 0,
        "missing_template_id_repairable": 0,
        "suspect_template_id_repairable": 0,
        "declined_controller_job_missing": 0,
        "declined_controller_template_missing": 0,
        "declined_inconsistent_org_mapping": 0,
        "declined_org_identity_unverified": 0,
    }
    for batch_tuple in batched(jobs, _BATCH_SIZE):
        batch = list(batch_tuple)
        uj_by_id = {row[0]: row for row in _rows(db_connection, _UNIFIED_JOBS_FOR_IDS, [[j["job_id"] for j in batch]])}
        ujt_ids = [row[1] for row in uj_by_id.values() if row[1] is not None]
        ujt_org_by_id = (
            {row[0]: row[1] for row in _rows(db_connection, _UNIFIED_TEMPLATES_FOR_IDS, [sorted(set(ujt_ids))])}
            if ujt_ids
            else {}
        )
        controller_org_ids = {row[2] for row in uj_by_id.values() if row[2] is not None}
        controller_org_ids.update(org_id for org_id in ujt_org_by_id.values() if org_id is not None)
        registry_uuids_by_org: dict[int, set[str]] = {}
        if controller_org_ids:
            for row in _rows(db_connection, _ORG_ANSIBLE_IDS_FOR_IDS, [sorted(controller_org_ids)]):
                registry_uuids_by_org.setdefault(row[0], set()).add(str(row[1]))

        for job in batch:
            counts["verify_total_jobs"] += 1
            outcome = _verify_job(job, uj_by_id, ujt_org_by_id, registry_uuids_by_org)
            counts[outcome] += 1

    counts["verify_repairable_total"] = (
        counts["missing_template_id_repairable"] + counts["suspect_template_id_repairable"]
    )
    declined = sum(v for k, v in counts.items() if k.startswith("declined_"))
    counts["verify_declined_total"] = declined
    categorized = counts["verified_template_ownership"] + counts["verify_repairable_total"] + declined
    counts["verify_categorized_total"] = categorized
    counts["verify_categories_sum_to_total"] = categorized == counts["verify_total_jobs"]
    return counts


def _verify_job(
    job: dict[str, Any],
    uj_by_id: dict[int, tuple],
    ujt_org_by_id: dict[int, Any],
    registry_uuids_by_org: dict[int, set[str]],
) -> str:
    # org identity must match via registry UUID; never trust name or local numeric ID alone
    outcome = "declined_controller_job_missing"  # purged or never collected from this Controller
    uj = uj_by_id.get(job["job_id"])
    if uj is not None:
        uj_template_id, uj_org_id = uj[1], uj[2]
        if uj_template_id is None or uj_template_id <= 0 or uj_template_id not in ujt_org_by_id:
            # nonpositive authoritative IDs are not real Controller template identities
            outcome = "declined_controller_template_missing"
        else:
            ujt_org_id = ujt_org_by_id[uj_template_id]
            if uj_org_id is None or ujt_org_id is None or uj_org_id != ujt_org_id:
                outcome = "declined_inconsistent_org_mapping"
            else:
                controller_uuids = registry_uuids_by_org.get(uj_org_id)
                local_uuid = job.get("organization_ansible_id")
                if (
                    not controller_uuids
                    or len(controller_uuids) != 1
                    or local_uuid is None
                    or str(local_uuid) != next(iter(controller_uuids))
                ):
                    # ambiguous (>1 distinct registry UUID), missing registry row, or mismatched UUID
                    outcome = "declined_org_identity_unverified"
                else:
                    local_template_id = job.get("template_id")
                    if local_template_id is not None and local_template_id > 0 and local_template_id == uj_template_id:
                        outcome = "verified_template_ownership"
                    elif local_template_id is None:
                        outcome = "missing_template_id_repairable"
                    else:
                        outcome = "suspect_template_id_repairable"
    return outcome
