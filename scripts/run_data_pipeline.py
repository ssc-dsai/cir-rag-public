#!/usr/bin/env python3
"""
Unified Data Processing Pipeline

Orchestrates the full data enrichment pipeline for CIR incidents:
  1. Entity Extraction  — LLM extracts sites, systems, technologies, keywords
  2. Clustering          — UMAP + HDBSCAN groups similar incidents
  3. Cluster Labeling    — LLM generates human-readable cluster labels

Usage (local, reads .env):
    python scripts/run_data_pipeline.py --steps all
    python scripts/run_data_pipeline.py --steps entities --limit 10   # test run
    python scripts/run_data_pipeline.py --steps clustering labeling

Usage (Azure):
    python scripts/run_data_pipeline.py --steps all \
        --host <host> --username <user> --database <db> \
        --sslmode require --tenant-id <tenant>
"""

import argparse
import asyncio
import logging
import os
import sys
import time

from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

# Ensure scripts/ and backend are importable
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(SCRIPT_DIR)
sys.path.insert(0, SCRIPT_DIR)
sys.path.insert(0, os.path.join(ROOT_DIR, "src", "backend"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger("pipeline")

ALL_STEPS = ["entities", "clustering", "labeling"]


def get_database_url(args):
    """Construct database URL from arguments or environment variables."""
    load_dotenv()

    if args.host:
        host = args.host
        database = args.database
        username = args.username
        sslmode = args.sslmode

        if host.endswith(".database.azure.com"):
            from azure.identity import AzureDeveloperCliCredential

            logger.info("Authenticating to Azure PostgreSQL using Azure Identity...")
            credential = (
                AzureDeveloperCliCredential(tenant_id=args.tenant_id, process_timeout=60)
                if args.tenant_id
                else AzureDeveloperCliCredential(process_timeout=60)
            )
            token = credential.get_token("https://ossrdbms-aad.database.windows.net/.default")
            password = token.token
        else:
            password = args.password or os.getenv("POSTGRES_PASSWORD", "postgres")

        url = f"postgresql+psycopg://{username}:{password}@{host}/{database}"
        if sslmode:
            url += f"?sslmode={sslmode}"
        return url
    else:
        host = os.getenv("POSTGRES_HOST", "localhost")
        port = os.getenv("POSTGRES_PORT", "5432")
        database = os.getenv("POSTGRES_DATABASE", "postgres")
        username = os.getenv("POSTGRES_USERNAME", "postgres")
        password = os.getenv("POSTGRES_PASSWORD", "postgres")
        return f"postgresql+psycopg://{username}:{password}@{host}:{port}/{database}"


def print_summary(session):
    """Print a summary of the current data state."""
    logger.info("")
    logger.info("=" * 60)
    logger.info("  DATA PIPELINE SUMMARY")
    logger.info("=" * 60)

    total = session.execute(text("SELECT COUNT(*) FROM cir_database")).scalar()
    logger.info(f"  Total incidents:           {total}")

    with_entities = session.execute(
        text("SELECT COUNT(*) FROM cir_database WHERE extracted_entities IS NOT NULL AND extracted_entities != ''")
    ).scalar()
    logger.info(f"  With extracted entities:   {with_entities} ({100 * with_entities // max(total, 1)}%)")

    with_cluster = session.execute(text("SELECT COUNT(*) FROM cir_database WHERE cluster_id IS NOT NULL")).scalar()
    logger.info(f"  With cluster assignment:   {with_cluster} ({100 * with_cluster // max(total, 1)}%)")

    try:
        cluster_count = session.execute(text("SELECT COUNT(*) FROM incident_clusters")).scalar()
        labeled = session.execute(
            text(
                "SELECT COUNT(*) FROM incident_clusters "
                "WHERE cluster_label NOT LIKE 'Cluster %' AND cluster_label != 'Unknown'"
            )
        ).scalar()
        logger.info(f"  Total clusters:            {cluster_count}")
        logger.info(f"  Labeled clusters:          {labeled}")
    except Exception:
        session.rollback()
        logger.info("  Clusters table:            not populated")

    logger.info("=" * 60)


# ── Step 1: Entity Extraction ──────────────────────────────────


async def run_entity_extraction(session, args):
    """Run LLM-based entity extraction on incidents missing extracted_entities."""
    from extract_entities import get_openai_client, process_incidents

    client, model = get_openai_client()
    logger.info(f"Entity extraction using model: {model}")

    await process_incidents(
        session,
        client,
        model,
        batch_size=args.batch_size,
        limit=args.limit,
    )


# ── Step 2: Clustering ─────────────────────────────────────────


def run_clustering(session, engine, args):
    """Run UMAP + HDBSCAN clustering on incident embeddings."""
    from cluster_embeddings import (
        assign_remaining_points,
        cluster_embeddings,
        compute_cluster_centroids,
        load_embeddings,
        reduce_dimensions,
        save_clusters_to_database,
    )

    from fastapi_app.postgres_models import Base

    # Ensure cluster table exists
    Base.metadata.create_all(engine)

    # Clear existing clusters (nullify FK references first)
    session.execute(text("UPDATE cir_database SET cluster_id = NULL"))
    session.execute(text("DELETE FROM incident_clusters"))
    session.commit()
    logger.info("Cleared existing cluster data")

    # Load embeddings
    embedding_column = args.embedding_column
    ids, embeddings = load_embeddings(session, args.sample_size, embedding_column)

    if len(ids) == 0:
        logger.error("No embeddings found in database — skipping clustering")
        return

    logger.info(f"Loaded {embeddings.shape[0]} embeddings ({embeddings.shape[1]} dims)")

    # Adjust n_components if needed
    n_components = args.n_components
    max_components = max(2, embeddings.shape[0] // 2)
    if n_components >= max_components:
        logger.warning(f"Reducing n_components from {n_components} to {max_components}")
        n_components = max_components

    # UMAP reduction
    reduced, reducer = reduce_dimensions(embeddings, n_components=n_components)

    # HDBSCAN clustering
    labels, _clusterer = cluster_embeddings(reduced, args.min_cluster_size, args.min_samples)

    # Compute centroids
    centroids = compute_cluster_centroids(reduced, labels)

    # Assign remaining points (if we sampled)
    assignments = {}
    if args.sample_size:
        clustered_ids = set(ids)
        assignments = assign_remaining_points(session, clustered_ids, centroids, reducer, embedding_column)

    # Save to database
    save_clusters_to_database(session, ids, labels, centroids, assignments)

    unique_labels = set(labels) - {-1}
    logger.info(f"Created {len(unique_labels)} clusters + 1 Uncategorized bucket")


# ── Step 3: Cluster Labeling ───────────────────────────────────


async def run_cluster_labeling(session, args):
    """Run LLM-based cluster labeling."""
    from label_clusters import get_openai_client, label_all_clusters

    client, model = get_openai_client()
    logger.info(f"Cluster labeling using model: {model}")

    await label_all_clusters(
        session,
        client,
        model,
        samples_per_cluster=args.samples_per_cluster,
    )


# ── Orchestrator ───────────────────────────────────────────────


async def run_pipeline(args):
    """Run the full data processing pipeline."""
    steps = args.steps if args.steps != ["all"] else ALL_STEPS

    logger.info(f"Pipeline steps: {', '.join(steps)}")
    logger.info("")

    db_url = get_database_url(args)
    engine = create_engine(db_url)
    Session = sessionmaker(bind=engine)
    session = Session()

    total_start = time.time()

    # Ensure any missing columns exist (create_all won't add to existing tables)
    with engine.connect() as conn:
        conn.execute(text("ALTER TABLE cir_database ADD COLUMN IF NOT EXISTS extraction_date TIMESTAMP"))
        conn.execute(text("ALTER TABLE cir_database ADD COLUMN IF NOT EXISTS extracted_entities TEXT"))
        conn.commit()
    logger.info("Schema migration check complete")

    try:
        if "entities" in steps:
            logger.info("=" * 60)
            logger.info("  STEP 1/3: Entity Extraction")
            logger.info("=" * 60)
            step_start = time.time()
            await run_entity_extraction(session, args)
            logger.info(f"  Entity extraction completed in {time.time() - step_start:.1f}s")
            logger.info("")

        if "clustering" in steps:
            logger.info("=" * 60)
            logger.info("  STEP 2/3: Clustering (UMAP + HDBSCAN)")
            logger.info("=" * 60)
            step_start = time.time()
            run_clustering(session, engine, args)
            logger.info(f"  Clustering completed in {time.time() - step_start:.1f}s")
            logger.info("")

        if "labeling" in steps:
            logger.info("=" * 60)
            logger.info("  STEP 3/3: Cluster Labeling")
            logger.info("=" * 60)
            step_start = time.time()
            await run_cluster_labeling(session, args)
            logger.info(f"  Cluster labeling completed in {time.time() - step_start:.1f}s")
            logger.info("")

        print_summary(session)

    except Exception as e:
        logger.error(f"Pipeline error: {e}")
        session.rollback()
        raise
    finally:
        elapsed = time.time() - total_start
        logger.info(f"Total pipeline time: {elapsed:.1f}s ({elapsed / 60:.1f} min)")
        session.close()
        engine.dispose()


def main():
    parser = argparse.ArgumentParser(
        description="Unified data processing pipeline: entities → clustering → labeling",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # Pipeline control
    parser.add_argument(
        "--steps",
        nargs="+",
        default=["all"],
        choices=ALL_STEPS + ["all"],
        help="Which pipeline steps to run (default: all)",
    )

    # Entity extraction options
    parser.add_argument("--batch-size", type=int, default=100, help="Entity extraction batch size")
    parser.add_argument("--limit", type=int, default=None, help="Max incidents for entity extraction (for testing)")

    # Clustering options
    parser.add_argument("--sample-size", type=int, default=None, help="Sample size for initial clustering")
    parser.add_argument("--min-cluster-size", type=int, default=50, help="HDBSCAN min cluster size")
    parser.add_argument("--min-samples", type=int, default=10, help="HDBSCAN min samples")
    parser.add_argument("--n-components", type=int, default=50, help="UMAP target dimensions")
    parser.add_argument("--embedding-column", type=str, default="embedding_3l", help="Embedding column to use")

    # Cluster labeling options
    parser.add_argument("--samples-per-cluster", type=int, default=15, help="Samples per cluster for labeling")

    # Database connection (for Azure)
    parser.add_argument("--host", type=str, help="Postgres host")
    parser.add_argument("--username", type=str, help="Postgres username")
    parser.add_argument("--password", type=str, help="Postgres password")
    parser.add_argument("--database", type=str, help="Postgres database")
    parser.add_argument("--sslmode", type=str, help="Postgres sslmode")
    parser.add_argument("--tenant-id", type=str, help="Azure tenant ID", default=None)

    args = parser.parse_args()

    asyncio.run(run_pipeline(args))


if __name__ == "__main__":
    main()
