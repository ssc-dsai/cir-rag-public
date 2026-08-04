#!/usr/bin/env python3
"""
Clustering Pipeline for CIR Database Incidents

This script performs semantic clustering on incident embeddings:
1. Loads embeddings from the database
2. Applies UMAP dimensionality reduction
3. Clusters with HDBSCAN
4. Computes cluster centroids
5. Assigns all incidents to clusters
6. Stores results back to database

Usage:
    python scripts/cluster_embeddings.py [--sample-size 200000] [--min-cluster-size 50]

For Azure PostgreSQL:
    python scripts/cluster_embeddings.py --host <host> --username <user> --database <db> --sslmode require --tenant-id <tenant>
"""

import argparse
import logging
import os
import sys
from datetime import datetime

import hdbscan
import numpy as np
import umap
from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

# Add the backend to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "backend"))

from fastapi_app.postgres_models import Base, IncidentCluster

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


def load_embeddings(session, sample_size: int = None, embedding_column: str = "embedding_3l"):
    """
    Load embeddings from the database.

    Args:
        session: SQLAlchemy session
        sample_size: If provided, randomly sample this many rows
        embedding_column: Which embedding column to use

    Returns:
        Tuple of (ids, embeddings as numpy array)
    """
    logger.info(f"Loading embeddings from column: {embedding_column}")

    # Count total rows
    count_query = text("SELECT COUNT(*) FROM cir_database WHERE embedding_3l IS NOT NULL")
    total_count = session.execute(count_query).scalar()
    logger.info(f"Total rows with embeddings: {total_count}")

    # Build query
    if sample_size and sample_size < total_count:
        logger.info(f"Sampling {sample_size} rows randomly")
        query = text(f"""
            SELECT id, {embedding_column}
            FROM cir_database
            WHERE {embedding_column} IS NOT NULL
            ORDER BY RANDOM()
            LIMIT :sample_size
        """)
        result = session.execute(query, {"sample_size": sample_size})
    else:
        logger.info("Loading all rows")
        query = text(f"""
            SELECT id, {embedding_column}
            FROM cir_database
            WHERE {embedding_column} IS NOT NULL
        """)
        result = session.execute(query)

    # Process results
    ids = []
    embeddings = []
    for row in result:
        ids.append(row[0])
        # pgvector returns as a list/array or string representation
        embedding_data = row[1]
        if embedding_data is None:
            logger.warning(f"Row {row[0]} has NULL embedding, skipping")
            ids.pop()  # Remove the id we just added
            continue
        if isinstance(embedding_data, str):
            # Parse string representation like "[0.1, 0.2, ...]"
            embedding_data = np.fromstring(embedding_data.strip("[]"), sep=",")
        embeddings.append(np.array(embedding_data))

    if len(embeddings) == 0:
        logger.error("No valid embeddings found!")
        return [], np.array([])

    embeddings = np.vstack(embeddings)  # Use vstack to ensure 2D array
    logger.info(f"Loaded {len(ids)} embeddings with shape {embeddings.shape}")

    return ids, embeddings


def reduce_dimensions(embeddings: np.ndarray, n_components: int = 50, random_state: int = 42):
    """
    Apply UMAP dimensionality reduction.

    Args:
        embeddings: High-dimensional embeddings (N x D)
        n_components: Target dimensionality
        random_state: For reproducibility

    Returns:
        Reduced embeddings (N x n_components), fitted UMAP model
    """
    logger.info(f"Reducing dimensions from {embeddings.shape[1]} to {n_components} with UMAP")

    reducer = umap.UMAP(
        n_components=n_components,
        metric="cosine",
        random_state=random_state,
        n_neighbors=15,
        min_dist=0.1,
        verbose=True,
    )

    reduced = reducer.fit_transform(embeddings)
    logger.info(f"Reduced embeddings shape: {reduced.shape}")

    return reduced, reducer


def cluster_embeddings(reduced_embeddings: np.ndarray, min_cluster_size: int = 50, min_samples: int = 10):
    """
    Apply HDBSCAN clustering.

    Args:
        reduced_embeddings: UMAP-reduced embeddings
        min_cluster_size: Minimum points to form a cluster
        min_samples: Core point threshold (higher = more conservative)

    Returns:
        Cluster labels (-1 for noise/outliers), fitted HDBSCAN model
    """
    logger.info(f"Clustering with HDBSCAN (min_cluster_size={min_cluster_size}, min_samples={min_samples})")

    clusterer = hdbscan.HDBSCAN(
        min_cluster_size=min_cluster_size,
        min_samples=min_samples,
        metric="euclidean",
        cluster_selection_method="eom",  # Excess of Mass - good for varying densities
        prediction_data=True,  # Enable soft clustering for new points
    )

    labels = clusterer.fit_predict(reduced_embeddings)

    n_clusters = len(set(labels)) - (1 if -1 in labels else 0)
    n_noise = list(labels).count(-1)

    logger.info(f"Found {n_clusters} clusters")
    logger.info(f"Noise points (outliers): {n_noise} ({100*n_noise/len(labels):.1f}%)")

    return labels, clusterer


def compute_cluster_centroids(reduced_embeddings: np.ndarray, labels: np.ndarray):
    """
    Compute centroid for each cluster.

    Args:
        reduced_embeddings: UMAP-reduced embeddings
        labels: Cluster labels from HDBSCAN

    Returns:
        Dictionary mapping cluster_id -> centroid (numpy array)
    """
    logger.info("Computing cluster centroids")

    centroids = {}
    unique_labels = set(labels)

    for label in unique_labels:
        if label == -1:
            continue  # Skip noise

        mask = labels == label
        cluster_points = reduced_embeddings[mask]
        centroid = np.mean(cluster_points, axis=0)
        centroids[label] = centroid

        # Compute average distance to centroid
        distances = np.linalg.norm(cluster_points - centroid, axis=1)
        avg_distance = np.mean(distances)
        logger.debug(f"Cluster {label}: {len(cluster_points)} points, avg_dist={avg_distance:.4f}")

    return centroids


def assign_remaining_points(
    session,
    clustered_ids: set,
    centroids: dict,
    reducer: umap.UMAP,
    embedding_column: str = "embedding_3l",
    batch_size: int = 10000,
):
    """
    Assign non-sampled points to nearest cluster centroid.

    Args:
        session: SQLAlchemy session
        clustered_ids: Set of IDs that were already clustered
        centroids: Dictionary of cluster_id -> centroid
        reducer: Fitted UMAP model for transforming new points
        embedding_column: Which embedding column to use
        batch_size: Process in batches to manage memory

    Returns:
        Dictionary mapping id -> cluster_id
    """
    logger.info("Assigning remaining points to nearest centroids")

    # Get IDs not yet clustered
    placeholders = ",".join([str(id) for id in clustered_ids])
    count_query = text(f"""
        SELECT COUNT(*)
        FROM cir_database
        WHERE {embedding_column} IS NOT NULL
        AND id NOT IN ({placeholders})
    """)
    remaining_count = session.execute(count_query).scalar()
    logger.info(f"Remaining points to assign: {remaining_count}")

    if remaining_count == 0:
        return {}

    # Convert centroids to array for efficient distance computation
    centroid_ids = sorted(centroids.keys())
    centroid_array = np.array([centroids[cid] for cid in centroid_ids])

    assignments = {}
    offset = 0

    while offset < remaining_count:
        query = text(f"""
            SELECT id, {embedding_column}
            FROM cir_database
            WHERE {embedding_column} IS NOT NULL
            AND id NOT IN ({placeholders})
            ORDER BY id
            LIMIT :batch_size OFFSET :offset
        """)
        result = session.execute(query, {"batch_size": batch_size, "offset": offset})

        batch_ids = []
        batch_embeddings = []
        for row in result:
            batch_ids.append(row[0])
            batch_embeddings.append(np.array(row[1]))

        if not batch_ids:
            break

        batch_embeddings = np.array(batch_embeddings)

        # Transform to UMAP space
        reduced = reducer.transform(batch_embeddings)

        # Find nearest centroid for each point
        for i, (id_, point) in enumerate(zip(batch_ids, reduced)):
            distances = np.linalg.norm(centroid_array - point, axis=1)
            nearest_idx = np.argmin(distances)
            assignments[id_] = centroid_ids[nearest_idx]

        offset += batch_size
        logger.info(f"Assigned {offset}/{remaining_count} remaining points")

    return assignments


def save_clusters_to_database(session, ids: list, labels: np.ndarray, centroids: dict, assignments: dict = None):
    """
    Save clustering results to database.

    Args:
        session: SQLAlchemy session
        ids: List of IDs that were directly clustered
        labels: Cluster labels for those IDs
        centroids: Cluster centroids
        assignments: Additional assignments for non-sampled points
    """
    logger.info("Saving clusters to database")

    # First, create the cluster records
    cluster_records = {}
    for cluster_id, centroid in centroids.items():
        # Count incidents in this cluster
        count = sum(1 for l in labels if l == cluster_id)
        if assignments:
            count += sum(1 for c in assignments.values() if c == cluster_id)

        # Only store centroid if it matches expected dimensions (50)
        # Otherwise skip - centroids are optional and only used for assigning new points
        centroid_to_store = None
        if len(centroid) == 50:
            centroid_to_store = centroid.tolist()
        else:
            logger.warning(f"Centroid has {len(centroid)} dims, expected 50. Skipping centroid storage.")

        cluster = IncidentCluster(
            cluster_label=f"Cluster {cluster_id}",  # Placeholder - will be updated by labeling script
            cluster_description=None,
            incident_count=count,
            centroid=centroid_to_store,
            created_at=datetime.now(),
        )
        session.add(cluster)
        session.flush()  # Get the auto-generated ID
        cluster_records[cluster_id] = cluster.id

    logger.info(f"Created {len(cluster_records)} cluster records")

    # Handle noise points - create a special "Uncategorized" cluster
    if -1 in set(labels):
        noise_count = sum(1 for l in labels if l == -1)
        noise_cluster = IncidentCluster(
            cluster_label="Uncategorized",
            cluster_description="Points that did not fit into any cluster (outliers/noise)",
            incident_count=noise_count,
            centroid=None,
            created_at=datetime.now(),
        )
        session.add(noise_cluster)
        session.flush()
        cluster_records[-1] = noise_cluster.id

    # Update incidents with cluster assignments
    logger.info("Updating incident cluster assignments")

    # Batch update for directly clustered points
    for i, (id_, label) in enumerate(zip(ids, labels)):
        db_cluster_id = cluster_records.get(label)
        if db_cluster_id:
            session.execute(
                text("UPDATE cir_database SET cluster_id = :cluster_id WHERE id = :id"),
                {"cluster_id": db_cluster_id, "id": id_},
            )

        if (i + 1) % 10000 == 0:
            logger.info(f"Updated {i + 1}/{len(ids)} directly clustered incidents")
            session.commit()

    # Batch update for assigned points
    if assignments:
        for i, (id_, label) in enumerate(assignments.items()):
            db_cluster_id = cluster_records.get(label)
            if db_cluster_id:
                session.execute(
                    text("UPDATE cir_database SET cluster_id = :cluster_id WHERE id = :id"),
                    {"cluster_id": db_cluster_id, "id": id_},
                )

            if (i + 1) % 10000 == 0:
                logger.info(f"Updated {i + 1}/{len(assignments)} assigned incidents")
                session.commit()

    session.commit()
    logger.info("Clustering results saved to database")


def main():
    parser = argparse.ArgumentParser(description="Cluster incident embeddings")
    # Clustering parameters
    parser.add_argument("--sample-size", type=int, default=None, help="Sample size for initial clustering")
    parser.add_argument("--min-cluster-size", type=int, default=50, help="Minimum cluster size for HDBSCAN")
    parser.add_argument("--min-samples", type=int, default=10, help="Min samples for HDBSCAN core points")
    parser.add_argument("--n-components", type=int, default=50, help="UMAP target dimensions")
    parser.add_argument("--embedding-column", type=str, default="embedding_3l", help="Embedding column to use")
    parser.add_argument("--dry-run", action="store_true", help="Run without saving to database")
    # Database connection parameters (for Azure)
    parser.add_argument("--host", type=str, help="Postgres host")
    parser.add_argument("--username", type=str, help="Postgres username")
    parser.add_argument("--password", type=str, help="Postgres password")
    parser.add_argument("--database", type=str, help="Postgres database")
    parser.add_argument("--sslmode", type=str, help="Postgres sslmode")
    parser.add_argument("--tenant-id", type=str, help="Azure tenant ID", default=None)

    args = parser.parse_args()

    logger.info("Starting clustering pipeline")
    logger.info(f"Parameters: {vars(args)}")

    # Connect to database
    database_url = get_database_url(args)
    engine = create_engine(database_url)
    Session = sessionmaker(bind=engine)
    session = Session()

    try:
        # Ensure the cluster table exists
        if not args.dry_run:
            Base.metadata.create_all(engine)
            # Clear existing clusters
            session.execute(text("DELETE FROM incident_clusters"))
            session.execute(text("UPDATE cir_database SET cluster_id = NULL"))
            session.commit()
            logger.info("Cleared existing cluster data")

        # Step 1: Load embeddings
        ids, embeddings = load_embeddings(session, args.sample_size, args.embedding_column)

        if len(ids) == 0:
            logger.error("No embeddings found in database")
            return

        # Validate embeddings shape
        if embeddings.ndim != 2:
            logger.error(f"Embeddings have wrong dimensions: {embeddings.shape}. Expected 2D array.")
            return

        logger.info(f"Embeddings matrix: {embeddings.shape[0]} rows x {embeddings.shape[1]} dimensions")

        # Check if we have enough data for UMAP
        # n_components must be significantly less than n_samples
        max_components = max(2, embeddings.shape[0] // 2)  # At most half the samples
        if args.n_components >= max_components:
            logger.warning(
                f"Only {embeddings.shape[0]} samples, reducing n_components from {args.n_components} "
                f"to {max_components}"
            )
            args.n_components = max_components

        # Step 2: UMAP dimensionality reduction
        reduced, reducer = reduce_dimensions(embeddings, n_components=args.n_components)

        # Step 3: HDBSCAN clustering
        labels, clusterer = cluster_embeddings(reduced, args.min_cluster_size, args.min_samples)

        # Step 4: Compute centroids
        centroids = compute_cluster_centroids(reduced, labels)

        # Step 5: Assign remaining points (if we sampled)
        assignments = {}
        if args.sample_size:
            clustered_ids = set(ids)
            assignments = assign_remaining_points(session, clustered_ids, centroids, reducer, args.embedding_column)

        # Step 6: Save to database
        if not args.dry_run:
            save_clusters_to_database(session, ids, labels, centroids, assignments)
        else:
            logger.info("Dry run - not saving to database")

        # Print summary
        unique_labels = set(labels) - {-1}
        logger.info("\n=== Clustering Summary ===")
        logger.info(f"Total incidents processed: {len(ids) + len(assignments)}")
        logger.info(f"Number of clusters: {len(unique_labels)}")
        logger.info(f"Noise/outlier points: {sum(1 for l in labels if l == -1)}")

        for cluster_id in sorted(unique_labels):
            count = sum(1 for l in labels if l == cluster_id)
            if assignments:
                count += sum(1 for c in assignments.values() if c == cluster_id)
            logger.info(f"  Cluster {cluster_id}: {count} incidents")

    except Exception as e:
        logger.error(f"Error during clustering: {e}")
        session.rollback()
        raise
    finally:
        session.close()

    logger.info("Clustering pipeline completed successfully")


if __name__ == "__main__":
    main()
