#!/usr/bin/env python3
"""
Script to load CSV data into lookup tables for the chatbot.
This script creates and populates the lookup tables from CSV files.
"""

import csv
import os
import sys
import asyncio
import argparse
import logging
from pathlib import Path
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from azure.identity import AzureDeveloperCliCredential
from dotenv import load_dotenv

# Add the current directory to the path so we can import our models
sys.path.insert(0, str(Path(__file__).parent))

from postgres_models import Base, DegreeOfOutage, DepartmentName, ITSMTool, ITSMToolCIRToEDR, Service

logger = logging.getLogger("ragapp")

# Load environment variables from .env file
load_dotenv()

async def get_azure_token(host, tenant_id=None):
    """Get Azure token for PostgreSQL authentication"""
    if host.endswith(".database.azure.com"):
        try:
            if tenant_id:
                credential = AzureDeveloperCliCredential(tenant_id=tenant_id, process_timeout=60)
            else:
                credential = AzureDeveloperCliCredential(process_timeout=60)
            
            token = credential.get_token("https://ossrdbms-aad.database.windows.net/.default")
            return token.token
        except Exception as e:
            logger.error(f"Failed to get Azure token: {e}")
            raise
    return None

def get_database_url(host=None, username=None, password=None, database=None, sslmode="prefer"):
    """Get database URL from arguments or environment variables"""
    if host and username and password and database:
        # Use provided arguments
        db_url = f"postgresql+psycopg://{username}:{password}@{host}:5432/{database}"
        if sslmode == "require":
            db_url += "?sslmode=require"
        return db_url
    else:
        # Use environment variables for local development
        db_host = os.getenv("POSTGRES_HOST", "localhost")
        db_port = os.getenv("POSTGRES_PORT", "5432")
        db_name = os.getenv("POSTGRES_DATABASE", os.getenv("POSTGRES_DB", "cir_rag"))
        db_user = os.getenv("POSTGRES_USERNAME", os.getenv("POSTGRES_USER", "postgres"))
        db_password = os.getenv("POSTGRES_PASSWORD", "password")
        sslmode_env = os.getenv("POSTGRES_SSL", "disable")

        db_url = f"postgresql+psycopg://{db_user}:{db_password}@{db_host}:{db_port}/{db_name}"
        if sslmode_env != "disable":
            db_url += f"?sslmode={sslmode_env}"
        return db_url

def create_tables(engine):
    """Create all lookup tables"""
    print("Creating lookup tables...")
    Base.metadata.create_all(engine)
    print("Lookup tables created successfully!")

def load_degree_of_outage(session, csv_path):
    """Load degree of outage data"""
    print(f"Loading degree of outage data from {csv_path}")
    
    with open(csv_path, 'r', encoding='utf-8-sig') as file:
        reader = csv.DictReader(file)
        for row in reader:
            english_name = row.get('Degree of Outage', '').strip()
            if english_name:
                existing = session.query(DegreeOfOutage).filter_by(english_name=english_name).first()
                if not existing:
                    record = DegreeOfOutage(
                        english_name=english_name,
                        french_name=row.get('Panne complète', '').strip() or None
                    )
                    session.add(record)
    
    session.commit()
    print("Degree of outage data loaded!")

def load_department_name(session, csv_path):
    """Load department name data"""
    print(f"Loading department name data from {csv_path}")
    
    with open(csv_path, 'r', encoding='utf-8-sig') as file:
        reader = csv.DictReader(file)
        rows_processed = 0
        rows_added = 0
        
        for row in reader:
            rows_processed += 1
            en_deptname = row.get('EN_DEPTNAME', '').strip()
            if en_deptname and en_deptname != '--- Clients ---':  # Skip empty rows and section headers
                # Check if record already exists
                existing = session.query(DepartmentName).filter_by(en_deptname=en_deptname).first()
                if not existing:
                    record = DepartmentName(
                        en_deptname=en_deptname,
                        en_deptac=row.get('EN_DEPTAC', '').strip() or None,
                        en_deptac_search=row.get('EN_DEPTAC_SEARCH', '').strip() or None,
                        fr_deptname=row.get('FR_DEPTNAME', '').strip() or None,
                        fr_deptac=row.get('FR_DEPTAC', '').strip() or None,
                        fr_deptac_search=row.get('FR_DEPTAC_SEARCH', '').strip() or None
                    )
                    session.add(record)
                    rows_added += 1
        
        print(f"Processed {rows_processed} rows, added {rows_added} new records")
    
    session.commit()
    print("Department name data loaded!")

def load_itsm_tool(session, csv_path):
    """Load ITSM tool data"""
    print(f"Loading ITSM tool data from {csv_path}")
    
    with open(csv_path, 'r', encoding='utf-8-sig') as file:
        reader = csv.DictReader(file)
        for row in reader:
            english_name = row.get('ITSM Tool', '').strip()
            if english_name:
                existing = session.query(ITSMTool).filter_by(english_name=english_name).first()
                if not existing:
                    record = ITSMTool(
                        english_name=english_name,
                        french_name=row.get('ARC/ASFC Remedy 9', '').strip() or None
                    )
                    session.add(record)
    
    session.commit()
    print("ITSM tool data loaded!")

def load_itsm_tool_cir_to_edr(session, csv_path):
    """Load ITSM tool CIR to EDR mapping data"""
    print(f"Loading ITSM tool CIR to EDR data from {csv_path}")
    
    with open(csv_path, 'r', encoding='utf-8-sig') as file:
        reader = csv.DictReader(file)
        for row in reader:
            itsm_tool_name = row.get('ITSM Tool - CIR-to-EDR', '').strip()
            edr_code = row.get('REM9', '').strip()
            if itsm_tool_name and edr_code:
                existing = session.query(ITSMToolCIRToEDR).filter_by(
                    itsm_tool_name=itsm_tool_name, 
                    edr_code=edr_code
                ).first()
                if not existing:
                    record = ITSMToolCIRToEDR(itsm_tool_name=itsm_tool_name, edr_code=edr_code)
                    session.add(record)
    
    session.commit()
    print("ITSM tool CIR to EDR data loaded!")

def load_service(session, csv_path):
    """Load service data"""
    print(f"Loading service data from {csv_path}")
    
    with open(csv_path, 'r', encoding='utf-8-sig') as file:
        reader = csv.DictReader(file)
        rows_processed = 0
        rows_added = 0
        
        for row in reader:
            rows_processed += 1
            en_service = row.get('EN_Service', '').strip()
            if en_service and en_service != 'Not SSC Service':  # Skip empty rows and non-SSC services
                # Check if record already exists
                existing = session.query(Service).filter_by(english_name=en_service).first()
                if not existing:
                    record = Service(
                        english_name=en_service,
                        french_name=row.get('FR_Service', '').strip() or None
                    )
                    session.add(record)
                    rows_added += 1
        
        print(f"Processed {rows_processed} rows, added {rows_added} new records")
    
    session.commit()
    print("Service data loaded!")

async def main_async():
    """Async main function to set up lookup tables"""
    parser = argparse.ArgumentParser(description="Set up lookup tables")
    parser.add_argument("--host", type=str, help="Postgres host")
    parser.add_argument("--username", type=str, help="Postgres username")
    parser.add_argument("--password", type=str, help="Postgres password")
    parser.add_argument("--database", type=str, help="Postgres database")
    parser.add_argument("--sslmode", type=str, help="Postgres sslmode", default="prefer")
    parser.add_argument("--tenant-id", type=str, help="Azure tenant ID", default=None)
    
    args = parser.parse_args()
    
    print("Setting up lookup tables...")
    
    # Get Azure token if needed
    password = args.password
    if args.host and args.host.endswith(".database.azure.com"):
        print("Using Azure authentication...")
        password = await get_azure_token(args.host, args.tenant_id)
    
    # Get database URL from arguments or environment variables
    db_url = get_database_url(
        host=args.host,
        username=args.username, 
        password=password,
        database=args.database,
        sslmode=args.sslmode
    )
    
    print(f"Connecting to database: {db_url.replace(db_url.split('@')[0].split('//')[1], '***')}")
    
    # Create sync engine and session
    engine = create_engine(db_url)
    Session = sessionmaker(bind=engine)
    session = Session()
    
    try:
        # Create tables
        create_tables(engine)
        
        # Get the directory where this script is located
        script_dir = Path(__file__).parent
        
        # Load data from CSV files
        csv_files = {
            'degree_of_outage.csv': load_degree_of_outage,
            'dept_name.csv': load_department_name,
            'itsm_tool.csv': load_itsm_tool,
            'itsm_tool_cir_to_edr.csv': load_itsm_tool_cir_to_edr,
            'service.csv': load_service
        }
        
        for csv_file, load_func in csv_files.items():
            csv_path = script_dir / csv_file
            if csv_path.exists():
                load_func(session, csv_path)
            else:
                print(f"Warning: {csv_file} not found at {csv_path}")
        
        print("\nLookup tables setup completed successfully!")
        
        # Print summary
        print("\nSummary:")
        print(f"Degree of Outage records: {session.query(DegreeOfOutage).count()}")
        print(f"Department Name records: {session.query(DepartmentName).count()}")
        print(f"ITSM Tool records: {session.query(ITSMTool).count()}")
        print(f"ITSM Tool CIR to EDR records: {session.query(ITSMToolCIRToEDR).count()}")
        print(f"Service records: {session.query(Service).count()}")
        
    except Exception as e:
        print(f"Error setting up lookup tables: {e}")
        session.rollback()
        raise
    finally:
        session.close()
        engine.dispose()

def main():
    """Synchronous wrapper for async main function"""
    asyncio.run(main_async())

if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    logger.setLevel(logging.INFO)
    main()
