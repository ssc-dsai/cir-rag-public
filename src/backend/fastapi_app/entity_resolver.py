"""
Entity Resolution System for CIR Database

Resolves fuzzy user inputs to canonical database values:
- "border services" → "CBSA"
- "P1" / "Priority 1" / "Critical" → "P1"
- "last month" → actual date range
"""

import logging
import re
from datetime import datetime, timedelta
from typing import Any, Optional

from rapidfuzz import fuzz, process
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fastapi_app.postgres_models import DepartmentName, ITSMTool, Service

logger = logging.getLogger("ragapp")


class EntityResolver:
    """Resolves fuzzy entity references to canonical database values."""

    def __init__(self, db_session: AsyncSession):
        self.db_session = db_session
        self.department_cache: Optional[dict[str, list[tuple[str, str]]]] = None
        self.service_cache: Optional[dict[str, list[tuple[str, str]]]] = None
        self.itsm_tool_cache: Optional[dict[str, list[tuple[str, str]]]] = None

    async def load_caches(self):
        """Pre-load lookup tables for fast fuzzy matching."""
        if self.department_cache is None:
            try:
                result = await self.db_session.execute(select(DepartmentName))
                departments = result.scalars().all()
                self.department_cache = {
                    "en_names": [(d.en_deptname, d.en_deptac) for d in departments],
                    "en_acronyms": [(d.en_deptac, d.en_deptac) for d in departments if d.en_deptac],
                    "en_alt": [(d.en_deptac_search, d.en_deptac) for d in departments if d.en_deptac_search],
                    "fr_names": [(d.fr_deptname, d.en_deptac) for d in departments if d.fr_deptname],
                    "fr_acronyms": [(d.fr_deptac, d.en_deptac) for d in departments if d.fr_deptac],
                }
                logger.info(f"Loaded {len(departments)} departments into cache")
            except Exception as e:
                logger.warning(f"Failed to load department cache: {e}")
                await self.db_session.rollback()
                self.department_cache = {
                    "en_names": [],
                    "en_acronyms": [],
                    "en_alt": [],
                    "fr_names": [],
                    "fr_acronyms": [],
                }

        if self.service_cache is None:
            try:
                svc_result = await self.db_session.execute(select(Service))
                services: list[Service] = list(svc_result.scalars().all())
                self.service_cache = {
                    "en": [(s.english_name, s.english_name) for s in services],
                    "fr": [(s.french_name, s.english_name) for s in services if s.french_name],
                }
                logger.info(f"Loaded {len(services)} services into cache")
            except Exception as e:
                logger.warning(f"Failed to load service cache: {e}")
                await self.db_session.rollback()
                self.service_cache = {"en": [], "fr": []}

        if self.itsm_tool_cache is None:
            try:
                tool_result = await self.db_session.execute(select(ITSMTool))
                tools: list[ITSMTool] = list(tool_result.scalars().all())
                self.itsm_tool_cache = {
                    "en": [(t.english_name, t.english_name) for t in tools],
                    "fr": [(t.french_name, t.english_name) for t in tools if t.french_name],
                }
                logger.info(f"Loaded {len(tools)} ITSM tools into cache")
            except Exception as e:
                logger.warning(f"Failed to load ITSM tool cache: {e}")
                await self.db_session.rollback()
                self.itsm_tool_cache = {"en": [], "fr": []}

    async def resolve_department(self, user_input: str, threshold: int = 80) -> Optional[tuple[str, float]]:
        """
        Resolve department name or acronym.

        Args:
            user_input: User's input (e.g., "border services", "CBSA", "revenue")
            threshold: Minimum fuzzy match score (0-100)

        Returns:
            Tuple of (canonical_acronym, confidence_score) or None
        """
        await self.load_caches()
        assert self.department_cache is not None  # Guaranteed by load_caches

        # Check all variants
        all_variants: list[tuple[str, str]] = []
        for key, variants in self.department_cache.items():
            all_variants.extend(variants)

        # Fuzzy match
        matches: list[tuple[str, float, int]] = process.extract(
            user_input,
            [v[0] for v in all_variants],
            scorer=fuzz.token_sort_ratio,
            limit=3,
        )

        if matches and matches[0][1] >= threshold:
            # Find the canonical value
            matched_text = matches[0][0]
            for variant, canonical in all_variants:
                if variant == matched_text:
                    logger.info(f"Resolved department '{user_input}' → '{canonical}' (confidence: {matches[0][1]}%)")
                    return (canonical, matches[0][1] / 100.0)

        logger.warning(f"Could not resolve department '{user_input}'")
        return None

    async def resolve_service(self, user_input: str, threshold: int = 80) -> Optional[tuple[str, float]]:
        """Resolve service name."""
        await self.load_caches()
        assert self.service_cache is not None  # Guaranteed by load_caches

        all_services: list[tuple[str, str]] = []
        for variants in self.service_cache.values():
            all_services.extend(variants)

        matches: list[tuple[str, float, int]] = process.extract(
            user_input,
            [s[0] for s in all_services],
            scorer=fuzz.token_sort_ratio,
            limit=3,
        )

        if matches and matches[0][1] >= threshold:
            matched_text = matches[0][0]
            for variant, canonical in all_services:
                if variant == matched_text:
                    logger.info(f"Resolved service '{user_input}' → '{canonical}' (confidence: {matches[0][1]}%)")
                    return (canonical, matches[0][1] / 100.0)

        return None

    def resolve_priority(self, user_input: str) -> Optional[str]:
        """
        Resolve priority mentions.

        Examples:
        - "P1", "p1", "priority 1", "critical" → "1"
        - "P2", "high" → "2"
        - "P3", "medium" → "3"
        - "P4", "low" → "4"
        """
        normalized = user_input.lower().strip()

        priority_map = {
            "1": "1",
            "p1": "1",
            "priority 1": "1",
            "critical": "1",
            "highest": "1",
            "2": "2",
            "p2": "2",
            "priority 2": "2",
            "high": "2",
            "3": "3",
            "p3": "3",
            "priority 3": "3",
            "medium": "3",
            "normal": "3",
            "4": "4",
            "p4": "4",
            "priority 4": "4",
            "low": "4",
            "lowest": "4",
        }

        if normalized in priority_map:
            canonical = priority_map[normalized]
            logger.info(f"Resolved priority '{user_input}' → '{canonical}'")
            return canonical

        return None

    def resolve_temporal(self, user_input: str) -> Optional[dict[str, Any]]:
        """
        Resolve temporal expressions to date ranges.

        Examples:
        - "last month" → {start: "2024-11-01", end: "2024-11-30"}
        - "Q1 2024" → {start: "2024-01-01", end: "2024-03-31"}
        - "last 90 days" → {start: "2024-09-13", end: "2024-12-12"}
        - "this year" → {start: "2024-01-01", end: "2024-12-31"}
        """
        normalized = user_input.lower().strip()
        today = datetime.now().date()

        # Last X days/weeks/months
        if "last" in normalized and "days" in normalized:
            try:
                num_days = int("".join(filter(str.isdigit, normalized)))
                start = today - timedelta(days=num_days)
                return {"start": start.isoformat(), "end": today.isoformat(), "type": "relative"}
            except ValueError:
                pass

        if "last week" in normalized:
            start = today - timedelta(days=7)
            return {"start": start.isoformat(), "end": today.isoformat(), "type": "relative"}

        if "last month" in normalized:
            # First day of last month
            first_of_this_month = today.replace(day=1)
            last_month_end = first_of_this_month - timedelta(days=1)
            last_month_start = last_month_end.replace(day=1)
            return {
                "start": last_month_start.isoformat(),
                "end": last_month_end.isoformat(),
                "type": "month",
            }

        if "this month" in normalized:
            first_of_month = today.replace(day=1)
            return {"start": first_of_month.isoformat(), "end": today.isoformat(), "type": "month"}

        if "this year" in normalized or normalized == "2024":
            year = today.year
            return {
                "start": f"{year}-01-01",
                "end": f"{year}-12-31",
                "type": "year",
            }

        if "last year" in normalized:
            year = today.year - 1
            return {
                "start": f"{year}-01-01",
                "end": f"{year}-12-31",
                "type": "year",
            }

        # Q1, Q2, Q3, Q4 - extract 4-digit year if present
        def extract_year(text: str) -> int:
            """Extract 4-digit year from text, default to current year."""
            year_match = re.search(r"\b(20\d{2})\b", text)
            if year_match:
                return int(year_match.group(1))
            return today.year

        if "q1" in normalized:
            year = extract_year(normalized)
            return {"start": f"{year}-01-01", "end": f"{year}-03-31", "type": "quarter"}
        if "q2" in normalized:
            year = extract_year(normalized)
            return {"start": f"{year}-04-01", "end": f"{year}-06-30", "type": "quarter"}
        if "q3" in normalized:
            year = extract_year(normalized)
            return {"start": f"{year}-07-01", "end": f"{year}-09-30", "type": "quarter"}
        if "q4" in normalized:
            year = extract_year(normalized)
            return {"start": f"{year}-10-01", "end": f"{year}-12-31", "type": "quarter"}

        return None

    async def resolve_query_entities(self, user_query: str) -> dict[str, Any]:
        """
        Extract and resolve all entities from a user query.

        Returns dictionary with resolved entities:
        {
            "departments": ["CBSA", "CRA"],
            "services": ["Email Service"],
            "priorities": ["P1"],
            "temporal": {"start": "2024-01-01", "end": "2024-12-31"},
            "original_query": "..."
        }
        """
        departments: list[str] = []
        services: list[str] = []
        priorities: list[str] = []
        temporal: Optional[dict[str, Any]] = None

        # Common department keywords
        dept_keywords = [
            "CBSA",
            "CRA",
            "GAC",
            "ESDC",
            "DND",
            "border services",
            "revenue",
            "global affairs",
            "employment",
            "defence",
            "defense",
        ]

        for keyword in dept_keywords:
            if keyword.lower() in user_query.lower():
                dept = await self.resolve_department(keyword)
                if dept and dept[0] not in departments:
                    departments.append(dept[0])

        # Priority keywords
        priority_keywords = ["P1", "P2", "P3", "P4", "critical", "high", "medium", "low"]
        for keyword in priority_keywords:
            if keyword.lower() in user_query.lower():
                priority = self.resolve_priority(keyword)
                if priority and priority not in priorities:
                    priorities.append(priority)

        # Temporal
        temporal_keywords = [
            "last month",
            "this month",
            "last year",
            "this year",
            "Q1",
            "Q2",
            "Q3",
            "Q4",
            "last 90 days",
            "last week",
        ]
        for keyword in temporal_keywords:
            if keyword.lower() in user_query.lower():
                temporal = self.resolve_temporal(keyword)
                if temporal:
                    break

        resolved: dict[str, Any] = {
            "departments": departments,
            "services": services,
            "priorities": priorities,
            "temporal": temporal,
            "original_query": user_query,
        }

        logger.info(f"Resolved entities: {resolved}")
        return resolved
