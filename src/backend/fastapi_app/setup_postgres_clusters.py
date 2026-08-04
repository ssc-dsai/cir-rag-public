"""
Add clustering columns to the database schema.

This script adds:
1. The incident_clusters table
2. The cluster_id column to cir_database

Run this once before running the clustering pipeline.
"""

import argparse
import asyncio
import logging

from dotenv import load_dotenv
from sqlalchemy import text

from fastapi_app.postgres_engine import create_postgres_engine_from_args, create_postgres_engine_from_env

logger = logging.getLogger("ragapp")


async def add_cluster_columns(engine):
    """Add clustering-related tables and columns to the database."""
    async with engine.begin() as conn:
        # Create incident_clusters table if it doesn't exist
        logger.info("Creating incident_clusters table...")
        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS incident_clusters (
                id SERIAL PRIMARY KEY,
                cluster_label VARCHAR(200) NOT NULL,
                cluster_description TEXT,
                incident_count INTEGER DEFAULT 0,
                centroid vector(50),
                avg_distance_to_centroid FLOAT,
                cluster_density FLOAT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """))

        # Add cluster_id column to cir_database if it doesn't exist
        logger.info("Adding cluster_id column to cir_database...")
        await conn.execute(text("""
            ALTER TABLE cir_database
            ADD COLUMN IF NOT EXISTS cluster_id INTEGER REFERENCES incident_clusters(id)
        """))

        # Create index on cluster_id for faster queries
        logger.info("Creating index on cluster_id...")
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_cir_database_cluster_id
            ON cir_database(cluster_id)
        """))

    await conn.close()
    logger.info("Cluster schema migration complete!")


async def main():
    parser = argparse.ArgumentParser(description="Add clustering columns to database")
    parser.add_argument("--host", type=str, help="Postgres host")
    parser.add_argument("--username", type=str, help="Postgres username")
    parser.add_argument("--password", type=str, help="Postgres password")
    parser.add_argument("--database", type=str, help="Postgres database")
    parser.add_argument("--sslmode", type=str, help="Postgres sslmode")
    parser.add_argument("--tenant-id", type=str, help="Azure tenant ID", default=None)

    args = parser.parse_args()
    if args.host is None:
        engine = await create_postgres_engine_from_env()
    else:
        engine = await create_postgres_engine_from_args(args)

    await add_cluster_columns(engine)
    await engine.dispose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    logger.setLevel(logging.INFO)
    load_dotenv(override=True)
    asyncio.run(main())
