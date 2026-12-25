"""Safety validation for SQL executed against the DuckDB analytics layer.

Every query produced by the NLP-to-SQL service (or any external caller) must
pass through :class:`SQLValidator` before execution. Defence in depth:

1. Comments are stripped and exactly one statement is allowed.
2. The statement must be a plain ``SELECT`` (CTEs via ``WITH`` are allowed).
3. A deny-list blocks DDL/DML and DuckDB-specific escape hatches
   (``ATTACH``, ``COPY``, ``INSTALL``, ``PRAGMA``, ...).
4. Every referenced table must be on the analytics-schema allow-list. DuckDB's
   own parser lists them, so none can hide behind a comma or in a subquery.
5. A ``LIMIT`` is enforced so a single query cannot return unbounded rows.

On top of this the executing connection is opened read-only, without access to
files, and wrapped in a timeout (see ``nlp_sql_service``), so validation is not
the only barrier.
"""

from __future__ import annotations

import json
import re
from typing import Any

import duckdb
import sqlparse

from src.main.utility.exceptions import SQLValidationError

#: Tables the NLP layer may query — the DuckDB star schema only.
APPROVED_TABLES: frozenset[str] = frozenset(
    {
        "dim_date",
        "dim_customer",
        "dim_product",
        "dim_category",
        "dim_channel",
        "dim_promotion",
        "dim_payment_method",
        "fact_sales",
        "fact_returns",
    }
)

_FORBIDDEN_KEYWORDS = re.compile(
    r"\b("
    r"insert|update|delete|drop|alter|truncate|create|replace|merge|"
    r"grant|revoke|attach|detach|copy|export|import|install|load|call|"
    r"pragma|set|reset|begin|commit|rollback|vacuum|checkpoint|"
    r"read_csv|read_parquet|read_json|glob|sniff_csv"
    r")\b",
    re.IGNORECASE,
)

# Parts of FROM that name no table themselves; what is inside them is checked too.
_HARMLESS_REFERENCES = frozenset({"JOIN", "SUBQUERY", "EMPTY", "EXPRESSION_LIST"})

_LIMIT_PATTERN = re.compile(r"\blimit\s+(\d+)", re.IGNORECASE)


class SQLValidator:
    """Validates that a SQL string is a safe, read-only analytics query."""

    def __init__(self, max_result_rows: int = 500) -> None:
        """Args:
        max_result_rows: LIMIT ceiling enforced on every query.
        """
        if max_result_rows <= 0:
            raise ValueError("max_result_rows must be positive")
        self.max_result_rows = max_result_rows

    def validate(self, sql: str) -> str:
        """Validate ``sql`` and return a sanitized, LIMIT-capped version.

        Raises:
            SQLValidationError: if the query is empty, not a single SELECT,
                references unapproved tables, or contains forbidden keywords.
        """
        if not sql or not sql.strip():
            raise SQLValidationError("Empty SQL statement.")

        cleaned = sqlparse.format(sql, strip_comments=True).strip()
        statements = [s for s in sqlparse.parse(cleaned) if str(s).strip(" ;\n\t")]
        if len(statements) != 1:
            raise SQLValidationError(
                f"Exactly one SQL statement is allowed, found {len(statements)}."
            )

        statement = str(statements[0]).strip().rstrip(";").strip()
        self._assert_select(statement)
        self._assert_no_forbidden_keywords(statement)
        tree = self._parse(statement)
        self._assert_approved_tables(tree)
        return self._enforce_limit(statement, tree)

    def _assert_select(self, statement: str) -> None:
        """Reject anything that is not a SELECT (or WITH ... SELECT)."""
        first_token = statement.split(None, 1)[0].lower() if statement else ""
        if first_token not in {"select", "with"}:
            raise SQLValidationError("Only SELECT queries are permitted.")
        if first_token == "with" and not re.search(r"\bselect\b", statement, re.IGNORECASE):
            raise SQLValidationError("WITH clause must terminate in a SELECT.")

    def _assert_no_forbidden_keywords(self, statement: str) -> None:
        """Deny-list scan across the whole statement (including strings —
        keywords inside literals are rare in analytics questions and blocking
        them errs on the safe side)."""
        match = _FORBIDDEN_KEYWORDS.search(statement)
        if match:
            raise SQLValidationError(
                f"Forbidden keyword detected: {match.group(1).upper()!r}."
            )

    @staticmethod
    def _parse(statement: str) -> dict[str, Any]:
        """Parse with DuckDB itself, so the checks see what will really run."""
        with duckdb.connect(":memory:") as parser:
            row = parser.execute("SELECT json_serialize_sql(?::VARCHAR)", [statement]).fetchone()
        parsed = json.loads(row[0])
        if parsed["error"] or len(parsed["statements"]) != 1:
            raise SQLValidationError("The SQL is not one valid SELECT statement.")
        return parsed["statements"][0]["node"]

    def _assert_approved_tables(self, node: Any, visible: frozenset[str] = APPROVED_TABLES) -> None:
        """Every table in the parsed query must be on the allow-list.

        ``visible`` grows with each CTE, so a CTE can be used by the queries
        after it but not inside its own definition, where the same name still
        means a real table.
        """
        if isinstance(node, list):
            for item in node:
                self._assert_approved_tables(item, visible)
        if not isinstance(node, dict):
            return
        for cte in (node.get("cte_map") or {}).get("map", []):
            self._assert_approved_tables(cte["value"], visible)
            visible = visible | {cte["key"].lower()}
        if "sample" in node and "alias" in node:  # a table reference
            self._assert_table_reference(node, visible)
        for key, value in node.items():
            if key != "cte_map":
                self._assert_approved_tables(value, visible)

    @staticmethod
    def _assert_table_reference(node: dict[str, Any], visible: frozenset[str]) -> None:
        """Allow approved tables, CTEs, joins and subqueries; refuse the rest."""
        if node["type"] in _HARMLESS_REFERENCES:
            return
        if node["type"] != "BASE_TABLE":
            raise SQLValidationError("Only the approved analytics tables can be queried.")
        parts = (node["catalog_name"], node["schema_name"], node["table_name"])
        qualified = ".".join(part for part in parts if part)
        name = node["table_name"].lower()
        if qualified.lower() == f"main.{name}":
            allowed = name in APPROVED_TABLES
        else:
            allowed = qualified.lower() == name and name in visible
        if not allowed:
            raise SQLValidationError(
                f"Table {qualified!r} is not in the approved analytics schema."
            )

    def _enforce_limit(self, statement: str, tree: dict[str, Any]) -> str:
        """Return the statement with its outermost LIMIT at or below the ceiling.

        Every candidate is parsed again before it is trusted. Editing SQL as
        text can miss: the number may sit inside a string, and an appended
        LIMIT may end up inside a comment.
        """
        if self._is_capped(tree):
            return statement
        cap = f"LIMIT {self.max_result_rows}"
        candidates = [f"{statement} {cap}"]
        for last in list(_LIMIT_PATTERN.finditer(statement))[-1:]:
            candidates.append(statement[:last.start()] + cap + statement[last.end():])
        candidates.append(f"SELECT * FROM (\n{statement}\n) AS capped {cap}")
        for candidate in candidates:
            try:
                if self._is_capped(self._parse(candidate)):
                    return candidate
            except SQLValidationError:
                continue
        raise SQLValidationError("The number of rows could not be limited.")

    def _is_capped(self, tree: dict[str, Any]) -> bool:
        """Whether the outermost LIMIT is a plain number within the ceiling."""
        for modifier in tree["modifiers"]:
            if modifier["type"] == "LIMIT_MODIFIER" and modifier["limit"]:
                requested = (modifier["limit"].get("value") or {}).get("value")
                return isinstance(requested, int) and requested <= self.max_result_rows
        return False
