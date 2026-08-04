"""
Lookup service for querying lookup tables to enhance chatbot understanding.
This service helps recognize terms from various lookup tables and provides
contextual information for better query processing.
"""

from typing import Dict, List, Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import or_, select

from fastapi_app.postgres_models import (
    DegreeOfOutage, 
    DepartmentName, 
    ITSMTool, 
    ITSMToolCIRToEDR, 
    Service
)

class LookupService:
    """Service for querying lookup tables"""
    
    def __init__(self, db_session: AsyncSession):
        self.db_session = db_session
    
    async def find_department_matches(self, query_text: str) -> List[Dict]:
        """Find department matches for a given query text"""
        matches = []
        
        # Search in English department names and acronyms
        result = await self.db_session.execute(
            select(DepartmentName).filter(
                or_(
                    DepartmentName.en_deptname.ilike(f'%{query_text}%'),
                    DepartmentName.en_deptac.ilike(f'%{query_text}%'),
                    DepartmentName.en_deptac_search.ilike(f'%{query_text}%'),
                    DepartmentName.fr_deptname.ilike(f'%{query_text}%'),
                    DepartmentName.fr_deptac.ilike(f'%{query_text}%'),
                    DepartmentName.fr_deptac_search.ilike(f'%{query_text}%')
                )
            )
        )
        dept_matches = result.scalars().all()
        
        for dept in dept_matches:
            matches.append({
                'type': 'department',
                'english_name': dept.en_deptname,
                'english_acronym': dept.en_deptac,
                'french_name': dept.fr_deptname,
                'french_acronym': dept.fr_deptac,
                'confidence': self._calculate_confidence(query_text, dept.en_deptname, dept.en_deptac)
            })
        
        return sorted(matches, key=lambda x: x['confidence'], reverse=True)
    
    async def find_service_matches(self, query_text: str) -> List[Dict]:
        """Find service matches for a given query text"""
        matches = []
        
        # Search in English and French service names
        result = await self.db_session.execute(
            select(Service).filter(
                or_(
                    Service.english_name.ilike(f'%{query_text}%'),
                    Service.french_name.ilike(f'%{query_text}%')
                )
            )
        )
        service_matches = result.scalars().all()
        
        for service in service_matches:
            matches.append({
                'type': 'service',
                'english_name': service.english_name,
                'french_name': service.french_name,
                'confidence': self._calculate_confidence(query_text, service.english_name)
            })
        
        return sorted(matches, key=lambda x: x['confidence'], reverse=True)
    
    async def find_itsm_tool_matches(self, query_text: str) -> List[Dict]:
        """Find ITSM tool matches for a given query text"""
        matches = []
        
        # Search in ITSM tool names
        result = await self.db_session.execute(
            select(ITSMTool).filter(
                or_(
                    ITSMTool.english_name.ilike(f'%{query_text}%'),
                    ITSMTool.french_name.ilike(f'%{query_text}%')
                )
            )
        )
        tool_matches = result.scalars().all()
        
        for tool in tool_matches:
            matches.append({
                'type': 'itsm_tool',
                'english_name': tool.english_name,
                'french_name': tool.french_name,
                'confidence': self._calculate_confidence(query_text, tool.english_name)
            })
        
        return sorted(matches, key=lambda x: x['confidence'], reverse=True)
    
    async def find_outage_degree_matches(self, query_text: str) -> List[Dict]:
        """Find outage degree matches for a given query text"""
        matches = []
        
        # Search in outage degree names
        result = await self.db_session.execute(
            select(DegreeOfOutage).filter(
                or_(
                    DegreeOfOutage.english_name.ilike(f'%{query_text}%'),
                    DegreeOfOutage.french_name.ilike(f'%{query_text}%')
                )
            )
        )
        outage_matches = result.scalars().all()
        
        for outage in outage_matches:
            matches.append({
                'type': 'outage_degree',
                'english_name': outage.english_name,
                'french_name': outage.french_name,
                'confidence': self._calculate_confidence(query_text, outage.english_name)
            })
        
        return sorted(matches, key=lambda x: x['confidence'], reverse=True)
    
    async def find_all_matches(self, query_text: str) -> Dict[str, List[Dict]]:
        """Find all types of matches for a given query text"""
        return {
            'departments': await self.find_department_matches(query_text),
            'services': await self.find_service_matches(query_text),
            'itsm_tools': await self.find_itsm_tool_matches(query_text),
            'outage_degrees': await self.find_outage_degree_matches(query_text)
        }
    
    async def get_department_by_acronym(self, acronym: str) -> Optional[Dict]:
        """Get department information by acronym"""
        result = await self.db_session.execute(
            select(DepartmentName).filter(
                or_(
                    DepartmentName.en_deptac.ilike(acronym),
                    DepartmentName.en_deptac_search.ilike(acronym),
                    DepartmentName.fr_deptac.ilike(acronym),
                    DepartmentName.fr_deptac_search.ilike(acronym)
                )
            )
        )
        dept = result.scalar_one_or_none()
        
        if dept:
            return {
                'type': 'department',
                'english_name': dept.en_deptname,
                'english_acronym': dept.en_deptac,
                'french_name': dept.fr_deptname,
                'french_acronym': dept.fr_deptac
            }
        return None
    
    async def get_edr_code_for_itsm_tool(self, itsm_tool_name: str) -> Optional[str]:
        """Get EDR code for an ITSM tool"""
        result = await self.db_session.execute(
            select(ITSMToolCIRToEDR).filter(
                ITSMToolCIRToEDR.itsm_tool_name.ilike(f'%{itsm_tool_name}%')
            )
        )
        mapping = result.scalar_one_or_none()
        
        return mapping.edr_code if mapping else None
    
    def _calculate_confidence(self, query: str, *targets: str) -> float:
        """Calculate confidence score for a match"""
        query_lower = query.lower()
        max_score = 0.0
        
        for target in targets:
            if not target:
                continue
                
            target_lower = target.lower()
            
            # Exact match gets highest score
            if query_lower == target_lower:
                return 1.0
            
            # Starts with gets high score
            if target_lower.startswith(query_lower):
                score = 0.9
            # Contains gets medium score
            elif query_lower in target_lower:
                score = 0.7
            # Word boundary match gets good score
            elif any(word in target_lower.split() for word in query_lower.split()):
                score = 0.6
            else:
                score = 0.3
            
            max_score = max(max_score, score)
        
        return max_score
    
    async def extract_known_terms(self, query_text: str) -> Dict[str, List[str]]:
        """Extract known terms from query text and return categorized results"""
        all_matches = await self.find_all_matches(query_text)
        
        extracted_terms = {
            'departments': [],
            'services': [],
            'itsm_tools': [],
            'outage_degrees': []
        }
        
        # Extract high-confidence matches
        for category, matches in all_matches.items():
            for match in matches:
                if match['confidence'] > 0.6:  # High confidence threshold
                    if category == 'departments':
                        extracted_terms['departments'].append(match['english_name'])
                        if match['english_acronym']:
                            extracted_terms['departments'].append(match['english_acronym'])
                    elif category == 'services':
                        extracted_terms['services'].append(match['english_name'])
                    elif category == 'itsm_tools':
                        extracted_terms['itsm_tools'].append(match['english_name'])
                    elif category == 'outage_degrees':
                        extracted_terms['outage_degrees'].append(match['english_name'])
        
        return extracted_terms
