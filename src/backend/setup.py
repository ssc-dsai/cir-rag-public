from setuptools import setup, find_packages

setup(
    name="fastapi_app",
    version="1.0.0",
    description="Create a RAG application with FastAPI and PostgreSQL",
    packages=find_packages(exclude=['static', 'static.*']),
    install_requires=[
        "fastapi>=0.111.0,<1.0.0",
        "uvicorn>=0.30.1,<1.0.0",
        "python-dotenv>=1.0.1,<2.0.0",
        "environs>=11.0.0,<15.0.0",
        "azure-identity>=1.16.1,<2.0.0",
        "aiohttp>=3.9.5,<4.0.0",
        "asyncpg>=0.29.0,<1.0.0",
        "SQLAlchemy[asyncio]>=2.0.30,<3.0.0",
        "pgvector>=0.3.0,<0.4.0",
        "openai>=1.34.0,<2.0.0",
        "azure-monitor-opentelemetry>=1.6.0,<2.0.0",
        "opentelemetry-instrumentation-sqlalchemy",
        "opentelemetry-instrumentation-aiohttp-client",
        "opentelemetry-instrumentation-openai",
        "openai-agents",
        "click>=8.0.0,<=8.1.8",
        "rapidfuzz>=3.0.0",
        "sqlparse>=0.5.0",
        "psycopg[binary]>=3.1.0",
        # Clustering dependencies (for scripts)
        "hdbscan>=0.8.33",
        "umap-learn>=0.5.5",
        "scikit-learn>=1.3.0",
    ],
    python_requires=">=3.9",
)
