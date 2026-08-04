import argparse
import asyncio
import logging

from dotenv import load_dotenv
from sqlalchemy import text

from fastapi_app.postgres_engine import create_postgres_engine_from_args, create_postgres_engine_from_env
from fastapi_app.postgres_models import Base

logger = logging.getLogger("ragapp")


async def create_db_schema(engine):
    async with engine.begin() as conn:
        logger.info("Enabling the pgvector extension for Postgres...")
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))

        # Create incident_clusters table FIRST (before cir_database references it)
        # This is needed because Base.metadata.create_all won't add columns to existing tables
        logger.info("Creating incident_clusters table if not exists...")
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

        logger.info("Creating database tables and indexes...")
        await conn.run_sync(Base.metadata.create_all)

        # Add cluster_id column to cir_database if it doesn't exist
        # (Base.metadata.create_all won't add columns to existing tables)
        logger.info("Adding cluster_id column if not exists...")
        await conn.execute(text("""
            ALTER TABLE cir_database
            ADD COLUMN IF NOT EXISTS cluster_id INTEGER REFERENCES incident_clusters(id)
        """))

        # Add extracted_entities column for entity resolution
        logger.info("Adding extracted_entities column if not exists...")
        await conn.execute(text("""
            ALTER TABLE cir_database
            ADD COLUMN IF NOT EXISTS extracted_entities TEXT
        """))

        # Add extraction_date column for data freshness tracking
        logger.info("Adding extraction_date column if not exists...")
        await conn.execute(text("""
            ALTER TABLE cir_database
            ADD COLUMN IF NOT EXISTS extraction_date TIMESTAMP
        """))

        # Create index on cluster_id
        logger.info("Creating cluster_id index...")
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_cir_database_cluster_id
            ON cir_database(cluster_id)
        """))

    await conn.close()


async def main():
    parser = argparse.ArgumentParser(description="Create database schema")
    parser.add_argument("--host", type=str, help="Postgres host")
    parser.add_argument("--username", type=str, help="Postgres username")
    parser.add_argument("--password", type=str, help="Postgres password")
    parser.add_argument("--database", type=str, help="Postgres database")
    parser.add_argument("--sslmode", type=str, help="Postgres sslmode")
    parser.add_argument("--tenant-id", type=str, help="Azure tenant ID", default=None)

    # if no args are specified, use environment variables
    args = parser.parse_args()
    if args.host is None:
        engine = await create_postgres_engine_from_env()
    else:
        engine = await create_postgres_engine_from_args(args)

    await create_db_schema(engine)

    await engine.dispose()

    logger.info("Database extension and tables created successfully.")


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    logger.setLevel(logging.INFO)
    load_dotenv(override=True)
    asyncio.run(main())
