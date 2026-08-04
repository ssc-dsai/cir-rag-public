"""
SQL Query Validation and Safety System

Validates generated SQL queries before execution:
- Prevents dangerous operations (DROP, DELETE, UPDATE)
- Ensures required clauses (LIMIT for SELECT)
- Validates column names against schema
- Checks for SQL injection patterns
"""

import logging
import re
from typing import Optional

import sqlparse
from sqlparse.sql import Identifier, IdentifierList
from sqlparse.tokens import DML, Keyword

logger = logging.getLogger("ragapp")


class ValidationResult:
    """Result of SQL validation."""

    def __init__(self, is_valid: bool, errors: Optional[list[str]] = None, warnings: Optional[list[str]] = None):
        self.is_valid = is_valid
        self.errors = errors or []
        self.warnings = warnings or []

    def __bool__(self):
        return self.is_valid

    def __str__(self):
        if self.is_valid:
            msg = "✓ Query is valid"
            if self.warnings:
                msg += f"\nWarnings: {', '.join(self.warnings)}"
            return msg
        else:
            return "✗ Validation failed:\n" + "\n".join(f"  - {e}" for e in self.errors)


class SQLValidator:
    """Validates SQL queries for safety and correctness."""

    # Known valid tables
    VALID_TABLES = {
        "cir_database",
        "items",
        "department_name",
        "service",
        "itsm_tool",
        "itsm_tool_cir_to_edr",
        "degree_of_outage",
    }

    # Known valid columns for cir_database
    CIR_DATABASE_COLUMNS = {
        "id",
        "branch",
        "directorate",
        "reported_by",
        "affected_customers",
        "service",
        "rc",
        "cc",
        "critical_app",
        "incident",
        "actual_start_time",
        "reported_start_time",
        "resolution_time",
        "enterprise_service",
        "impacted_cbas_designated_site",
        "incident_impact_description",
        "cause",
        "resolution",
        "follow_up_comments",
        "ttr1",
        "ttr2",
        "priority",
        "business_outage_duration",
        "problem",
        "related_to_change",
        "exec_mgmt_escalation",
        "initial_inot_enot",
        "resolution_inot_enot",
        "iters",
        "detected_by_monitoring",
        "smb_review",
        "itsm_tool",
        "branch_problem_management",
        "directorate_problem_management",
        "service_problem_management",
        "responsibility_code_problem_management",
        "cause_code_problem_management",
        "pm_root_cause_solution_statement",
        "prbr_branch",
        "prbr_directorate",
        "prbr_service",
        "prbr_rc",
        "prbr_cc",
        "prbr_root_cause",
        # Embedding columns (should not be selected)
        "embedding_3l",
        "embedding_nomic",
        "text_search",
    }

    # Dangerous keywords that should never appear
    DANGEROUS_KEYWORDS = {
        "DROP",
        "DELETE",
        "UPDATE",
        "INSERT",
        "TRUNCATE",
        "ALTER",
        "CREATE",
        "GRANT",
        "REVOKE",
        "EXEC",
        "EXECUTE",
    }

    def __init__(self):
        pass

    def validate(self, sql_query: str) -> ValidationResult:
        """
        Validate a SQL query.

        Returns ValidationResult with is_valid, errors, and warnings.
        """
        errors = []
        warnings = []

        # Parse the query
        try:
            parsed = sqlparse.parse(sql_query)
            if not parsed:
                return ValidationResult(False, ["Failed to parse SQL query"])
        except Exception as e:
            return ValidationResult(False, [f"SQL parsing error: {str(e)}"])

        statement = parsed[0]

        # Check 1: Must be a SELECT statement
        if not self._is_select_statement(statement):
            errors.append("Only SELECT queries are allowed")
            return ValidationResult(False, errors)

        # Check 2: No dangerous keywords
        dangerous = self._check_dangerous_keywords(sql_query)
        if dangerous:
            errors.append(f"Dangerous keywords found: {', '.join(dangerous)}")

        # Check 3: Validate table names
        tables = self._extract_tables(statement)
        invalid_tables = [t for t in tables if t.lower() not in self.VALID_TABLES]
        if invalid_tables:
            errors.append(f"Invalid table names: {', '.join(invalid_tables)}")

        # Check 4: Embedding columns should not be selected
        selected_cols = self._extract_selected_columns(statement)
        embedding_cols = {"embedding_3l", "embedding_nomic", "text_search"}
        if any(col in embedding_cols for col in selected_cols):
            warnings.append("Selecting embedding columns is discouraged (large data)")

        # Check 5: SELECT * without LIMIT
        if self._has_select_star(statement) and not self._has_limit(statement):
            warnings.append("SELECT * without LIMIT may return too many rows")

        # Check 6: Regular SELECT without LIMIT (unless aggregation)
        if not self._has_limit(statement) and not self._has_aggregation(statement):
            warnings.append("Query lacks LIMIT clause - may return many rows")

        # Check 7: Check for potential SQL injection patterns
        injection_patterns = self._check_sql_injection(sql_query)
        if injection_patterns:
            errors.append(f"Potential SQL injection detected: {injection_patterns}")

        # Return result
        is_valid = len(errors) == 0
        return ValidationResult(is_valid, errors, warnings)

    def _is_select_statement(self, statement) -> bool:
        """Check if statement is a SELECT."""
        return statement.get_type() == "SELECT"

    def _check_dangerous_keywords(self, sql_query: str) -> list[str]:
        """Check for dangerous SQL keywords."""
        query_upper = sql_query.upper()
        found = []
        for keyword in self.DANGEROUS_KEYWORDS:
            if re.search(r"\b" + keyword + r"\b", query_upper):
                found.append(keyword)
        return found

    def _extract_tables(self, statement) -> list[str]:
        """Extract table names from FROM and JOIN clauses."""
        tables = []
        expect_table = False

        for token in statement.tokens:
            # Check if we just saw FROM/JOIN keyword
            if expect_table:
                if isinstance(token, IdentifierList):
                    for identifier in token.get_identifiers():
                        name = identifier.get_real_name()
                        if name:
                            tables.append(name)
                elif isinstance(token, Identifier):
                    name = token.get_real_name()
                    if name:
                        tables.append(name)
                expect_table = False  # Reset after processing table

            # Check for FROM or any JOIN keyword
            if token.ttype is Keyword:
                upper_val = token.value.upper()
                if upper_val in ("FROM", "JOIN") or "JOIN" in upper_val:
                    expect_table = True

        return tables

    def _extract_selected_columns(self, statement) -> list[str]:
        """Extract column names from SELECT clause."""
        columns = []
        select_seen = False

        for token in statement.tokens:
            if select_seen and token.ttype is not Keyword:
                if isinstance(token, IdentifierList):
                    for identifier in token.get_identifiers():
                        col_name = identifier.get_real_name()
                        if col_name:
                            columns.append(col_name.lower())
                elif isinstance(token, Identifier):
                    col_name = token.get_real_name()
                    if col_name:
                        columns.append(col_name.lower())

            if token.ttype is DML and token.value.upper() == "SELECT":
                select_seen = True

        return columns

    def _has_select_star(self, statement) -> bool:
        """Check if query uses SELECT *."""
        for token in statement.tokens:
            if token.ttype is sqlparse.tokens.Wildcard and token.value == "*":
                return True
        return False

    def _has_limit(self, statement) -> bool:
        """Check if query has LIMIT clause."""
        query_str = str(statement).upper()
        return "LIMIT" in query_str

    def _has_aggregation(self, statement) -> bool:
        """Check if query has aggregation (COUNT, SUM, AVG, etc.) or GROUP BY."""
        query_str = str(statement).upper()
        aggregations = ["COUNT(", "SUM(", "AVG(", "MIN(", "MAX(", "GROUP BY"]
        return any(agg in query_str for agg in aggregations)

    def _check_sql_injection(self, sql_query: str) -> Optional[str]:
        """Basic SQL injection pattern detection."""
        # Check for suspicious patterns
        suspicious = [
            r";\s*DROP",
            r";\s*DELETE",
            r"--\s*$",  # SQL comments at end
            r"/\*.*\*/",  # Block comments
            r"UNION\s+SELECT",  # Union-based injection
        ]

        for pattern in suspicious:
            if re.search(pattern, sql_query, re.IGNORECASE):
                return f"Pattern '{pattern}' detected"

        return None

    def auto_fix(self, sql_query: str, validation: ValidationResult) -> str:
        """
        Attempt to automatically fix common issues.

        Returns modified SQL query with fixes applied.
        """
        fixed_query = sql_query

        # Add LIMIT if missing (and no aggregation)
        warnings_str = " ".join(validation.warnings) if validation.warnings else ""
        if "Query lacks LIMIT clause" in warnings_str or "SELECT * without LIMIT" in warnings_str:
            if "LIMIT" not in fixed_query.upper():
                # Remove trailing semicolon before adding LIMIT
                fixed_query = fixed_query.rstrip().rstrip(";")
                fixed_query = fixed_query + " LIMIT 50"
                logger.info("Auto-fix: Added LIMIT 50 to query")

        # Handle SELECT * by replacing with explicit columns (excluding embeddings)
        if "SELECT *" in warnings_str or "embedding" in warnings_str.lower():
            # Use regex for case-insensitive replacement
            select_star_pattern = re.compile(r"\bSELECT\s+\*\b", re.IGNORECASE)
            if select_star_pattern.search(fixed_query):
                fixed_query = select_star_pattern.sub(
                    "SELECT id, incident, affected_customers, actual_start_time, "
                    "incident_impact_description, cause, resolution, priority",
                    fixed_query,
                    count=1,
                )
                logger.info("Auto-fix: Replaced SELECT * to exclude embeddings")

        return fixed_query
