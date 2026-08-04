#!/usr/bin/env python3
"""
Entity Extraction Script

This script extracts structured entities from incident text using LLM:
- Sites/Locations
- Systems/Applications
- Technologies/Tools
- Other relevant keywords

Usage:
    python scripts/extract_entities.py [--batch-size 100]

For Azure PostgreSQL:
    python scripts/extract_entities.py --host <host> --username <user> --database <db> --sslmode require --tenant-id <tenant>
"""

import argparse
import asyncio
import json
import logging
import os
import sys

from dotenv import load_dotenv
from openai import AsyncAzureOpenAI, AsyncOpenAI
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

# Add the backend to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "backend"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


def get_database_url(args=None):
    """Construct database URL from arguments or environment variables."""
    load_dotenv()

    if args and args.host:
        # Use command line arguments (for Azure deployment)
        host = args.host
        database = args.database
        username = args.username
        sslmode = args.sslmode

        # For Azure PostgreSQL, get token from Azure CLI
        if host.endswith(".database.azure.com"):
            from azure.identity import AzureDeveloperCliCredential

            logger.info("Authenticating to Azure Database for PostgreSQL using Azure Identity...")
            if args.tenant_id:
                credential = AzureDeveloperCliCredential(tenant_id=args.tenant_id, process_timeout=60)
            else:
                credential = AzureDeveloperCliCredential(process_timeout=60)
            token = credential.get_token("https://ossrdbms-aad.database.windows.net/.default")
            password = token.token
        else:
            password = args.password or os.getenv("POSTGRES_PASSWORD", "postgres")

        url = f"postgresql+psycopg://{username}:{password}@{host}/{database}"
        if sslmode:
            url += f"?sslmode={sslmode}"
        return url
    else:
        # Use environment variables (for local development)
        host = os.getenv("POSTGRES_HOST", "localhost")
        port = os.getenv("POSTGRES_PORT", "5432")
        database = os.getenv("POSTGRES_DATABASE", "postgres")
        username = os.getenv("POSTGRES_USERNAME", "postgres")
        password = os.getenv("POSTGRES_PASSWORD", "postgres")

        return f"postgresql+psycopg://{username}:{password}@{host}:{port}/{database}"


def get_openai_client():
    """Create OpenAI client based on environment configuration."""
    load_dotenv()

    host = os.getenv("OPENAI_CHAT_HOST", "azure")

    if host == "azure":
        # Use GPT-4o-mini for entity extraction (much cheaper: ~15x less than GPT-4o)
        # GPT-4o-mini: $0.15/$0.60 per 1M tokens vs GPT-4o: $2.50/$10 per 1M tokens
        # For 1M incidents: ~$90 with mini vs ~$1,400 with gpt-4o
        model = os.getenv("AZURE_OPENAI_CHAT_DEPLOYMENT_MINI", "gpt-4o-mini")
        return AsyncAzureOpenAI(
            api_version=os.getenv("AZURE_OPENAI_VERSION", "2024-03-01-preview"),
            azure_endpoint=os.getenv("AZURE_OPENAI_ENDPOINT"),
            api_key=os.getenv("AZURE_OPENAI_KEY"),
        ), model
    else:
        # Default to gpt-4o-mini for cost efficiency
        return AsyncOpenAI(api_key=os.getenv("OPENAICOM_KEY")), "gpt-4o-mini"


async def extract_entities_from_incident(client, model: str, incident_data: dict) -> dict:
    """
    Use LLM to extract entities from incident text.

    Args:
        client: OpenAI client
        model: Model name/deployment
        incident_data: Dict with incident fields

    Returns:
        Dict with extracted entities: {
            "sites": ["Site A", "Ottawa Data Center"],
            "systems": ["VPN Gateway", "Active Directory"],
            "technologies": ["Cisco VPN", "LDAP"],
            "keywords": ["authentication", "timeout"]
        }
    """
    # Combine relevant text fields
    text_parts = []
    if incident_data.get("incident_impact_description"):
        text_parts.append(f"Impact: {incident_data['incident_impact_description']}")
    if incident_data.get("cause"):
        text_parts.append(f"Cause: {incident_data['cause']}")
    if incident_data.get("resolution"):
        text_parts.append(f"Resolution: {incident_data['resolution']}")
    if incident_data.get("follow_up_comments"):
        text_parts.append(f"Follow-up: {incident_data['follow_up_comments']}")

    combined_text = "\n".join(text_parts)

    if not combined_text.strip():
        return {"sites": [], "systems": [], "technologies": [], "keywords": []}

    prompt = f"""Extract structured entities from this IT incident report.

Incident Text:
{combined_text}

Extract the following types of entities (return empty lists if none found):
1. SITES/LOCATIONS: Physical locations, data centers, offices, regions, cities
2. SYSTEMS: Specific applications, databases, servers mentioned by name
3. TECHNOLOGIES: Technical tools, protocols, vendors (e.g., "Cisco VPN", "LDAP", "Azure")
4. KEYWORDS: Important technical terms that describe the nature of the issue

Return ONLY a JSON object with this exact structure (no markdown, no explanation):
{{
  "sites": ["site1", "site2"],
  "systems": ["system1", "system2"],
  "technologies": ["tech1", "tech2"],
  "keywords": ["keyword1", "keyword2"]
}}"""

    try:
        response = await client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "system",
                    "content": "You are an entity extraction expert. Extract entities and return only valid JSON.",
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0.1,
            max_tokens=500,
        )

        content = response.choices[0].message.content.strip()

        # Remove markdown code blocks if present
        if content.startswith("```json"):
            content = content[7:]
        if content.startswith("```"):
            content = content[3:]
        if content.endswith("```"):
            content = content[:-3]
        content = content.strip()

        entities = json.loads(content)

        # Validate structure
        for key in ["sites", "systems", "technologies", "keywords"]:
            if key not in entities:
                entities[key] = []
            # Ensure it's a list
            if not isinstance(entities[key], list):
                entities[key] = []

        return entities

    except Exception as e:
        logger.error(f"Error extracting entities: {e}")
        return {"sites": [], "systems": [], "technologies": [], "keywords": []}


async def process_incidents(session, client, model: str, batch_size: int = 100, limit: int = None):
    """
    Process incidents and extract entities.

    Args:
        session: SQLAlchemy session
        client: OpenAI client
        model: Model name
        batch_size: Number of incidents to process in each batch
        limit: Maximum incidents to process (for testing)
    """
    # Count total incidents to process
    count_query = text("SELECT COUNT(*) FROM cir_database WHERE extracted_entities IS NULL")
    total_count = session.execute(count_query).scalar()
    logger.info(f"Total incidents to process: {total_count}")

    if limit:
        total_count = min(total_count, limit)

    processed = 0
    offset = 0

    while processed < total_count:
        # Fetch batch
        query = text("""
            SELECT id, incident_impact_description, cause, resolution, follow_up_comments
            FROM cir_database
            WHERE extracted_entities IS NULL
            ORDER BY id
            LIMIT :batch_size OFFSET :offset
        """)
        result = session.execute(query, {"batch_size": batch_size, "offset": offset})

        batch = []
        for row in result:
            batch.append(
                {
                    "id": row[0],
                    "incident_impact_description": row[1],
                    "cause": row[2],
                    "resolution": row[3],
                    "follow_up_comments": row[4],
                }
            )

        if not batch:
            break

        logger.info(f"Processing batch of {len(batch)} incidents (offset {offset})...")

        # Extract entities for each incident in batch
        for incident in batch:
            entities = await extract_entities_from_incident(client, model, incident)

            # Store as JSON
            entities_json = json.dumps(entities)

            # Update database
            update_query = text("""
                UPDATE cir_database
                SET extracted_entities = :entities
                WHERE id = :id
            """)
            session.execute(update_query, {"entities": entities_json, "id": incident["id"]})

            processed += 1
            if processed % 10 == 0:
                logger.info(f"Processed {processed}/{total_count} incidents")
                session.commit()

            # Small delay to avoid rate limiting
            await asyncio.sleep(0.1)

        session.commit()
        offset += batch_size

    logger.info(f"Entity extraction complete. Processed {processed} incidents.")


async def main_async(args):
    """Async main function."""
    logger.info("Starting entity extraction")

    # Connect to database
    database_url = get_database_url(args)
    engine = create_engine(database_url)
    Session = sessionmaker(bind=engine)
    session = Session()

    # Get OpenAI client
    client, model = get_openai_client()
    logger.info(f"Using model: {model}")

    try:
        await process_incidents(session, client, model, args.batch_size, args.limit)
    finally:
        session.close()


def main():
    parser = argparse.ArgumentParser(description="Extract entities from incident text using LLM")
    parser.add_argument("--batch-size", type=int, default=100, help="Number of incidents per batch")
    parser.add_argument("--limit", type=int, default=None, help="Max incidents to process (for testing)")
    # Database connection parameters (for Azure)
    parser.add_argument("--host", type=str, help="Postgres host")
    parser.add_argument("--username", type=str, help="Postgres username")
    parser.add_argument("--password", type=str, help="Postgres password")
    parser.add_argument("--database", type=str, help="Postgres database")
    parser.add_argument("--sslmode", type=str, help="Postgres sslmode")
    parser.add_argument("--tenant-id", type=str, help="Azure tenant ID", default=None)

    args = parser.parse_args()

    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
