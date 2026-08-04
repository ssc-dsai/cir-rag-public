"""
Database Schema Analyzer

Analyzes the cir_database table to generate comprehensive column annotations
for improving LLM query generation.

Usage:
    python scripts/analyze_schema.py

Output:
    - Prints analysis to console
    - Generates schema_annotations.md with detailed column info
"""

import os
import sys
from datetime import datetime

# Add the backend to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "backend"))

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session


def get_database_url() -> str:
    """Get database URL from environment or use default."""
    # Try to load from .env file
    env_path = os.path.join(os.path.dirname(__file__), "..", ".env")
    if os.path.exists(env_path):
        with open(env_path) as f:
            for line in f:
                if line.startswith("POSTGRES_"):
                    key, _, value = line.strip().partition("=")
                    os.environ.setdefault(key, value)

    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DATABASE", "postgres")
    username = os.environ.get("POSTGRES_USERNAME", "postgres")
    password = os.environ.get("POSTGRES_PASSWORD", "postgres")

    return f"postgresql+psycopg://{username}:{password}@{host}:{port}/{database}"


def analyze_column(session: Session, table: str, column: str, column_type: str) -> dict:
    """Analyze a single column and return statistics."""
    result = {
        "name": column,
        "type": column_type,
        "total_rows": 0,
        "null_count": 0,
        "null_percentage": 0,
        "distinct_count": 0,
        "sample_values": [],
        "value_distribution": {},
        "min_value": None,
        "max_value": None,
        "avg_length": None,
    }

    try:
        # Total rows
        total = session.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar()
        result["total_rows"] = total

        # Null count
        null_count = session.execute(
            text(f"SELECT COUNT(*) FROM {table} WHERE {column} IS NULL")
        ).scalar()
        result["null_count"] = null_count
        result["null_percentage"] = round((null_count / total * 100), 1) if total > 0 else 0

        # Distinct count
        distinct = session.execute(
            text(f"SELECT COUNT(DISTINCT {column}) FROM {table} WHERE {column} IS NOT NULL")
        ).scalar()
        result["distinct_count"] = distinct

        # For text columns with low cardinality, get value distribution
        if column_type in ("text", "character varying") and distinct and distinct <= 50:
            dist_query = text(f"""
                SELECT {column}, COUNT(*) as cnt
                FROM {table}
                WHERE {column} IS NOT NULL
                GROUP BY {column}
                ORDER BY cnt DESC
                LIMIT 20
            """)
            dist_rows = session.execute(dist_query).fetchall()
            result["value_distribution"] = {str(row[0]): row[1] for row in dist_rows}
            result["sample_values"] = list(result["value_distribution"].keys())[:10]

        # For text columns with high cardinality, just get samples
        elif column_type in ("text", "character varying"):
            sample_query = text(f"""
                SELECT DISTINCT {column}
                FROM {table}
                WHERE {column} IS NOT NULL
                LIMIT 10
            """)
            samples = session.execute(sample_query).fetchall()
            result["sample_values"] = [str(row[0])[:100] for row in samples]

            # Get average length
            avg_len = session.execute(
                text(f"SELECT AVG(LENGTH({column})) FROM {table} WHERE {column} IS NOT NULL")
            ).scalar()
            result["avg_length"] = round(avg_len, 1) if avg_len else None

        # For timestamp columns, get min/max
        elif "timestamp" in column_type.lower():
            min_val = session.execute(
                text(f"SELECT MIN({column}) FROM {table}")
            ).scalar()
            max_val = session.execute(
                text(f"SELECT MAX({column}) FROM {table}")
            ).scalar()
            result["min_value"] = str(min_val) if min_val else None
            result["max_value"] = str(max_val) if max_val else None

        # For numeric columns
        elif column_type in ("integer", "bigint", "numeric", "real", "double precision"):
            min_val = session.execute(
                text(f"SELECT MIN({column}) FROM {table} WHERE {column} IS NOT NULL")
            ).scalar()
            max_val = session.execute(
                text(f"SELECT MAX({column}) FROM {table} WHERE {column} IS NOT NULL")
            ).scalar()
            result["min_value"] = min_val
            result["max_value"] = max_val

    except Exception as e:
        result["error"] = str(e)

    return result


def get_table_columns(session: Session, table: str) -> list[tuple[str, str]]:
    """Get all columns and their types for a table."""
    query = text("""
        SELECT column_name, data_type
        FROM information_schema.columns
        WHERE table_name = :table
        ORDER BY ordinal_position
    """)
    rows = session.execute(query, {"table": table}).fetchall()
    return [(row[0], row[1]) for row in rows]


def generate_markdown_report(analyses: dict[str, list[dict]], output_path: str):
    """Generate a markdown report with schema annotations."""
    with open(output_path, "w") as f:
        f.write("# Database Schema Analysis\n\n")
        f.write(f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n")

        for table, columns in analyses.items():
            f.write(f"## Table: {table}\n\n")

            # Summary stats
            if columns:
                total_rows = columns[0].get("total_rows", 0)
                f.write(f"**Total Rows:** {total_rows:,}\n\n")

            f.write("### Column Details\n\n")

            for col in columns:
                name = col["name"]
                col_type = col["type"]

                # Skip embedding columns
                if "embedding" in name.lower() or name == "text_search":
                    f.write(f"#### {name}\n")
                    f.write(f"- **Type:** {col_type}\n")
                    f.write("- **Note:** Vector/search column - do not select in queries\n\n")
                    continue

                f.write(f"#### {name}\n")
                f.write(f"- **Type:** {col_type}\n")

                null_pct = col.get("null_percentage", 0)
                if null_pct > 0:
                    f.write(f"- **Null:** {null_pct}% ({col.get('null_count', 0):,} rows)\n")
                else:
                    f.write("- **Null:** None (all rows have values)\n")

                distinct = col.get("distinct_count", 0)
                f.write(f"- **Distinct Values:** {distinct:,}\n")

                # Value distribution for categorical columns
                if col.get("value_distribution"):
                    f.write("- **Value Distribution:**\n")
                    for val, count in list(col["value_distribution"].items())[:15]:
                        pct = round(count / col["total_rows"] * 100, 1) if col["total_rows"] > 0 else 0
                        display_val = val[:50] + "..." if len(val) > 50 else val
                        f.write(f"  - `{display_val}`: {count:,} ({pct}%)\n")
                    if len(col["value_distribution"]) > 15:
                        f.write(f"  - ... and {len(col['value_distribution']) - 15} more values\n")

                # Sample values for high-cardinality text columns
                elif col.get("sample_values"):
                    f.write("- **Sample Values:** ")
                    samples = [f"`{v[:40]}{'...' if len(v) > 40 else ''}`" for v in col["sample_values"][:5]]
                    f.write(", ".join(samples) + "\n")

                # Min/max for dates and numbers
                if col.get("min_value") is not None:
                    f.write(f"- **Range:** {col['min_value']} to {col['max_value']}\n")

                # Average length for text
                if col.get("avg_length"):
                    f.write(f"- **Avg Length:** {col['avg_length']} characters\n")

                f.write("\n")

            f.write("---\n\n")


def generate_prompt_snippet(analyses: dict[str, list[dict]], output_path: str):
    """Generate a snippet that can be added to query.txt prompt."""
    with open(output_path, "w") as f:
        f.write("# Enhanced Column Annotations (Auto-Generated)\n\n")
        f.write("Use this information to write more accurate SQL queries.\n\n")

        for table, columns in analyses.items():
            if table != "cir_database":
                continue  # Focus on main table

            f.write(f"## {table} Column Reference\n\n")

            # Group columns by category
            categories = {
                "identification": ["id", "incident"],
                "organization": ["branch", "directorate", "affected_customers", "service",
                               "enterprise_service", "critical_app", "itsm_tool"],
                "time": ["actual_start_time", "reported_start_time", "resolution_time"],
                "description": ["incident_impact_description", "cause", "resolution", "follow_up_comments"],
                "classification": ["priority", "rc", "cc", "problem", "related_to_change",
                                 "business_outage_duration"],
                "management": ["reported_by", "exec_mgmt_escalation", "smb_review", "detected_by_monitoring"],
            }

            col_dict = {c["name"]: c for c in columns}

            for category, col_names in categories.items():
                f.write(f"### {category.title()}\n\n")
                for name in col_names:
                    if name not in col_dict:
                        continue
                    col = col_dict[name]

                    f.write(f"**{name}** ({col['type']})")

                    # Add null info
                    null_pct = col.get("null_percentage", 0)
                    if null_pct > 50:
                        f.write(f"{null_pct}% NULL")
                    elif null_pct > 0:
                        f.write(f"{null_pct}% NULL")

                    f.write("\n")

                    # Value distribution
                    if col.get("value_distribution"):
                        values = list(col["value_distribution"].keys())
                        if len(values) <= 10:
                            f.write(f"  - Values: {', '.join(f'`{v}`' for v in values)}\n")
                        else:
                            f.write(f"  - Common values: {', '.join(f'`{v}`' for v in values[:10])}\n")
                            f.write(f"  - ({len(values)} distinct values total)\n")

                    # Date range
                    elif col.get("min_value") and "timestamp" in col["type"]:
                        f.write(f"  - Range: {col['min_value'][:10]} to {col['max_value'][:10]}\n")

                    # Sample values
                    elif col.get("sample_values") and col.get("distinct_count", 0) > 10:
                        samples = col["sample_values"][:5]
                        f.write(f"  - Examples: {', '.join(f'`{v[:30]}`' for v in samples)}\n")
                        f.write(f"  - ({col['distinct_count']} distinct values)\n")

                    f.write("\n")

                f.write("\n")


def main():
    print("🔍 Analyzing database schema...\n")

    db_url = get_database_url()
    print("Connecting to database...")

    engine = create_engine(db_url)

    analyses = {}

    with Session(engine) as session:
        # Analyze main table
        tables = ["cir_database", "department_name", "service", "itsm_tool"]

        for table in tables:
            print(f"\n📊 Analyzing table: {table}")
            columns = get_table_columns(session, table)

            if not columns:
                print(f"Table {table} not found or has no columns")
                continue

            print(f"Found {len(columns)} columns")

            table_analysis = []
            for col_name, col_type in columns:
                # Skip vector columns (they're huge)
                if "vector" in col_type.lower():
                    table_analysis.append({
                        "name": col_name,
                        "type": col_type,
                        "note": "Vector embedding - skip in queries"
                    })
                    continue

                print(f"  - Analyzing {col_name}...", end=" ", flush=True)
                analysis = analyze_column(session, table, col_name, col_type)
                table_analysis.append(analysis)
                print(f"✓ ({analysis.get('distinct_count', 0)} distinct)")

            analyses[table] = table_analysis

    # Generate reports
    output_dir = os.path.dirname(__file__)

    md_path = os.path.join(output_dir, "..", "schema_annotations.md")
    generate_markdown_report(analyses, md_path)
    print(f"\n✅ Full report saved to: {md_path}")

    snippet_path = os.path.join(output_dir, "..", "schema_prompt_snippet.md")
    generate_prompt_snippet(analyses, snippet_path)
    print(f"✅ Prompt snippet saved to: {snippet_path}")

    # Print summary
    print("\n" + "=" * 60)
    print("SUMMARY")
    print("=" * 60)

    for table, columns in analyses.items():
        print(f"\n{table}:")
        total = columns[0].get("total_rows", 0) if columns else 0
        print(f"  Total rows: {total:,}")
        print(f"  Columns: {len(columns)}")

        # Show columns with high null rates
        high_null = [c for c in columns if c.get("null_percentage", 0) > 50]
        if high_null:
            print(f"  ⚠️ High NULL columns: {', '.join(c['name'] for c in high_null)}")

        # Show categorical columns (good for filtering)
        categorical = [c for c in columns
                      if c.get("value_distribution") and len(c["value_distribution"]) <= 20]
        if categorical:
            print(f"  📋 Categorical columns: {', '.join(c['name'] for c in categorical)}")


if __name__ == "__main__":
    main()
