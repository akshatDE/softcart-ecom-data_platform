"""Security tests for the NLP-to-SQL validation layer.

Unit tests over :class:`SQLValidator`. They need no server and no Ollama, only
DuckDB in memory or in a temp folder, so this file always runs and acts as the
regression suite for the safety guarantees of the /nlp/query endpoint.
"""

from __future__ import annotations

import duckdb
import pytest

from src.main.databases.duckdb_connector import DuckDBConnector
from src.main.utility.exceptions import ETLError, SQLValidationError
from src.main.utility.sql_validator import APPROVED_TABLES, SQLValidator


@pytest.fixture()
def validator() -> SQLValidator:
    """Validator with a small row ceiling to make LIMIT behaviour visible."""
    return SQLValidator(max_result_rows=100)


class TestSelectOnly:
    """Only read queries may pass."""

    @pytest.mark.parametrize(
        "sql",
        [
            "INSERT INTO fact_sales VALUES (1)",
            "UPDATE dim_customer SET email = 'x'",
            "DELETE FROM fact_sales",
            "DROP TABLE dim_product",
            "ALTER TABLE fact_sales ADD COLUMN x INT",
            "TRUNCATE fact_sales",
            "CREATE TABLE evil (x INT)",
            "GRANT ALL ON fact_sales TO public",
        ],
    )
    def test_write_statements_rejected(self, validator: SQLValidator, sql: str) -> None:
        with pytest.raises(SQLValidationError):
            validator.validate(sql)

    def test_plain_select_allowed(self, validator: SQLValidator) -> None:
        sql = validator.validate("SELECT product_name FROM dim_product")
        assert sql.startswith("SELECT")

    def test_cte_select_allowed(self, validator: SQLValidator) -> None:
        sql = validator.validate(
            "WITH spend AS (SELECT customer_key, SUM(net_revenue) AS s "
            "FROM fact_sales GROUP BY 1) SELECT * FROM spend"
        )
        assert "WITH" in sql.upper()

    def test_empty_sql_rejected(self, validator: SQLValidator) -> None:
        with pytest.raises(SQLValidationError):
            validator.validate("   ")


class TestInjectionResistance:
    """Classic injection shapes must be blocked."""

    def test_stacked_statements_rejected(self, validator: SQLValidator) -> None:
        with pytest.raises(SQLValidationError):
            validator.validate("SELECT * FROM fact_sales; DROP TABLE fact_sales")

    def test_comment_hidden_payload_rejected(self, validator: SQLValidator) -> None:
        # Comment stripping must not let a second statement sneak through.
        with pytest.raises(SQLValidationError):
            validator.validate("SELECT 1 FROM fact_sales -- x\n; DELETE FROM fact_sales")

    def test_forbidden_keyword_anywhere_rejected(self, validator: SQLValidator) -> None:
        with pytest.raises(SQLValidationError):
            validator.validate(
                "SELECT * FROM fact_sales WHERE 1 = (SELECT 1) AND 'a' = 'a' "
                "UNION SELECT * FROM read_csv('/etc/passwd')"
            )

    @pytest.mark.parametrize(
        "sql",
        [
            "ATTACH '/tmp/other.db' AS other",
            "COPY fact_sales TO '/tmp/out.csv'",
            "PRAGMA database_list",
            "INSTALL httpfs",
            "SET memory_limit='1GB'",
            "CALL pragma_table_info('fact_sales')",
        ],
    )
    def test_duckdb_escape_hatches_rejected(self, validator: SQLValidator, sql: str) -> None:
        with pytest.raises(SQLValidationError):
            validator.validate(sql)


class TestTableAllowList:
    """Only the approved star schema is queryable."""

    def test_unknown_table_rejected(self, validator: SQLValidator) -> None:
        with pytest.raises(SQLValidationError):
            validator.validate("SELECT * FROM pipeline_runs")

    def test_system_catalog_rejected(self, validator: SQLValidator) -> None:
        with pytest.raises(SQLValidationError):
            validator.validate("SELECT * FROM information_schema.tables")

    def test_all_approved_tables_pass(self, validator: SQLValidator) -> None:
        for table in APPROVED_TABLES:
            assert validator.validate(f"SELECT * FROM {table}")

    def test_joins_across_approved_tables_pass(self, validator: SQLValidator) -> None:
        sql = validator.validate(
            "SELECT c.category_name, SUM(f.net_revenue) FROM fact_sales f "
            "JOIN dim_category c USING (category_key) GROUP BY 1"
        )
        assert "fact_sales" in sql

    def test_join_to_unapproved_table_rejected(self, validator: SQLValidator) -> None:
        with pytest.raises(SQLValidationError):
            validator.validate(
                "SELECT * FROM fact_sales f JOIN secret_table s ON f.order_id = s.id"
            )


    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT p.run_id FROM fact_sales f, pipeline_runs p",
            "SELECT t.table_name FROM dim_channel c, information_schema.tables t",
            "SELECT s.name FROM dim_channel c, duckdb_settings() s",
            "SELECT x.content FROM dim_channel c, read_text('/etc/hostname') x",
            "SELECT x.* FROM dim_channel c, read_csv_auto('/etc/passwd') x",
            "SELECT x.* FROM dim_channel c, '/tmp/file.csv' x",
            "SELECT c.*, (SELECT MAX(run_id) FROM pipeline_runs) FROM dim_channel c",
            "WITH pipeline_runs AS (SELECT * FROM pipeline_runs) SELECT * FROM pipeline_runs",
            "SELECT * FROM information_schema.dim_date",
        ],
    )
    def test_every_table_reference_is_checked(self, validator: SQLValidator, sql: str) -> None:
        with pytest.raises(SQLValidationError):
            validator.validate(sql)

    def test_comma_join_of_approved_tables_passes(self, validator: SQLValidator) -> None:
        assert validator.validate(
            "SELECT * FROM fact_sales f, dim_channel c WHERE f.channel_key = c.channel_key"
        )


class TestRowLimits:
    """Every query is capped."""

    def test_limit_appended_when_missing(self, validator: SQLValidator) -> None:
        sql = validator.validate("SELECT * FROM dim_product")
        assert sql.endswith("LIMIT 100")

    def test_existing_small_limit_preserved(self, validator: SQLValidator) -> None:
        sql = validator.validate("SELECT * FROM dim_product LIMIT 10")
        assert "LIMIT 10" in sql

    def test_oversized_limit_capped(self, validator: SQLValidator) -> None:
        sql = validator.validate("SELECT * FROM dim_product LIMIT 999999")
        assert "LIMIT 100" in sql and "999999" not in sql

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT * FROM fact_sales WHERE channel_key IN "
            "(SELECT channel_key FROM dim_channel LIMIT 6)",
            "SELECT * FROM fact_sales UNION ALL (SELECT * FROM fact_sales LIMIT 5)",
            "SELECT * FROM fact_sales LIMIT 100_000",
            "SELECT * FROM fact_sales LIMIT 1e5",
            "SELECT * FROM fact_sales LIMIT 90%",
            "SELECT * FROM fact_sales OFFSET 10",
            "SELECT * FROM fact_sales WHERE 'limit 5' = 'limit 5'",
            # sqlparse reads the backslash as an escape and keeps the "--".
            "SELECT 'a\\' AS x, f.* FROM fact_sales f --'",
        ],
    )
    def test_no_query_returns_more_than_the_cap(self, validator: SQLValidator, sql: str) -> None:
        with duckdb.connect(":memory:") as db:
            db.execute("CREATE TABLE dim_channel AS SELECT range AS channel_key FROM range(6)")
            db.execute(
                "CREATE TABLE fact_sales AS "
                "SELECT range AS sales_key, range % 6 AS channel_key FROM range(1000)"
            )
            assert len(db.execute(validator.validate(sql)).fetchall()) <= 100


class TestReadOnlyConnection:
    """The database refuses what validation might miss."""

    def test_reader_cannot_open_files(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("SOFTCART_DUCKDB__DATABASE_PATH", str(tmp_path / "test.duckdb"))
        writer = DuckDBConnector()
        writer.execute_script("CREATE TABLE dim_channel (channel_key INTEGER)")
        writer.close()
        private = tmp_path / "private.txt"
        private.write_text("secret", encoding="utf-8")
        reader = DuckDBConnector(read_only=True)
        try:
            with pytest.raises(ETLError):
                reader.query_df(f"SELECT content FROM read_text('{private}')")
        finally:
            reader.close()
