import logging
from typing import Any, Optional, Union

import numpy as np
from openai import AsyncAzureOpenAI, AsyncOpenAI
from sqlalchemy import Float, Integer, column, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from fastapi_app.api_models import Filter
from fastapi_app.embeddings import compute_text_embedding
from fastapi_app.postgres_models import Incident

logger = logging.getLogger("ragapp")

# Valid columns from sql_validator.py CIR_DATABASE_COLUMNS
VALID_COLUMNS = {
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
    "cluster_id",
    "extracted_entities",
    "embedding_3l",
    "embedding_nomic",
    "text_search",
}

VALID_OPERATORS = {"=", "<", ">", "<=", ">=", "<>", "!=", "LIKE", "ILIKE", "IN"}

VALID_AGG_FUNCTIONS = {"COUNT", "SUM", "AVG", "MIN", "MAX"}

VALID_ENTITY_TYPES = {"sites", "systems", "technologies", "keywords"}


class PostgresSearcher:
    def __init__(
        self,
        db_session: AsyncSession,
        openai_embed_client: Union[AsyncOpenAI, AsyncAzureOpenAI],
        embed_deployment: Optional[str],  # Not needed for non-Azure OpenAI or for retrieval_mode="text"
        embed_model: str,
        embed_dimensions: Optional[int],
        embedding_column: str,
    ):
        self.db_session = db_session
        self.openai_embed_client = openai_embed_client
        self.embed_model = embed_model
        self.embed_deployment = embed_deployment
        self.embed_dimensions = embed_dimensions
        self.embedding_column = embedding_column
        self._last_executed_sql = ""

    def _validate_column(self, column: str) -> str:
        """Validate column name against whitelist to prevent SQL injection."""
        if column.lower() not in VALID_COLUMNS:
            raise ValueError(f"Invalid column name: {column}")
        return column

    def _validate_operator(self, operator: str) -> str:
        """Validate SQL operator against whitelist to prevent SQL injection."""
        if operator.upper() not in VALID_OPERATORS:
            raise ValueError(f"Invalid operator: {operator}")
        return operator

    def _validate_agg_function(self, agg_function: str) -> str:
        """Validate aggregation function against whitelist to prevent SQL injection."""
        if agg_function.upper() not in VALID_AGG_FUNCTIONS:
            raise ValueError(f"Invalid aggregation function: {agg_function}")
        return agg_function.upper()

    def _validate_entity_type(self, entity_type: str) -> str:
        """Validate entity type against whitelist to prevent SQL injection."""
        if entity_type.lower() not in VALID_ENTITY_TYPES:
            raise ValueError(f"Invalid entity type: {entity_type}")
        return entity_type.lower()

    def build_filter_clause(self, filters: Optional[list[Filter]]) -> tuple[str, str, dict[str, Any]]:
        """
        Build parameterized filter clauses to prevent SQL injection.

        Returns:
            Tuple of (WHERE clause, AND clause, parameters dict)
        """
        if filters is None:
            return "", "", {}
        filter_clauses = []
        params: dict[str, Any] = {}
        for i, filter in enumerate(filters):
            # Validate column and operator
            column = self._validate_column(filter.column)
            operator = self._validate_operator(filter.comparison_operator)

            # Use parameterized placeholder
            param_name = f"filter_{i}"
            filter_clauses.append(f"{column} {operator} :{param_name}")
            params[param_name] = filter.value

        filter_clause = " AND ".join(filter_clauses)
        if len(filter_clause) > 0:
            return f"WHERE {filter_clause}", f"AND {filter_clause}", params
        return "", "", {}

    async def search(
        self,
        query_text: Optional[str],
        query_vector: list[float],
        top: int = 5,
        filters: Optional[list[Filter]] = None,
        score_threshold: float = 0.0,
    ):
        """
        Search incidents using hybrid (vector + full-text) search.

        Args:
            query_text: Text query for full-text search
            query_vector: Vector embedding for semantic search
            top: Maximum number of results to return
            filters: Additional filters (date, customer, etc.)
            score_threshold: Minimum score threshold (0.0-1.0). Only results with score >= threshold are returned.
                           Default: 0.0 (no filtering)
                           Recommended: 0.01-0.05 for quality filtering

        Returns:
            List of Incident models ordered by score (DESC), then actual_start_time (DESC)
        """
        filter_clause_where, filter_clause_and, filter_params = self.build_filter_clause(filters)
        table_name = Incident.__tablename__  # Item.__tablename__
        vector_query = f"""
            SELECT id, RANK () OVER (
                ORDER BY {self.embedding_column} <=> :embedding, actual_start_time DESC
            ) AS rank
                FROM {table_name}
                {filter_clause_where}
                ORDER BY {self.embedding_column} <=> :embedding, actual_start_time DESC
            """
        fulltext_query = f"""
            SELECT id, RANK () OVER (
                ORDER BY ts_rank_cd(to_tsvector('english', text_search), query) DESC,
                         actual_start_time DESC
            )
                FROM {table_name}, plainto_tsquery('english', :query) query
                WHERE to_tsvector('english', text_search) @@ query {filter_clause_and}
                ORDER BY ts_rank_cd(to_tsvector('english', text_search), query) DESC,
                         actual_start_time DESC
            """

        # Hybrid query with score threshold filtering and proper ordering
        hybrid_query = f"""
        WITH vector_search AS (
            {vector_query}
        ),
        fulltext_search AS (
            {fulltext_query}
        ),
        scored_results AS (
            SELECT
                COALESCE(vector_search.id, fulltext_search.id) AS id,
                COALESCE(1.0 / (:k + vector_search.rank), 0.0) +
                COALESCE(1.0 / (:k + fulltext_search.rank), 0.0) AS score
            FROM vector_search
            FULL OUTER JOIN fulltext_search ON vector_search.id = fulltext_search.id
            WHERE (COALESCE(1.0 / (:k + vector_search.rank), 0.0) +
                   COALESCE(1.0 / (:k + fulltext_search.rank), 0.0)) >= :score_threshold
        )
        SELECT scored_results.id, scored_results.score, {table_name}.actual_start_time
        FROM scored_results
        JOIN {table_name} ON scored_results.id = {table_name}.id
        ORDER BY scored_results.score DESC, {table_name}.actual_start_time DESC
        """

        if query_text is not None and len(query_vector) > 0:
            sql = text(hybrid_query).columns(column("id", Integer), column("score", Float), column("actual_start_time"))
        elif len(query_vector) > 0:
            sql = text(vector_query).columns(column("id", Integer), column("rank", Integer))
        elif query_text is not None:
            sql = text(fulltext_query).columns(column("id", Integer), column("rank", Integer))
        else:
            raise ValueError("Both query text and query vector are empty")

        search_mode = "hybrid" if query_text and len(query_vector) > 0 else "vector" if len(query_vector) > 0 else "fulltext"
        logger.info(f"Semantic search: mode={search_mode}, query='{query_text}', top={top}, score_threshold={score_threshold}")
        logger.info(f"Semantic search SQL: {str(sql)}")
        self._last_executed_sql = str(sql)
        try:
            results = (
                await self.db_session.execute(
                    sql,
                    {
                        "embedding": np.array(query_vector),
                        "query": query_text,
                        "k": 60,
                        "score_threshold": score_threshold,
                        **filter_params,
                    },
                )
            ).fetchall()
        except Exception:
            await self.db_session.rollback()
            raise
        logger.info(f"Semantic search returned {len(results)} total matches, returning top {min(top, len(results))}")
        # Convert results to SQLAlchemy models and attach scores
        row_models = []
        for row in results[:top]:
            id = row[0]  # First column is always id
            score = row[1] if len(row) > 1 else None  # Second column is score (for hybrid queries)
            item = await self.db_session.execute(select(Incident).where(Incident.id == id))
            incident = item.scalar()
            if incident and score is not None:
                # Attach score as a temporary attribute for RAG similarity reporting
                incident._rag_score = float(score)
            row_models.append(incident)
        if row_models and hasattr(row_models[0], "_rag_score"):
            scores = [m._rag_score for m in row_models if hasattr(m, "_rag_score")]
            if scores:
                logger.info(f"Semantic search scores: min={min(scores):.4f}, max={max(scores):.4f}, avg={sum(scores)/len(scores):.4f}")
        return row_models

    async def execute_aggregation_query(
        self,
        query: str,
        params: Optional[dict[str, Any]] = None,
    ) -> list[dict[str, Any]]:
        """
        Execute aggregation queries (COUNT, GROUP BY, SUM, etc.) and return results as dictionaries.

        Args:
            query: SQL query with aggregation functions
            params: Query parameters

        Returns:
            List of dictionaries with column names as keys
        """
        if params is None:
            params = {}

        sql = text(query)
        self._last_executed_sql = str(sql)
        try:
            result = await self.db_session.execute(sql, params)
            rows = result.fetchall()
        except Exception:
            await self.db_session.rollback()
            raise

        return [dict(row._mapping) for row in rows]

    async def count_records(
        self,
        table_name: str = None,
        filters: Optional[list[Filter]] = None,
        group_by: Optional[list[str]] = None,
        having: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """
        Count records with optional grouping and filtering.

        Args:
            table_name: Table to count from (defaults to incidents)
            filters: WHERE conditions
            group_by: Columns to group by
            having: HAVING clause for grouped results (NOTE: currently disabled for security)
        """
        if table_name is None:
            table_name = Incident.__tablename__

        # Validate group_by columns
        validated_group_by = []
        if group_by:
            for col in group_by:
                validated_group_by.append(self._validate_column(col))

        # Build base query
        if validated_group_by:
            select_cols = ", ".join(validated_group_by) + ", COUNT(*) as count"
            query = f"SELECT {select_cols} FROM {table_name}"
        else:
            query = f"SELECT COUNT(*) as count FROM {table_name}"

        # Add parameterized filters
        params: dict[str, Any] = {}
        filter_conditions = []
        if filters:
            for i, filter_obj in enumerate(filters):
                column = self._validate_column(filter_obj.column)
                operator = self._validate_operator(filter_obj.comparison_operator)
                param_name = f"filter_{i}"
                filter_conditions.append(f"{column} {operator} :{param_name}")
                params[param_name] = filter_obj.value

                # Handle date range filters
                if hasattr(filter_obj, "end_value") and filter_obj.end_value:
                    end_param_name = f"filter_{i}_end"
                    filter_conditions.append(f"{column} <= :{end_param_name}")
                    params[end_param_name] = filter_obj.end_value

        if filter_conditions:
            query += f" WHERE {' AND '.join(filter_conditions)}"

        # Add GROUP BY
        if validated_group_by:
            query += f" GROUP BY {', '.join(validated_group_by)}"

        # HAVING clause disabled for security - would need careful validation
        # if having:
        #     query += f" HAVING {having}"

        return await self.execute_aggregation_query(query, params)

    async def aggregate_by_column(
        self,
        column: str,
        agg_function: str = "COUNT",
        agg_column: str = "*",
        table_name: str = None,
        filters: Optional[list[Filter]] = None,
        order_by: Optional[str] = None,
        limit: Optional[int] = None,
        duration_unit: Optional[str] = None,
        exclude_nulls: bool = True,
    ) -> list[dict[str, Any]]:
        """
        Aggregate data by a specific column.

        Args:
            column: Column to group by
            agg_function: Aggregation function (COUNT, SUM, AVG, MAX, MIN)
            agg_column: Column to aggregate (default: *). Special value:
                       - "resolution_duration" for computed duration
            table_name: Table name
            filters: WHERE conditions
            order_by: ORDER BY clause (restricted to result column for security)
            limit: LIMIT clause
            duration_unit: Unit for duration calculations ("seconds", "minutes", "hours", "days")
            exclude_nulls: Exclude NULL values in aggregated column
        """
        if table_name is None:
            table_name = Incident.__tablename__

        # Validate inputs
        validated_column = self._validate_column(column)
        validated_agg = self._validate_agg_function(agg_function)
        if agg_column not in ("*", "resolution_duration"):
            self._validate_column(agg_column)

        params: dict[str, Any] = {}

        # Handle special computed columns
        null_filter_clause = ""
        if agg_column == "resolution_duration":
            # Compute duration - always calculate hours and days for dual-format display
            duration_hours_expr = "EXTRACT(EPOCH FROM (resolution_time - actual_start_time)) / 3600"
            duration_days_expr = "EXTRACT(EPOCH FROM (resolution_time - actual_start_time)) / 86400"

            # Main result in requested unit
            agg_col = "EXTRACT(EPOCH FROM (resolution_time - actual_start_time))"
            if duration_unit == "minutes":
                agg_col = f"({agg_col} / 60)"
            elif duration_unit == "hours":
                agg_col = f"({agg_col} / 3600)"
            elif duration_unit == "days":
                agg_col = f"({agg_col} / 86400)"

            null_filter_clause = "resolution_time IS NOT NULL AND actual_start_time IS NOT NULL"

            # SELECT with multiple duration columns
            query = (
                f"SELECT {validated_column}, "
                f"{validated_agg}({agg_col}) as {validated_agg.lower()}_result, "
                f"{validated_agg}({duration_hours_expr}) as result_hours, "
                f"{validated_agg}({duration_days_expr}) as result_days "
                f"FROM {table_name}"
            )
        elif agg_column == "*":
            agg_col = "*"
            result_name = f"{validated_agg.lower()}_result"
            query = f"SELECT {validated_column}, {validated_agg}({agg_col}) as {result_name} FROM {table_name}"
        else:
            agg_col = agg_column
            if exclude_nulls:
                null_filter_clause = f"{agg_column} IS NOT NULL"
            result_name = f"{validated_agg.lower()}_result"
            query = f"SELECT {validated_column}, {validated_agg}({agg_col}) as {result_name} FROM {table_name}"

        # Add parameterized filters
        filter_conditions = []
        if filters:
            for i, filter_obj in enumerate(filters):
                col = self._validate_column(filter_obj.column)
                operator = self._validate_operator(filter_obj.comparison_operator)
                param_name = f"filter_{i}"
                filter_conditions.append(f"{col} {operator} :{param_name}")
                params[param_name] = filter_obj.value

                # Handle date range filters
                if hasattr(filter_obj, "end_value") and filter_obj.end_value:
                    end_param_name = f"filter_{i}_end"
                    filter_conditions.append(f"{col} <= :{end_param_name}")
                    params[end_param_name] = filter_obj.end_value

        # Combine filter conditions with NULL filter
        all_conditions = filter_conditions.copy()
        if null_filter_clause:
            all_conditions.append(null_filter_clause)

        if all_conditions:
            query += f" WHERE {' AND '.join(all_conditions)}"

        query += f" GROUP BY {validated_column}"

        # Restrict order_by to the result column for security
        query += f" ORDER BY {validated_agg.lower()}_result DESC"
        if limit:
            query += " LIMIT :limit"
            params["limit"] = limit

        results = await self.execute_aggregation_query(query, params)

        # Add formatted duration for resolution_duration results
        if agg_column == "resolution_duration":
            for result_row in results:
                if "result_days" in result_row and "result_hours" in result_row:
                    days = result_row["result_days"]
                    hours = result_row["result_hours"]
                    if days is not None and hours is not None:
                        result_row["duration_formatted"] = f"{days:.2f} days ({hours:.2f} hours)"

        return results

    async def execute_raw_query(
        self,
        query: str,
        params: Optional[dict[str, Any]] = None,
        return_type: str = "dict",  # Changed default to "dict"
        model_class=None,
    ) -> Union[list[Any], list[dict], list]:
        """
        Execute any PostgreSQL query with flexible return types.

        Args:
            query: Raw SQL query string
            params: Query parameters
            return_type: "models" (SQLAlchemy objects), "raw" (tuples), "dict" (dictionaries)
            model_class: Model class for "models" return type
        """
        if params is None:
            params = {}

        sql = text(query)
        self._last_executed_sql = str(sql)
        try:
            result = await self.db_session.execute(sql, params)
            rows = result.fetchall()
        except Exception:
            # Rollback the failed transaction so the session remains usable
            # for subsequent queries (prevents InFailedSQLTransactionError)
            await self.db_session.rollback()
            raise

        if return_type == "raw":
            return rows
        elif return_type == "dict":
            return [dict(row._mapping) for row in rows]
        elif return_type == "models":
            # Only try to convert to models if query returns ID column
            model_cls = model_class or Incident
            row_models = []
            for row in rows:
                try:
                    id_value = row[0] if hasattr(row, "__getitem__") else getattr(row, "id", None)
                    if id_value:
                        item = await self.db_session.execute(select(model_cls).where(model_cls.id == id_value))
                        model_obj = item.scalar()
                        if model_obj:
                            row_models.append(model_obj)
                except (IndexError, AttributeError):
                    # If we can't extract ID, skip model conversion
                    logger.warning(f"Could not convert row to model: {row}")
                    continue
            return row_models
        else:
            raise ValueError(f"Invalid return_type: {return_type}")

    async def aggregate_with_semantic_filter(
        self,
        query_text: Optional[str],
        query_vector: list[float],
        agg_function: str = "COUNT",
        agg_column: str = "*",
        group_by: Optional[list[str]] = None,
        order_by: Optional[str] = None,
        score_threshold: float = 0.01,  # Minimum semantic relevance score
        filters: Optional[list[Filter]] = None,
        duration_unit: Optional[str] = None,  # "seconds", "minutes", "hours", "days"
        exclude_nulls: bool = True,  # Exclude NULL values in aggregated column
    ) -> dict[str, Any]:
        """
        Combine semantic search with SQL aggregations.

        This method addresses the key limitation in RAG systems: the tension between
        semantic retrieval (which uses LIMIT) and SQL aggregations (which need full result sets).

        Strategy:
        1. Use hybrid search (vector + full-text) to find semantically relevant rows
        2. Filter by score threshold (only semantically relevant matches)
        3. Apply additional filters (dates, customers, etc.)
        4. Handle NULL values and duration calculations
        5. Aggregate over the filtered result set

        Args:
            query_text: Text query for full-text search
            query_vector: Vector embedding for semantic search
            agg_function: SQL aggregation function (COUNT, SUM, AVG, MAX, MIN, etc.)
            agg_column: Column to aggregate. Special values:
                       - "*" for COUNT(*)
                       - "resolution_duration" for computed duration (resolution_time - actual_start_time)
                       - any regular column name
            group_by: Columns to group by
            order_by: ORDER BY clause (e.g., "result DESC", "affected_customers ASC")
            score_threshold: Minimum semantic relevance score (0.0-1.0)
                           Lower = more permissive, higher = more strict
            filters: Additional filters (DateFilter, CustomerFilter, etc.)
            duration_unit: Unit for duration calculations ("seconds", "minutes", "hours", "days")
                          Only used when agg_column="resolution_duration"
            exclude_nulls: Exclude NULL values in aggregated column (default: True)
                          Metadata will report how many records were dropped

        Returns:
            Dictionary with:
                - results: List of aggregation results
                - metadata: Query metadata including:
                    - score_threshold, match_count, min/max/avg scores
                    - null_count: Number of records with NULL values (if exclude_nulls=True)
                    - included_count: Number of records included in aggregation
                    - duration_unit: Unit used for duration calculations (if applicable)

        Example queries:
            - "Count network outages for CBSA in February 2024"
              → agg_column="*", agg_function="COUNT"

            - "Average resolution time for database incidents"
              → agg_column="resolution_duration", agg_function="AVG", duration_unit="hours"
              → Automatically filters out NULL resolution_time/actual_start_time

            - "Total outages by department last month"
              → agg_column="*", agg_function="COUNT", group_by=["affected_customers"]
        """
        filter_clause_where, filter_clause_and, filter_params = self.build_filter_clause(filters)
        table_name = Incident.__tablename__

        # Build hybrid search CTE that scores all semantically relevant rows
        vector_query = f"""
            SELECT id, RANK () OVER (ORDER BY {self.embedding_column} <=> :embedding) AS rank
            FROM {table_name}
            {filter_clause_where}
        """

        fulltext_query = f"""
            SELECT id, RANK () OVER (ORDER BY ts_rank_cd(to_tsvector('english', text_search), query) DESC)
            FROM {table_name}, plainto_tsquery('english', :query) query
            WHERE to_tsvector('english', text_search) @@ query {filter_clause_and}
        """

        # Hybrid scoring with threshold filter
        hybrid_query = f"""
        WITH vector_search AS (
            {vector_query}
        ),
        fulltext_search AS (
            {fulltext_query}
        ),
        scored_results AS (
            SELECT
                COALESCE(vector_search.id, fulltext_search.id) AS id,
                COALESCE(1.0 / (:k + vector_search.rank), 0.0) +
                COALESCE(1.0 / (:k + fulltext_search.rank), 0.0) AS score
            FROM vector_search
            FULL OUTER JOIN fulltext_search ON vector_search.id = fulltext_search.id
            WHERE (COALESCE(1.0 / (:k + vector_search.rank), 0.0) +
                   COALESCE(1.0 / (:k + fulltext_search.rank), 0.0)) >= :score_threshold
        )
        """

        # Handle special computed columns
        computed_column = None
        null_filter_clause = ""
        duration_divisor = 1  # For converting EPOCH seconds to other units

        if agg_column == "resolution_duration":
            # Compute duration in seconds using EPOCH
            # EXTRACT(EPOCH FROM interval) returns total seconds as float
            computed_column = "EXTRACT(EPOCH FROM (resolution_time - actual_start_time))"

            # Convert to requested unit
            if duration_unit == "minutes":
                duration_divisor = 60
            elif duration_unit == "hours":
                duration_divisor = 3600
            elif duration_unit == "days":
                duration_divisor = 86400
            # else: seconds (divisor = 1)

            if duration_divisor != 1:
                computed_column = f"({computed_column} / {duration_divisor})"

            # Must exclude NULLs for duration calculation
            null_filter_clause = "AND resolution_time IS NOT NULL AND actual_start_time IS NOT NULL"

        elif exclude_nulls and agg_column != "*":
            # Exclude NULLs for regular columns
            null_filter_clause = f"AND {agg_column} IS NOT NULL"

        # Build aggregation query
        agg_expression = computed_column if computed_column else agg_column

        # For duration calculations, also calculate in hours for dual-format display
        if agg_column == "resolution_duration":
            # Calculate both in days and hours
            duration_hours_expr = "EXTRACT(EPOCH FROM (resolution_time - actual_start_time)) / 3600"
            duration_days_expr = "EXTRACT(EPOCH FROM (resolution_time - actual_start_time)) / 86400"

            if group_by:
                group_cols = ", ".join(group_by)
                select_clause = (
                    f"SELECT {group_cols}, "
                    f"{agg_function}({agg_expression}) as result, "
                    f"{agg_function}({duration_hours_expr}) as result_hours, "
                    f"{agg_function}({duration_days_expr}) as result_days"
                )
                group_clause = f"GROUP BY {group_cols}"
            else:
                select_clause = (
                    f"SELECT {agg_function}({agg_expression}) as result, "
                    f"{agg_function}({duration_hours_expr}) as result_hours, "
                    f"{agg_function}({duration_days_expr}) as result_days"
                )
                group_clause = ""
        else:
            if group_by:
                group_cols = ", ".join(group_by)
                select_clause = f"SELECT {group_cols}, {agg_function}({agg_expression}) as result"
                group_clause = f"GROUP BY {group_cols}"
            else:
                select_clause = f"SELECT {agg_function}({agg_expression}) as result"
                group_clause = ""

        # Order by clause
        order_clause = f"ORDER BY {order_by}" if order_by else ""

        # Final query: aggregate over semantically filtered rows
        final_query = f"""
        {hybrid_query}
        {select_clause}
        FROM {table_name}
        WHERE id IN (SELECT id FROM scored_results) {null_filter_clause}
        {group_clause}
        {order_clause}
        """

        # Also get metadata about the semantic matches and NULL filtering
        metadata_query = f"""
        {hybrid_query}
        SELECT
            COUNT(*) as total_matches,
            MIN(score) as min_score,
            MAX(score) as max_score,
            AVG(score) as avg_score
        FROM scored_results
        """

        # Count records after NULL filtering (if applicable)
        if null_filter_clause:
            null_count_query = f"""
            {hybrid_query}
            SELECT
                COUNT(*) as included_count,
                (SELECT COUNT(*) FROM scored_results) - COUNT(*) as null_count
            FROM {table_name}
            WHERE id IN (SELECT id FROM scored_results) {null_filter_clause}
            """
        else:
            null_count_query = None

        # Execute main query
        logger.info(f"Semantic aggregate: query='{query_text}', agg={agg_function}({agg_column}), group_by={group_by}, score_threshold={score_threshold}")
        sql = text(final_query)
        logger.info(f"Semantic aggregate SQL: {str(sql)}")
        self._last_executed_sql = str(sql)
        params = {
            "embedding": np.array(query_vector),
            "query": query_text,
            "k": 60,
            "score_threshold": score_threshold,
            **filter_params,
        }
        try:
            result = await self.db_session.execute(sql, params)
            rows = result.fetchall()

            # Execute metadata query
            metadata_sql = text(metadata_query)
            metadata_result = await self.db_session.execute(metadata_sql, params)
            metadata_row = metadata_result.fetchone()
        except Exception:
            await self.db_session.rollback()
            raise
        logger.info(f"Semantic aggregate: {len(rows)} result rows, {metadata_row[0] if metadata_row else 0} total semantic matches")

        # Execute NULL count query if applicable
        null_stats = None
        if null_count_query:
            null_sql = text(null_count_query)
            null_result = await self.db_session.execute(null_sql, params)
            null_stats = null_result.fetchone()

        # Build metadata dictionary
        metadata = {
            "score_threshold": score_threshold,
            "total_matches": metadata_row[0] if metadata_row else 0,
            "min_score": float(metadata_row[1]) if metadata_row and metadata_row[1] else None,
            "max_score": float(metadata_row[2]) if metadata_row and metadata_row[2] else None,
            "avg_score": float(metadata_row[3]) if metadata_row and metadata_row[3] else None,
            "agg_function": agg_function,
            "group_by": group_by,
        }

        # Add NULL filtering stats
        if null_stats:
            metadata["included_count"] = null_stats[0]
            metadata["null_count"] = null_stats[1]
            metadata["null_percentage"] = (
                round(null_stats[1] / metadata["total_matches"] * 100, 2) if metadata["total_matches"] > 0 else 0
            )

        # Process results and add formatted duration if applicable
        results_list = [dict(row._mapping) for row in rows]
        if agg_column == "resolution_duration":
            metadata["duration_unit"] = duration_unit or "seconds"
            metadata["computed_column"] = "resolution_time - actual_start_time"

            # Format each result to show "X days (Y hours)"
            for result_row in results_list:
                if "result_days" in result_row and "result_hours" in result_row:
                    days = result_row["result_days"]
                    hours = result_row["result_hours"]
                    if days is not None and hours is not None:
                        result_row["duration_formatted"] = f"{days:.2f} days ({hours:.2f} hours)"
                    # Keep the original result value based on requested unit
                    # result already contains the value in the requested unit

        return {
            "results": results_list,
            "metadata": metadata,
        }

    async def search_and_embed(
        self,
        query_text: Optional[str] = None,
        top: int = 5,
        enable_vector_search: bool = False,
        enable_text_search: bool = False,
        filters: Optional[list[Filter]] = None,
        return_sql: bool = False,
        score_threshold: float = 0.0,
    ) -> list[Incident]:  # list[Item]:
        # ) -> Union[list[Incident], tuple[list[Incident], str]]:
        """
        Search rows by query text. Optionally converts the query text to a vector if enable_vector_search is True.

        Args:
            query_text: Text query for search
            top: Maximum number of results to return
            enable_vector_search: Enable vector/semantic search
            enable_text_search: Enable full-text search
            filters: Additional filters (date, customer, etc.)
            return_sql: Return SQL query string (deprecated)
            score_threshold: Minimum score threshold for hybrid search (0.0-1.0).
                           Only applies when both enable_vector_search and enable_text_search are True.
                           Default: 0.0 (no filtering)
                           Recommended: 0.01-0.05 for quality filtering
        """
        vector: list[float] = []
        return_sql = False
        if enable_vector_search and query_text is not None:
            vector = await compute_text_embedding(
                query_text,
                self.openai_embed_client,
                self.embed_model,
                self.embed_deployment,
                self.embed_dimensions,
            )
        if not enable_text_search:
            query_text = None

        results = await self.search(query_text, vector, top, filters, score_threshold)

        if return_sql:
            # Capture the SQL from the search method
            sql_query = self._last_executed_sql  # You'll need to store this
            return results, sql_query
        return results
        # return await self.search(query_text, vector, top, filters)

    # ==================== CLUSTER-AWARE METHODS ====================

    async def get_all_clusters(self) -> list[dict[str, Any]]:
        """
        Get all cluster labels and their incident counts.

        Returns:
            List of dictionaries with cluster info (id, label, description, count)
        """
        query = text("""
            SELECT id, cluster_label, cluster_description, incident_count
            FROM incident_clusters
            ORDER BY incident_count DESC
        """)
        try:
            result = await self.db_session.execute(query)
            rows = result.fetchall()
            return [dict(row._mapping) for row in rows]
        except Exception as e:
            logger.warning(f"Could not query incident_clusters table (may not exist yet): {e}")
            await self.db_session.rollback()
            return []

    async def get_cluster_by_label(self, label: str) -> Optional[dict[str, Any]]:
        """
        Get cluster info by label (fuzzy match).

        Args:
            label: Cluster label to search for

        Returns:
            Cluster dictionary or None
        """
        query = text("""
            SELECT id, cluster_label, cluster_description, incident_count
            FROM incident_clusters
            WHERE LOWER(cluster_label) LIKE LOWER(:label)
            ORDER BY incident_count DESC
            LIMIT 1
        """)
        result = await self.db_session.execute(query, {"label": f"%{label}%"})
        row = result.fetchone()
        return dict(row._mapping) if row else None

    async def get_incidents_by_cluster(
        self,
        cluster_id: int,
        limit: int = 50,
        filters: Optional[list[Filter]] = None,
    ) -> list[Incident]:
        """
        Get incidents belonging to a specific cluster.

        Args:
            cluster_id: Database cluster ID
            limit: Maximum number of results
            filters: Additional filters

        Returns:
            List of Incident models
        """
        filter_clause_where, _, filter_params = self.build_filter_clause(filters)

        # Add cluster filter
        if filter_clause_where:
            filter_clause_where += " AND cluster_id = :cluster_id"
        else:
            filter_clause_where = "WHERE cluster_id = :cluster_id"

        query = text(f"""
            SELECT id FROM {Incident.__tablename__}
            {filter_clause_where}
            ORDER BY actual_start_time DESC
            LIMIT :limit
        """)

        result = await self.db_session.execute(query, {"cluster_id": cluster_id, "limit": limit, **filter_params})
        rows = result.fetchall()

        # Fetch full models
        incidents = []
        for row in rows:
            item = await self.db_session.execute(select(Incident).where(Incident.id == row[0]))
            incident = item.scalar()
            if incident:
                incidents.append(incident)

        return incidents

    async def aggregate_by_cluster(
        self,
        agg_function: str = "COUNT",
        agg_column: str = "*",
        filters: Optional[list[Filter]] = None,
        order_by: str = "count_result DESC",
        limit: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """
        Aggregate incidents grouped by cluster.

        Args:
            agg_function: COUNT, SUM, AVG, etc.
            agg_column: Column to aggregate
            filters: Additional filters
            order_by: ORDER BY clause
            limit: Maximum clusters to return

        Returns:
            List of dictionaries with cluster_label and aggregation result
        """
        # Validate inputs
        validated_agg = self._validate_agg_function(agg_function)
        if agg_column != "*":
            self._validate_column(agg_column)

        filter_clause_where, _, filter_params = self.build_filter_clause(filters)

        # Add cluster_id IS NOT NULL filter
        if filter_clause_where:
            filter_clause_where += " AND c.cluster_id IS NOT NULL"
        else:
            filter_clause_where = "WHERE c.cluster_id IS NOT NULL"

        query = f"""
            SELECT
                cl.cluster_label,
                cl.cluster_description,
                {validated_agg}({agg_column}) as count_result
            FROM {Incident.__tablename__} c
            JOIN incident_clusters cl ON c.cluster_id = cl.id
            {filter_clause_where}
            GROUP BY cl.id, cl.cluster_label, cl.cluster_description
            ORDER BY count_result DESC
        """

        params = {**filter_params}
        if limit:
            query += " LIMIT :limit"
            params["limit"] = limit

        result = await self.db_session.execute(text(query), params)
        rows = result.fetchall()
        return [dict(row._mapping) for row in rows]

    async def get_cluster_distribution(
        self,
        group_by_column: str,
        cluster_id: Optional[int] = None,
        filters: Optional[list[Filter]] = None,
    ) -> list[dict[str, Any]]:
        """
        Get distribution of a column within a cluster or across all clusters.

        Args:
            group_by_column: Column to analyze (e.g., 'affected_customers', 'cc', 'service')
            cluster_id: Specific cluster to analyze (None for all)
            filters: Additional filters

        Returns:
            List of dictionaries with column value and count
        """
        # Validate the group_by_column
        validated_column = self._validate_column(group_by_column)

        # Build parameterized filter conditions
        filter_conditions = []
        params: dict[str, Any] = {}

        if cluster_id is not None:
            filter_conditions.append("cluster_id = :cluster_id")
            params["cluster_id"] = cluster_id

        if filters:
            for i, f in enumerate(filters):
                column = self._validate_column(f.column)
                operator = self._validate_operator(f.comparison_operator)
                param_name = f"filter_{i}"
                filter_conditions.append(f"{column} {operator} :{param_name}")
                params[param_name] = f.value

        where_clause = "WHERE " + " AND ".join(filter_conditions) if filter_conditions else ""

        query = text(f"""
            SELECT
                {validated_column},
                COUNT(*) as count
            FROM {Incident.__tablename__}
            {where_clause}
            GROUP BY {validated_column}
            ORDER BY count DESC
            LIMIT 20
        """)

        result = await self.db_session.execute(query, params)
        rows = result.fetchall()
        return [dict(row._mapping) for row in rows]

    async def compare_clusters(
        self,
        cluster_ids: list[int],
        compare_column: str,
    ) -> dict[str, list[dict[str, Any]]]:
        """
        Compare distribution of a column across multiple clusters.

        Args:
            cluster_ids: List of cluster IDs to compare
            compare_column: Column to compare (e.g., 'cc', 'service', 'affected_customers')

        Returns:
            Dictionary mapping cluster_label -> distribution list
        """
        result = {}

        for cluster_id in cluster_ids:
            # Get cluster label
            cluster_query = text("""
                SELECT cluster_label FROM incident_clusters WHERE id = :id
            """)
            cluster_result = await self.db_session.execute(cluster_query, {"id": cluster_id})
            cluster_row = cluster_result.fetchone()
            cluster_label = cluster_row[0] if cluster_row else f"Cluster {cluster_id}"

            # Get distribution
            dist = await self.get_cluster_distribution(compare_column, cluster_id)
            result[cluster_label] = dist

        return result

    async def search_within_cluster(
        self,
        cluster_id: int,
        query_text: str,
        query_vector: list[float],
        top: int = 10,
        score_threshold: float = 0.0,
    ) -> list[Incident]:
        """
        Perform semantic search within a specific cluster.

        Args:
            cluster_id: Cluster to search within
            query_text: Search query text
            query_vector: Query embedding
            top: Maximum results
            score_threshold: Minimum relevance score

        Returns:
            List of matching Incident models
        """
        # Use existing search with cluster filter
        cluster_filter = Filter(column="cluster_id", comparison_operator="=", value=cluster_id)
        return await self.search(query_text, query_vector, top, [cluster_filter], score_threshold)

    # ==================== ENTITY-AWARE METHODS ====================

    async def search_by_entity(
        self,
        entity_type: str,
        entity_value: str,
        limit: int = 50,
        filters: Optional[list[Filter]] = None,
    ) -> list[Incident]:
        """
        Search incidents by extracted entity.

        Args:
            entity_type: Type of entity ('sites', 'systems', 'technologies', 'keywords')
            entity_value: Entity value to search for
            limit: Maximum number of results
            filters: Additional filters

        Returns:
            List of Incident models containing the specified entity
        """
        # Validate entity type to prevent SQL injection
        validated_entity_type = self._validate_entity_type(entity_type)

        filter_clause_where, _, filter_params = self.build_filter_clause(filters)

        # Build entity filter using PostgreSQL JSON operators
        # extracted_entities is stored as JSON text, so we cast it to jsonb
        entity_condition = f"extracted_entities::jsonb -> '{validated_entity_type}' ? :entity_value"

        if filter_clause_where:
            filter_clause_where += f" AND {entity_condition}"
        else:
            filter_clause_where = f"WHERE {entity_condition}"

        query = text(f"""
            SELECT id FROM {Incident.__tablename__}
            {filter_clause_where}
            ORDER BY actual_start_time DESC
            LIMIT :limit
        """)

        result = await self.db_session.execute(query, {"entity_value": entity_value, "limit": limit, **filter_params})
        rows = result.fetchall()

        # Fetch full models
        incidents = []
        for row in rows:
            item = await self.db_session.execute(select(Incident).where(Incident.id == row[0]))
            incident = item.scalar()
            if incident:
                incidents.append(incident)

        return incidents

    async def get_all_entities(
        self,
        entity_type: str,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """
        Get all unique entities of a given type with their counts.

        Args:
            entity_type: Type of entity ('sites', 'systems', 'technologies', 'keywords')
            limit: Maximum number of entities to return

        Returns:
            List of dictionaries with entity value and count
        """
        # Use jsonb_array_elements to expand the entity arrays and count occurrences
        query = text(f"""
            SELECT
                entity_value,
                COUNT(*) as count
            FROM {Incident.__tablename__},
                 jsonb_array_elements_text(extracted_entities::jsonb -> :entity_type) as entity_value
            WHERE extracted_entities IS NOT NULL
            GROUP BY entity_value
            ORDER BY count DESC
            LIMIT :limit
        """)

        result = await self.db_session.execute(query, {"entity_type": entity_type, "limit": limit})
        rows = result.fetchall()
        return [dict(row._mapping) for row in rows]

    async def search_by_multiple_entities(
        self,
        entities: dict[str, list[str]],
        match_mode: str = "any",
        limit: int = 50,
        filters: Optional[list[Filter]] = None,
    ) -> list[Incident]:
        """
        Search incidents by multiple entities with AND/OR logic.

        Args:
            entities: Dictionary of entity_type -> list of values
                     Example: {"sites": ["Site A", "Site B"], "systems": ["VPN"]}
            match_mode: "any" (OR) or "all" (AND)
            limit: Maximum number of results
            filters: Additional filters

        Returns:
            List of Incident models matching the entity criteria
        """
        filter_clause_where, _, filter_params = self.build_filter_clause(filters)

        # Build entity conditions
        entity_conditions = []
        params: dict[str, Any] = {"limit": limit, **filter_params}

        for i, (entity_type, values) in enumerate(entities.items()):
            # Validate entity type
            validated_type = self._validate_entity_type(entity_type)
            for j, value in enumerate(values):
                param_name = f"entity_{i}_{j}"
                entity_conditions.append(f"extracted_entities::jsonb -> '{validated_type}' ? :{param_name}")
                params[param_name] = value

        if not entity_conditions:
            return []

        # Combine with AND or OR
        operator = " AND " if match_mode == "all" else " OR "
        entity_filter = f"({operator.join(entity_conditions)})"

        if filter_clause_where:
            filter_clause_where += f" AND {entity_filter}"
        else:
            filter_clause_where = f"WHERE {entity_filter}"

        query = text(f"""
            SELECT id FROM {Incident.__tablename__}
            {filter_clause_where}
            ORDER BY actual_start_time DESC
            LIMIT :limit
        """)

        result = await self.db_session.execute(query, params)
        rows = result.fetchall()

        # Fetch full models
        incidents = []
        for row in rows:
            item = await self.db_session.execute(select(Incident).where(Incident.id == row[0]))
            incident = item.scalar()
            if incident:
                incidents.append(incident)

        return incidents

    async def aggregate_by_entity(
        self,
        entity_type: str,
        agg_function: str = "COUNT",
        agg_column: str = "*",
        filters: Optional[list[Filter]] = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """
        Aggregate incidents grouped by entity values.

        Args:
            entity_type: Type of entity ('sites', 'systems', 'technologies', 'keywords')
            agg_function: COUNT, SUM, AVG, etc.
            agg_column: Column to aggregate
            filters: Additional filters
            limit: Maximum entities to return

        Returns:
            List of dictionaries with entity value and aggregation result
        """
        # Validate inputs
        validated_agg = self._validate_agg_function(agg_function)
        if agg_column != "*":
            self._validate_column(agg_column)
        validated_entity_type = self._validate_entity_type(entity_type)

        filter_clause_where, _, filter_params = self.build_filter_clause(filters)

        # Add extracted_entities IS NOT NULL filter
        if filter_clause_where:
            filter_clause_where += " AND extracted_entities IS NOT NULL"
        else:
            filter_clause_where = "WHERE extracted_entities IS NOT NULL"

        query = text(f"""
            SELECT
                entity_value,
                {validated_agg}({agg_column}) as agg_result
            FROM {Incident.__tablename__},
                 jsonb_array_elements_text(extracted_entities::jsonb -> '{validated_entity_type}') as entity_value
            {filter_clause_where}
            GROUP BY entity_value
            ORDER BY agg_result DESC
            LIMIT :limit
        """)

        result = await self.db_session.execute(query, {"limit": limit, **filter_params})
        rows = result.fetchall()
        return [dict(row._mapping) for row in rows]

    async def hybrid_entity_cluster_search(
        self,
        query_text: Optional[str],
        query_vector: list[float],
        entity_filters: Optional[dict[str, list[str]]] = None,
        cluster_id: Optional[int] = None,
        top: int = 10,
        score_threshold: float = 0.0,
        filters: Optional[list[Filter]] = None,
    ) -> list[Incident]:
        """
        Hybrid search combining semantic search, entity filtering, and cluster filtering.

        This is the most powerful search method, combining:
        - Semantic search (vector + full-text)
        - Entity filtering (sites, systems, technologies, keywords)
        - Cluster filtering (pre-computed semantic groups)
        - Standard filters (date, customer, etc.)

        Args:
            query_text: Text query for semantic search
            query_vector: Vector embedding for semantic search
            entity_filters: Dictionary of entity_type -> list of values to filter by
            cluster_id: Optional cluster ID to filter by
            top: Maximum number of results
            score_threshold: Minimum semantic relevance score
            filters: Additional standard filters

        Returns:
            List of Incident models matching all criteria

        Example:
            # Find VPN issues at Ottawa involving Cisco equipment
            results = await searcher.hybrid_entity_cluster_search(
                query_text="VPN connection failures",
                query_vector=embedding,
                entity_filters={"sites": ["Ottawa"], "technologies": ["Cisco"]},
                cluster_id=7,  # VPN issues cluster
                top=20
            )
        """
        # Build all filter conditions with parameterized values
        filter_conditions = []
        all_params: dict[str, Any] = {}

        # Standard filters - use parameterized queries
        if filters:
            for i, f in enumerate(filters):
                column = self._validate_column(f.column)
                operator = self._validate_operator(f.comparison_operator)
                param_name = f"std_filter_{i}"
                filter_conditions.append(f"{column} {operator} :{param_name}")
                all_params[param_name] = f.value

        # Cluster filter - parameterized
        if cluster_id is not None:
            filter_conditions.append("cluster_id = :cluster_id_param")
            all_params["cluster_id_param"] = cluster_id

        # Entity filters
        if entity_filters:
            entity_conditions = []
            for i, (entity_type, values) in enumerate(entity_filters.items()):
                # Validate entity type
                validated_type = self._validate_entity_type(entity_type)
                for j, value in enumerate(values):
                    param_name = f"entity_{i}_{j}"
                    entity_conditions.append(f"extracted_entities::jsonb -> '{validated_type}' ? :{param_name}")
                    all_params[param_name] = value

            if entity_conditions:
                # Use OR within entities (find incidents with ANY of the specified entities)
                filter_conditions.append(f"({' OR '.join(entity_conditions)})")

        filter_clause_where = ""
        filter_clause_and = ""
        if filter_conditions:
            combined = " AND ".join(filter_conditions)
            filter_clause_where = f"WHERE {combined}"
            filter_clause_and = f"AND {combined}"

        table_name = Incident.__tablename__

        # Build hybrid query with all filters
        vector_query = f"""
            SELECT id, RANK () OVER (
                ORDER BY {self.embedding_column} <=> :embedding, actual_start_time DESC
            ) AS rank
                FROM {table_name}
                {filter_clause_where}
                ORDER BY {self.embedding_column} <=> :embedding, actual_start_time DESC
            """

        fulltext_query = f"""
            SELECT id, RANK () OVER (
                ORDER BY ts_rank_cd(to_tsvector('english', text_search), query) DESC,
                         actual_start_time DESC
            )
                FROM {table_name}, plainto_tsquery('english', :query) query
                WHERE to_tsvector('english', text_search) @@ query {filter_clause_and}
                ORDER BY ts_rank_cd(to_tsvector('english', text_search), query) DESC,
                         actual_start_time DESC
            """

        hybrid_query = f"""
        WITH vector_search AS (
            {vector_query}
        ),
        fulltext_search AS (
            {fulltext_query}
        ),
        scored_results AS (
            SELECT
                COALESCE(vector_search.id, fulltext_search.id) AS id,
                COALESCE(1.0 / (:k + vector_search.rank), 0.0) +
                COALESCE(1.0 / (:k + fulltext_search.rank), 0.0) AS score
            FROM vector_search
            FULL OUTER JOIN fulltext_search ON vector_search.id = fulltext_search.id
            WHERE (COALESCE(1.0 / (:k + vector_search.rank), 0.0) +
                   COALESCE(1.0 / (:k + fulltext_search.rank), 0.0)) >= :score_threshold
        )
        SELECT scored_results.id, scored_results.score, {table_name}.actual_start_time
        FROM scored_results
        JOIN {table_name} ON scored_results.id = {table_name}.id
        ORDER BY scored_results.score DESC, {table_name}.actual_start_time DESC
        """

        # Build params
        params = {
            "embedding": np.array(query_vector),
            "query": query_text,
            "k": 60,
            "score_threshold": score_threshold,
            **all_params,
        }

        logger.info(f"Hybrid entity/cluster search: query='{query_text}', cluster_id={cluster_id}, entities={entity_filters}, top={top}, score_threshold={score_threshold}")
        sql = text(hybrid_query).columns(column("id", Integer), column("score", Float), column("actual_start_time"))
        logger.info(f"Hybrid entity/cluster search SQL: {str(sql)}")
        self._last_executed_sql = str(sql)

        try:
            results = (await self.db_session.execute(sql, params)).fetchall()
        except Exception:
            await self.db_session.rollback()
            raise
        logger.info(f"Hybrid entity/cluster search returned {len(results)} total matches, returning top {min(top, len(results))}")

        # Convert to models with scores
        row_models = []
        for row in results[:top]:
            id_ = row[0]
            score = row[1]
            item = await self.db_session.execute(select(Incident).where(Incident.id == id_))
            incident = item.scalar()
            if incident and score is not None:
                incident._rag_score = float(score)
            row_models.append(incident)

        return row_models
