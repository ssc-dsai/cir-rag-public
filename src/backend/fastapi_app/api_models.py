from datetime import datetime
from enum import Enum
from typing import Any, Optional

from openai.types.responses import ResponseInputItemParam
from pydantic import BaseModel, Field


class AIChatRoles(str, Enum):
    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"


class Message(BaseModel):
    content: str
    role: AIChatRoles = AIChatRoles.USER


class RetrievalMode(str, Enum):
    TEXT = "text"
    VECTORS = "vectors"
    HYBRID = "hybrid"


class ChatRequestOverrides(BaseModel):
    top: int = 3
    temperature: float = 0.3
    retrieval_mode: RetrievalMode = RetrievalMode.HYBRID
    use_advanced_flow: bool = True
    prompt_template: Optional[str] = None
    seed: Optional[int] = None


class ChatRequestContext(BaseModel):
    overrides: ChatRequestOverrides


class ChatRequest(BaseModel):
    messages: list[ResponseInputItemParam]
    context: ChatRequestContext
    sessionState: Optional[Any] = None


class ItemPublic(BaseModel):
    id: int
    incident: Optional[str] = None
    branch: Optional[str] = None
    affected_customers: Optional[str] = None
    actual_start_time: Optional[datetime] = None
    incident_impact_description: Optional[str] = None
    cause: Optional[str] = None
    resolution: Optional[str] = None
    rag_score: Optional[float] = None  # RAG similarity score from semantic search

    def to_str_for_rag(self):
        parts = [f"Id: {self.id}"]
        if self.incident:
            parts.append(f"Incident number: {self.incident}")
        if self.affected_customers:
            parts.append(f"Customer: {self.affected_customers}")
        if self.actual_start_time:
            parts.append(f"Date: {self.actual_start_time}")
        if self.incident_impact_description:
            parts.append(f"Description of incident: {self.incident_impact_description}")
        if self.cause:
            parts.append(f"Cause: {self.cause}")
        if self.resolution:
            parts.append(f"Resolution: {self.resolution}")
        # Include RAG similarity score if available
        if self.rag_score is not None:
            parts.append(f"[RAG similarity score: {self.rag_score:.4f}]")
        return " ".join(parts)


# class ItemPublic(BaseModel):
#    id: int
#    incident: str
#    branch: str
#    reported_start_time: str
#    incident_impact_description: str
#    affected_customers: str
#    def to_str_for_rag(self):
#        return (
#            f"Incident number:{self.incident} Date: {self.reported_start_time} "
#            f"Affected Customer: {self.affected_customers} "
#            f"Description: {self.incident_impact_description}"
#        )


class ItemWithDistance(ItemPublic):
    distance: float

    def __init__(self, **data):
        super().__init__(**data)
        self.distance = round(self.distance, 2)


class GroundingResult(BaseModel):
    is_grounded: bool
    cited_ids: list[int] = []
    available_ids: list[int] = []
    ungrounded_ids: list[int] = []
    data_coverage: str = ""


class ThoughtStep(BaseModel):
    title: str
    description: Any
    props: dict = {}


class RAGContext(BaseModel):
    data_points: dict[int, ItemPublic]
    thoughts: list[ThoughtStep]
    followup_questions: Optional[list[str]] = None


class ErrorResponse(BaseModel):
    error: str


class RetrievalResponse(BaseModel):
    message: Message
    context: RAGContext
    sessionState: Optional[Any] = None


class RetrievalResponseDelta(BaseModel):
    delta: Optional[Message] = None
    context: Optional[RAGContext] = None
    sessionState: Optional[Any] = None


class ChatParams(ChatRequestOverrides):
    prompt_template: str
    response_token_limit: int = 2048  # Increased from 1024 to prevent mid-response halting
    enable_text_search: bool
    enable_vector_search: bool
    original_user_query: str
    past_messages: list[ResponseInputItemParam]


class Filter(BaseModel):
    column: str
    comparison_operator: str
    value: Any


class CustomerFilter(Filter):
    column: str = Field(
        default="affected_customers",
        description="The column to filter on (always 'affected_customers' for this filter)",
    )
    comparison_operator: str = Field(description="The operator for customer comparison ('=' or '!=')")
    value: str = Field(description="The customer name to compare against (e.g., 'CBSA')")


class DateFilter(Filter):
    column: str = Field(
        default="actual_start_time", description="The column to filter on (always 'actual_start_time' for this filter)"
    )
    comparison_operator: str = Field(description="The operator for date comparison ('>', '<', '>=', '<=', '=')")
    value: str = Field(description="The date to compare against (e.g., '2012-02-12')")
    end_value: Optional[str] = Field(default=None, description="End date for date range queries (e.g., '2012-02-28')")


class PriorityFilter(Filter):
    column: str = Field(default="priority", description="The column to filter on (always 'priority' for this filter)")
    comparison_operator: str = Field(description="The operator for priority comparison ('=' or '!=')")
    value: str = Field(description="The priority level to filter by (e.g., '1', '2', '3', '4')")


class ServiceFilter(Filter):
    column: str = Field(default="service", description="The column to filter on (always 'service' for this filter)")
    comparison_operator: str = Field(
        description="The operator for service comparison ('=' or '!=', 'ILIKE' for pattern matching)"
    )
    value: str = Field(description="The service name to filter by")


class BranchFilter(Filter):
    column: str = Field(default="branch", description="The column to filter on (always 'branch' for this filter)")
    comparison_operator: str = Field(description="The operator for branch comparison ('=' or '!=')")
    value: str = Field(description="The branch name to filter by")


class DirectorateFilter(Filter):
    column: str = Field(
        default="directorate", description="The column to filter on (always 'directorate' for this filter)"
    )
    comparison_operator: str = Field(description="The operator for directorate comparison ('=' or '!=')")
    value: str = Field(description="The directorate name to filter by")


class SearchResults(BaseModel):
    query: str
    """The original search query"""

    items: list[ItemPublic]
    """List of items that match the search query and filters"""

    filters: list[Filter]
    """List of filters applied to the search results"""

    sql_query: Optional[str] = None
    """The SQL query that was executed"""

    extraction_type: Optional[str] = None
    """The type of extraction performed (latest, count, etc.)"""

    metadata: Optional[dict[str, Any]] = None
    """Additional metadata about the search results (e.g., limiting info)"""


class AppMetadata(BaseModel):
    """Metadata about the application for display in the UI splash screen."""

    datasetLastUpdated: Optional[str] = None
    """The most recent extraction date from the CIR database (ISO 8601 format)."""

    codeDeployedAt: Optional[str] = None
    """Timestamp when the application was last deployed (ISO 8601 format)."""

    dataSources: list[str] = []
    """List of database tables being used by the application."""

    appVersion: str
    """Application version string."""

    chatModel: str
    """Name of the chat model being used."""

    embedModel: str
    """Name of the embedding model being used."""
