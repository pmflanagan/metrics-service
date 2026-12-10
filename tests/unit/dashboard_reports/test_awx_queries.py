import uuid
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from apps.dashboard_reports import awx_queries
from apps.dashboard_reports.awx_queries import AWXQuery, _execute_count_query, _execute_db_query


@pytest.mark.unit
class TestExecuteDbQuery:
    """Unit tests for _execute_db_query helper."""

    def test_returns_columns_and_rows(self):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.__enter__ = MagicMock(return_value=mock_cursor)
        mock_cursor.__exit__ = MagicMock(return_value=False)
        mock_cursor.description = [("id",), ("name",)]
        mock_cursor.fetchall.return_value = [(1, "Org")]
        mock_conn.cursor.return_value = mock_cursor

        columns, data = _execute_db_query(mock_conn, "SELECT id, name FROM t", [])

        assert columns == ["id", "name"]
        assert data == [(1, "Org")]
        mock_cursor.execute.assert_called_once_with("SELECT id, name FROM t", [])

    def test_passes_params_to_execute(self):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.__enter__ = MagicMock(return_value=mock_cursor)
        mock_cursor.__exit__ = MagicMock(return_value=False)
        mock_cursor.description = []
        mock_cursor.fetchall.return_value = []
        mock_conn.cursor.return_value = mock_cursor

        _execute_db_query(mock_conn, "SELECT 1 WHERE id = %s", [42])

        mock_cursor.execute.assert_called_once_with("SELECT 1 WHERE id = %s", [42])


@pytest.mark.unit
class TestExecuteCountQuery:
    """Unit tests for _execute_count_query helper."""

    def test_returns_integer_count(self):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.__enter__ = MagicMock(return_value=mock_cursor)
        mock_cursor.__exit__ = MagicMock(return_value=False)
        mock_cursor.fetchone.return_value = (7,)
        mock_conn.cursor.return_value = mock_cursor

        result = _execute_count_query(mock_conn, "SELECT COUNT(*) FROM t", [])

        assert result == 7
        assert isinstance(result, int)

    def test_returns_zero_for_empty_table(self):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.__enter__ = MagicMock(return_value=mock_cursor)
        mock_cursor.__exit__ = MagicMock(return_value=False)
        mock_cursor.fetchone.return_value = (0,)
        mock_conn.cursor.return_value = mock_cursor

        result = _execute_count_query(mock_conn, "SELECT COUNT(*) FROM t", [])

        assert result == 0


@pytest.mark.unit
class TestAWXQueries:
    def test_build_where_clause_none(self):
        clause, params = awx_queries._build_where_clause("", None, None)
        assert clause == ""
        assert params == []

    def test_build_where_clause_search(self):
        clause, params = awx_queries._build_where_clause("x.", "foo", None)
        assert clause == " WHERE x.name ilike %s ESCAPE E'\\\\'"
        assert params == ["%foo%"]

    def test_build_where_clause_pk(self):
        clause, params = awx_queries._build_where_clause("y.", None, 42)
        assert clause == " WHERE y.id = %s"
        assert params == [42]

    def test_build_where_clause_both(self):
        clause, params = awx_queries._build_where_clause("z.", "bar", 7)
        assert clause == " WHERE z.name ilike %s ESCAPE E'\\\\' AND z.id = %s"
        assert params == ["%bar%", 7]

    def test_format_id_name_rows(self):
        rows = [(1, "A"), (2, "B")]
        result = awx_queries.format_id_name_rows(rows)
        assert result == [{"id": 1, "name": "A"}, {"id": 2, "name": "B"}]

    @patch("apps.dashboard_reports.awx_queries._execute_db_query")
    def test_fetch_data_from_db(self, mock_exec):
        mock_exec.return_value = (["id", "name"], [(1, "X")])
        db_conn = MagicMock()
        rows, total = awx_queries.fetch_data_from_db(
            AWXQuery.ORGANIZATIONS, join_alias="", db_connection=db_conn, search_str=None, pk=None
        )
        assert rows == [(1, "X")]
        assert total == 1  # len(rows) when no limit
        mock_exec.assert_called()

    @patch("apps.dashboard_reports.awx_queries._execute_db_query")
    @patch("apps.dashboard_reports.awx_queries._execute_count_query")
    def test_fetch_data_from_db_with_limit(self, mock_count, mock_exec):
        mock_count.return_value = 42
        mock_exec.return_value = (["id", "name"], [(1, "X"), (2, "Y")])
        db_conn = MagicMock()
        rows, total = awx_queries.fetch_data_from_db(
            AWXQuery.ORGANIZATIONS,
            join_alias="",
            db_connection=db_conn,
            search_str=None,
            pk=None,
            limit=10,
            offset=0,
        )
        assert rows == [(1, "X"), (2, "Y")]
        assert total == 42
        mock_count.assert_called_once()
        mock_exec.assert_called_once()

    @patch("apps.dashboard_reports.awx_queries.fetch_data_from_db")
    def test_fetch_id_name_success(self, mock_fetch):
        mock_fetch.return_value = ([(3, "C")], 1)
        items, total = awx_queries.fetch_id_name(AWXQuery.ORGANIZATIONS, error_msg="err", db_connection=MagicMock())
        assert items == [{"id": 3, "name": "C"}]
        assert total == 1

    @patch("apps.dashboard_reports.awx_queries.fetch_data_from_db")
    def test_fetch_id_name_error(self, mock_fetch):
        mock_fetch.side_effect = Exception("fail")
        with pytest.raises(Exception, match="fail"):
            awx_queries.fetch_id_name(AWXQuery.ORGANIZATIONS, error_msg="err", db_connection=MagicMock())

    @patch("apps.dashboard_reports.awx_queries.fetch_id_name")
    def test_fetch_organizations(self, mock_fetch):
        mock_fetch.return_value = ([{"id": 1, "name": "Org"}], 1)
        items, total = awx_queries.fetch_organizations(db_connection=MagicMock())
        assert items == [{"id": 1, "name": "Org"}]
        assert total == 1

    @patch("apps.dashboard_reports.awx_queries.fetch_id_name")
    def test_fetch_templates(self, mock_fetch):
        mock_fetch.return_value = ([{"id": 2, "name": "Tpl"}], 1)
        items, total = awx_queries.fetch_templates(db_connection=MagicMock())
        assert items == [{"id": 2, "name": "Tpl"}]
        assert total == 1

    @patch("apps.dashboard_reports.awx_queries.fetch_id_name")
    def test_fetch_projects(self, mock_fetch):
        mock_fetch.return_value = ([{"id": 3, "name": "Prj"}], 1)
        items, total = awx_queries.fetch_projects(db_connection=MagicMock())
        assert items == [{"id": 3, "name": "Prj"}]
        assert total == 1

    def test_format_label_rows_unique_names(self):
        rows = [(1, "Lbl", "OrgA"), (2, "Other", "OrgB")]
        result = awx_queries.format_label_rows(rows, duplicate_names=set())
        assert result == [{"id": 1, "name": "Lbl"}, {"id": 2, "name": "Other"}]

    def test_format_label_rows_disambiguates_duplicates(self):
        rows = [(1, "prod", "OrgA"), (2, "prod", "OrgB"), (3, "prod", "OrgC"), (4, "staging", "OrgA")]
        result = awx_queries.format_label_rows(rows, duplicate_names={"prod"})
        assert result == [
            {"id": 1, "name": "prod (OrgA)"},
            {"id": 2, "name": "prod (OrgB)"},
            {"id": 3, "name": "prod (OrgC)"},
            {"id": 4, "name": "staging"},
        ]

    def test_format_label_rows_uses_provided_duplicate_names_not_page_contents(self):
        """A single-row page must still be disambiguated if its name is a known duplicate overall."""
        rows = [(2, "prod", "OrgB")]
        result = awx_queries.format_label_rows(rows, duplicate_names={"prod"})
        assert result == [{"id": 2, "name": "prod (OrgB)"}]

    @patch("apps.dashboard_reports.awx_queries._fetch_duplicate_label_names")
    @patch("apps.dashboard_reports.awx_queries.fetch_data_from_db")
    def test_fetch_labels(self, mock_fetch, mock_dupes):
        mock_fetch.return_value = ([(4, "Lbl", "OrgA")], 1)
        mock_dupes.return_value = set()
        items, total = awx_queries.fetch_labels(db_connection=MagicMock())
        assert items == [{"id": 4, "name": "Lbl"}]
        assert total == 1

    @patch("apps.dashboard_reports.awx_queries._fetch_duplicate_label_names")
    @patch("apps.dashboard_reports.awx_queries.fetch_data_from_db")
    def test_fetch_labels_dedupes_duplicate_names_by_organization(self, mock_fetch, mock_dupes):
        mock_fetch.return_value = ([(1, "prod", "OrgA"), (2, "prod", "OrgB")], 2)
        mock_dupes.return_value = {"prod"}
        items, total = awx_queries.fetch_labels(db_connection=MagicMock())
        assert items == [{"id": 1, "name": "prod (OrgA)"}, {"id": 2, "name": "prod (OrgB)"}]
        assert total == 2

    @patch("apps.dashboard_reports.awx_queries._fetch_duplicate_label_names")
    @patch("apps.dashboard_reports.awx_queries.fetch_data_from_db")
    def test_fetch_labels_dedupe_stays_consistent_across_pages(self, mock_fetch, mock_dupes):
        """Regression test: a duplicate name split across pages (limit=1) must be disambiguated on
        every page, since duplicate detection is computed from the full dataset, not the page."""
        mock_dupes.return_value = {"prod"}

        mock_fetch.return_value = ([(1, "prod", "OrgA")], 2)
        page_one, total_one = awx_queries.fetch_labels(db_connection=MagicMock(), limit=1, offset=0)
        assert page_one == [{"id": 1, "name": "prod (OrgA)"}]
        assert total_one == 2

        mock_fetch.return_value = ([(2, "prod", "OrgB")], 2)
        page_two, total_two = awx_queries.fetch_labels(db_connection=MagicMock(), limit=1, offset=1)
        assert page_two == [{"id": 2, "name": "prod (OrgB)"}]
        assert total_two == 2

    @patch("apps.dashboard_reports.awx_queries._fetch_duplicate_label_names")
    @patch("apps.dashboard_reports.awx_queries.fetch_data_from_db")
    def test_fetch_labels_error(self, mock_fetch, mock_dupes):
        mock_fetch.side_effect = Exception("fail")
        with pytest.raises(Exception, match="fail"):
            awx_queries.fetch_labels(db_connection=MagicMock())

    def test_fetch_duplicate_label_names(self):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.__enter__ = MagicMock(return_value=mock_cursor)
        mock_cursor.__exit__ = MagicMock(return_value=False)
        mock_cursor.fetchall.return_value = [("prod",)]
        mock_conn.cursor.return_value = mock_cursor

        result = awx_queries._fetch_duplicate_label_names(mock_conn, "l.", None, None)

        assert result == {"prod"}
        executed_query = mock_cursor.execute.call_args[0][0]
        assert "GROUP BY name HAVING COUNT(*) > 1" in executed_query
        assert "LIMIT" not in executed_query

    def test_labels_query_joins_organization(self):
        """LABELS must join main_organization so org name is available to disambiguate duplicates."""
        assert "main_label l" in AWXQuery.LABELS.value
        assert "JOIN main_organization o" in AWXQuery.LABELS.value
        assert "organization_name" in AWXQuery.LABELS.value


@pytest.mark.unit
class TestFetchJobTypesForIds:
    @staticmethod
    def _connection(rows):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.__enter__ = MagicMock(return_value=mock_cursor)
        mock_cursor.__exit__ = MagicMock(return_value=False)
        mock_cursor.fetchall.return_value = rows
        mock_conn.cursor.return_value = mock_cursor
        return mock_conn, mock_cursor

    def test_returns_model_names_for_requested_ids(self):
        """Returns the Controller model mapped to each requested unified-job ID."""
        mock_conn, mock_cursor = self._connection([(11, "job"), (12, "systemjob")])

        result = awx_queries.fetch_job_types_for_ids(mock_conn, [11, 12])

        assert result == {11: "job", 12: "systemjob"}
        mock_cursor.execute.assert_called_once_with(AWXQuery.JOB_TYPES_FOR_IDS.value, [[11, 12]])

    def test_empty_ids_skip_the_query(self):
        """Avoids a Controller database query when no job IDs are requested."""
        mock_conn, _ = self._connection([])

        assert awx_queries.fetch_job_types_for_ids(mock_conn, []) == {}
        mock_conn.cursor.assert_not_called()

    def test_query_joins_content_type_for_unified_jobs(self):
        """Uses Django content types to resolve Controller unified-job model names."""
        query = AWXQuery.JOB_TYPES_FOR_IDS.value
        assert "FROM main_unifiedjob uj" in query
        assert "JOIN django_content_type dct" in query
        assert "uj.polymorphic_ctype_id" in query
        assert "WHERE uj.id = ANY(%s)" in query


def _mock_connection(rows=()):
    """Build a mock AWX connection/cursor returning the given rows."""
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_cursor.__enter__ = MagicMock(return_value=mock_cursor)
    mock_cursor.__exit__ = MagicMock(return_value=False)
    mock_cursor.description = [("id",)]
    mock_cursor.fetchall.return_value = list(rows)
    mock_conn.cursor.return_value = mock_cursor
    return mock_conn, mock_cursor


@pytest.mark.unit
class TestNormalizeAllowedOrganizationIds:
    def test_none_passes_through(self):
        assert awx_queries._normalize_allowed_organization_ids(None) is None

    def test_deduplicates_preserving_order(self):
        assert awx_queries._normalize_allowed_organization_ids([3, 1, 3, 2, 1]) == [3, 1, 2]

    def test_coerces_numeric_strings(self):
        assert awx_queries._normalize_allowed_organization_ids(["4", 5]) == [4, 5]

    def test_rejects_non_integer_values(self):
        with pytest.raises(ValueError, match="allowed_organization_ids"):
            awx_queries._normalize_allowed_organization_ids(["not-an-int"])

    def test_rejects_none_items(self):
        with pytest.raises(ValueError, match="allowed_organization_ids"):
            awx_queries._normalize_allowed_organization_ids([None])


@pytest.mark.unit
class TestBuildWhereClauseScoping:
    def test_scoped_clause_uses_any(self):
        clause, params = awx_queries._build_where_clause(
            "l.", None, None, org_column="l.organization_id", allowed_organization_ids=[3, 4]
        )
        assert clause == " WHERE l.organization_id = ANY(%s)"
        assert params == [[3, 4]]

    def test_scoped_clause_combines_with_search_and_pk(self):
        clause, params = awx_queries._build_where_clause(
            "ujt.", "foo", 7, org_column="ujt.organization_id", allowed_organization_ids=[1, 2]
        )
        assert clause == " WHERE ujt.name ilike %s ESCAPE E'\\\\' AND ujt.id = %s AND ujt.organization_id = ANY(%s)"
        assert params == ["%foo%", 7, [1, 2]]

    def test_scoping_requires_org_column(self):
        with pytest.raises(ValueError, match="org_column"):
            awx_queries._build_where_clause("", None, None, allowed_organization_ids=[1])

    def test_unscoped_behavior_unchanged(self):
        clause, params = awx_queries._build_where_clause("y.", None, 42)
        assert clause == " WHERE y.id = %s"
        assert params == [42]


@pytest.mark.unit
class TestOrgScopedOptionQueries:
    """Filter-option list/retrieve/count queries scoped to server-derived org IDs."""

    @patch("apps.dashboard_reports.awx_queries._execute_db_query")
    @patch("apps.dashboard_reports.awx_queries._execute_count_query")
    def test_templates_scoped_and_counted(self, mock_count, mock_exec):
        mock_count.return_value = 5
        mock_exec.return_value = (["id", "name"], [(9, "Tpl")])
        db_conn = MagicMock()

        rows, total = awx_queries.fetch_templates(
            db_connection=db_conn, limit=5, offset=10, allowed_organization_ids=[1, 2]
        )

        assert rows == [{"id": 9, "name": "Tpl"}]
        assert total == 5
        _, count_query, count_params = mock_count.call_args.args
        assert "ujt.organization_id = ANY(%s)" in count_query
        assert count_params == [[1, 2]]
        _, data_query, data_params = mock_exec.call_args.args
        assert "ujt.organization_id = ANY(%s)" in data_query
        assert data_params == [[1, 2], 5, 10]

    @patch("apps.dashboard_reports.awx_queries._execute_db_query")
    def test_organizations_scoped_by_own_id(self, mock_exec):
        mock_exec.return_value = (["id", "name"], [(1, "Org A")])

        items, total = awx_queries.fetch_organizations(db_connection=MagicMock(), allowed_organization_ids=[1])

        _, query, params = mock_exec.call_args.args
        assert "id = ANY(%s)" in query
        assert "organization_id" not in query
        assert params == [[1]]
        assert items == [{"id": 1, "name": "Org A"}]
        assert total == 1

    @patch("apps.dashboard_reports.awx_queries._execute_db_query")
    def test_projects_scoped(self, mock_exec):
        mock_exec.return_value = (["id", "name"], [(3, "Prj")])

        awx_queries.fetch_projects(db_connection=MagicMock(), allowed_organization_ids=[8])

        _, query, params = mock_exec.call_args.args
        assert "ujt.organization_id = ANY(%s)" in query
        assert params == [[8]]

    @patch("apps.dashboard_reports.awx_queries._execute_db_query")
    def test_labels_scoped(self, mock_exec):
        mock_exec.return_value = (["id", "name", "organization_name"], [(4, "Lbl", "Org A")])

        awx_queries.fetch_labels(db_connection=MagicMock(), allowed_organization_ids=[2])

        _, query, params = mock_exec.call_args.args
        assert "l.organization_id = ANY(%s)" in query
        assert params == [[2]]

    @patch("apps.dashboard_reports.awx_queries._execute_db_query")
    def test_scoped_retrieve_by_pk(self, mock_exec):
        mock_exec.return_value = (["id", "name"], [(9, "Tpl")])

        awx_queries.fetch_templates(db_connection=MagicMock(), pk=9, allowed_organization_ids=[1, 2])

        _, query, params = mock_exec.call_args.args
        assert "ujt.id = %s" in query
        assert "ujt.organization_id = ANY(%s)" in query
        assert params == [9, [1, 2]]

    def test_empty_allowed_ids_returns_no_results_without_query(self):
        with (
            patch("apps.dashboard_reports.awx_queries._execute_count_query") as mock_count,
            patch("apps.dashboard_reports.awx_queries._execute_db_query") as mock_exec,
        ):
            rows, total = awx_queries.fetch_templates(
                db_connection=MagicMock(), limit=10, offset=0, allowed_organization_ids=[]
            )

        assert rows == []
        assert total == 0
        mock_count.assert_not_called()
        mock_exec.assert_not_called()

    def test_empty_allowed_ids_retrieve_returns_nothing_without_query(self):
        with patch("apps.dashboard_reports.awx_queries._execute_db_query") as mock_exec:
            items, total = awx_queries.fetch_organizations(db_connection=MagicMock(), pk=5, allowed_organization_ids=[])

        assert items == []
        assert total == 0
        mock_exec.assert_not_called()

    def test_scoping_unsupported_query_fails_closed(self):
        with pytest.raises(ValueError, match="not supported"):
            awx_queries.fetch_data_from_db(
                AWXQuery.RETENTION_SETTINGS, join_alias="s.", db_connection=MagicMock(), allowed_organization_ids=[1]
            )

    @patch("apps.dashboard_reports.awx_queries._execute_db_query")
    def test_none_preserves_unscoped_sql(self, mock_exec):
        mock_exec.return_value = (["id", "name"], [(1, "Org")])

        awx_queries.fetch_organizations(db_connection=MagicMock())

        _, query, params = mock_exec.call_args.args
        assert "ANY(%s)" not in query
        assert params == []


@pytest.mark.unit
class TestScopedLabelDuplicates:
    def test_duplicate_names_query_is_scoped(self):
        mock_conn, mock_cursor = _mock_connection(rows=[("prod",)])

        result = awx_queries._fetch_duplicate_label_names(mock_conn, "l.", None, None, allowed_organization_ids=[5])

        assert result == {"prod"}
        executed_query, params = mock_cursor.execute.call_args.args
        assert "l.organization_id = ANY(%s)" in executed_query
        assert params == [[5]]

    def test_duplicate_names_empty_allowed_ids_skips_query(self):
        mock_conn, _ = _mock_connection()

        result = awx_queries._fetch_duplicate_label_names(mock_conn, "l.", None, None, allowed_organization_ids=[])

        assert result == set()
        mock_conn.cursor.assert_not_called()

    def test_duplicate_names_unscoped_by_default(self):
        mock_conn, mock_cursor = _mock_connection(rows=[("prod",)])

        awx_queries._fetch_duplicate_label_names(mock_conn, "l.", None, None)

        executed_query, params = mock_cursor.execute.call_args.args
        assert "organization_id = ANY" not in executed_query
        assert params == []

    @patch("apps.dashboard_reports.awx_queries._fetch_duplicate_label_names")
    @patch("apps.dashboard_reports.awx_queries.fetch_data_from_db")
    def test_fetch_labels_forwards_allowed_ids_to_duplicate_detection(self, mock_fetch, mock_dupes):
        mock_fetch.return_value = ([(1, "prod", "Org A")], 1)
        mock_dupes.return_value = set()

        awx_queries.fetch_labels(db_connection=MagicMock(), allowed_organization_ids=[3, 4])

        assert mock_dupes.call_args.kwargs["allowed_organization_ids"] == [3, 4]

    @patch("apps.dashboard_reports.awx_queries._execute_db_query")
    def test_fetch_labels_empty_allowed_ids_skips_queries(self, mock_exec):
        items, total = awx_queries.fetch_labels(db_connection=MagicMock(), allowed_organization_ids=[])

        assert items == []
        assert total == 0
        mock_exec.assert_not_called()


@pytest.mark.unit
class TestFetchAllowedOrganizationIds:
    def test_none_returns_none_without_query(self):
        mock_conn, _ = _mock_connection()

        assert awx_queries.fetch_allowed_organization_ids(mock_conn, None) is None
        mock_conn.cursor.assert_not_called()

    def test_empty_uuids_return_empty_list_without_query(self):
        mock_conn, _ = _mock_connection()

        assert awx_queries.fetch_allowed_organization_ids(mock_conn, []) == []
        mock_conn.cursor.assert_not_called()

    def test_resolves_uuids_via_resource_registry_lookup(self):
        uuid_a, uuid_b = uuid.uuid4(), uuid.uuid4()
        mock_conn, mock_cursor = _mock_connection(rows=[(11,), (12,)])

        result = awx_queries.fetch_allowed_organization_ids(mock_conn, [uuid_a, uuid_b])

        assert result == [11, 12]
        query, params = mock_cursor.execute.call_args.args
        assert "FROM main_organization o" in query
        assert "JOIN django_content_type dct ON dct.app_label = 'main' AND dct.model = 'organization'" in query
        assert "dab_resource_registry_resource r ON r.content_type_id = dct.id AND r.object_id = o.id::text" in query
        assert "r.ansible_id = ANY(%s)" in query
        assert params == [[uuid_a, uuid_b]]

    def test_accepts_uuid_strings_and_deduplicates(self):
        uuid_a = uuid.uuid4()
        mock_conn, mock_cursor = _mock_connection(rows=[(7,)])

        result = awx_queries.fetch_allowed_organization_ids(mock_conn, [str(uuid_a), uuid_a])

        assert result == [7]
        params = mock_cursor.execute.call_args.args[1]
        assert params == [[uuid_a]]

    def test_unmatched_uuids_yield_no_ids(self):
        mock_conn, _ = _mock_connection(rows=[])

        assert awx_queries.fetch_allowed_organization_ids(mock_conn, [uuid.uuid4()]) == []

    def test_malformed_uuid_raises_without_query(self):
        mock_conn, _ = _mock_connection()

        with pytest.raises(ValueError, match="UUID"):
            awx_queries.fetch_allowed_organization_ids(mock_conn, ["not-a-uuid"])

        mock_conn.cursor.assert_not_called()


@pytest.mark.unit
class TestFetchIdsMatchingSearchScoping:
    FIELD_ORG_COLUMNS = {
        "organization": "id = ANY(%s)",
        "template": "ujt.organization_id = ANY(%s)",
        "project": "ujt.organization_id = ANY(%s)",
        "label": "l.organization_id = ANY(%s)",
    }

    def test_scoped_query_restricts_inner_option_query(self):
        for field, org_column in self.FIELD_ORG_COLUMNS.items():
            with patch("apps.dashboard_reports.awx_queries._execute_db_query") as mock_exec:
                mock_exec.return_value = (["id"], [(11,)])

                result = awx_queries.fetch_ids_matching_search(
                    field, ["foo"], MagicMock(), allowed_organization_ids=[1, 2]
                )

            _, query, params = mock_exec.call_args.args
            assert org_column in query
            assert params == [[1, 2], ["%foo%"]]
            assert result == {11}

    def test_empty_allowed_ids_returns_empty_set_without_query(self):
        with patch("apps.dashboard_reports.awx_queries._execute_db_query") as mock_exec:
            result = awx_queries.fetch_ids_matching_search(
                "template", ["foo"], MagicMock(), allowed_organization_ids=[]
            )

        assert result == set()
        mock_exec.assert_not_called()

    def test_none_preserves_unscoped_query(self):
        with patch("apps.dashboard_reports.awx_queries._execute_db_query") as mock_exec:
            mock_exec.return_value = (["id"], [(5,)])

            result = awx_queries.fetch_ids_matching_search("label", ["foo"], MagicMock())

        _, query, params = mock_exec.call_args.args
        assert "organization_id = ANY" not in query
        assert "ILIKE ANY(%s)" in query
        assert params == [["%foo%"]]
        assert result == {5}

    def test_scoped_search_passes_valid_ids_through(self):
        with patch("apps.dashboard_reports.awx_queries._execute_db_query") as mock_exec:
            mock_exec.return_value = (["id"], [])

            mixed_ids: Any = [7, "8"]  # numeric strings are coerced, like any sequence input
            awx_queries.fetch_ids_matching_search(
                "organization", ["a"], MagicMock(), allowed_organization_ids=mixed_ids
            )

        params = mock_exec.call_args.args[2]
        assert params == [[7, 8], ["%a%"]]


# Temporary copies of the AWX tables the scoped queries read, created in the test database.
# django_content_type and dab_resource_registry_resource shadow the real DAB tables for the
# session (TEMP tables win name resolution), so no shared state is touched.
SCOPED_TEMP_TABLES = [
    "CREATE TEMP TABLE IF NOT EXISTS main_organization (id integer PRIMARY KEY, name text NOT NULL)",
    "CREATE TEMP TABLE IF NOT EXISTS django_content_type (id integer PRIMARY KEY, app_label text NOT NULL, model text NOT NULL)",
    "CREATE TEMP TABLE IF NOT EXISTS dab_resource_registry_resource (content_type_id integer NOT NULL, object_id text NOT NULL, ansible_id uuid NOT NULL)",
    "CREATE TEMP TABLE IF NOT EXISTS main_unifiedjobtemplate (id integer PRIMARY KEY, name text NOT NULL, organization_id integer NULL)",
    "CREATE TEMP TABLE IF NOT EXISTS main_jobtemplate (unifiedjobtemplate_ptr_id integer PRIMARY KEY)",
    "CREATE TEMP TABLE IF NOT EXISTS main_project (unifiedjobtemplate_ptr_id integer PRIMARY KEY)",
    "CREATE TEMP TABLE IF NOT EXISTS main_label (id integer PRIMARY KEY, name text NOT NULL, organization_id integer NOT NULL)",
]
SCOPED_TEMP_TABLE_NAMES = [
    "main_organization",
    "django_content_type",
    "dab_resource_registry_resource",
    "main_unifiedjobtemplate",
    "main_jobtemplate",
    "main_project",
    "main_label",
]

UUID_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
UUID_B = uuid.UUID("22222222-2222-2222-2222-222222222222")
UUID_WRONG_TYPE = uuid.UUID("33333333-3333-3333-3333-333333333333")


@pytest.fixture
def awx_option_tables(db):
    """Seed temporary AWX tables with org-scoped rows and return the connection to use in queries."""
    from django.db import connection

    with connection.cursor() as cursor:
        for statement in SCOPED_TEMP_TABLES:
            cursor.execute(statement)
        for table in SCOPED_TEMP_TABLE_NAMES:
            cursor.execute(f"DELETE FROM {table}")  # noqa: S608 table names come from the hardcoded SCOPED_TEMP_TABLE_NAMES list
        cursor.execute("INSERT INTO main_organization VALUES (1, 'Org A'), (2, 'Org B'), (3, 'Org C')")
        cursor.execute("INSERT INTO django_content_type VALUES (1, 'main', 'organization'), (2, 'main', 'jobtemplate')")
        cursor.execute("INSERT INTO dab_resource_registry_resource VALUES (1, '1', %s)", [UUID_A])
        cursor.execute("INSERT INTO dab_resource_registry_resource VALUES (1, '2', %s)", [UUID_B])
        # Same-UUID rows registered under the wrong content type must not resolve an organization.
        cursor.execute("INSERT INTO dab_resource_registry_resource VALUES (2, '3', %s)", [UUID_A])
        cursor.execute("INSERT INTO dab_resource_registry_resource VALUES (2, '2', %s)", [UUID_WRONG_TYPE])
        cursor.execute(
            "INSERT INTO main_unifiedjobtemplate VALUES "
            "(1, 'Template A', 1), (2, 'Template B', 2), (3, 'Template C', 3), (4, 'Global Template', NULL)"
        )
        cursor.execute("INSERT INTO main_jobtemplate VALUES (1), (2), (3), (4)")
        cursor.execute(
            "INSERT INTO main_unifiedjobtemplate VALUES (101, 'Project A', 1), (102, 'Project B', 2), (103, 'Project C', 3)"
        )
        cursor.execute("INSERT INTO main_project VALUES (101), (102), (103)")
        cursor.execute("INSERT INTO main_label VALUES (1, 'prod', 1), (2, 'prod', 3), (3, 'uniquelabel', 2)")
    return connection


@pytest.mark.unit
@pytest.mark.django_db
class TestOrgScopingOnPostgres:
    """Scoped option queries exercised against real SQL (temporary AWX tables)."""

    def test_resolver_maps_shared_uuids_to_organization_ids(self, awx_option_tables):
        result = awx_queries.fetch_allowed_organization_ids(awx_option_tables, [UUID_A, UUID_B])

        assert result is not None
        assert sorted(result) == [1, 2]

    def test_resolver_ignores_resources_registered_under_another_content_type(self, awx_option_tables):
        assert awx_queries.fetch_allowed_organization_ids(awx_option_tables, [UUID_WRONG_TYPE]) == []
        # UUID_A has registry rows under both content types; only the main.organization row counts.
        assert awx_queries.fetch_allowed_organization_ids(awx_option_tables, [UUID_A]) == [1]

    def test_scoped_organizations_list(self, awx_option_tables):
        items, total = awx_queries.fetch_organizations(db_connection=awx_option_tables, allowed_organization_ids=[1, 3])

        assert {item["id"] for item in items} == {1, 3}
        assert total == 2

    def test_scoped_templates_exclude_other_and_unowned_rows(self, awx_option_tables):
        items, total = awx_queries.fetch_templates(db_connection=awx_option_tables, allowed_organization_ids=[1])

        assert items == [{"id": 1, "name": "Template A"}]
        assert total == 1

    def test_unscoped_templates_include_everything(self, awx_option_tables):
        items, total = awx_queries.fetch_templates(db_connection=awx_option_tables)

        assert {item["id"] for item in items} == {1, 2, 3, 4}
        assert total == 4

    def test_scoped_templates_count_excludes_unowned(self, awx_option_tables):
        items, total = awx_queries.fetch_templates(
            db_connection=awx_option_tables, allowed_organization_ids=[1, 2, 3], limit=10, offset=0
        )

        assert {item["id"] for item in items} == {1, 2, 3}
        assert total == 3

    def test_scoped_projects(self, awx_option_tables):
        items, total = awx_queries.fetch_projects(db_connection=awx_option_tables, allowed_organization_ids=[2])

        assert items == [{"id": 102, "name": "Project B"}]
        assert total == 1

    def test_scoped_labels_duplicate_detection_limited_to_authorized_orgs(self, awx_option_tables):
        # 'prod' exists in org A and org C: with org A authorized only, no disambiguation suffix leaks org C.
        items, total = awx_queries.fetch_labels(db_connection=awx_option_tables, allowed_organization_ids=[1])

        assert items == [{"id": 1, "name": "prod"}]
        assert total == 1

    def test_scoped_labels_duplicate_detection_within_authorized_orgs(self, awx_option_tables):
        items, total = awx_queries.fetch_labels(db_connection=awx_option_tables, allowed_organization_ids=[1, 3])

        assert items == [{"id": 1, "name": "prod (Org A)"}, {"id": 2, "name": "prod (Org C)"}]
        assert total == 2

    def test_scoped_search_matching_restricts_to_authorized_orgs(self, awx_option_tables):
        ids = awx_queries.fetch_ids_matching_search(
            "template", ["Template"], awx_option_tables, allowed_organization_ids=[2]
        )

        assert ids == {2}

    def test_scoped_search_matching_labels(self, awx_option_tables):
        ids = awx_queries.fetch_ids_matching_search("label", ["prod"], awx_option_tables, allowed_organization_ids=[3])

        assert ids == {2}
