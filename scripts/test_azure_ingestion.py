#!/usr/bin/env python3
"""
Test script for Azure Blob Storage ingestion.
This helps you verify the configuration and data transformation before running the full pipeline.

Usage:
    python scripts/test_azure_ingestion.py --config config/azure_tables_config.yaml --sample 100
"""

import argparse
import io
import logging
import os
import sys
import zipfile

import pandas as pd
import yaml
from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient
from dotenv import load_dotenv

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


def test_azure_connection(storage_account, container):
    """Test Azure Blob Storage connection."""
    logger.info("Testing Azure Blob Storage connection...")

    account_url = f"https://{storage_account}.blob.core.windows.net"

    # Check for API key first, then fall back to Azure credential
    storage_key = os.getenv("AZURE_STORAGE_KEY")

    if storage_key:
        logger.info("Using API key authentication")
        blob_service_client = BlobServiceClient(account_url=account_url, credential=storage_key)
    else:
        logger.info("Using DefaultAzureCredential")
        credential = DefaultAzureCredential()
        blob_service_client = BlobServiceClient(account_url=account_url, credential=credential)

    container_client = blob_service_client.get_container_client(container)

    # List blobs
    blobs = list(container_client.list_blobs())
    logger.info(f"✓ Connected successfully. Found {len(blobs)} blobs in container")

    return container_client


def download_and_extract(container_client, blob_name):
    """Download and extract SAS7BDAT file."""
    logger.info(f"Downloading: {blob_name}")

    blob_client = container_client.get_blob_client(blob_name)

    if not blob_client.exists():
        raise ValueError(f"Blob does not exist: {blob_name}")

    # Get blob size
    props = blob_client.get_blob_properties()
    size_mb = props.size / (1024 * 1024)
    logger.info(f"Blob size: {size_mb:.2f} MB")

    # Download
    blob_data = blob_client.download_blob().readall()

    # Extract if zipped
    if blob_name.endswith(".zip"):
        logger.info("Extracting ZIP file...")
        with zipfile.ZipFile(io.BytesIO(blob_data)) as zf:
            sas_files = [f for f in zf.namelist() if f.endswith(".sas7bdat")]
            if not sas_files:
                raise ValueError("No .sas7bdat file found in ZIP")

            logger.info(f"Found SAS file: {sas_files[0]}")
            with zf.open(sas_files[0]) as sas_file:
                df = pd.read_sas(sas_file, format="sas7bdat", encoding="utf-8")
    else:
        df = pd.read_sas(io.BytesIO(blob_data), format="sas7bdat", encoding="utf-8")

    logger.info(f"✓ Loaded DataFrame: {df.shape[0]:,} rows × {df.shape[1]} columns")
    return df


def test_column_mapping(df, column_mapping):
    """Test column mapping."""
    logger.info("\nTesting column mapping...")

    # Reverse mapping (db_col -> sas_col)
    reverse_mapping = {v: k for k, v in column_mapping.items()}

    # Check which SAS columns exist
    missing_sas_cols = []
    for sas_col in reverse_mapping.keys():
        if sas_col not in df.columns:
            missing_sas_cols.append(sas_col)

    if missing_sas_cols:
        logger.warning(f"⚠ Missing {len(missing_sas_cols)} SAS columns:")
        for col in missing_sas_cols[:10]:  # Show first 10
            logger.warning(f"  - {col}")
    else:
        logger.info("✓ All SAS columns found in DataFrame")

    # Show sample mapping
    logger.info("\nSample column mapping:")
    for db_col, sas_col in list(column_mapping.items())[:5]:
        exists = "✓" if sas_col in df.columns else "✗"
        logger.info(f"  {exists} {db_col} ← {sas_col}")

    return reverse_mapping


def test_transformation(df, table_config):
    """Test data transformation."""
    logger.info("\nTesting data transformation...")

    column_mapping = table_config.get("column_mapping", {})
    reverse_mapping = {v: k for k, v in column_mapping.items()}

    # Rename columns
    df_transformed = df.rename(columns=reverse_mapping)

    logger.info("Columns after transformation:")
    logger.info(f"  Original: {list(df.columns)[:10]}")
    logger.info(f"  Transformed: {list(df_transformed.columns)[:10]}")

    # Check date columns
    transformations = table_config.get("transformations", {})
    date_formats = transformations.get("date_formats", {})

    if date_formats:
        logger.info(f"\nTesting date parsing for {len(date_formats)} columns:")
        for col, fmt in date_formats.items():
            if col in df_transformed.columns:
                try:
                    df_transformed[col] = pd.to_datetime(df_transformed[col], format=fmt, errors="coerce")
                    null_count = df_transformed[col].isna().sum()
                    logger.info(f"  ✓ {col}: Parsed successfully ({null_count:,} nulls)")
                except Exception as e:
                    logger.error(f"  ✗ {col}: Failed - {e}")

    return df_transformed


def test_embedding_text(df, table_config, num_samples=3):
    """Test embedding text generation."""
    logger.info(f"\nTesting embedding text generation ({num_samples} samples):")

    embedding_columns = table_config.get("embedding_columns", [])

    for idx in range(min(num_samples, len(df))):
        row = df.iloc[idx]
        parts = []

        for col_config in embedding_columns:
            col_name = col_config["name"]
            label = col_config.get("label", col_name)

            if col_name in row.index and pd.notna(row[col_name]):
                value = str(row[col_name])
                parts.append(f"{label}: {value}")

        embedding_text = "\n".join(parts)

        logger.info(f"\n--- Sample {idx + 1} ---")
        logger.info(embedding_text[:200] + "..." if len(embedding_text) > 200 else embedding_text)


def main():
    parser = argparse.ArgumentParser(description="Test Azure Blob Storage ingestion configuration")
    parser.add_argument("--config", required=True, help="Path to YAML configuration file")
    parser.add_argument("--storage-account", help="Azure storage account name (overrides config)")
    parser.add_argument("--container", help="Azure container name (overrides config)")
    parser.add_argument("--sample", type=int, default=100, help="Number of rows to sample (default: 100)")

    args = parser.parse_args()
    load_dotenv()

    # Load configuration
    logger.info(f"Loading configuration from: {args.config}")
    with open(args.config) as f:
        config = yaml.safe_load(f)

    # Get Azure settings
    storage_account = args.storage_account or config["azure"]["storage_account_name"] or os.getenv("AZURE_STORAGE_ACCOUNT")
    container = args.container or config["azure"]["container_name"] or os.getenv("AZURE_STORAGE_CONTAINER")

    if not storage_account or not container:
        logger.error("Storage account and container must be provided")
        sys.exit(1)

    # Test connection
    container_client = test_azure_connection(storage_account, container)

    # Process first enabled table
    tables = [t for t in config.get("tables", []) if t.get("enabled", True)]
    if not tables:
        logger.error("No enabled tables in configuration")
        sys.exit(1)

    table_config = tables[0]
    logger.info(f"\n{'='*80}")
    logger.info(f"Testing table: {table_config['name']}")
    logger.info(f"{'='*80}")

    # Download blob
    blob_name = table_config["blob_name"]
    if table_config.get("is_zipped", False) and not blob_name.endswith(".zip"):
        blob_name += ".zip"

    df = download_and_extract(container_client, blob_name)

    # Sample data if too large
    if len(df) > args.sample:
        logger.info(f"\nSampling {args.sample} rows from {len(df):,} total rows")
        df = df.sample(args.sample, random_state=42)

    # Test column mapping
    test_column_mapping(df, table_config["column_mapping"])

    # Test transformation
    df_transformed = test_transformation(df, table_config)

    # Show sample data
    logger.info(f"\n{'='*80}")
    logger.info("Sample transformed data:")
    logger.info(f"{'='*80}")
    logger.info(df_transformed.head())

    # Test embedding text
    test_embedding_text(df_transformed, table_config, num_samples=3)

    # Show statistics
    logger.info(f"\n{'='*80}")
    logger.info("Data Statistics:")
    logger.info(f"{'='*80}")
    logger.info(f"Total rows: {len(df_transformed):,}")
    logger.info(f"Total columns: {len(df_transformed.columns)}")
    logger.info(f"Memory usage: {df_transformed.memory_usage(deep=True).sum() / (1024**2):.2f} MB")

    # Check important columns
    important_cols = ["incident", "branch", "incident_impact_description", "impacted_cbas_designated_site"]
    logger.info("\nImportant columns:")
    for col in important_cols:
        if col in df_transformed.columns:
            null_count = df_transformed[col].isna().sum()
            null_pct = null_count / len(df_transformed) * 100
            unique_count = df_transformed[col].nunique()
            logger.info(f"  {col}: {null_count:,} nulls ({null_pct:.1f}%), {unique_count:,} unique values")

    logger.info(f"\n{'='*80}")
    logger.info("✓ Test completed successfully!")
    logger.info(f"{'='*80}")


if __name__ == "__main__":
    main()
