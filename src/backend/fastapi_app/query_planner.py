"""
Query Planning System

Breaks down complex user queries into executable steps.
Handles multi-step queries like:
- "Show me incidents for the top 5 customers, broken down by priority"
- "Compare P1 resolution times between CBSA and CRA in Q1 vs Q2"
"""

import json
import logging
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel

logger = logging.getLogger("ragapp")


class StepType(str, Enum):
    """Types of execution steps."""

    SQL_QUERY = "sql_query"
    AGGREGATION = "aggregation"
    COMPARISON = "comparison"
    VISUALIZATION = "visualization"
    ENTITY_RESOLUTION = "entity_resolution"


class QueryStep(BaseModel):
    """A single step in query execution."""

    step_number: int
    step_type: StepType
    description: str
    depends_on: list[int] = []  # Step numbers this depends on
    parameters: dict[str, Any] = {}
    estimated_complexity: str = "simple"  # simple, medium, complex


class QueryPlan(BaseModel):
    """Complete execution plan for a user query."""

    original_query: str
    complexity: str  # simple, medium, complex
    steps: list[QueryStep]
    requires_clarification: bool = False
    clarification_questions: list[str] = []
    estimated_tools_needed: list[str] = []

    def to_dict(self):
        return {
            "original_query": self.original_query,
            "complexity": self.complexity,
            "steps": [step.model_dump() for step in self.steps],
            "requires_clarification": self.requires_clarification,
            "clarification_questions": self.clarification_questions,
            "estimated_tools_needed": self.estimated_tools_needed,
        }


class QueryPlanner:
    """Plans execution strategy for complex queries."""

    # Keywords that indicate complexity
    COMPLEXITY_INDICATORS = {
        "simple": ["show", "list", "get", "find"],
        "medium": ["count", "group by", "breakdown", "compare", "top", "average"],
        "complex": ["trend", "correlation", "predict", "analyze", "year over year"],
    }

    # Keywords that suggest visualization
    VISUALIZATION_KEYWORDS = ["chart", "plot", "graph", "visualize", "show me a", "pie", "bar", "line", "trend"]

    # Comparison keywords
    COMPARISON_KEYWORDS = ["compare", "vs", "versus", "difference between", "better than", "worse than"]

    # Aggregation keywords
    AGGREGATION_KEYWORDS = ["top", "bottom", "most", "least", "average", "total", "sum"]

    def __init__(self, openai_client, chat_model: str):
        self.openai_client = openai_client
        self.chat_model = chat_model

    async def create_plan(self, user_query: str, resolved_entities: Optional[dict] = None) -> QueryPlan:
        """
        Create an execution plan for a user query.

        Args:
            user_query: The user's natural language query
            resolved_entities: Pre-resolved entities (departments, dates, etc.)

        Returns:
            QueryPlan with execution steps
        """
        # Analyze complexity
        complexity = self._assess_complexity(user_query)

        # For simple queries, create a basic plan
        if complexity == "simple":
            return self._create_simple_plan(user_query, resolved_entities)

        # For medium/complex queries, use LLM to plan
        return await self._create_llm_plan(user_query, complexity, resolved_entities)

    def _assess_complexity(self, user_query: str) -> str:
        """Assess query complexity based on keywords."""
        query_lower = user_query.lower()

        # Check for complex indicators
        for keyword in self.COMPLEXITY_INDICATORS["complex"]:
            if keyword in query_lower:
                return "complex"

        # Check for medium indicators
        medium_count = sum(1 for kw in self.COMPLEXITY_INDICATORS["medium"] if kw in query_lower)
        if medium_count >= 2:
            return "complex"
        elif medium_count >= 1:
            return "medium"

        # Check for comparison
        if any(kw in query_lower for kw in self.COMPARISON_KEYWORDS):
            return "medium"

        # Check for aggregation + breakdown
        has_aggregation = any(kw in query_lower for kw in self.AGGREGATION_KEYWORDS)
        has_breakdown = "broken down" in query_lower or "breakdown" in query_lower
        if has_aggregation and has_breakdown:
            return "medium"

        return "simple"

    def _create_simple_plan(self, user_query: str, resolved_entities: Optional[dict] = None) -> QueryPlan:
        """Create plan for simple queries."""
        steps = []
        tools_needed = ["execute_sql_query"]

        # Step 1: SQL Query
        steps.append(
            QueryStep(
                step_number=1,
                step_type=StepType.SQL_QUERY,
                description="Execute SQL query to retrieve data",
                parameters={"resolved_entities": resolved_entities or {}},
                estimated_complexity="simple",
            )
        )

        # Check if visualization is requested
        if any(kw in user_query.lower() for kw in self.VISUALIZATION_KEYWORDS):
            steps.append(
                QueryStep(
                    step_number=2,
                    step_type=StepType.VISUALIZATION,
                    description="Create visualization from query results",
                    depends_on=[1],
                    parameters={"chart_type": "auto"},
                    estimated_complexity="simple",
                )
            )
            tools_needed.append("create_plot")

        return QueryPlan(
            original_query=user_query, complexity="simple", steps=steps, estimated_tools_needed=tools_needed
        )

    async def _create_llm_plan(
        self, user_query: str, complexity: str, resolved_entities: Optional[dict] = None
    ) -> QueryPlan:
        """Use LLM to create a plan for medium/complex queries."""

        planning_prompt = f"""You are a query planner for a database system.

Given a user query, break it down into executable steps.

Available step types:
1. sql_query - Execute a SQL query
2. aggregation - Perform calculations on results
3. comparison - Compare two sets of results
4. visualization - Create a chart/graph
5. entity_resolution - Resolve fuzzy entity names

User Query: "{user_query}"

Resolved Entities (if any): {json.dumps(resolved_entities or {}, indent=2)}

Create a step-by-step execution plan. Return as JSON:
{{
    "complexity": "simple|medium|complex",
    "requires_clarification": false,
    "clarification_questions": [],
    "steps": [
        {{
            "step_number": 1,
            "step_type": "sql_query",
            "description": "Get incidents for CBSA in 2024",
            "depends_on": [],
            "parameters": {{"filters": {{"customer": "CBSA", "year": 2024}}}}
        }},
        ...
    ],
    "estimated_tools_needed": ["execute_sql_query", "create_plot"]
}}

Focus on breaking down complex queries into manageable steps.
If the query is ambiguous, set requires_clarification=true and list questions.
"""

        try:
            response = await self.openai_client.chat.completions.create(
                model=self.chat_model,
                messages=[
                    {"role": "system", "content": "You are a query planning expert."},
                    {"role": "user", "content": planning_prompt},
                ],
                temperature=0.1,
                response_format={"type": "json_object"},
            )

            content = response.choices[0].message.content
            if not content:
                logger.warning("Empty response from LLM, falling back to simple plan")
                return self._create_simple_plan(user_query, resolved_entities)

            plan_dict = json.loads(content)

            # Validate required fields exist
            if "steps" not in plan_dict or not plan_dict["steps"]:
                logger.warning("No steps in LLM plan, falling back to simple plan")
                return self._create_simple_plan(user_query, resolved_entities)

            # Convert to QueryPlan with validation
            steps = []
            for i, step_data in enumerate(plan_dict["steps"]):
                # Ensure step_number exists
                if "step_number" not in step_data:
                    step_data["step_number"] = i + 1
                # Ensure step_type is valid
                if "step_type" not in step_data:
                    step_data["step_type"] = "sql_query"
                # Ensure description exists
                if "description" not in step_data:
                    step_data["description"] = f"Step {i + 1}"

                try:
                    steps.append(QueryStep(**step_data))
                except Exception as step_err:
                    logger.warning(f"Invalid step data, skipping: {step_err}")
                    continue

            if not steps:
                logger.warning("No valid steps parsed, falling back to simple plan")
                return self._create_simple_plan(user_query, resolved_entities)

            return QueryPlan(
                original_query=user_query,
                complexity=plan_dict.get("complexity", complexity),
                steps=steps,
                requires_clarification=plan_dict.get("requires_clarification", False),
                clarification_questions=plan_dict.get("clarification_questions", []),
                estimated_tools_needed=plan_dict.get("estimated_tools_needed", []),
            )

        except json.JSONDecodeError as e:
            logger.error(f"Failed to parse LLM response as JSON: {e}")
            return self._create_simple_plan(user_query, resolved_entities)
        except Exception as e:
            logger.error(f"Error creating LLM plan: {e}")
            # Fallback to simple plan
            return self._create_simple_plan(user_query, resolved_entities)

    def needs_multi_step(self, plan: QueryPlan) -> bool:
        """Check if plan requires multiple execution steps."""
        return len(plan.steps) > 1

    def get_next_step(self, plan: QueryPlan, completed_steps: list[int]) -> Optional[QueryStep]:
        """Get the next step to execute based on dependencies."""
        for step in plan.steps:
            if step.step_number in completed_steps:
                continue

            # Check if all dependencies are completed
            if all(dep in completed_steps for dep in step.depends_on):
                return step

        return None
