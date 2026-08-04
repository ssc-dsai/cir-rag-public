#!/usr/bin/env python3
"""
Add clustering columns to the database schema.

This script adds:
1. The incident_clusters table
2. The cluster_id column to cir_database

Run this once before running the clustering pipeline.
"""

import os
import sys

from dotenv import load_dotenv
from sqlalchemy import create_engine, text

# Add the backend to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "backend"))


def get_database_url():
    """Construct database URL from environment variables."""
    load_dotenv()

    host = os.getenv("POSTGRES_HOST", "localhost")
    port = os.getenv("POSTGRES_PORT", "5432")
    database = os.getenv("POSTGRES_DATABASE", "postgres")
    username = os.getenv("POSTGRES_USERNAME", "postgres")
    password = os.getenv("POSTGRES_PASSWORD", "postgres")

    return f"postgresql+psycopg://{username}:{password}@{host}:{port}/{database}"


def main():
    database_url = get_database_url()
    engine = create_engine(database_url)

    with engine.connect() as conn:
        # Create incident_clusters table if it doesn't exist
        print("Creating incident_clusters table...")
        conn.execute(text("""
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
        conn.commit()
        print("  Done.")

        # Add cluster_id column to cir_database if it doesn't exist
        print("Adding cluster_id column to cir_database...")
        try:
            conn.execute(text("""
                ALTER TABLE cir_database
                ADD COLUMN IF NOT EXISTS cluster_id INTEGER REFERENCES incident_clusters(id)
            """))
            conn.commit()
            print("  Done.")
        except Exception as e:
            if "already exists" in str(e).lower():
                print("  Column already exists, skipping.")
            else:
                raise

        # Create index on cluster_id for faster queries
        print("Creating index on cluster_id...")
        try:
            conn.execute(text("""
                CREATE INDEX IF NOT EXISTS idx_cir_database_cluster_id
                ON cir_database(cluster_id)
            """))
            conn.commit()
            print("  Done.")
        except Exception as e:
            print(f"  Index creation note: {e}")

        print("\nSchema migration complete!")
        print("You can now run: python scripts/cluster_embeddings.py")


if __name__ == "__main__":
    main()
