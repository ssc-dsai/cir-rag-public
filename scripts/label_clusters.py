#!/usr/bin/env python3
"""
Cluster Labeling Script

This script generates human-readable labels for clusters using an LLM:
1. For each cluster, samples incidents closest to the centroid
2. Sends samples to LLM to generate a descriptive label
3. Updates the cluster record with the label

Usage:
    python scripts/label_clusters.py [--samples-per-cluster 15]

For Azure PostgreSQL:
    python scripts/label_clusters.py --host <host> --username <user> --database <db> --sslmode require --tenant-id <tenant>
"""

import argparse
import asyncio
import logging
import os
import sys

import numpy as np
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
        # Use GPT-4o-mini for cluster labeling (cheaper and sufficient for this task)
        model = os.getenv("AZURE_OPENAI_CHAT_DEPLOYMENT_MINI", "gpt-4o-mini")
        return AsyncAzureOpenAI(
            api_version=os.getenv("AZURE_OPENAI_VERSION", "2024-03-01-preview"),
            azure_endpoint=os.getenv("AZURE_OPENAI_ENDPOINT"),
            api_key=os.getenv("AZURE_OPENAI_KEY"),
        ), model
    else:
        # Default to gpt-4o-mini for cost efficiency
        return AsyncOpenAI(api_key=os.getenv("OPENAICOM_KEY")), "gpt-4o-mini"


def get_cluster_samples(session, cluster_id: int, centroid: np.ndarray, n_samples: int = 15):
    """
    Get sample incidents from a cluster, prioritizing those closest to centroid.

    Args:
        session: SQLAlchemy session
        cluster_id: Database cluster ID
        centroid: Cluster centroid (UMAP-reduced)
        n_samples: Number of samples to retrieve

    Returns:
        List of incident dictionaries
    """
    # Get incidents in this cluster with their text fields
    query = text("""
        SELECT
            id,
            incident,
            affected_customers,
            branch,
            service,
            cc,
            incident_impact_description,
            cause,
            resolution,
            follow_up_comments
        FROM cir_database
        WHERE cluster_id = :cluster_id
        LIMIT :limit
    """)

    result = session.execute(query, {"cluster_id": cluster_id, "limit": n_samples * 2})

    samples = []
    for row in result:
        samples.append(
            {
                "id": row[0],
                "incident": row[1],
                "affected_customers": row[2],
                "branch": row[3],
                "service": row[4],
                "cause_code": row[5],
                "impact_description": row[6],
                "cause": row[7],
                "resolution": row[8],
                "follow_up": row[9],
            }
        )

    # Return top N samples (ideally we'd sort by distance to centroid, but for simplicity take first N)
    return samples[:n_samples]


async def generate_cluster_label(client, model: str, samples: list) -> tuple[str, str]:
    """
    Use LLM to generate a label and description for a cluster.

    Args:
        client: OpenAI client
        model: Model name/deployment
        samples: List of sample incident dictionaries

    Returns:
        Tuple of (label, description)
    """
    # Format samples for the prompt
    sample_text = ""
    for i, s in enumerate(samples, 1):
        sample_text += f"\n--- Sample {i} ---\n"
        if s.get("affected_customers"):
            sample_text += f"Customer: {s['affected_customers']}\n"
        if s.get("cause_code"):
            sample_text += f"Cause Code: {s['cause_code']}\n"
        if s.get("impact_description"):
            sample_text += f"Impact: {s['impact_description'][:200]}\n"
        if s.get("cause"):
            sample_text += f"Cause: {s['cause'][:200]}\n"
        if s.get("resolution"):
            sample_text += f"Resolution: {s['resolution'][:200]}\n"

    prompt = f"""Analyze these incident reports from the same cluster and provide:
1. A SHORT LABEL (3-6 words) that captures the main theme/category
2. A DESCRIPTION (1-2 sentences) explaining what types of incidents are in this cluster

The label should be specific enough to distinguish this cluster from others.
Focus on the technical nature of the incidents, not administrative details.

{sample_text}

Respond in this exact format:
LABEL: <your short label>
DESCRIPTION: <your description>"""

    try:
        response = await client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "system",
                    "content": "You are an IT incident analyst. Generate clear, technical labels for incident clusters.",
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0.3,
            max_tokens=200,
        )

        content = response.choices[0].message.content

        # Parse response
        label = "Unknown"
        description = ""

        for line in content.split("\n"):
            if line.startswith("LABEL:"):
                label = line.replace("LABEL:", "").strip()
            elif line.startswith("DESCRIPTION:"):
                description = line.replace("DESCRIPTION:", "").strip()

        return label, description

    except Exception as e:
        logger.error(f"Error generating label: {e}")
        return "Unknown", f"Error generating label: {str(e)}"


async def label_all_clusters(session, client, model: str, samples_per_cluster: int = 15):
    """
    Generate labels for all clusters in the database.

    Args:
        session: SQLAlchemy session
        client: OpenAI client
        model: Model name/deployment
        samples_per_cluster: Number of samples to use per cluster
    """
    # Get all clusters
    query = text("""
        SELECT id, cluster_label, centroid, incident_count
        FROM incident_clusters
        WHERE cluster_label LIKE 'Cluster %' OR cluster_label = 'Unknown'
        ORDER BY incident_count DESC
    """)

    clusters = session.execute(query).fetchall()
    logger.info(f"Found {len(clusters)} clusters to label")

    for cluster in clusters:
        cluster_id = cluster[0]
        current_label = cluster[1]
        centroid = np.array(cluster[2]) if cluster[2] else None
        incident_count = cluster[3]

        logger.info(f"Labeling cluster {cluster_id} ({current_label}, {incident_count} incidents)")

        # Skip the "Uncategorized" cluster
        if current_label == "Uncategorized":
            logger.info("  Skipping Uncategorized cluster")
            continue

        # Get samples
        samples = get_cluster_samples(session, cluster_id, centroid, samples_per_cluster)

        if not samples:
            logger.warning(f"  No samples found for cluster {cluster_id}")
            continue

        # Generate label
        label, description = await generate_cluster_label(client, model, samples)
        logger.info(f"  Generated label: {label}")

        # Update database
        update_query = text("""
            UPDATE incident_clusters
            SET cluster_label = :label, cluster_description = :description
            WHERE id = :id
        """)
        session.execute(update_query, {"label": label, "description": description, "id": cluster_id})
        session.commit()

        # Small delay to avoid rate limiting
        await asyncio.sleep(0.5)

    logger.info("Cluster labeling completed")


async def main_async(args):
    """Async main function."""
    logger.info("Starting cluster labeling")

    # Connect to database
    database_url = get_database_url(args)
    engine = create_engine(database_url)
    Session = sessionmaker(bind=engine)
    session = Session()

    # Get OpenAI client
    client, model = get_openai_client()
    logger.info(f"Using model: {model}")

    try:
        await label_all_clusters(session, client, model, args.samples_per_cluster)
    finally:
        session.close()


def main():
    parser = argparse.ArgumentParser(description="Generate labels for incident clusters using LLM")
    parser.add_argument(
        "--samples-per-cluster", type=int, default=15, help="Number of samples to use per cluster for labeling"
    )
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
