#!/usr/bin/env python3
"""
Azure Blob Storage SAS7BDAT Ingestion Script

This script:
1. Downloads SAS7BDAT.zip files from Azure Blob Storage
2. Processes and transforms the data according to configuration
3. Performs incremental updates to PostgreSQL (only new/changed rows)
4. Generates embeddings for new/updated rows
5. Extracts entities from new/updated rows
6. Updates clusters if significant data changes

Usage:
    # Using environment variables
    python scripts/ingest_azure_tables.py --config config/azure_tables_config.yaml

    # With specific Azure credentials
    python scripts/ingest_azure_tables.py --config config/azure_tables_config.yaml \\
        --storage-account myaccount --container mycontainer

    # Dry run (no database writes)
    python scripts/ingest_azure_tables.py --config config/azure_tables_config.yaml --dry-run

Environment Variables:
    AZURE_STORAGE_ACCOUNT: Azure storage account name
    AZURE_STORAGE_CONTAINER: Container name
    POSTGRES_HOST, POSTGRES_DATABASE, POSTGRES_USERNAME, etc.
"""

import argparse
import asyncio
import hashlib
import io
import json
import logging
import os
import sys
import zipfile
from datetime import datetime
from pathlib import Path
from urllib.parse import quote_plus

import numpy as np
import pandas as pd
import yaml
import azure.identity
from azure.identity import DefaultAzureCredential, AzureDeveloperCliCredential
from azure.storage.blob import BlobServiceClient
from dotenv import load_dotenv
from openai import AsyncAzureOpenAI, AsyncOpenAI
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

# Add backend to path
sys.path.insert(0, str(Path(__file__).parent.parent / "src" / "backend"))

from fastapi_app.postgres_models import Incident

# Ensure logs directory exists BEFORE configuring file handler
os.makedirs("logs", exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler("logs/azure_ingestion.log")],
)
logger = logging.getLogger(__name__)


class AzureBlobIngester:
    """Handles ingestion of SAS7BDAT tables from Azure Blob Storage."""

    def __init__(self, config: dict, args):
        """Initialize the ingester with configuration."""
        self.config = config
        self.args = args
        self.blob_client = None
        self.db_engine = None
        self.openai_client = None
        self.openai_model = None
        self.stats = {
            "rows_processed": 0,
            "rows_inserted": 0,
            "rows_updated": 0,
            "rows_skipped": 0,
            "embeddings_generated": 0,
            "entities_extracted": 0,
        }

    def initialize_azure_blob(self):
        """Initialize Azure Blob Storage client."""
        storage_account = self.args.storage_account or os.getenv("AZURE_STORAGE_ACCOUNT")
        container = self.args.container or os.getenv("AZURE_STORAGE_CONTAINER")

        if not storage_account or not container:
            raise ValueError("Storage account and container must be provided via args or environment variables")

        account_url = f"https://{storage_account}.blob.core.windows.net"

        # Check for API key first, then fall back to Azure credential
        storage_key = os.getenv("AZURE_STORAGE_KEY")

        if storage_key:
            # Use API key authentication
            logger.info("Using API key authentication for Azure Blob Storage")
            self.blob_client = BlobServiceClient(account_url=account_url, credential=storage_key)
        else:
            # Use DefaultAzureCredential (managed identity, Azure CLI, etc.)
            logger.info("Using DefaultAzureCredential for Azure Blob Storage")
            credential = DefaultAzureCredential()
            self.blob_client = BlobServiceClient(account_url=account_url, credential=credential)

        self.container_client = self.blob_client.get_container_client(container)

        logger.info(f"Connected to Azure Blob Storage: {storage_account}/{container}")

    def initialize_database(self):
        """Initialize PostgreSQL database connection."""
        load_dotenv()

        if self.args.host:
            host = self.args.host
            database = self.args.database
            username = self.args.username
            sslmode = self.args.sslmode or "require"

            # Azure PostgreSQL authentication
            if host.endswith(".database.azure.com"):
                from azure.identity import AzureDeveloperCliCredential

                logger.info("Authenticating to Azure PostgreSQL via Azure AD...")

                # Use tenant_id if provided (same pattern as postgres_engine.py)
                tenant_id = getattr(self.args, 'tenant_id', None)
                if tenant_id:
                    logger.info(f"Using tenant ID: {tenant_id}")
                    azure_credential = AzureDeveloperCliCredential(
                        tenant_id=tenant_id, process_timeout=60
                    )
                else:
                    azure_credential = AzureDeveloperCliCredential(process_timeout=60)

                def get_password_from_credential():
                    token = azure_credential.get_token(
                        "https://ossrdbms-aad.database.windows.net/.default"
                    )
                    return token.token

                # Get initial token
                password = get_password_from_credential()
                logger.info(f"Token obtained, length: {len(password)}")

                # Build connection URL (password will be updated via event listener)
                url = f"postgresql+psycopg://{username}:{password}@{host}:{5432}/{database}"
                if sslmode:
                    url += f"?sslmode={sslmode}"

                self.db_engine = create_engine(url)

                # Add event listener to refresh token on each connection (handles token expiry)
                @event.listens_for(self.db_engine, "do_connect")
                def update_password_token(dialect, conn_rec, cargs, cparams):
                    logger.debug("Refreshing Azure AD token for connection")
                    cparams["password"] = get_password_from_credential()

                logger.info(f"Connected to Azure PostgreSQL: {host}/{database} (sslmode={sslmode})")
                return
            else:
                password = self.args.password or os.getenv("POSTGRES_PASSWORD")

            # URL-encode password to handle special characters
            encoded_password = quote_plus(password) if password else ""
            url = f"postgresql+psycopg://{username}:{encoded_password}@{host}/{database}?sslmode={sslmode}"
        else:
            # Use environment variables
            host = os.getenv("POSTGRES_HOST", "localhost")
            port = os.getenv("POSTGRES_PORT", "5432")
            database = os.getenv("POSTGRES_DATABASE")
            username = os.getenv("POSTGRES_USERNAME")
            password = os.getenv("POSTGRES_PASSWORD")
            # URL-encode password to handle special characters
            encoded_password = quote_plus(password) if password else ""
            url = f"postgresql+psycopg://{username}:{encoded_password}@{host}:{port}/{database}"

        self.db_engine = create_engine(url)
        logger.info(f"Connected to PostgreSQL: {host}/{database}")

    def initialize_openai(self):
        """Initialize OpenAI client for embeddings."""
        load_dotenv()

        # Use OPENAI_EMBED_HOST for embeddings (not OPENAI_CHAT_HOST)
        openai_host = os.getenv("OPENAI_EMBED_HOST", os.getenv("OPENAI_CHAT_HOST", "azure"))
        embedding_config = self.config.get("embedding", {})

        # Log all OpenAI-related environment variables for debugging
        logger.info("=== OpenAI Configuration ===")
        logger.info(f"OPENAI_EMBED_HOST: {os.getenv('OPENAI_EMBED_HOST', '(not set)')}")
        logger.info(f"OPENAI_CHAT_HOST: {os.getenv('OPENAI_CHAT_HOST', '(not set)')}")
        logger.info(f"Resolved host: {openai_host}")
        logger.info(f"AZURE_OPENAI_ENDPOINT: {os.getenv('AZURE_OPENAI_ENDPOINT', '(not set)')}")
        logger.info(f"AZURE_OPENAI_VERSION: {os.getenv('AZURE_OPENAI_VERSION', '(not set)')}")
        logger.info(f"AZURE_OPENAI_EMBED_DEPLOYMENT: {os.getenv('AZURE_OPENAI_EMBED_DEPLOYMENT', '(not set)')}")
        logger.info(f"AZURE_OPENAI_KEY: {'(set)' if os.getenv('AZURE_OPENAI_KEY') else '(not set)'}")
        logger.info("============================")

        if openai_host == "azure":
            azure_endpoint = os.getenv("AZURE_OPENAI_ENDPOINT")
            api_key = os.getenv("AZURE_OPENAI_KEY")
            api_version = os.getenv("AZURE_OPENAI_VERSION", "2024-03-01-preview")
            azure_deployment = os.getenv("AZURE_OPENAI_EMBED_DEPLOYMENT") or embedding_config.get(
                "model", "text-embedding-3-large"
            )

            if not azure_endpoint:
                raise ValueError("AZURE_OPENAI_ENDPOINT environment variable is required for Azure OpenAI")

            if not azure_endpoint.startswith("https://"):
                raise ValueError(f"AZURE_OPENAI_ENDPOINT must be a valid URL, got: {azure_endpoint}")

            # Use API key if available, otherwise use Azure AD credentials (same as main app)
            if api_key:
                logger.info("Setting up Azure OpenAI client for embeddings using API key")
                self.openai_client = AsyncAzureOpenAI(
                    api_version=api_version,
                    azure_endpoint=azure_endpoint,
                    azure_deployment=azure_deployment,
                    api_key=api_key,
                )
            else:
                # Use Azure AD credentials - try AzureDeveloperCliCredential first (for local dev)
                logger.info("Setting up Azure OpenAI client for embeddings using Azure AD credentials")
                try:
                    # Use tenant ID if provided
                    tenant_id = self.args.tenant_id if hasattr(self.args, 'tenant_id') else os.getenv("AZURE_TENANT_ID")
                    if tenant_id:
                        azure_credential = AzureDeveloperCliCredential(tenant_id=tenant_id, process_timeout=60)
                    else:
                        azure_credential = AzureDeveloperCliCredential(process_timeout=60)

                    token_provider = azure.identity.get_bearer_token_provider(
                        azure_credential, "https://cognitiveservices.azure.com/.default"
                    )
                    self.openai_client = AsyncAzureOpenAI(
                        api_version=api_version,
                        azure_endpoint=azure_endpoint,
                        azure_deployment=azure_deployment,
                        azure_ad_token_provider=token_provider,
                    )
                except Exception as e:
                    logger.error(f"Failed to set up Azure AD credentials: {e}")
                    raise ValueError(
                        "Azure OpenAI requires either AZURE_OPENAI_KEY or valid Azure AD credentials. "
                        "Make sure you're logged in with 'azd auth login' or 'az login'."
                    )

            self.openai_model = azure_deployment
            logger.info(f"Using Azure OpenAI endpoint: {azure_endpoint}")
            logger.info(f"Using deployment: {azure_deployment}")
        else:
            self.openai_client = AsyncOpenAI(api_key=os.getenv("OPENAICOM_KEY"))
            self.openai_model = embedding_config.get("model", "text-embedding-3-large")

        logger.info(f"Initialized OpenAI client with model/deployment: {self.openai_model}")

    def _read_sas_with_fallback(self, file_obj) -> pd.DataFrame:
        """Read SAS file with encoding fallback."""
        # Try different encodings - SAS files often use Latin-1 or Windows-1252
        encodings = ["utf-8", "latin-1", "cp1252", "iso-8859-1"]

        for encoding in encodings:
            try:
                file_obj.seek(0)  # Reset file position for retry
                df = pd.read_sas(file_obj, format="sas7bdat", encoding=encoding)
                logger.info(f"Successfully read SAS file with encoding: {encoding}")
                return df
            except UnicodeDecodeError:
                logger.warning(f"Encoding {encoding} failed, trying next...")
                continue

        # Last resort: read without encoding specification (let pandas guess)
        file_obj.seek(0)
        logger.warning("All encodings failed, attempting read without encoding spec")
        return pd.read_sas(file_obj, format="sas7bdat")

    def download_and_extract_blob(self, blob_name: str) -> pd.DataFrame:
        """Download and extract SAS7BDAT file from blob storage."""
        logger.info(f"Downloading blob: {blob_name}")

        blob_client = self.container_client.get_blob_client(blob_name)
        blob_data = blob_client.download_blob().readall()

        # Check if zipped
        if blob_name.endswith(".zip"):
            logger.info(f"Extracting zip file: {blob_name}")
            with zipfile.ZipFile(io.BytesIO(blob_data)) as zf:
                sas_files = [f for f in zf.namelist() if f.endswith(".sas7bdat")]
                if not sas_files:
                    raise ValueError(f"No .sas7bdat file found in {blob_name}")

                logger.info(f"Found SAS file: {sas_files[0]}")
                with zf.open(sas_files[0]) as sas_file:
                    # Read into BytesIO for seek support
                    sas_bytes = io.BytesIO(sas_file.read())
                    df = self._read_sas_with_fallback(sas_bytes)
        else:
            # Direct SAS7BDAT file
            df = self._read_sas_with_fallback(io.BytesIO(blob_data))

        logger.info(f"Loaded table: {df.shape[0]} rows, {df.shape[1]} columns")
        return df

    def transform_table(self, df: pd.DataFrame, table_config: dict) -> pd.DataFrame:
        """Transform DataFrame according to table configuration."""
        logger.info(f"Transforming table: {table_config['name']}")

        # Apply column mapping
        column_mapping = table_config.get("column_mapping", {})
        if column_mapping:
            # Reverse mapping: sas_col -> db_col
            reverse_mapping = {v: k for k, v in column_mapping.items()}
            df = df.rename(columns=reverse_mapping)

        # Apply transformations
        transformations = table_config.get("transformations", {})

        # Date parsing
        date_formats = transformations.get("date_formats", {})
        for col, fmt in date_formats.items():
            if col in df.columns:
                df[col] = pd.to_datetime(df[col], format=fmt, errors="coerce")

        # Value mappings
        value_mappings = transformations.get("value_mappings", {})
        for col, mapping in value_mappings.items():
            if col in df.columns:
                df[col] = df[col].map(mapping).fillna(df[col])

        # Apply filters
        filters = table_config.get("filters", {})
        original_count = len(df)

        # Exclude specific customers
        exclude_customers = filters.get("exclude_customers", [])
        if exclude_customers and "affected_customers" in df.columns:
            df = df[~df["affected_customers"].isin(exclude_customers)]
            excluded_count = original_count - len(df)
            if excluded_count > 0:
                logger.info(f"Filtered out {excluded_count} rows for excluded customers: {exclude_customers}")

        # Include only specific customers (if specified)
        include_customers = filters.get("include_customers", [])
        if include_customers and "affected_customers" in df.columns:
            before_count = len(df)
            df = df[df["affected_customers"].isin(include_customers)]
            included_count = before_count - len(df)
            if included_count > 0:
                logger.info(f"Filtered to include only {include_customers}, removed {included_count} rows")

        logger.info(f"Transformed table: {df.shape}")
        return df

    def create_embedding_text(self, row: pd.Series, table_config: dict) -> str:
        """Create text for embedding from row data."""
        embedding_columns = table_config.get("embedding_columns", [])

        parts = []
        for col_config in embedding_columns:
            col_name = col_config["name"]
            label = col_config.get("label", col_name)

            if col_name in row.index and pd.notna(row[col_name]):
                value = str(row[col_name])
                parts.append(f"{label}: {value}")

        return "\n".join(parts)

    def compute_row_hash(self, row: pd.Series, key_columns: list[str]) -> str:
        """Compute hash of row content for change detection."""
        # Include all non-null values except embeddings and metadata
        exclude_cols = ["embedding_3l", "embedding_nomic", "extracted_entities", "cluster_id", "text_search", "id"]
        content_cols = [col for col in row.index if col not in exclude_cols and pd.notna(row[col])]

        # Sort columns for consistent hashing
        content_cols.sort()

        # Normalize values for consistent hashing across different types
        def normalize_value(val):
            # Normalize datetime/timestamp to ISO format string
            if isinstance(val, (datetime, pd.Timestamp)):
                return val.strftime("%Y-%m-%d %H:%M:%S")
            # Normalize numpy types
            if isinstance(val, (np.integer, np.floating)):
                return str(val.item())
            # Normalize floats to fixed precision
            if isinstance(val, float):
                return f"{val:.6f}"
            return str(val)

        # Create hash from concatenated normalized values
        content = "|".join(normalize_value(row[col]) for col in content_cols)
        return hashlib.md5(content.encode()).hexdigest()

    async def generate_embedding(self, text: str) -> list[float]:
        """Generate embedding for text using OpenAI."""
        embedding_config = self.config.get("embedding", {})
        dimensions = embedding_config.get("dimensions", 3072)

        try:
            response = await self.openai_client.embeddings.create(
                model=self.openai_model, input=text, dimensions=dimensions
            )
            return response.data[0].embedding
        except Exception as e:
            logger.error(f"Error generating embedding: {e}")
            return None

    async def extract_entities(self, client, model: str, row_data: dict) -> dict:
        """Extract entities from incident data using LLM."""
        # Create text for entity extraction
        text_parts = []
        for field in ["incident_impact_description", "cause", "resolution", "follow_up_comments"]:
            if field in row_data and row_data[field]:
                text_parts.append(str(row_data[field]))

        text = " ".join(text_parts)

        if not text.strip():
            return {"sites": [], "systems": [], "technologies": [], "keywords": []}

        prompt = f"""Extract structured entities from this incident report:

{text}

Return a JSON object with these categories:
- sites: Physical locations, data centers, offices
- systems: Applications, services, platforms
- technologies: Tools, frameworks, protocols, hardware
- keywords: Important technical terms, error codes

Format: {{"sites": [...], "systems": [...], "technologies": [...], "keywords": [...]}}
"""

        try:
            response = await client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.1,
                response_format={"type": "json_object"},
            )

            entities = json.loads(response.choices[0].message.content)
            return entities
        except Exception as e:
            logger.error(f"Error extracting entities: {e}")
            return {"sites": [], "systems": [], "technologies": [], "keywords": []}

    async def process_incremental_updates(self, df: pd.DataFrame, table_config: dict):
        """Process incremental updates to the database."""
        logger.info(f"Processing incremental updates for {len(df)} rows")

        Session = sessionmaker(bind=self.db_engine)
        session = Session()

        # Get entity extraction client if needed
        entity_client = None
        entity_model = None
        if self.config.get("processing", {}).get("auto_extract_entities", False):
            openai_host = os.getenv("OPENAI_CHAT_HOST", "azure")
            if openai_host == "azure":
                entity_client = AsyncAzureOpenAI(
                    api_version=os.getenv("AZURE_OPENAI_VERSION", "2024-03-01-preview"),
                    azure_endpoint=os.getenv("AZURE_OPENAI_ENDPOINT"),
                    api_key=os.getenv("AZURE_OPENAI_KEY"),
                )
                entity_model = "gpt-4o-mini"
            else:
                entity_client = AsyncOpenAI(api_key=os.getenv("OPENAICOM_KEY"))
                entity_model = "gpt-4o-mini"

        try:
            # Sync the PostgreSQL sequence with the max existing ID to prevent duplicate key errors
            # This is necessary when data was loaded outside of the normal auto-increment flow
            from sqlalchemy import text
            result = session.execute(text("SELECT MAX(id) FROM cir_database")).scalar()
            if result is not None:
                # Set the sequence to start after the current max ID
                session.execute(text(f"SELECT setval('cir_database_id_seq', {result}, true)"))
                session.commit()
                logger.info(f"Synced ID sequence to start after {result}")

            # Determine unique identifier column (use 'incident' field)
            id_column = "incident"

            # Apply row limit if specified (useful for testing/dry-run)
            if self.args.limit:
                df = df.head(self.args.limit)
                logger.info(f"Limited to {self.args.limit} rows for processing")

            # Get valid column names once for efficiency
            valid_columns = set(Incident.__table__.columns.keys())

            for idx, row in df.iterrows():
                self.stats["rows_processed"] += 1

                if self.stats["rows_processed"] % 100 == 0:
                    logger.info(f"Processed {self.stats['rows_processed']} rows...")

                # Check if row exists (use proper pandas indexing, not deprecated .get())
                incident_id = row[id_column] if id_column in row.index else None
                if pd.isna(incident_id):
                    logger.warning(f"Row {idx} missing incident ID, skipping")
                    self.stats["rows_skipped"] += 1
                    continue

                existing = session.execute(select(Incident).where(Incident.incident == str(incident_id))).first()

                # Build row data dict (don't modify pandas row directly)
                row_data = {k: v for k, v in row.items() if pd.notna(v)}

                if existing:
                    # Row already exists - skip entirely to avoid unnecessary embedding API calls
                    # This ensures we never regenerate embeddings for existing incidents
                    self.stats["rows_skipped"] += 1
                    continue
                else:
                    # Insert new row
                    logger.info(f"Inserting new incident: {incident_id}")

                    # Generate embedding if configured (skip in dry-run to save API costs)
                    if not self.args.dry_run and self.config.get("processing", {}).get("generate_embeddings", True):
                        embedding_text = self.create_embedding_text(row, table_config)
                        row_data['text_search']=embedding_text
                        embedding = await self.generate_embedding(embedding_text)
                        if embedding:
                            row_data["embedding_3l"] = np.array(embedding)
                            self.stats["embeddings_generated"] += 1
                            if self.stats["embeddings_generated"] < 10:
                                logger.info(f"Embedding text: {embedding_text}")
                                logger.info(f"Embedding dimension: {np.array(embedding).shape}")

                    # Extract entities if configured (skip in dry-run to save API costs)
                    should_extract = self.config.get("processing", {}).get("auto_extract_entities", False)
                    if not self.args.dry_run and entity_client and should_extract:
                        entities = await self.extract_entities(entity_client, entity_model, row_data)
                        row_data["extracted_entities"] = json.dumps(entities)
                        self.stats["entities_extracted"] += 1

                    # Create new incident (exclude 'id' - let database auto-generate it)
                    if not self.args.dry_run:
                        incident_data = {k: v for k, v in row_data.items() if k in valid_columns and k != 'id'}
                        new_incident = Incident(**incident_data)
                        session.add(new_incident)

                    self.stats["rows_inserted"] += 1

                # Commit in batches
                batch_size = self.config.get("processing", {}).get("db_batch_size", 1000)
                if self.stats["rows_processed"] % batch_size == 0 and not self.args.dry_run:
                    session.commit()
                    logger.info(f"Committed batch of {batch_size} rows")

            # Final commit
            if not self.args.dry_run:
                session.commit()
                logger.info("Final commit completed")

        except Exception as e:
            logger.error(f"Error during incremental updates: {e}")
            session.rollback()
            raise
        finally:
            session.close()

    async def run(self):
        """Run the complete ingestion pipeline."""
        logger.info("=" * 80)
        logger.info("Azure Blob Storage SAS7BDAT Ingestion Pipeline")
        logger.info("=" * 80)

        # Initialize connections
        self.initialize_azure_blob()

        if not self.args.skip_db:
            self.initialize_database()

            if self.config.get("processing", {}).get("generate_embeddings", True) and not self.args.dry_run:
                self.initialize_openai()
        else:
            logger.info("Skipping database connection (--skip-db mode)")

        # Process each table
        tables_config = self.config.get("tables", [])
        enabled_tables = [t for t in tables_config if t.get("enabled", True)]

        logger.info(f"Processing {len(enabled_tables)} enabled tables")

        for table_config in enabled_tables:
            logger.info(f"\n{'='*80}")
            logger.info(f"Processing table: {table_config['name']}")
            logger.info(f"{'='*80}")

            try:
                # Download and extract
                blob_name = table_config["blob_name"]
                if table_config.get("is_zipped", False) and not blob_name.endswith(".zip"):
                    blob_name += ".zip"

                df = self.download_and_extract_blob(blob_name)

                # Transform
                df = self.transform_table(df, table_config)

                # Apply row limit for preview
                if self.args.limit:
                    df = df.head(self.args.limit)
                    logger.info(f"Limited to {self.args.limit} rows")

                if self.args.skip_db:
                    # Just show data preview, no database operations
                    logger.info(f"\n--- DATA PREVIEW ({len(df)} rows) ---")
                    logger.info(f"Columns: {list(df.columns)}")
                    logger.info("\nFirst few rows:")
                    for idx, row in df.head(3).iterrows():
                        incident_id = row.get("incident", "N/A")
                        customer = row.get("affected_customers", "N/A")
                        logger.info(f"  [{idx}] Incident: {incident_id}, Customer: {customer}")
                    logger.info(f"\nData types:\n{df.dtypes.to_string()}")
                    self.stats["rows_processed"] = len(df)
                else:
                    # Process incremental updates
                    await self.process_incremental_updates(df, table_config)

                logger.info(f"Completed processing: {table_config['name']}")

            except Exception as e:
                logger.error(f"Error processing table {table_config['name']}: {e}")
                if self.args.fail_fast:
                    raise

        # Print statistics
        logger.info(f"\n{'='*80}")
        logger.info("INGESTION STATISTICS")
        logger.info(f"{'='*80}")
        logger.info(f"Rows processed: {self.stats['rows_processed']}")
        logger.info(f"Rows inserted: {self.stats['rows_inserted']}")
        logger.info(f"Rows updated: {self.stats['rows_updated']}")
        logger.info(f"Rows skipped: {self.stats['rows_skipped']}")
        logger.info(f"Embeddings generated: {self.stats['embeddings_generated']}")
        logger.info(f"Entities extracted: {self.stats['entities_extracted']}")
        logger.info(f"{'='*80}")

        # Trigger clustering if configured
        if self.config.get("processing", {}).get("auto_cluster", False) and self.stats["rows_inserted"] > 0:
            logger.info("\nTriggering cluster update...")
            # TODO: Call clustering script

        logger.info("\nIngestion pipeline completed successfully!")


def main():
    parser = argparse.ArgumentParser(description="Ingest SAS7BDAT tables from Azure Blob Storage")
    parser.add_argument("--config", required=True, help="Path to YAML configuration file")
    parser.add_argument("--storage-account", help="Azure storage account name")
    parser.add_argument("--container", help="Azure container name")
    parser.add_argument("--host", help="PostgreSQL host")
    parser.add_argument("--database", help="PostgreSQL database")
    parser.add_argument("--username", help="PostgreSQL username")
    parser.add_argument("--password", help="PostgreSQL password")
    parser.add_argument("--sslmode", help="PostgreSQL SSL mode")
    parser.add_argument("--tenant-id", help="Azure tenant ID for AD authentication")
    parser.add_argument("--dry-run", action="store_true", help="Run without making database changes")
    parser.add_argument("--skip-db", action="store_true", help="Skip database (test blob parsing only)")
    parser.add_argument("--limit", type=int, help="Limit number of rows to process (useful for testing)")
    parser.add_argument("--fail-fast", action="store_true", help="Stop on first error")

    args = parser.parse_args()

    # Load configuration
    with open(args.config) as f:
        config = yaml.safe_load(f)

    # Create and run ingester
    ingester = AzureBlobIngester(config, args)

    asyncio.run(ingester.run())


if __name__ == "__main__":
    load_dotenv()
    main()
