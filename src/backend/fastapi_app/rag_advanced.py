import asyncio
import json
import logging
import re
from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Any, Optional, Union

import sqlparse
from agents import (
    Agent,
    ItemHelpers,
    MessageOutputItem,
    ModelSettings,
    OpenAIChatCompletionsModel,
    Runner,
    ToolCallItem,
    ToolCallOutputItem,
    function_tool,
    set_tracing_disabled,
)
from openai import AsyncAzureOpenAI, AsyncOpenAI
from openai.types.responses import EasyInputMessageParam, ResponseInputItemParam, ResponseTextDeltaEvent

from fastapi_app.api_models import (
    AIChatRoles,
    ChatRequestOverrides,
    ItemPublic,
    Message,
    RAGContext,
    RetrievalResponse,
    RetrievalResponseDelta,
    ThoughtStep,
)
from fastapi_app.embeddings import compute_text_embedding
from fastapi_app.entity_resolver import EntityResolver
from fastapi_app.postgres_searcher import PostgresSearcher
from fastapi_app.query_planner import QueryPlan, QueryPlanner
from fastapi_app.rag_base import RAGChatBase
from fastapi_app.sql_validator import SQLValidator

logger = logging.getLogger("ragapp")

set_tracing_disabled(disabled=True)


class AdvancedRAGChat(RAGChatBase):
    query_prompt_template = open(RAGChatBase.prompts_dir / "query.txt").read()
    query_fewshots = open(RAGChatBase.prompts_dir / "query_fewshots.json").read()

    # Intent classification prompt
    intent_classifier_prompt = """You are an intent classifier for a database chat system.
Analyze the user's query and classify it into ONE of these intents:

1. DATA_QUERY: User wants NEW data from the database (execute SQL query)
   Examples: "Show me incidents for CBSA", "Count incidents in 2024", "What's the latest incident?"

2. FOLLOWUP_ANALYSIS: User is asking about EXISTING results without needing new data
   Examples: "What does this mean?", "Tell me more about the first one", "Summarize these"

3. VISUALIZATION_REQUEST: User explicitly wants a chart/graph
   Examples: "Make a pie chart", "Plot this over time", "Show me a bar chart"

4. CONVERSATIONAL: General chat, greetings, or unclear requests
   Examples: "Hello", "Thanks", "What can you do?"

Respond with ONLY the intent name (DATA_QUERY, FOLLOWUP_ANALYSIS, VISUALIZATION_REQUEST, or CONVERSATIONAL).
"""

    def __init__(
        self,
        *,
        messages: list[ResponseInputItemParam],
        overrides: ChatRequestOverrides,
        searcher: PostgresSearcher,
        openai_chat_client: Union[AsyncOpenAI, AsyncAzureOpenAI],
        chat_model: str,
        chat_deployment: Optional[str],  # Not needed for non-Azure OpenAI
        chat_deployment_fast: Optional[str] = None,  # Lightweight model for classification/planning
    ):
        self.searcher = searcher
        self.chat_params = self.get_chat_params(messages, overrides)
        self.plot_outputs = []  # Store plot outputs for use in answer methods

        # NEW: Session context for storing last query results
        self.last_sql_results = None
        self.last_query_metadata = {}
        self._query_error: Optional[str] = None  # Set when execute_sql_query fails
        self._semantic_context: Optional[dict[str, Any]] = None  # Cross-turn semantic context
        self._agent_fallback_text: Optional[str] = None  # Set when search agent produces text instead of querying

        # NEW: SQL Validator for safety checks
        self.sql_validator = SQLValidator()

        # NEW: Entity Resolver for fuzzy matching (uses db session from searcher)
        self.entity_resolver = EntityResolver(searcher.db_session)

        # Fast deployment for lightweight LLM calls (intent classification, query planning)
        # Falls back to the main deployment if not configured
        self.chat_deployment_fast = chat_deployment_fast or chat_deployment

        # NEW: Query Planner for complex multi-step queries (uses fast model)
        fast_model = self.chat_deployment_fast or chat_model
        self.query_planner = QueryPlanner(openai_chat_client, fast_model)

        self.model_for_thoughts = (
            {"model": chat_model, "deployment": chat_deployment} if chat_deployment else {"model": chat_model}
        )
        self.openai_chat_client = openai_chat_client
        self.chat_model = chat_model
        self.chat_deployment = chat_deployment
        openai_agents_model = OpenAIChatCompletionsModel(
            model=chat_model if chat_deployment is None else chat_deployment, openai_client=openai_chat_client
        )

        # Create tools for SQL execution, analysis, plotting, and entity/cluster lookup
        tools_list = [
            function_tool(self.execute_sql_query, name_override="execute_sql_query"),
            function_tool(self.analyze_results, name_override="analyze_results"),
            function_tool(self.create_plot, name_override="create_plot"),
            function_tool(self.create_dynamic_plot, name_override="create_dynamic_plot"),
            function_tool(self.create_advanced_plot, name_override="create_advanced_plot"),
            function_tool(self.list_entities, name_override="list_entities"),
            function_tool(self.search_clusters, name_override="search_clusters"),
            function_tool(self.search_by_cluster, name_override="search_by_cluster"),
            function_tool(self.search_by_entity, name_override="search_by_entity"),
        ]

        self.search_agent = Agent(
            name="SQL_Query_Agent",
            instructions=self.query_prompt_template,
            tools=tools_list,
            tool_use_behavior="run_llm_again",  # Allow multiple tool calls if needed
            model=openai_agents_model,
            model_settings=ModelSettings(
                temperature=0.0,  # Lower temperature for more consistent SQL query generation
            ),
        )
        self.answer_agent = Agent(
            name="Answer_Agent",
            instructions=self.chat_params.prompt_template,
            model=openai_agents_model,
            model_settings=ModelSettings(
                temperature=self.chat_params.temperature,
                max_tokens=self.chat_params.response_token_limit,
                extra_body={"seed": self.chat_params.seed} if self.chat_params.seed is not None else {},
            ),
        )

    def _inject_id_filter(self, sql_query: str, id_filter: str) -> str:
        """Inject ID filter into SQL query using case-insensitive matching."""
        # Check if WHERE exists (case-insensitive)
        if re.search(r"\bWHERE\b", sql_query, re.IGNORECASE):
            return re.sub(r"\bWHERE\b", f"WHERE {id_filter} AND ", sql_query, count=1, flags=re.IGNORECASE)
        elif re.search(r"\bORDER\s+BY\b", sql_query, re.IGNORECASE):
            return re.sub(r"\bORDER\s+BY\b", f"WHERE {id_filter} ORDER BY", sql_query, count=1, flags=re.IGNORECASE)
        elif re.search(r"\bGROUP\s+BY\b", sql_query, re.IGNORECASE):
            return re.sub(r"\bGROUP\s+BY\b", f"WHERE {id_filter} GROUP BY", sql_query, count=1, flags=re.IGNORECASE)
        elif re.search(r"\bLIMIT\b", sql_query, re.IGNORECASE):
            return re.sub(r"\bLIMIT\b", f"WHERE {id_filter} LIMIT", sql_query, count=1, flags=re.IGNORECASE)
        else:
            return f"{sql_query} WHERE {id_filter}"

    def _should_recommend_semantic_search(self, user_query: str, resolved_entities: dict[str, Any]) -> bool:
        """
        Determine if the query would benefit from embedding-based semantic search.

        Returns True when the query uses conceptual/descriptive language that
        won't map cleanly to structured SQL column filters (e.g. "network outages",
        "performance issues", "authentication failures").
        """
        q = user_query.lower()

        # Conceptual keywords that describe incident types/symptoms rather than
        # structured fields like department, date, or priority
        semantic_keywords = [
            "outage",
            "outages",
            "failure",
            "failures",
            "issue",
            "issues",
            "problem",
            "problems",
            "performance",
            "degradation",
            "latency",
            "timeout",
            "error",
            "errors",
            "crash",
            "downtime",
            "disruption",
            "connectivity",
            "authentication",
            "login",
            "security",
            "breach",
            "vulnerability",
            "network",
            "storage",
            "memory",
            "cpu",
            "disk",
            "certificate",
            "dns",
            "ssl",
            "vpn",
            "firewall",
            "backup",
            "migration",
            "upgrade",
            "patch",
            "deployment",
            "related to",
            "about",
            "involving",
            "caused by",
            "similar to",
        ]

        has_semantic_term = any(kw in q for kw in semantic_keywords)

        # Only recommend semantic search when conceptual/descriptive keywords are present.
        # Do NOT fall back to "no structured entities = semantic" — queries like
        # "list incidents in Sept 2025" have no structured entities but are purely structured SQL.
        if not has_semantic_term:
            return False

        # Don't recommend for pure aggregation/counting queries
        aggregation_keywords = ["count", "how many", "total", "average", "sum", "group by", "top", "most", "least"]
        is_aggregation = any(kw in q for kw in aggregation_keywords)
        if is_aggregation:
            # Only recommend if there's an actual conceptual term alongside the aggregation
            return has_semantic_term

        return True

    def _extract_previous_semantic_context(self) -> Optional[dict[str, Any]]:
        """
        Scan past_messages for a SEMANTIC_CONTEXT HTML comment from the previous assistant turn.
        Returns a dict with 'filter', 'ids', and 'count' if found, else None.
        """
        pattern = r"<!-- SEMANTIC_CONTEXT: filter=\"([^\"]+)\" ids=\[([^\]]*)\] count=(\d+) -->"
        for msg in reversed(self.chat_params.past_messages):
            content = ""
            if isinstance(msg, dict):
                content = msg.get("content", "")
            elif hasattr(msg, "content"):
                content = getattr(msg, "content", "")
            if not isinstance(content, str):
                continue
            match = re.search(pattern, content)
            if match:
                filter_text = match.group(1)
                ids_str = match.group(2)
                count = int(match.group(3))
                ids = [int(x.strip()) for x in ids_str.split(",") if x.strip()] if ids_str.strip() else []
                return {"filter": filter_text, "ids": ids, "count": count}
        return None

    def _classify_intent_fast(self, user_query: str) -> Optional[str]:
        """Keyword-based fast path for intent classification. Returns None if uncertain."""
        q = user_query.lower().strip()

        # Conversational: greetings and meta-questions
        conversational_patterns = [
            "hello",
            "hi ",
            "hi!",
            "hey",
            "thanks",
            "thank you",
            "merci",
            "bonjour",
            "what can you do",
            "who are you",
            "help me",
        ]
        if any(q.startswith(p) or q == p.rstrip() for p in conversational_patterns):
            return "CONVERSATIONAL"

        # Visualization: explicit chart/plot requests
        viz_keywords = ["plot", "chart", "graph", "visualize", "pie chart", "bar chart", "line chart", "heatmap"]
        if any(kw in q for kw in viz_keywords):
            return "VISUALIZATION_REQUEST"

        # Follow-up: references to prior results without new data requests
        followup_patterns = [
            "tell me more",
            "what does this mean",
            "explain",
            "summarize these",
            "the first one",
            "the last one",
            "elaborate",
            "why is that",
        ]
        if any(p in q for p in followup_patterns) and not any(
            kw in q for kw in ["show", "find", "get", "list", "count", "how many"]
        ):
            return "FOLLOWUP_ANALYSIS"

        # Data query: clear database-oriented keywords
        data_keywords = [
            "show me",
            "list",
            "count",
            "how many",
            "incidents",
            "latest",
            "recent",
            "find",
            "search",
            "query",
            "get",
            "select",
            "total",
            "average",
        ]
        if any(kw in q for kw in data_keywords):
            return "DATA_QUERY"

        # Uncertain — fall through to LLM
        return None

    async def classify_intent(self, user_query: str, conversation_history: list) -> str:
        """
        Classify user intent to determine how to handle the query.

        Returns one of: DATA_QUERY, FOLLOWUP_ANALYSIS, VISUALIZATION_REQUEST, CONVERSATIONAL
        """
        # Fast path: keyword heuristic (no LLM call)
        fast_result = self._classify_intent_fast(user_query)
        if fast_result is not None:
            logger.info(f"Fast-classified intent: {fast_result} for query: {user_query}")
            return fast_result

        # Slow path: LLM classification for ambiguous queries
        try:
            # Build context from recent conversation
            context = ""
            if len(conversation_history) > 0:
                context = "Recent conversation:\n"
                for msg in conversation_history[-3:]:  # Last 3 messages
                    role = msg.get("role", "unknown")
                    content = msg.get("content", "")
                    if isinstance(content, str):
                        context += f"{role}: {content[:200]}\n"

            # Call OpenAI for classification
            messages = [
                {"role": "system", "content": self.intent_classifier_prompt},
                {"role": "user", "content": f"{context}\n\nCurrent query: {user_query}"},
            ]

            # Use fast model for lightweight classification
            model_name = self.chat_deployment_fast or self.chat_model
            response = await self.openai_chat_client.chat.completions.create(
                model=model_name,
                messages=messages,
                temperature=0.0,
                max_tokens=50,
            )

            content = response.choices[0].message.content
            intent = content.strip() if content else "DATA_QUERY"
            logger.info(f"LLM-classified intent: {intent} for query: {user_query}")

            # Validate intent
            valid_intents = ["DATA_QUERY", "FOLLOWUP_ANALYSIS", "VISUALIZATION_REQUEST", "CONVERSATIONAL"]
            if intent not in valid_intents:
                logger.warning(f"Invalid intent '{intent}', defaulting to DATA_QUERY")
                return "DATA_QUERY"

            return intent

        except Exception as e:
            logger.error(f"Error classifying intent: {e}")
            # Default to DATA_QUERY if classification fails
            return "DATA_QUERY"

    async def resolve_entities_in_sql(self, sql_query: str) -> tuple[str, dict[str, str]]:
        """
        Resolve fuzzy entity names in SQL string literals to canonical database values.

        For example:
        - "border services" → "CBSA"
        - "revenue agency" → "CRA"
        - "global affairs" → "GAC"

        Args:
            sql_query: The SQL query containing potential fuzzy entity names

        Returns:
            Tuple of (resolved_sql_query, replacements_made)
        """
        # Ensure entity resolver cache is loaded
        await self.entity_resolver.load_caches()

        # Find all string literals in the SQL (both single and double quoted)
        string_pattern = r"'([^']+)'|\"([^\"]+)\""
        matches = re.findall(string_pattern, sql_query)

        replacements: dict[str, str] = {}
        resolved_sql = sql_query

        for match in matches:
            # match is a tuple from the alternation - get the non-empty one
            original_value = match[0] if match[0] else match[1]

            # Skip values that look like dates, numbers, or SQL keywords
            if re.match(r"^\d{4}-\d{2}-\d{2}", original_value):  # Date format
                continue
            if re.match(r"^\d+$", original_value):  # Pure number
                continue
            if original_value.upper() in ("ASC", "DESC", "NULL", "TRUE", "FALSE"):
                continue

            # Try to resolve as department
            dept_result = await self.entity_resolver.resolve_department(original_value)
            if dept_result:
                canonical, score = dept_result
                if canonical.upper() != original_value.upper():  # Only replace if different
                    logger.info(f"Entity resolution: '{original_value}' → '{canonical}' (score: {score:.1f})")
                    # Replace in the SQL, preserving the original quote style
                    resolved_sql = resolved_sql.replace(f"'{original_value}'", f"'{canonical}'")
                    resolved_sql = resolved_sql.replace(f'"{original_value}"', f"'{canonical}'")
                    replacements[original_value] = canonical
                continue

            # Try to resolve as service
            service_result = await self.entity_resolver.resolve_service(original_value)
            if service_result:
                canonical, score = service_result
                if canonical.upper() != original_value.upper():
                    logger.info(f"Entity resolution: '{original_value}' → '{canonical}' (score: {score:.1f})")
                    resolved_sql = resolved_sql.replace(f"'{original_value}'", f"'{canonical}'")
                    resolved_sql = resolved_sql.replace(f'"{original_value}"', f"'{canonical}'")
                    replacements[original_value] = canonical
                continue

            # Try to resolve as priority
            priority_result = self.entity_resolver.resolve_priority(original_value)
            if priority_result and priority_result.upper() != original_value.upper():
                logger.info(f"Entity resolution: '{original_value}' → '{priority_result}'")
                resolved_sql = resolved_sql.replace(f"'{original_value}'", f"'{priority_result}'")
                resolved_sql = resolved_sql.replace(f'"{original_value}"', f"'{priority_result}'")
                replacements[original_value] = priority_result

        if replacements:
            logger.info(f"Entity resolution applied {len(replacements)} replacements to SQL query")

        return resolved_sql, replacements

    async def execute_sql_query(
        self,
        sql_query: str,
        semantic_filter: Optional[str] = None,
        score_threshold: float = 0.01,
    ) -> dict[str, Any]:
        """
        Execute a SQL query against the PostgreSQL database.

        This tool gives you direct access to query the incident database and lookup tables.
        You can write any valid PostgreSQL query including JOINs, aggregations, and subqueries.

        Args:
            sql_query: The SQL query to execute. Must be valid PostgreSQL syntax.
                      Examples:
                      - "SELECT * FROM cir_database WHERE affected_customers = 'CBSA'
                         ORDER BY actual_start_time DESC LIMIT 10"
                      - "SELECT COUNT(*) FROM cir_database WHERE actual_start_time >= '2024-01-01'"
                      - "SELECT affected_customers, COUNT(*) as count FROM cir_database
                         GROUP BY affected_customers"

            semantic_filter: Optional semantic/conceptual filter to apply AFTER the SQL query.
                           Use this when you want to find incidents semantically related to a concept.
                           Examples:
                           - "network outages" - finds incidents semantically similar to network issues
                           - "database performance problems" - finds database-related incidents
                           - "authentication failures" - finds login/auth related incidents

                           When to use semantic_filter:
                           - User asks for incidents "about" or "related to" a concept
                           - Query involves descriptive terms (outage, performance, failure, etc.)
                           - Looking for incidents by technical symptoms rather than structured data

                           When NOT to use semantic_filter:
                           - Queries based on structured fields (customer, date, priority)
                           - Counting or aggregating
                           - Looking up definitions in lookup tables

            score_threshold: Minimum semantic similarity score (0.0-1.0) for semantic filtering.
                           Default: 0.01 (filters out very low quality matches)
                           Higher values = stricter filtering, fewer but more relevant results
                           Only used when semantic_filter is provided.

        Returns:
            Dictionary containing:
            - results: List of matching records as dictionaries
            - sql_query: The SQL query that was executed
            - row_count: Number of rows returned
            - semantic_filter: The semantic filter applied (if any)
            - metadata: Additional metadata about the query execution

        Example Usage:

            1. Simple incident search:
               sql_query = "SELECT * FROM cir_database WHERE affected_customers = 'CBSA'
                           AND actual_start_time >= '2024-01-01' ORDER BY actual_start_time DESC LIMIT 10"

            2. Incident search with semantic filtering:
               sql_query = "SELECT * FROM cir_database WHERE affected_customers = 'CBSA'
                           AND actual_start_time >= '2024-01-01'"
               semantic_filter = "network outages"
               → First filters by CBSA and date, then finds semantically relevant network incidents

            3. Count by customer:
               sql_query = "SELECT affected_customers, COUNT(*) as incident_count
                           FROM cir_database
                           WHERE actual_start_time >= '2024-01-01'
                           GROUP BY affected_customers
                           ORDER BY incident_count DESC"

            4. Join with lookup table:
               sql_query = "SELECT c.incident, c.affected_customers, d.en_deptname
                           FROM cir_database c
                           LEFT JOIN department_name d ON c.affected_customers = d.en_deptac
                           WHERE c.actual_start_time >= '2024-01-01'
                           LIMIT 10"

            5. Average resolution time:
               sql_query = "SELECT affected_customers,
                           AVG(EXTRACT(EPOCH FROM (resolution_time - actual_start_time)) / 3600) as avg_hours
                           FROM cir_database
                           WHERE resolution_time IS NOT NULL AND actual_start_time IS NOT NULL
                           GROUP BY affected_customers"

        IMPORTANT NOTES:
            - Always use ORDER BY actual_start_time DESC for time-based queries
            - Use LIMIT to avoid returning too many rows (10-50 is usually good)
            - For date comparisons, use format: '2024-01-01' or '2024-01-01 12:00:00'
            - For duration calculations: EXTRACT(EPOCH FROM (resolution_time - actual_start_time))
            - Semantic filtering adds value for conceptual searches but not for structured queries
        """
        try:
            logger.info(f"Executing SQL query: {sql_query}")

            # Ensure session is usable — if a prior query (e.g. entity resolution
            # during phase 1) left the transaction in a failed state, rollback to
            # clear the aborted state (prevents InFailedSQLTransactionError).
            if not self.searcher.db_session.is_active:
                logger.warning("DB session in failed state, rolling back before query execution")
                await self.searcher.db_session.rollback()

            # STEP 0: Resolve fuzzy entity names to canonical values
            original_sql = sql_query
            entity_replacements: dict[str, str] = {}
            try:
                sql_query, entity_replacements = await self.resolve_entities_in_sql(sql_query)
                if entity_replacements:
                    logger.info(f"Entity resolution: {entity_replacements}")
            except Exception as e:
                logger.warning(f"Entity resolution failed, proceeding with original SQL: {e}")
                await self.searcher.db_session.rollback()

            # STEP 1: Validate SQL query for safety
            validation = self.sql_validator.validate(sql_query)

            if not validation.is_valid:
                logger.error(f"SQL validation failed: {validation}")
                return {
                    "error": f"SQL validation failed: {'; '.join(validation.errors)}",
                    "sql_query": sql_query,
                    "results": [],
                    "row_count": 0,
                    "metadata": {"validation_errors": validation.errors},
                }

            # STEP 2: Auto-fix common issues (add LIMIT, etc.)
            if validation.warnings:
                logger.warning(f"SQL validation warnings: {validation.warnings}")
                sql_query = self.sql_validator.auto_fix(sql_query, validation)
                logger.info(f"Auto-fixed SQL: {sql_query}")

            if semantic_filter:
                logger.info(f"With semantic filter: {semantic_filter}")

            # Initialize semantic variables before the conditional block
            # so they are always defined for the metadata dict and exception paths
            semantic_ids: list[int] = []
            semantic_scores: dict[int, float] = {}
            pre_semantic_sql: Optional[str] = None
            score_stats: dict[str, float] = {}

            # If semantic filter is provided, use hybrid search approach
            if semantic_filter:
                # Generate embedding for semantic filter
                query_vector = await compute_text_embedding(
                    semantic_filter,
                    self.searcher.openai_embed_client,
                    self.searcher.embed_model,
                    self.searcher.embed_deployment,
                    self.searcher.embed_dimensions,
                )

                # Use the semantic search to get scored IDs
                semantic_results = await self.searcher.search(
                    query_text=semantic_filter,
                    query_vector=query_vector,
                    top=1000,  # Get many results, we'll filter with SQL
                    filters=None,
                    score_threshold=score_threshold,
                )

                # Extract IDs and scores (cap at 500 to avoid oversized IN clauses)
                max_semantic_ids = 500
                semantic_ids = [result.id for result in semantic_results[:max_semantic_ids]]
                semantic_scores = {
                    result.id: result._rag_score
                    for result in semantic_results[:max_semantic_ids]
                    if hasattr(result, "_rag_score")
                }

                if not semantic_ids:
                    return {
                        "results": [],
                        "sql_query": sql_query,
                        "row_count": 0,
                        "semantic_filter": semantic_filter,
                        "metadata": {
                            "message": "No semantically relevant results found",
                            "score_threshold": score_threshold,
                        },
                    }

                # Compute score statistics for enriched thought step
                score_values = [s for s in semantic_scores.values() if s is not None]
                score_stats = {}
                if score_values:
                    score_stats = {
                        "min": round(float(min(score_values)), 4),
                        "max": round(float(max(score_values)), 4),
                        "avg": round(float(sum(score_values) / len(score_values)), 4),
                    }

                # Save pre-injection SQL for thought step comparison
                pre_semantic_sql = sql_query

                # Modify SQL query to include semantic ID filter
                # Build the ID filter clause
                id_filter = f"id IN ({','.join(map(str, semantic_ids))})"
                sql_query = self._inject_id_filter(sql_query, id_filter)

                logger.info(f"Modified SQL with semantic filter: {sql_query}")

            # Execute the SQL query
            results = await self.searcher.execute_raw_query(sql_query, return_type="dict")

            # Clean up results: remove embedding columns and convert non-serializable types
            cleaned_results = []
            for result in results:
                cleaned_result = {}
                for key, value in result.items():
                    # Skip embedding and vector columns
                    if key in ("embedding_3l", "embedding_nomic", "text_search"):
                        continue

                    # Convert datetime objects to ISO format strings
                    if hasattr(value, "isoformat"):
                        cleaned_result[key] = value.isoformat()
                    # Convert any remaining numpy types to Python types
                    elif hasattr(value, "item"):  # numpy scalar
                        cleaned_result[key] = value.item()
                    else:
                        cleaned_result[key] = value

                # If semantic filtering was used, attach scores to results
                if semantic_filter and semantic_scores and "id" in result:
                    if result["id"] in semantic_scores:
                        score = semantic_scores[result["id"]]
                        # Convert numpy float to Python float if needed
                        cleaned_result["rag_score"] = float(score) if hasattr(score, "item") else score

                cleaned_results.append(cleaned_result)

            # Store results in session context
            result_data = {
                "results": cleaned_results,
                "sql_query": sql_query,
                "original_sql_query": original_sql if entity_replacements else None,
                "row_count": len(cleaned_results),
                "semantic_filter": semantic_filter,
                "metadata": {
                    "score_threshold": score_threshold if semantic_filter else None,
                    "semantic_matches": len(semantic_ids) if semantic_filter else None,
                    "entity_replacements": entity_replacements if entity_replacements else None,
                    # Enriched semantic metadata for thought step
                    "pre_semantic_sql": pre_semantic_sql if semantic_filter else None,
                    "score_stats": score_stats if semantic_filter else None,
                    "semantic_ids": semantic_ids[:100] if semantic_filter else None,
                    "semantic_ids_total": len(semantic_ids) if semantic_filter else None,
                    "sql_filtered_count": len(cleaned_results) if semantic_filter else None,
                },
            }
            self.last_sql_results = result_data
            self.last_query_metadata = {
                "query": sql_query,
                "row_count": len(cleaned_results),
                "timestamp": datetime.now().isoformat(),
            }

            return result_data

        except Exception as e:
            logger.error(f"Error executing SQL query: {e}")
            return {
                "error": str(e),
                "sql_query": sql_query,
                "results": [],
                "row_count": 0,
                "metadata": {"error_type": type(e).__name__},
            }

    async def analyze_results(
        self,
        data_json: str,
        analysis_instruction: str,
        output_format: str = "table",
    ) -> dict[str, Any]:
        """
        Perform semantic analysis on query results using LLM.

        Use this tool when you need to:
        - Categorize or group free-text fields semantically (e.g., group similar causes)
        - Identify patterns or themes across multiple records
        - Summarize or extract insights from unstructured text
        - Compare or correlate information across records
        - Count occurrences of conceptually similar items

        This tool is powerful for questions that SQL alone cannot answer, such as:
        - "What are the most common causes of X?" (requires semantic grouping)
        - "What patterns do you see in these incidents?" (requires pattern detection)
        - "Summarize the main issues affecting X" (requires thematic analysis)
        - "Compare the resolution approaches for X vs Y" (requires comparative analysis)

        Args:
            data_json: JSON string containing the data to analyze.
                  This should be the 'results' field from execute_sql_query output, as a JSON string.
                  Example: '[{"id": 1, "cause": "Router failed"}, {"id": 2, "cause": "Router crash"}]'

            analysis_instruction: Clear instruction for what analysis to perform.
                  Be specific about:
                  - Which fields to analyze
                  - What grouping/categorization to apply
                  - What output format you want
                  Examples:
                  - "Categorize incidents by root cause type. Group similar causes together
                     (e.g., 'router failure' and 'router crashed' = 'Hardware - Router').
                     Return categories with counts, sorted by frequency."
                  - "Identify the top 5 recurring themes in the 'cause' and 'resolution'
                     fields. For each theme, provide a brief description and example."
                  - "Compare resolution approaches: What percentage involved reboots vs
                     replacements vs configuration changes?"

            output_format: Format for the analysis output. Options:
                  - "table": Structured table format (default) - best for counts/categories
                  - "summary": Narrative summary - best for insights/patterns
                  - "list": Bulleted list - best for themes/findings
                  - "json": Structured JSON - best for further processing

        Returns:
            Dictionary containing:
            - analysis: The LLM's analysis in the requested format
            - record_count: Number of records analyzed
            - fields_analyzed: List of fields that were present in the data
            - instruction: The analysis instruction that was used

        Example Usage:

            1. Categorize causes:
               data = execute_sql_query("SELECT cause FROM cir_database
                                        WHERE affected_customers = 'ESDC'")['results']
               analyze_results(
                   data=data,
                   analysis_instruction="Group these causes into categories. Merge similar
                       causes (e.g., 'network down' and 'network outage' are the same).
                       Return a table with Category, Count, and Example Cause.",
                   output_format="table"
               )

            2. Find patterns:
               data = execute_sql_query("SELECT cause, resolution, incident_impact_description
                                        FROM cir_database WHERE priority = 'P1'")['results']
               analyze_results(
                   data=data,
                   analysis_instruction="What are the recurring patterns in P1 incidents?
                       Identify common root causes, typical resolutions, and any correlations.",
                   output_format="summary"
               )

            3. Compare approaches:
               data = execute_sql_query("SELECT cc, cause, resolution FROM cir_database
                                        WHERE cc IN ('Hardware', 'Software')")['results']
               analyze_results(
                   data=data,
                   analysis_instruction="Compare how Hardware vs Software issues are resolved.
                       What are the typical resolution strategies for each category?",
                   output_format="summary"
               )

        IMPORTANT NOTES:
            - Use this AFTER execute_sql_query to analyze the results
            - Keep data size reasonable (< 100 records ideal, < 500 max)
            - Be specific in your analysis_instruction for better results
            - This tool uses an LLM call, so use it when semantic understanding is needed
        """
        try:
            # Parse JSON string to list of dicts
            try:
                data = json.loads(data_json)
            except json.JSONDecodeError as e:
                return {
                    "error": f"Invalid JSON: {str(e)}",
                    "analysis": "Failed to parse data_json as JSON.",
                    "record_count": 0,
                    "fields_analyzed": [],
                    "instruction": analysis_instruction,
                }

            if not data:
                return {
                    "analysis": "No data provided for analysis.",
                    "record_count": 0,
                    "fields_analyzed": [],
                    "instruction": analysis_instruction,
                }

            # Get fields present in the data
            fields_analyzed = list(data[0].keys()) if data else []

            # Truncate data if too large to avoid context limits
            max_records = 200
            truncated = False
            if len(data) > max_records:
                data = data[:max_records]
                truncated = True
                logger.warning(f"Truncated analysis data from {len(data)} to {max_records} records")

            # Format the data for the LLM (already have it as string, but re-format for consistency)
            data_str = json.dumps(data, indent=2, default=str)

            # Build the analysis prompt
            format_instructions = {
                "table": "Format your response as a markdown table with clear headers.",
                "summary": "Format your response as a clear narrative summary with key insights.",
                "list": "Format your response as a bulleted list of findings.",
                "json": "Format your response as valid JSON that could be parsed programmatically.",
            }

            analysis_prompt = f"""You are a data analyst. Analyze the following data and respond to the instruction.

DATA ({len(data)} records{", truncated from larger dataset" if truncated else ""}):
{data_str}

INSTRUCTION:
{analysis_instruction}

OUTPUT FORMAT:
{format_instructions.get(output_format, format_instructions["table"])}

Provide a clear, accurate analysis. If grouping or categorizing, be consistent and explain your logic.
If counts don't match the total, explain why (e.g., records may fall into multiple categories or none)."""

            # Call the LLM for analysis
            model_name = self.chat_deployment if self.chat_deployment else self.chat_model
            system_msg = (
                "You are a precise data analyst. Analyze data accurately and provide clear, actionable insights."
            )
            response = await self.openai_chat_client.chat.completions.create(
                model=model_name,
                messages=[
                    {"role": "system", "content": system_msg},
                    {"role": "user", "content": analysis_prompt},
                ],
                temperature=0.1,  # Low temperature for consistent analysis
                max_tokens=2000,
            )

            analysis = response.choices[0].message.content

            logger.info(f"Completed analysis of {len(data)} records")

            return {
                "analysis": analysis,
                "record_count": len(data),
                "fields_analyzed": fields_analyzed,
                "instruction": analysis_instruction,
                "truncated": truncated,
            }

        except Exception as e:
            logger.error(f"Error analyzing results: {e}")
            record_count = 0
            try:
                record_count = len(data)  # type: ignore[possibly-undefined]
            except NameError:
                pass
            return {
                "error": str(e),
                "analysis": f"Analysis failed: {str(e)}",
                "record_count": record_count,
                "fields_analyzed": [],
                "instruction": analysis_instruction,
            }

    async def create_plot(
        self,
        sql_query: str,
        chart_type: str = "bar",
        x_column: Optional[str] = None,
        y_column: Optional[str] = None,
        title: Optional[str] = None,
        x_label: Optional[str] = None,
        y_label: Optional[str] = None,
    ) -> str:
        """
        Create a Plotly chart from SQL query results.

        This tool generates visualizations by executing a SQL query and formatting the results
        as a Plotly chart specification. The chart will be rendered in the chat interface.

        Args:
            sql_query: The SQL query to execute to get the data for the plot.
                      Should return columns that can be used for x and y axes.
                      Examples:
                      - "SELECT affected_customers, COUNT(*) as count FROM cir_database
                         GROUP BY affected_customers ORDER BY count DESC LIMIT 10"
                      - "SELECT DATE(actual_start_time) as date, COUNT(*) as incidents
                         FROM cir_database WHERE actual_start_time >= '2024-01-01'
                         GROUP BY DATE(actual_start_time) ORDER BY date"

            chart_type: Type of chart to create. Options:
                       - "bar" (default): Bar chart
                       - "line": Line chart
                       - "scatter": Scatter plot
                       - "pie": Pie chart
                       - "histogram": Histogram

            x_column: Name of the column to use for x-axis. If not specified, uses first column.

            y_column: Name of the column to use for y-axis. If not specified, uses second column.
                     For pie charts, this is the values column.

            title: Optional title for the chart. If not specified, auto-generates from query.

            x_label: Optional label for x-axis. If not specified, uses column name.

            y_label: Optional label for y-axis. If not specified, uses column name.

        Returns:
            A string containing the Plotly chart specification wrapped in markdown code block.
            This will be automatically rendered as an interactive chart in the UI.

        Example Usage:

            1. Bar chart of incidents by customer:
               sql_query = "SELECT affected_customers, COUNT(*) as incident_count
                           FROM cir_database GROUP BY affected_customers
                           ORDER BY incident_count DESC LIMIT 10"
               chart_type = "bar"
               x_column = "affected_customers"
               y_column = "incident_count"
               title = "Top 10 Customers by Incident Count"

            2. Line chart of incidents over time:
               sql_query = "SELECT DATE(actual_start_time) as date, COUNT(*) as count
                           FROM cir_database WHERE actual_start_time >= '2024-01-01'
                           GROUP BY DATE(actual_start_time) ORDER BY date"
               chart_type = "line"
               title = "Incidents Over Time"

            3. Pie chart of incidents by priority:
               sql_query = "SELECT priority, COUNT(*) as count FROM cir_database
                           GROUP BY priority"
               chart_type = "pie"

        IMPORTANT NOTES:
            - SQL query should return data in a format suitable for the chart type
            - For time series, ensure dates are properly formatted and ordered
            - Limit results to avoid cluttered charts (10-50 items usually works well)
            - For pie charts, query should return category and value columns
        """
        try:
            if not self.searcher.db_session.is_active:
                await self.searcher.db_session.rollback()

            logger.info(f"Creating {chart_type} plot from SQL: {sql_query}")

            # Execute the SQL query
            results = await self.searcher.execute_raw_query(sql_query, return_type="dict")

            if not results:
                return "No data returned from query. Cannot create plot."

            # Convert results to clean format
            cleaned_results = []
            for result in results:
                cleaned_result = {}
                for key, value in result.items():
                    # Skip embedding columns
                    if key in ("embedding_3l", "embedding_nomic", "text_search"):
                        continue

                    # Convert datetime objects to ISO format strings
                    if hasattr(value, "isoformat"):
                        cleaned_result[key] = value.isoformat()
                    # Convert numpy types to Python types
                    elif hasattr(value, "item"):
                        cleaned_result[key] = value.item()
                    else:
                        cleaned_result[key] = value

                cleaned_results.append(cleaned_result)

            # Determine x and y columns if not specified
            if not cleaned_results:
                return "No valid data for plotting."

            columns = list(cleaned_results[0].keys())
            if len(columns) < 2 and chart_type != "pie":
                return f"Insufficient columns for {chart_type} chart. Need at least 2 columns."

            x_col = x_column or columns[0]
            y_col = y_column or (columns[1] if len(columns) > 1 else columns[0])

            # Extract data for plotting
            x_data = [row.get(x_col) for row in cleaned_results]
            y_data = [row.get(y_col) for row in cleaned_results]

            # Create Plotly specification based on chart type
            plotly_spec = {"data": [], "layout": {}}

            if chart_type == "bar":
                plotly_spec["data"] = [{"x": x_data, "y": y_data, "type": "bar", "name": y_col}]
            elif chart_type == "line":
                plotly_spec["data"] = [
                    {"x": x_data, "y": y_data, "type": "scatter", "mode": "lines+markers", "name": y_col}
                ]
            elif chart_type == "scatter":
                plotly_spec["data"] = [{"x": x_data, "y": y_data, "type": "scatter", "mode": "markers", "name": y_col}]
            elif chart_type == "pie":
                plotly_spec["data"] = [
                    {
                        "labels": x_data,
                        "values": y_data,
                        "type": "pie",
                        "textinfo": "label+percent",
                        "textposition": "auto",
                        "hoverinfo": "label+value+percent",
                        "automargin": True,
                    }
                ]
            elif chart_type == "histogram":
                plotly_spec["data"] = [{"x": x_data, "type": "histogram", "name": x_col}]
            else:
                return f"Unknown chart type: {chart_type}"

            # Set layout options
            if chart_type == "pie":
                plotly_spec["layout"] = {
                    "title": title or f"{chart_type.capitalize()} Chart",
                    "showlegend": True,
                    "autosize": True,
                    "margin": {"t": 60, "r": 120, "b": 40, "l": 20},
                }
            else:
                plotly_spec["layout"] = {
                    "title": title or f"{chart_type.capitalize()} Chart",
                    "xaxis": {"title": x_label or x_col},
                    "yaxis": {"title": y_label or y_col},
                    "showlegend": True,
                }

            # Store the plot data for later insertion
            plotly_json = json.dumps(plotly_spec, indent=2)
            plot_code_block = f"```plotly\n{plotly_json}\n```"
            self.plot_outputs.append(plot_code_block)

            # Return a simple placeholder that won't disrupt streaming
            return "[Chart generated - see visualization above]"

        except Exception as e:
            logger.error(f"Error creating plot: {e}")
            return f"Error creating plot: {str(e)}"

    async def create_dynamic_plot(
        self,
        sql_query: str,
        chart_type: str = "bar",
        x_column: Optional[str] = None,
        y_column: Optional[str] = None,
        breakdown_column: Optional[str] = None,
        title: Optional[str] = None,
        x_label: Optional[str] = None,
        y_label: Optional[str] = None,
    ) -> str:
        """
        Create advanced Plotly charts with support for breakdowns and grouping.

        This enhanced plotting tool supports:
        - Stacked bar charts (breakdown by category)
        - Grouped bar charts
        - Multi-line charts (time series with multiple series)
        - Advanced aggregations

        Args:
            sql_query: The SQL query to execute to get the data for the plot.
                      For breakdowns, query should return three columns: x_value, breakdown_category, y_value
                      Examples:
                      - "SELECT DATE(actual_start_time) as date, priority, COUNT(*) as count
                         FROM cir_database WHERE actual_start_time >= '2024-01-01'
                         GROUP BY date, priority ORDER BY date, priority"

            chart_type: Type of chart. Options:
                       - "bar" (default): Bar chart (can be stacked if breakdown_column provided)
                       - "line": Line chart (supports multiple lines if breakdown_column provided)
                       - "scatter": Scatter plot
                       - "pie": Pie chart (breakdown creates donut chart)

            x_column: Name of the column for x-axis. If not specified, uses first column.

            y_column: Name of the column for y-axis (values). If not specified, uses last column.

            breakdown_column: Optional column to use for creating multiple series/categories.
                            This enables:
                            - Stacked/grouped bar charts
                            - Multiple lines in line charts
                            - Nested pie charts

            title: Optional chart title.

            x_label: Optional x-axis label.

            y_label: Optional y-axis label.

        Returns:
            A string with the chart specification that will be rendered in the UI.

        Example Usage:

            1. Stacked bar chart - incidents by month, broken down by priority:
               sql_query = "SELECT DATE_TRUNC('month', actual_start_time) as month,
                           priority, COUNT(*) as count FROM cir_database
                           WHERE actual_start_time >= '2024-01-01'
                           GROUP BY month, priority ORDER BY month, priority"
               chart_type = "bar"
               x_column = "month"
               y_column = "count"
               breakdown_column = "priority"
               title = "Incidents by Month (by Priority)"

            2. Multi-line chart - incidents over time for different customers:
               sql_query = "SELECT DATE(actual_start_time) as date, affected_customers, COUNT(*) as count
                           FROM cir_database WHERE actual_start_time >= '2024-01-01'
                           AND affected_customers IN ('CBSA', 'CRA', 'GAC')
                           GROUP BY date, affected_customers ORDER BY date"
               chart_type = "line"
               breakdown_column = "affected_customers"
               title = "Incidents Over Time by Customer"

            3. Grouped bar chart - average resolution time by customer and priority:
               sql_query = "SELECT affected_customers, priority,
                           AVG(EXTRACT(EPOCH FROM (resolution_time - actual_start_time)) / 3600) as avg_hours
                           FROM cir_database WHERE resolution_time IS NOT NULL
                           GROUP BY affected_customers, priority"
               chart_type = "bar"
               breakdown_column = "priority"
               title = "Avg Resolution Time by Customer and Priority"
        """
        try:
            if not self.searcher.db_session.is_active:
                await self.searcher.db_session.rollback()

            logger.info(f"Creating dynamic {chart_type} plot with breakdown from SQL: {sql_query}")

            # Execute the SQL query
            results = await self.searcher.execute_raw_query(sql_query, return_type="dict")

            if not results:
                return "No data returned from query. Cannot create plot."

            # Convert results to clean format
            cleaned_results = []
            for result in results:
                cleaned_result = {}
                for key, value in result.items():
                    if key in ("embedding_3l", "embedding_nomic", "text_search"):
                        continue
                    if hasattr(value, "isoformat"):
                        cleaned_result[key] = value.isoformat()
                    elif hasattr(value, "item"):
                        cleaned_result[key] = value.item()
                    else:
                        cleaned_result[key] = value
                cleaned_results.append(cleaned_result)

            if not cleaned_results:
                return "No valid data for plotting."

            columns = list(cleaned_results[0].keys())
            if len(columns) < 2:
                return f"Insufficient columns for {chart_type} chart. Need at least 2 columns."

            # Determine columns
            x_col = x_column or columns[0]
            y_col = y_column or columns[-1]
            breakdown_col = breakdown_column

            plotly_spec = {"data": [], "layout": {}}

            # If no breakdown, use simple plotting
            if not breakdown_col or breakdown_col not in columns:
                x_data = [row.get(x_col) for row in cleaned_results]
                y_data = [row.get(y_col) for row in cleaned_results]

                if chart_type == "bar":
                    plotly_spec["data"] = [{"x": x_data, "y": y_data, "type": "bar", "name": y_col}]
                elif chart_type == "line":
                    plotly_spec["data"] = [
                        {"x": x_data, "y": y_data, "type": "scatter", "mode": "lines+markers", "name": y_col}
                    ]
                elif chart_type == "scatter":
                    plotly_spec["data"] = [
                        {"x": x_data, "y": y_data, "type": "scatter", "mode": "markers", "name": y_col}
                    ]
                elif chart_type == "pie":
                    plotly_spec["data"] = [
                        {
                            "labels": x_data,
                            "values": y_data,
                            "type": "pie",
                            "textinfo": "label+percent",
                            "hoverinfo": "label+value+percent",
                        }
                    ]
            else:
                # WITH BREAKDOWN: Create multiple series
                import pandas as pd

                df = pd.DataFrame(cleaned_results)

                if chart_type == "bar":
                    # Stacked or grouped bar chart
                    for category in df[breakdown_col].unique():
                        category_data = df[df[breakdown_col] == category]
                        plotly_spec["data"].append(
                            {
                                "x": category_data[x_col].tolist(),
                                "y": category_data[y_col].tolist(),
                                "type": "bar",
                                "name": str(category),
                            }
                        )
                    plotly_spec["layout"]["barmode"] = "stack"  # or "group" for side-by-side

                elif chart_type == "line":
                    # Multi-line chart
                    for category in df[breakdown_col].unique():
                        category_data = df[df[breakdown_col] == category]
                        plotly_spec["data"].append(
                            {
                                "x": category_data[x_col].tolist(),
                                "y": category_data[y_col].tolist(),
                                "type": "scatter",
                                "mode": "lines+markers",
                                "name": str(category),
                            }
                        )

                elif chart_type == "scatter":
                    # Scatter plot with categories as colors
                    for category in df[breakdown_col].unique():
                        category_data = df[df[breakdown_col] == category]
                        plotly_spec["data"].append(
                            {
                                "x": category_data[x_col].tolist(),
                                "y": category_data[y_col].tolist(),
                                "type": "scatter",
                                "mode": "markers",
                                "name": str(category),
                            }
                        )

                elif chart_type == "pie":
                    # Sunburst or nested donut chart
                    plotly_spec["data"] = [
                        {
                            "labels": df[breakdown_col].tolist(),
                            "values": df[y_col].tolist(),
                            "type": "pie",
                            "textinfo": "label+percent",
                            "hoverinfo": "label+value+percent",
                        }
                    ]

            # Set layout
            if chart_type == "pie":
                plotly_spec["layout"] = {
                    "title": title or f"{chart_type.capitalize()} Chart",
                    "showlegend": True,
                    "autosize": True,
                    "margin": {"t": 60, "r": 120, "b": 40, "l": 20},
                }
            else:
                plotly_spec["layout"] = {
                    "title": title or f"{chart_type.capitalize()} Chart",
                    "xaxis": {"title": x_label or x_col},
                    "yaxis": {"title": y_label or y_col},
                    "showlegend": True,
                    "hovermode": "closest",
                }

            # Store and return
            plotly_json = json.dumps(plotly_spec, indent=2)
            plot_code_block = f"```plotly\n{plotly_json}\n```"
            self.plot_outputs.append(plot_code_block)

            return "[Chart generated - see visualization above]"

        except Exception as e:
            logger.error(f"Error creating dynamic plot: {e}")
            return f"Error creating dynamic plot: {str(e)}"

    async def create_advanced_plot(
        self,
        sql_query: str,
        chart_type: str = "bar",
        x_column: Optional[str] = None,
        y_column: Optional[str] = None,
        z_column: Optional[str] = None,
        breakdown_column: Optional[str] = None,
        size_column: Optional[str] = None,
        title: Optional[str] = None,
        x_label: Optional[str] = None,
        y_label: Optional[str] = None,
        color_scale: Optional[str] = None,
        orientation: Optional[str] = None,
        show_values: bool = False,
    ) -> str:
        """
        Create advanced Plotly visualizations with extended chart type support.

        This comprehensive plotting tool supports all standard and advanced chart types:

        BASIC CHARTS:
        - "bar": Bar chart (vertical or horizontal)
        - "line": Line chart with markers
        - "scatter": Scatter plot
        - "pie": Pie chart
        - "histogram": Histogram for distributions

        STATISTICAL CHARTS:
        - "box": Box plot for distribution analysis (shows median, quartiles, outliers)
        - "violin": Violin plot (box plot + density distribution)

        ADVANCED CHARTS:
        - "heatmap": Heatmap for correlation matrices or 2D data patterns
        - "area": Area chart (filled line chart, good for cumulative data)
        - "treemap": Hierarchical treemap (better than pie for many categories)
        - "bubble": Bubble chart (scatter with size dimension)
        - "funnel": Funnel chart for process/conversion analysis
        - "waterfall": Waterfall chart for showing cumulative effect
        - "gauge": Gauge/indicator for KPIs (single value display)
        - "table": Formatted data table

        MULTI-AXIS:
        - "dual_axis": Dual Y-axis chart (compare different scales)

        Args:
            sql_query: SQL query to get data. Format depends on chart type:
                - Box/Violin: SELECT category, value FROM ... (or just SELECT value FROM ...)
                - Heatmap: SELECT x_cat, y_cat, value FROM ... (pivot table format)
                - Treemap: SELECT category, parent_category, value FROM ...
                - Bubble: SELECT x, y, size, [label] FROM ...
                - Gauge: SELECT value, [max_value] FROM ... LIMIT 1
                - Waterfall: SELECT category, value FROM ... (positive/negative values)

            chart_type: Type of chart (see list above)

            x_column: Column for x-axis (auto-detected if not specified)
            y_column: Column for y-axis / values
            z_column: Column for z-axis (heatmap values) or secondary y-axis (dual_axis)
            breakdown_column: Column for grouping/coloring data points
            size_column: Column for bubble sizes (bubble chart only)

            title: Chart title
            x_label: X-axis label
            y_label: Y-axis label
            color_scale: Color scale for heatmaps ("Viridis", "Blues", "RdYlGn", "Plasma")
            orientation: "v" (vertical) or "h" (horizontal) for bar/box charts
            show_values: Show values on chart (for bar, waterfall)

        Returns:
            Chart specification string that renders in UI.

        Example Usage:

            1. Box plot - resolution times by priority:
               sql_query = "SELECT priority, EXTRACT(EPOCH FROM (resolution_time - actual_start_time))/3600 as hours
                           FROM cir_database WHERE resolution_time IS NOT NULL"
               chart_type = "box"
               x_column = "priority"
               y_column = "hours"
               title = "Resolution Time Distribution by Priority"

            2. Heatmap - incidents by day of week and hour:
               sql_query = "SELECT EXTRACT(DOW FROM actual_start_time) as day,
                           EXTRACT(HOUR FROM actual_start_time) as hour, COUNT(*) as count
                           FROM cir_database GROUP BY day, hour"
               chart_type = "heatmap"
               x_column = "hour"
               y_column = "day"
               z_column = "count"
               title = "Incident Heatmap by Day and Hour"

            3. Treemap - incidents by branch and service:
               sql_query = "SELECT branch, service, COUNT(*) as count
                           FROM cir_database GROUP BY branch, service"
               chart_type = "treemap"
               title = "Incidents by Branch and Service"

            4. Bubble chart - customers by incident count and avg resolution time:
               sql_query = "SELECT affected_customers, COUNT(*) as incidents,
                           AVG(EXTRACT(EPOCH FROM (resolution_time - actual_start_time))/3600) as avg_hours
                           FROM cir_database WHERE resolution_time IS NOT NULL
                           GROUP BY affected_customers"
               chart_type = "bubble"
               x_column = "incidents"
               y_column = "avg_hours"
               size_column = "incidents"
               title = "Customers: Incidents vs Resolution Time"

            5. Gauge - current month incident count:
               sql_query = "SELECT COUNT(*) as value FROM cir_database
                           WHERE actual_start_time >= DATE_TRUNC('month', CURRENT_DATE)"
               chart_type = "gauge"
               title = "Incidents This Month"

            6. Area chart - cumulative incidents over time:
               sql_query = "SELECT DATE(actual_start_time) as date, COUNT(*) as count
                           FROM cir_database GROUP BY date ORDER BY date"
               chart_type = "area"
               title = "Incidents Over Time"

            7. Waterfall - incident changes by month:
               sql_query = "SELECT TO_CHAR(actual_start_time, 'Mon') as month, COUNT(*) as count
                           FROM cir_database GROUP BY month, DATE_TRUNC('month', actual_start_time)
                           ORDER BY DATE_TRUNC('month', actual_start_time)"
               chart_type = "waterfall"
               title = "Monthly Incident Counts"
        """
        try:
            if not self.searcher.db_session.is_active:
                await self.searcher.db_session.rollback()

            logger.info(f"Creating advanced {chart_type} plot from SQL: {sql_query}")

            # Execute the SQL query
            results = await self.searcher.execute_raw_query(sql_query, return_type="dict")

            if not results:
                return "No data returned from query. Cannot create plot."

            # Clean results
            cleaned_results = []
            for result in results:
                cleaned_result = {}
                for key, value in result.items():
                    if key in ("embedding_3l", "embedding_nomic", "text_search"):
                        continue
                    if hasattr(value, "isoformat"):
                        cleaned_result[key] = value.isoformat()
                    elif hasattr(value, "item"):
                        cleaned_result[key] = value.item()
                    elif value is None:
                        cleaned_result[key] = None
                    else:
                        cleaned_result[key] = value
                cleaned_results.append(cleaned_result)

            if not cleaned_results:
                return "No valid data for plotting."

            import pandas as pd

            df = pd.DataFrame(cleaned_results)
            columns = list(df.columns)

            # Auto-detect columns
            x_col = x_column or columns[0]
            y_col = y_column or (columns[1] if len(columns) > 1 else columns[0])
            z_col = z_column or (columns[2] if len(columns) > 2 else None)

            plotly_spec: dict = {"data": [], "layout": {}}

            # ==================== BASIC CHARTS ====================
            if chart_type == "bar":
                if breakdown_column and breakdown_column in columns:
                    for category in df[breakdown_column].unique():
                        cat_df = df[df[breakdown_column] == category]
                        trace = {
                            "x": cat_df[x_col].tolist(),
                            "y": cat_df[y_col].tolist(),
                            "type": "bar",
                            "name": str(category),
                            "orientation": orientation or "v",
                        }
                        if show_values:
                            trace["text"] = cat_df[y_col].tolist()
                            trace["textposition"] = "auto"
                        plotly_spec["data"].append(trace)
                    plotly_spec["layout"]["barmode"] = "stack"
                else:
                    trace = {
                        "x": df[x_col].tolist(),
                        "y": df[y_col].tolist(),
                        "type": "bar",
                        "name": y_col,
                        "orientation": orientation or "v",
                    }
                    if show_values:
                        trace["text"] = df[y_col].tolist()
                        trace["textposition"] = "auto"
                    plotly_spec["data"] = [trace]

            elif chart_type == "line":
                if breakdown_column and breakdown_column in columns:
                    for category in df[breakdown_column].unique():
                        cat_df = df[df[breakdown_column] == category].sort_values(x_col)
                        plotly_spec["data"].append(
                            {
                                "x": cat_df[x_col].tolist(),
                                "y": cat_df[y_col].tolist(),
                                "type": "scatter",
                                "mode": "lines+markers",
                                "name": str(category),
                            }
                        )
                else:
                    df_sorted = df.sort_values(x_col) if x_col in df.columns else df
                    plotly_spec["data"] = [
                        {
                            "x": df_sorted[x_col].tolist(),
                            "y": df_sorted[y_col].tolist(),
                            "type": "scatter",
                            "mode": "lines+markers",
                            "name": y_col,
                        }
                    ]

            elif chart_type == "scatter":
                if breakdown_column and breakdown_column in columns:
                    for category in df[breakdown_column].unique():
                        cat_df = df[df[breakdown_column] == category]
                        plotly_spec["data"].append(
                            {
                                "x": cat_df[x_col].tolist(),
                                "y": cat_df[y_col].tolist(),
                                "type": "scatter",
                                "mode": "markers",
                                "name": str(category),
                            }
                        )
                else:
                    plotly_spec["data"] = [
                        {
                            "x": df[x_col].tolist(),
                            "y": df[y_col].tolist(),
                            "type": "scatter",
                            "mode": "markers",
                            "name": y_col,
                        }
                    ]

            elif chart_type == "pie":
                plotly_spec["data"] = [
                    {
                        "labels": df[x_col].tolist(),
                        "values": df[y_col].tolist(),
                        "type": "pie",
                        "textinfo": "label+percent",
                        "hoverinfo": "label+value+percent",
                    }
                ]

            elif chart_type == "histogram":
                plotly_spec["data"] = [
                    {
                        "x": df[x_col].tolist(),
                        "type": "histogram",
                        "name": x_col,
                        "nbinsx": 20,
                    }
                ]

            # ==================== STATISTICAL CHARTS ====================
            elif chart_type == "box":
                if breakdown_column and breakdown_column in columns:
                    for category in df[breakdown_column].unique():
                        cat_df = df[df[breakdown_column] == category]
                        plotly_spec["data"].append(
                            {
                                "y": cat_df[y_col].tolist(),
                                "type": "box",
                                "name": str(category),
                                "boxpoints": "outliers",
                            }
                        )
                elif x_col != y_col and x_col in columns:
                    # Group by x_col
                    for category in df[x_col].unique():
                        cat_df = df[df[x_col] == category]
                        plotly_spec["data"].append(
                            {
                                "y": cat_df[y_col].tolist(),
                                "type": "box",
                                "name": str(category),
                                "boxpoints": "outliers",
                            }
                        )
                else:
                    plotly_spec["data"] = [
                        {
                            "y": df[y_col].tolist(),
                            "type": "box",
                            "name": y_col,
                            "boxpoints": "outliers",
                        }
                    ]

            elif chart_type == "violin":
                if breakdown_column and breakdown_column in columns:
                    for category in df[breakdown_column].unique():
                        cat_df = df[df[breakdown_column] == category]
                        plotly_spec["data"].append(
                            {
                                "y": cat_df[y_col].tolist(),
                                "type": "violin",
                                "name": str(category),
                                "box": {"visible": True},
                                "meanline": {"visible": True},
                            }
                        )
                elif x_col != y_col and x_col in columns:
                    for category in df[x_col].unique():
                        cat_df = df[df[x_col] == category]
                        plotly_spec["data"].append(
                            {
                                "y": cat_df[y_col].tolist(),
                                "type": "violin",
                                "name": str(category),
                                "box": {"visible": True},
                                "meanline": {"visible": True},
                            }
                        )
                else:
                    plotly_spec["data"] = [
                        {
                            "y": df[y_col].tolist(),
                            "type": "violin",
                            "name": y_col,
                            "box": {"visible": True},
                            "meanline": {"visible": True},
                        }
                    ]

            # ==================== ADVANCED CHARTS ====================
            elif chart_type == "heatmap":
                # Pivot data for heatmap
                if z_col and z_col in columns:
                    pivot_df = df.pivot_table(index=y_col, columns=x_col, values=z_col, aggfunc="sum").fillna(0)
                else:
                    pivot_df = df.pivot_table(index=y_col, columns=x_col, values=columns[-1], aggfunc="sum").fillna(0)

                plotly_spec["data"] = [
                    {
                        "z": pivot_df.values.tolist(),
                        "x": [str(c) for c in pivot_df.columns.tolist()],
                        "y": [str(i) for i in pivot_df.index.tolist()],
                        "type": "heatmap",
                        "colorscale": color_scale or "Viridis",
                        "hoverongaps": False,
                    }
                ]
                plotly_spec["layout"]["yaxis"] = {"autorange": "reversed"}

            elif chart_type == "area":
                if breakdown_column and breakdown_column in columns:
                    for category in df[breakdown_column].unique():
                        cat_df = df[df[breakdown_column] == category].sort_values(x_col)
                        plotly_spec["data"].append(
                            {
                                "x": cat_df[x_col].tolist(),
                                "y": cat_df[y_col].tolist(),
                                "type": "scatter",
                                "mode": "lines",
                                "fill": "tonexty",
                                "name": str(category),
                            }
                        )
                else:
                    df_sorted = df.sort_values(x_col) if x_col in df.columns else df
                    plotly_spec["data"] = [
                        {
                            "x": df_sorted[x_col].tolist(),
                            "y": df_sorted[y_col].tolist(),
                            "type": "scatter",
                            "mode": "lines",
                            "fill": "tozeroy",
                            "name": y_col,
                        }
                    ]

            elif chart_type == "treemap":
                # Treemap: needs labels, parents, values
                if breakdown_column and breakdown_column in columns:
                    # Two-level hierarchy
                    labels = []
                    parents = []
                    values = []

                    # Add parent categories
                    parent_sums = df.groupby(breakdown_column)[y_col].sum()
                    for parent in parent_sums.index:
                        labels.append(str(parent))
                        parents.append("")
                        values.append(parent_sums[parent])

                    # Add children
                    for _, row in df.iterrows():
                        labels.append(f"{row[x_col]}")
                        parents.append(str(row[breakdown_column]))
                        values.append(row[y_col])

                    plotly_spec["data"] = [
                        {
                            "type": "treemap",
                            "labels": labels,
                            "parents": parents,
                            "values": values,
                            "textinfo": "label+value+percent entry",
                        }
                    ]
                else:
                    plotly_spec["data"] = [
                        {
                            "type": "treemap",
                            "labels": df[x_col].astype(str).tolist(),
                            "parents": [""] * len(df),
                            "values": df[y_col].tolist(),
                            "textinfo": "label+value+percent entry",
                        }
                    ]

            elif chart_type == "bubble":
                size_col = size_column or (columns[2] if len(columns) > 2 else y_col)
                sizes = df[size_col].tolist() if size_col in columns else df[y_col].tolist()
                # Normalize sizes
                max_size = max(sizes) if sizes else 1
                normalized_sizes = [max(5, (s / max_size) * 50) for s in sizes]

                if breakdown_column and breakdown_column in columns:
                    for category in df[breakdown_column].unique():
                        cat_df = df[df[breakdown_column] == category]
                        cat_sizes = [max(5, (s / max_size) * 50) for s in cat_df[size_col].tolist()]
                        plotly_spec["data"].append(
                            {
                                "x": cat_df[x_col].tolist(),
                                "y": cat_df[y_col].tolist(),
                                "type": "scatter",
                                "mode": "markers",
                                "marker": {"size": cat_sizes, "sizemode": "diameter"},
                                "name": str(category),
                                "text": cat_df[x_col].astype(str).tolist() if x_col in cat_df else None,
                            }
                        )
                else:
                    plotly_spec["data"] = [
                        {
                            "x": df[x_col].tolist(),
                            "y": df[y_col].tolist(),
                            "type": "scatter",
                            "mode": "markers",
                            "marker": {"size": normalized_sizes, "sizemode": "diameter"},
                            "text": df[columns[0]].astype(str).tolist() if columns else None,
                            "name": "Data",
                        }
                    ]

            elif chart_type == "funnel":
                plotly_spec["data"] = [
                    {
                        "type": "funnel",
                        "y": df[x_col].tolist(),
                        "x": df[y_col].tolist(),
                        "textinfo": "value+percent initial",
                    }
                ]

            elif chart_type == "waterfall":
                plotly_spec["data"] = [
                    {
                        "type": "waterfall",
                        "x": df[x_col].tolist(),
                        "y": df[y_col].tolist(),
                        "connector": {"line": {"color": "rgb(63, 63, 63)"}},
                        "increasing": {"marker": {"color": "green"}},
                        "decreasing": {"marker": {"color": "red"}},
                        "textposition": "outside",
                        "text": df[y_col].tolist() if show_values else None,
                    }
                ]

            elif chart_type == "gauge":
                value = df[y_col].iloc[0] if len(df) > 0 else 0
                max_val = df[z_col].iloc[0] if z_col and z_col in columns and len(df) > 0 else value * 1.5
                plotly_spec["data"] = [
                    {
                        "type": "indicator",
                        "mode": "gauge+number+delta",
                        "value": value,
                        "title": {"text": title or y_col},
                        "gauge": {
                            "axis": {"range": [0, max_val]},
                            "bar": {"color": "darkblue"},
                            "steps": [
                                {"range": [0, max_val * 0.5], "color": "lightgray"},
                                {"range": [max_val * 0.5, max_val * 0.75], "color": "gray"},
                                {"range": [max_val * 0.75, max_val], "color": "darkgray"},
                            ],
                            "threshold": {
                                "line": {"color": "red", "width": 4},
                                "thickness": 0.75,
                                "value": max_val * 0.9,
                            },
                        },
                    }
                ]

            elif chart_type == "table":
                # Formatted table
                header_values = list(df.columns)
                cell_values = [df[col].tolist() for col in df.columns]
                plotly_spec["data"] = [
                    {
                        "type": "table",
                        "header": {
                            "values": header_values,
                            "fill_color": "paleturquoise",
                            "align": "left",
                        },
                        "cells": {
                            "values": cell_values,
                            "fill_color": "lavender",
                            "align": "left",
                        },
                    }
                ]

            elif chart_type == "dual_axis":
                # Dual Y-axis chart
                y2_col = z_col or (columns[2] if len(columns) > 2 else y_col)
                plotly_spec["data"] = [
                    {
                        "x": df[x_col].tolist(),
                        "y": df[y_col].tolist(),
                        "type": "scatter",
                        "mode": "lines+markers",
                        "name": y_col,
                        "yaxis": "y1",
                    },
                    {
                        "x": df[x_col].tolist(),
                        "y": df[y2_col].tolist(),
                        "type": "scatter",
                        "mode": "lines+markers",
                        "name": y2_col,
                        "yaxis": "y2",
                    },
                ]
                plotly_spec["layout"]["yaxis2"] = {
                    "title": y2_col,
                    "overlaying": "y",
                    "side": "right",
                }

            else:
                supported = "bar, line, scatter, pie, histogram, box, violin, heatmap, "
                supported += "area, treemap, bubble, funnel, waterfall, gauge, table, dual_axis"
                return f"Unknown chart type: {chart_type}. Supported: {supported}"

            # ==================== LAYOUT ====================
            if chart_type not in ("pie", "gauge", "table", "treemap"):
                plotly_spec["layout"].update(
                    {
                        "title": title or f"{chart_type.capitalize()} Chart",
                        "xaxis": plotly_spec["layout"].get("xaxis", {}) | {"title": x_label or x_col},
                        "yaxis": plotly_spec["layout"].get("yaxis", {}) | {"title": y_label or y_col},
                        "showlegend": True,
                        "hovermode": "closest",
                    }
                )
            elif chart_type == "pie":
                plotly_spec["layout"] = {
                    "title": title or "Pie Chart",
                    "showlegend": True,
                }
            elif chart_type == "treemap":
                plotly_spec["layout"] = {
                    "title": title or "Treemap",
                }
            elif chart_type == "gauge":
                plotly_spec["layout"] = {
                    "margin": {"t": 50, "b": 50, "l": 50, "r": 50},
                }

            # Store and return
            plotly_json = json.dumps(plotly_spec, indent=2)
            plot_code_block = f"```plotly\n{plotly_json}\n```"
            self.plot_outputs.append(plot_code_block)

            return "[Chart generated - see visualization above]"

        except Exception as e:
            logger.error(f"Error creating advanced plot: {e}")
            import traceback

            logger.error(traceback.format_exc())
            return f"Error creating advanced plot: {str(e)}"

    async def search_clusters(self) -> dict[str, Any]:
        """
        List all incident clusters with their labels, descriptions, and sizes.

        Use this tool when:
        - User asks about types/categories of incidents
        - User wants to see how incidents are grouped
        - User asks "what clusters exist?" or "show me the categories"

        Returns:
            Dictionary with cluster list and count.
        """
        try:
            if not self.searcher.db_session.is_active:
                await self.searcher.db_session.rollback()

            logger.info("Fetching all clusters")
            clusters = await self.searcher.get_all_clusters()

            if not clusters:
                return {
                    "clusters": [],
                    "total": 0,
                    "message": "No clusters found. Clustering may not have been run yet.",
                }

            return {
                "clusters": clusters,
                "total": len(clusters),
                "message": f"Found {len(clusters)} incident clusters",
            }

        except Exception as e:
            logger.error(f"Error fetching clusters: {e}")
            return {"error": str(e), "clusters": [], "total": 0}

    async def search_by_cluster(
        self,
        cluster_id: int,
        limit: int = 20,
    ) -> dict[str, Any]:
        """
        Get incidents belonging to a specific cluster.

        Use this tool when:
        - User wants to drill into a specific cluster
        - User asks "show me incidents in cluster X"
        - User asks about a specific category of incidents after seeing cluster list

        Args:
            cluster_id: The cluster ID to query (get from search_clusters results).
            limit: Maximum number of incidents to return (default 20).

        Returns:
            Dictionary with incidents and cluster info.
        """
        try:
            if not self.searcher.db_session.is_active:
                await self.searcher.db_session.rollback()

            logger.info(f"Fetching incidents for cluster {cluster_id}")
            incidents = await self.searcher.get_incidents_by_cluster(cluster_id=cluster_id, limit=limit)

            # Convert to serializable dicts
            results = []
            for inc in incidents:
                try:
                    results.append(ItemPublic.model_validate(inc.to_dict()).model_dump())
                except Exception:
                    results.append({"id": inc.id, "incident": getattr(inc, "incident", None)})

            return {
                "cluster_id": cluster_id,
                "results": results,
                "row_count": len(results),
                "message": f"Found {len(results)} incidents in cluster {cluster_id}",
            }

        except Exception as e:
            logger.error(f"Error fetching cluster incidents: {e}")
            return {"error": str(e), "cluster_id": cluster_id, "results": [], "row_count": 0}

    async def search_by_entity(
        self,
        entity_type: str,
        entity_value: str,
        limit: int = 20,
    ) -> dict[str, Any]:
        """
        Find incidents that contain a specific extracted entity.

        Use this tool when:
        - User asks about incidents involving a specific system, site, or technology
        - User asks "show me incidents related to VPN" or "incidents at Ottawa Data Center"
        - Use list_entities first to discover available entity values

        Args:
            entity_type: One of "sites", "systems", "technologies", "keywords".
            entity_value: The entity value to search for (e.g., "VPN Gateway", "Ottawa").
            limit: Maximum number of incidents to return (default 20).

        Returns:
            Dictionary with matching incidents.
        """
        try:
            if not self.searcher.db_session.is_active:
                await self.searcher.db_session.rollback()

            valid_types = ["sites", "systems", "technologies", "keywords"]
            if entity_type not in valid_types:
                return {
                    "error": f"Invalid entity_type '{entity_type}'. Must be one of: {valid_types}",
                    "results": [],
                    "row_count": 0,
                }

            logger.info(f"Searching incidents by entity: {entity_type}={entity_value}")
            incidents = await self.searcher.search_by_entity(
                entity_type=entity_type,
                entity_value=entity_value,
                limit=limit,
            )

            results = []
            for inc in incidents:
                try:
                    results.append(ItemPublic.model_validate(inc.to_dict()).model_dump())
                except Exception:
                    results.append({"id": inc.id, "incident": getattr(inc, "incident", None)})

            return {
                "entity_type": entity_type,
                "entity_value": entity_value,
                "results": results,
                "row_count": len(results),
                "message": f"Found {len(results)} incidents with {entity_type}='{entity_value}'",
            }

        except Exception as e:
            logger.error(f"Error searching by entity: {e}")
            return {
                "error": str(e),
                "entity_type": entity_type,
                "entity_value": entity_value,
                "results": [],
                "row_count": 0,
            }

    async def list_entities(
        self,
        entity_type: str,
        limit: int = 50,
    ) -> dict[str, Any]:
        """
        List available entities of a specific type from the extracted_entities column.

        Use this tool to discover what entities exist in the database before filtering.
        This helps you understand what sites, systems, technologies, or keywords are available.

        Args:
            entity_type: The type of entity to list. Options:
                        - "sites": Physical locations, data centers, offices
                        - "systems": Applications, databases, servers
                        - "technologies": Tools, protocols, vendors
                        - "keywords": Technical terms describing issues

            limit: Maximum number of unique entities to return (default: 50)

        Returns:
            Dictionary containing:
            - entity_type: The type of entity queried
            - entities: List of unique entity values with their counts
            - total_unique: Total number of unique entities of this type
            - message: Summary message

        Example Usage:
            1. List all sites mentioned in incidents:
               list_entities(entity_type="sites", limit=20)
               → Returns: {"entities": [{"value": "Ottawa Data Center", "count": 45}, ...]}

            2. List all systems mentioned:
               list_entities(entity_type="systems")
               → Returns: {"entities": [{"value": "Active Directory", "count": 120}, ...]}

            3. List technologies:
               list_entities(entity_type="technologies", limit=30)
               → Returns: {"entities": [{"value": "Cisco VPN", "count": 80}, ...]}

        IMPORTANT NOTES:
            - Use this before filtering by entity to verify the entity exists
            - Entity values are case-sensitive - use the exact value returned
            - If no entities are returned, entity extraction may not have been run yet
        """
        try:
            if not self.searcher.db_session.is_active:
                await self.searcher.db_session.rollback()

            logger.info(f"Listing entities of type: {entity_type}")

            valid_types = ["sites", "systems", "technologies", "keywords"]
            if entity_type not in valid_types:
                return {
                    "error": f"Invalid entity_type: {entity_type}. Must be one of: {valid_types}",
                    "entity_type": entity_type,
                    "entities": [],
                    "total_unique": 0,
                }

            # Query to extract and count entities
            sql_query = f"""
                SELECT entity_value, COUNT(*) as incident_count
                FROM (
                    SELECT jsonb_array_elements_text(extracted_entities::jsonb -> '{entity_type}') as entity_value
                    FROM cir_database
                    WHERE extracted_entities IS NOT NULL
                    AND extracted_entities != ''
                    AND extracted_entities::jsonb -> '{entity_type}' IS NOT NULL
                ) subq
                GROUP BY entity_value
                ORDER BY incident_count DESC
                LIMIT {limit}
            """

            results = await self.searcher.execute_raw_query(sql_query, return_type="dict")

            entities = []
            for row in results:
                entities.append(
                    {
                        "value": row.get("entity_value"),
                        "count": row.get("incident_count", 0),
                    }
                )

            # Get total unique count
            count_query = f"""
                SELECT COUNT(DISTINCT entity_value) as total
                FROM (
                    SELECT jsonb_array_elements_text(extracted_entities::jsonb -> '{entity_type}') as entity_value
                    FROM cir_database
                    WHERE extracted_entities IS NOT NULL
                    AND extracted_entities != ''
                    AND extracted_entities::jsonb -> '{entity_type}' IS NOT NULL
                ) subq
            """
            count_result = await self.searcher.execute_raw_query(count_query, return_type="dict")
            total_unique = count_result[0].get("total", 0) if count_result else 0

            return {
                "entity_type": entity_type,
                "entities": entities,
                "total_unique": total_unique,
                "message": f"Found {len(entities)} {entity_type} (showing top {limit}, total unique: {total_unique})",
            }

        except Exception as e:
            logger.error(f"Error listing entities: {e}")
            return {
                "error": str(e),
                "entity_type": entity_type,
                "entities": [],
                "total_unique": 0,
            }

    async def prepare_context(self) -> tuple[list[ItemPublic], list[ThoughtStep]]:
        thoughts: list[ThoughtStep] = []

        # Phase 1: Question Analysis
        intent, resolved_entities = await self._phase_question_analysis(thoughts)

        # Phase 2: Query Planning
        query_plan = await self._phase_query_planning(intent, resolved_entities, thoughts)

        # Phase 3-4: Execute search agent (SQL generation + execution)
        items_list = await self._phase_execute(intent, resolved_entities, query_plan, thoughts)

        return items_list, thoughts

    async def _phase_question_analysis(self, thoughts: list[ThoughtStep]) -> tuple[str, dict[str, Any]]:
        """Phase 1: Classify intent and extract/resolve entities from user query."""
        user_query = self.chat_params.original_user_query

        # Run intent classification and entity resolution in parallel (they're independent)
        intent, resolved_entities = await asyncio.gather(
            self.classify_intent(user_query, self.chat_params.past_messages),
            self.entity_resolver.resolve_query_entities(user_query),
        )

        # Build description showing what was understood
        description_parts = [f"**Intent**: {intent}"]
        if resolved_entities.get("departments"):
            description_parts.append(f"**Departments**: {', '.join(resolved_entities['departments'])}")
        if resolved_entities.get("services"):
            description_parts.append(f"**Services**: {', '.join(resolved_entities['services'])}")
        if resolved_entities.get("priorities"):
            description_parts.append(f"**Priorities**: {', '.join(resolved_entities['priorities'])}")
        if resolved_entities.get("temporal"):
            t = resolved_entities["temporal"]
            description_parts.append(f"**Date range**: {t['start']} to {t['end']} ({t['type']})")
        if not any(resolved_entities.get(k) for k in ["departments", "services", "priorities", "temporal"]):
            description_parts.append("No structured entities detected — will rely on semantic understanding")

        # Indicate whether semantic (embedding) search will be recommended
        if self._should_recommend_semantic_search(user_query, resolved_entities):
            description_parts.append("**Search strategy**: Semantic (embedding-based) search recommended")
        else:
            description_parts.append("**Search strategy**: Structured SQL query")

        thoughts.append(
            ThoughtStep(
                title="Question Analysis",
                description="\n".join(description_parts),
                props={
                    "intent": intent,
                    "entities_found": len([v for k, v in resolved_entities.items() if k != "original_query" and v]),
                },
            )
        )

        return intent, resolved_entities

    async def _phase_query_planning(
        self,
        intent: str,
        resolved_entities: dict[str, Any],
        thoughts: list[ThoughtStep],
    ) -> Optional[QueryPlan]:
        """Phase 2: Create a query execution plan."""
        if intent == "CONVERSATIONAL":
            thoughts.append(
                ThoughtStep(
                    title="Query Plan",
                    description="Conversational query — no database access needed",
                    props={"plan_type": "conversational"},
                )
            )
            return None

        plan = await self.query_planner.create_plan(self.chat_params.original_user_query, resolved_entities)

        # Format plan as readable steps
        steps_desc = []
        for step in plan.steps:
            steps_desc.append(f"**Step {step.step_number}** ({step.step_type.value}): {step.description}")

        thoughts.append(
            ThoughtStep(
                title="Query Plan",
                description="\n".join(steps_desc),
                props={
                    "complexity": plan.complexity,
                    "steps": len(plan.steps),
                    "tools_needed": plan.estimated_tools_needed,
                },
            )
        )

        return plan

    async def _phase_execute(
        self,
        intent: str,
        resolved_entities: dict[str, Any],
        query_plan: Optional[QueryPlan],
        thoughts: list[ThoughtStep],
    ) -> list[ItemPublic]:
        """Phase 3-4: Run the search agent with context from prior phases."""
        few_shots: list[ResponseInputItemParam] = json.loads(self.query_fewshots)

        # Inject resolved entity context into the agent's user message
        context_prefix = ""
        if resolved_entities.get("departments"):
            context_prefix += f"[Resolved departments: {', '.join(resolved_entities['departments'])}] "
        if resolved_entities.get("priorities"):
            context_prefix += f"[Resolved priorities: {', '.join(resolved_entities['priorities'])}] "
        if resolved_entities.get("temporal"):
            t = resolved_entities["temporal"]
            context_prefix += f"[Date range: {t['start']} to {t['end']}] "

        # Detect conceptual/descriptive queries that benefit from semantic search
        semantic_hint = ""
        if self._should_recommend_semantic_search(self.chat_params.original_user_query, resolved_entities):
            q_lower = self.chat_params.original_user_query.lower()
            aggregation_keywords = [
                "count", "how many", "total", "average", "sum", "group by",
                "top", "most", "least", "number of",
            ]
            is_aggregation = any(kw in q_lower for kw in aggregation_keywords)

            if is_aggregation:
                semantic_hint = (
                    " [IMPORTANT: This query combines aggregation (count/total) with a conceptual topic. "
                    "You MUST use the semantic_filter parameter together with your aggregation SQL "
                    "in a SINGLE execute_sql_query call. The semantic_filter will pre-filter incidents "
                    "by concept, then your SQL aggregation runs on the filtered set. "
                    "Example: To count network incidents for CBSA, use: "
                    'sql_query="SELECT COUNT(*) as total FROM cir_database WHERE affected_customers = \'CBSA\'", '
                    'semantic_filter="network issues"]'
                )
            else:
                semantic_hint = (
                    " [RECOMMENDED: This query involves conceptual/descriptive terms. "
                    "Use the semantic_filter parameter in execute_sql_query to leverage "
                    "embedding-based search for better results. Pass the conceptual phrase "
                    "as semantic_filter alongside your SQL query.]"
                )

        user_query = (
            f"Find search results for user query: {context_prefix}{self.chat_params.original_user_query}{semantic_hint}"
        )
        new_user_message = EasyInputMessageParam(role="user", content=user_query)
        all_messages = few_shots + self.chat_params.past_messages + [new_user_message]

        run_results = await Runner.run(self.search_agent, input=all_messages)

        # Collect LLM reasoning, tool calls, and their outputs
        all_tool_calls = []
        sql_results = None
        current_tool_call_name = None
        current_tool_call_args: Optional[dict] = None
        reasoning_step = 0
        agent_reasoning_texts: list[str] = []  # Track agent text output for fallback

        for item in run_results.new_items:
            # LLM reasoning / thinking text between tool calls
            if isinstance(item, MessageOutputItem):
                text = ItemHelpers.text_message_output(item)
                if text and text.strip():
                    reasoning_step += 1
                    agent_reasoning_texts.append(text.strip())
                    thoughts.append(
                        ThoughtStep(
                            title=f"Agent Reasoning (step {reasoning_step})",
                            description=text.strip(),
                            props={"source": "search_agent"},
                        )
                    )

            # Tool call initiation — capture name and arguments
            elif isinstance(item, ToolCallItem):
                current_tool_call_name = getattr(item.raw_item, "name", None) or getattr(
                    item.raw_item, "function_name", None
                )
                # Parse arguments to extract the SQL or other params the LLM chose
                raw_args = getattr(item.raw_item, "arguments", None)
                if raw_args:
                    try:
                        current_tool_call_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    except (json.JSONDecodeError, TypeError):
                        current_tool_call_args = None
                else:
                    current_tool_call_args = None

                # Surface the tool call as a thought step so users see what the LLM decided
                call_desc_parts = [f"**Tool**: `{current_tool_call_name}`"]
                if current_tool_call_args:
                    if "sql_query" in current_tool_call_args:
                        formatted = sqlparse.format(
                            current_tool_call_args["sql_query"],
                            reindent=True,
                            keyword_case="upper",
                            indent_width=4,
                        )
                        call_desc_parts.append(f"**SQL**:\n```sql\n{formatted}\n```")
                    if current_tool_call_args.get("semantic_filter"):
                        call_desc_parts.append(f"**Semantic filter**: {current_tool_call_args['semantic_filter']}")
                    if current_tool_call_args.get("chart_type"):
                        call_desc_parts.append(f"**Chart type**: {current_tool_call_args['chart_type']}")
                    if current_tool_call_args.get("analysis_instruction"):
                        call_desc_parts.append(f"**Analysis**: {current_tool_call_args['analysis_instruction'][:200]}")
                thoughts.append(
                    ThoughtStep(
                        title=f"Tool Call: {current_tool_call_name}",
                        description="\n".join(call_desc_parts),
                        props={},
                    )
                )
                logger.info(f"Tool call initiated: {current_tool_call_name}")

            elif isinstance(item, ToolCallOutputItem):
                tool_output = item.output
                tool_name = current_tool_call_name if current_tool_call_name else "unknown_tool"
                logger.info(f"Tool output received for: {tool_name}")

                all_tool_calls.append({"tool_name": tool_name, "output": tool_output})
                current_tool_call_name = None
                current_tool_call_args = None

                # Store SQL results
                if isinstance(tool_output, dict) and "sql_query" in tool_output:
                    sql_results = tool_output
                    # Capture semantic context for cross-turn persistence
                    if isinstance(tool_output, dict) and tool_output.get("semantic_filter"):
                        meta = tool_output.get("metadata", {})
                        self._semantic_context = {
                            "filter": tool_output["semantic_filter"],
                            "ids": meta.get("semantic_ids", []),
                            "count": meta.get("semantic_ids_total", 0),
                        }

        # Build thoughts from tool calls
        items_list: list[ItemPublic] = []

        if sql_results and sql_results.get("error"):
            # Query failed — surface the error clearly and mark it so the answer agent won't hallucinate
            error_msg = sql_results["error"]
            sql_query_str = sql_results.get("sql_query", "")
            formatted_sql = ""
            if sql_query_str:
                formatted_sql = sqlparse.format(sql_query_str, reindent=True, keyword_case="upper", indent_width=4)

            error_desc_parts = [f"**Error**: {error_msg}"]
            if formatted_sql:
                error_desc_parts.append(f"**SQL attempted**:\n```sql\n{formatted_sql}\n```")
            error_metadata = sql_results.get("metadata", {})
            if error_metadata and error_metadata.get("error_type"):
                error_desc_parts.append(f"**Error type**: `{error_metadata['error_type']}`")

            thoughts.append(
                ThoughtStep(
                    title="Query Error",
                    description="\n".join(error_desc_parts),
                    props={"error": True, "error_type": error_metadata.get("error_type", "unknown")},
                )
            )

            # Store the error in sql_results so answer() can detect it
            self._query_error = error_msg
            return items_list

        elif sql_results:
            # Surface entity resolution as a separate thought step
            metadata = sql_results.get("metadata", {})
            entity_replacements = metadata.get("entity_replacements") if metadata else None
            if entity_replacements:
                replacement_lines = [
                    f"'{original}' -> '{canonical}'" for original, canonical in entity_replacements.items()
                ]
                thoughts.append(
                    ThoughtStep(
                        title="Entity Resolution",
                        description="**Replacements applied in SQL**:\n" + "\n".join(replacement_lines),
                        props={"replacements": len(entity_replacements)},
                    )
                )

            # Surface SQL validation as a thought step
            sql_query_str = sql_results.get("sql_query", "")
            original_sql = sql_results.get("original_sql_query")
            validation = self.sql_validator.validate(sql_query_str)
            validation_desc_parts = [f"**Result**: {'Pass' if validation.is_valid else 'FAIL'}"]
            if validation.warnings:
                validation_desc_parts.append(f"**Warnings**: {', '.join(validation.warnings)}")
            if original_sql and original_sql != sql_query_str:
                validation_desc_parts.append("**Auto-fixes applied**: Entity names resolved in SQL")
            thoughts.append(
                ThoughtStep(
                    title="SQL Validation",
                    description="\n".join(validation_desc_parts),
                    props={
                        "is_valid": validation.is_valid,
                        "warnings": len(validation.warnings),
                    },
                )
            )

            # Format the SQL query nicely
            formatted_sql = sqlparse.format(sql_query_str, reindent=True, keyword_case="upper", indent_width=4)

            # Add enriched semantic filter info if present
            if sql_results.get("semantic_filter"):
                sem_meta = sql_results.get("metadata", {})
                sem_concept = sql_results["semantic_filter"]
                threshold = sem_meta.get("score_threshold", 0.01)
                sem_total = sem_meta.get("semantic_ids_total", sem_meta.get("semantic_matches", "N/A"))
                sql_filtered = sem_meta.get("sql_filtered_count", sql_results.get("row_count", "N/A"))
                score_stats = sem_meta.get("score_stats", {})
                sample_ids = sem_meta.get("semantic_ids", [])[:20]
                pre_sql = sem_meta.get("pre_semantic_sql")

                sem_desc_parts = [
                    f'**Semantic concept**: "{sem_concept}"',
                    f"**Score threshold**: {threshold}",
                    f"**Embedding matches**: {sem_total} incidents found via semantic similarity",
                    f"**After SQL filter**: {sql_filtered} incidents survived additional SQL constraints",
                ]

                if score_stats:
                    sem_desc_parts.append(
                        f"**Score distribution**: min={score_stats.get('min', 'N/A')}, "
                        f"max={score_stats.get('max', 'N/A')}, "
                        f"avg={score_stats.get('avg', 'N/A')}"
                    )

                if pre_sql:
                    formatted_pre = sqlparse.format(
                        pre_sql, reindent=True, keyword_case="upper", indent_width=4
                    )
                    formatted_post = sqlparse.format(
                        sql_results.get("sql_query", ""), reindent=True, keyword_case="upper", indent_width=4
                    )
                    sem_desc_parts.append(
                        f"**Original SQL** (before ID injection):\n```sql\n{formatted_pre}\n```"
                    )
                    sem_desc_parts.append(
                        f"**Modified SQL** (with semantic IDs):\n```sql\n{formatted_post}\n```"
                    )

                if sample_ids:
                    ids_display = ", ".join(str(i) for i in sample_ids)
                    suffix = f" ... ({sem_total} total)" if len(sample_ids) < (sem_total or 0) else ""
                    sem_desc_parts.append(f"**Sample IDs**: {ids_display}{suffix}")

                thoughts.append(
                    ThoughtStep(
                        title="Semantic Filter Applied",
                        description="\n".join(sem_desc_parts),
                        props={
                            "semantic_filter": sem_concept,
                            "embedding_matches": sem_total,
                            "sql_filtered_count": sql_filtered,
                        },
                    )
                )
            else:
                # Only show "SQL Query Executed" when there is no semantic filter
                # (the semantic filter step already shows both original and modified SQL)
                thoughts.append(
                    ThoughtStep(
                        title="SQL Query Executed",
                        description=f"```sql\n{formatted_sql}\n```",
                        props={"query_type": "text_to_sql"},
                    )
                )

            # Add results summary
            row_count = sql_results.get("row_count", 0)
            results = sql_results.get("results", [])
            thoughts.append(
                ThoughtStep(
                    title=f"Query Results ({row_count} rows)",
                    description=f"Retrieved {row_count} records from the database",
                    props={"row_count": row_count},
                )
            )

            # Add detailed results thought step so the answer agent can access them
            if results:
                thoughts.append(
                    ThoughtStep(
                        title="Detailed Results",
                        description=results,
                        props={"query_type": "text_to_sql"},
                    )
                )

            # Convert results to ItemPublic objects if they are incidents
            for result in results:
                # Check if this looks like an incident record
                if "incident" in result or "id" in result:
                    try:
                        items_list.append(ItemPublic.model_validate(result))
                    except Exception as e:
                        logger.warning(f"Could not convert result to ItemPublic: {e}")

        elif not self.plot_outputs:
            # No SQL results and no plots — check if this is a problem
            query_lower = self.chat_params.original_user_query.lower()

            # Keywords that strongly indicate the user expects database access
            data_keywords = [
                "show me",
                "list",
                "count",
                "how many",
                "incidents",
                "latest",
                "recent",
                "first",
                "last",
                "when was",
                "what is the",
                "find",
                "search",
                "query",
                "get",
                "display",
                "retrieve",
                "fetch",
                "select",
                "total",
                "average",
                "sum",
                "max",
                "min",
                "oldest",
                "newest",
                "all incidents",
                "summary",
                "yearly",
                "monthly",
                "priority",
            ]

            # Check if the query likely needed database access
            likely_needs_data = any(keyword in query_lower for keyword in data_keywords)

            if likely_needs_data:
                # Agent should have called tools but didn't - this is a validation failure
                orig_query = self.chat_params.original_user_query
                logger.warning(f"Validation failure: Agent did not execute SQL for query: {orig_query}")

                # Store agent reasoning so the answer agent knows what happened
                if agent_reasoning_texts:
                    self._agent_fallback_text = " ".join(agent_reasoning_texts)
                    logger.warning(f"Search agent produced text instead of querying: {self._agent_fallback_text[:200]}")

                thoughts.append(
                    ThoughtStep(
                        title="Warning: No Query Executed",
                        description=(
                            "The agent did not execute any database queries for this request. "
                            "This appears to be a data-related question that should have queried the database. "
                            "The response may be hallucinated. Please try rephrasing your question or try again."
                        ),
                        props={"validation_warning": True, "query": orig_query},
                    )
                )
            else:
                # Conversational query — no database access expected
                thoughts.append(
                    ThoughtStep(
                        title="No Query Executed",
                        description=(
                            "The agent did not execute any SQL queries. This is expected for conversational queries."
                        ),
                    )
                )

        # Note: Plot details are already shown in the "Tool Call: create_plot" thought step
        # and rendered in the chat response, so no additional thought step is needed here.

        return items_list

    def _verify_grounding(
        self,
        answer_text: str,
        items: list[ItemPublic],
        sql_results: Optional[dict],
    ) -> ThoughtStep:
        """Phase 5: Verify that the answer is grounded in the query results."""
        # Extract cited incident numbers/IDs from the answer
        cited_pattern = r"\[(\d+)\]|incident\s+#?(\d+)|INC\d+"
        cited_matches = re.findall(cited_pattern, answer_text, re.IGNORECASE)
        cited_ids: set[int] = set()
        for match in cited_matches:
            for group in match:
                if group:
                    try:
                        cited_ids.add(int(group))
                    except ValueError:
                        pass

        # Available IDs from results
        available_ids: set[int] = {item.id for item in items}
        if sql_results:
            for r in sql_results.get("results", []):
                if isinstance(r, dict) and "id" in r:
                    try:
                        available_ids.add(int(r["id"]))
                    except (ValueError, TypeError):
                        pass

        # Check grounding
        ungrounded = cited_ids - available_ids if available_ids else set()

        # Build data coverage summary
        coverage_parts = []
        if sql_results:
            coverage_parts.append(f"{sql_results.get('row_count', 0)} rows retrieved")
        if items:
            dates = [i.actual_start_time for i in items if i.actual_start_time]
            if dates:
                coverage_parts.append(f"Date range: {min(dates).date()} to {max(dates).date()}")

        is_grounded = len(ungrounded) == 0

        description_parts = []
        if cited_ids:
            description_parts.append(f"**Citations found**: {len(cited_ids)} references")
            if ungrounded:
                description_parts.append(
                    f"**WARNING: {len(ungrounded)} ungrounded references**: IDs {sorted(ungrounded)}"
                )
            else:
                description_parts.append("All citations verified against query results")
        else:
            description_parts.append("No specific ID citations in response")

        if coverage_parts:
            description_parts.append(f"**Data coverage**: {', '.join(coverage_parts)}")

        if not is_grounded:
            description_parts.append("Response may contain information not from the database results")

        return ThoughtStep(
            title="Grounding Verification",
            description="\n".join(description_parts),
            props={
                "is_grounded": is_grounded,
                "cited_count": len(cited_ids),
                "ungrounded_count": len(ungrounded),
            },
        )

    def prepare_rag_request(
        self,
        user_query: str,
        items: list[ItemPublic],
        sql_results: Optional[dict] = None,
        plot_outputs: list[str] = None,
    ) -> str:
        """Prepare the request for the answer agent"""

        plot_outputs = plot_outputs or []
        request_parts = []

        # Add user query first
        request_parts.append(user_query)

        # If we have SQL results with aggregations or no items, format differently
        if sql_results and (not items or sql_results.get("row_count", 0) > len(items)):
            results_str = "Query Type: SQL Query\n"

            # Safely access sql_query
            sql_query = sql_results.get("sql_query", "N/A")
            results_str += f"SQL: {sql_query}\n"

            # Safely access row_count, calculate from results if not available
            row_count = sql_results.get("row_count", len(sql_results.get("results", [])))
            results_str += f"Row Count: {row_count}\n"
            results_str += "Results:\n"

            for result in sql_results.get("results", [])[:50]:  # Limit to 50 results
                if isinstance(result, dict):
                    result_line = ", ".join([f"{k}: {v}" for k, v in result.items()])
                    results_str += f"- {result_line}\n"

            request_parts.append(f"Database Query Results:\n{results_str}")

        # Regular incident results
        elif items:
            sources_str = "\n".join([item.to_str_for_rag() for item in items])
            request_parts.append(f"Sources:\n{sources_str}")

        # No data was retrieved — tell the answer agent what happened
        elif hasattr(self, "_agent_fallback_text") and self._agent_fallback_text:
            request_parts.append(
                "Note: The search agent did not execute a database query for this request. "
                "No data was retrieved. Please inform the user that the query could not be executed "
                "and suggest they rephrase their question. Do NOT make up data or hallucinate results."
            )

        # Note about visualizations if they exist (but don't include the actual JSON)
        if plot_outputs:
            request_parts.append(
                f"\nNote: {len(plot_outputs)} chart(s) have been generated and will be displayed automatically. "
                "You don't need to include the chart data in your response."
            )

        return "\n\n".join(request_parts)

    def _extract_sql_results_from_thoughts(self, earlier_thoughts: list[ThoughtStep]) -> Optional[dict]:
        """Extract SQL results from thought steps for use in answer generation and grounding."""
        # Find the detailed results thought step (contains actual result rows)
        detailed_results = None
        sql_query_str = None
        for thought in earlier_thoughts:
            # Capture the SQL query from the execution step
            if thought.props and thought.props.get("query_type") == "text_to_sql":
                if "Detailed Results" not in thought.title:
                    sql_query_str = thought.description
            # Capture the detailed results
            if "Detailed Results" in thought.title and isinstance(thought.description, list):
                detailed_results = thought.description
        if detailed_results is not None:
            return {
                "results": detailed_results,
                "sql_query": sql_query_str or "N/A",
                "row_count": len(detailed_results),
            }
        return None

    async def answer(
        self,
        items: list[ItemPublic],
        earlier_thoughts: list[ThoughtStep],
    ) -> RetrievalResponse:
        # If the query failed, return a clear error message instead of hallucinating
        if self._query_error:
            error_content = (
                "I'm sorry, but the database query failed and I cannot provide an answer based on data.\n\n"
                f"**Error**: {self._query_error}\n\n"
                "Please try rephrasing your question or simplifying the query."
            )
            return RetrievalResponse(
                message=Message(content=error_content, role=AIChatRoles.ASSISTANT),
                context=RAGContext(
                    data_points={},
                    thoughts=earlier_thoughts,
                ),
            )

        sql_results = self._extract_sql_results_from_thoughts(earlier_thoughts)

        # Prepare the request content
        request_content = self.prepare_rag_request(
            self.chat_params.original_user_query, items, sql_results, self.plot_outputs
        )

        run_results = await Runner.run(
            self.answer_agent,
            input=self.chat_params.past_messages + [{"content": request_content, "role": "user"}],
        )

        # Append plot code blocks to the response if they exist
        final_content = str(run_results.final_output)
        if self.plot_outputs:
            final_content += "\n\n" + "\n\n".join(self.plot_outputs)

        # Phase 5: Grounding verification
        grounding_thought = self._verify_grounding(final_content, items, sql_results)

        return RetrievalResponse(
            message=Message(content=final_content, role=AIChatRoles.ASSISTANT),
            context=RAGContext(
                data_points={item.id: item for item in items},
                thoughts=earlier_thoughts
                + [
                    grounding_thought,
                ],
            ),
        )

    async def answer_stream(
        self,
        items: list[ItemPublic],
        earlier_thoughts: list[ThoughtStep],
    ) -> AsyncGenerator[RetrievalResponseDelta, None]:
        # If the query failed, return a clear error message instead of hallucinating
        if self._query_error:
            error_content = (
                "I'm sorry, but the database query failed and I cannot provide an answer based on data.\n\n"
                f"**Error**: {self._query_error}\n\n"
                "Please try rephrasing your question or simplifying the query."
            )
            yield RetrievalResponseDelta(
                delta=Message(content=error_content, role=AIChatRoles.ASSISTANT),
                context=RAGContext(
                    data_points={},
                    thoughts=earlier_thoughts,
                ),
            )
            return

        sql_results = self._extract_sql_results_from_thoughts(earlier_thoughts)

        request_content = self.prepare_rag_request(
            self.chat_params.original_user_query, items, sql_results, self.plot_outputs
        )

        run_results = Runner.run_streamed(
            self.answer_agent,
            input=self.chat_params.past_messages + [{"content": request_content, "role": "user"}],
        )

        yield RetrievalResponseDelta(
            context=RAGContext(
                data_points={item.id: item for item in items},
                thoughts=earlier_thoughts,
            ),
        )

        # Collect streamed content for grounding verification
        streamed_content_parts: list[str] = []
        async for event in run_results.stream_events():
            if event.type == "raw_response_event" and isinstance(event.data, ResponseTextDeltaEvent):
                delta_text = str(event.data.delta)
                streamed_content_parts.append(delta_text)
                yield RetrievalResponseDelta(delta=Message(content=delta_text, role=AIChatRoles.ASSISTANT))

        # After streaming is complete, append plot code blocks all at once
        if self.plot_outputs:
            plot_content = "\n\n" + "\n\n".join(self.plot_outputs)
            yield RetrievalResponseDelta(delta=Message(content=plot_content, role=AIChatRoles.ASSISTANT))

        # Phase 5: Grounding verification (after full answer is assembled)
        # Must include the full thoughts list because the frontend replaces (not appends) on each delta
        full_answer = "".join(streamed_content_parts)
        grounding_thought = self._verify_grounding(full_answer, items, sql_results)
        yield RetrievalResponseDelta(
            context=RAGContext(
                data_points={item.id: item for item in items},
                thoughts=earlier_thoughts
                + [
                    grounding_thought,
                ],
            ),
        )
