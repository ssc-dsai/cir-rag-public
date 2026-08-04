import argparse
import asyncio
import json
import logging
import os

from dotenv import load_dotenv
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from fastapi_app.dependencies import common_parameters, get_azure_credential
from fastapi_app.embeddings import compute_text_embedding
from fastapi_app.openai_clients import create_openai_embed_client
from fastapi_app.postgres_engine import create_postgres_engine_from_env
from fastapi_app.postgres_models import Item, Incident

logger = logging.getLogger("ragapp")

BATCH_SIZE = 50


def _get_embedding_column():
    """Determine the embedding column from environment configuration."""
    OPENAI_EMBED_HOST = os.getenv("OPENAI_EMBED_HOST")
    if OPENAI_EMBED_HOST == "azure":
        return os.getenv("AZURE_OPENAI_EMBEDDING_COLUMN", "embedding_3l")
    elif OPENAI_EMBED_HOST == "ollama":
        return os.getenv("OLLAMA_EMBEDDING_COLUMN", "embedding_nomic")
    elif OPENAI_EMBED_HOST == "github":
        return os.getenv("GITHUB_EMBEDDING_COLUMN", "embedding_3l")
    else:
        return os.getenv("OPENAICOM_EMBEDDING_COLUMN", "embedding_3l")


async def recompute_incident_embeddings(batch_size=BATCH_SIZE):
    """Recompute embeddings for all Incident rows in batches."""
    azure_credential = await get_azure_credential()
    engine = await create_postgres_engine_from_env(azure_credential)
    openai_embed_client = await create_openai_embed_client(azure_credential)
    common_params = await common_parameters()

    embedding_column = _get_embedding_column()
    logger.info(f"Recomputing incident embeddings in column: {embedding_column}")
    logger.info(
        f"Model: {common_params.openai_embed_model}, "
        f"dimensions: {common_params.openai_embed_dimensions}"
    )

    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        # Get total count for progress reporting
        total = (await session.scalar(select(func.count(Incident.id)))) or 0
        logger.info(f"Total incidents to recompute: {total}")

        if total == 0:
            return

        offset = 0
        updated = 0

        while offset < total:
            rows = (
                await session.scalars(
                    select(Incident).order_by(Incident.id).offset(offset).limit(batch_size)
                )
            ).all()

            if not rows:
                break

            for row in rows:
                embedding = await compute_text_embedding(
                    row.to_str_for_embedding(),
                    openai_client=openai_embed_client,
                    embed_model=common_params.openai_embed_model,
                    embed_deployment=common_params.openai_embed_deployment,
                    embedding_dimensions=common_params.openai_embed_dimensions,
                )
                setattr(row, embedding_column, embedding)
                updated += 1

            await session.commit()
            logger.info(f"Batch committed: {updated}/{total} incidents ({100 * updated // total}%)")

            offset += batch_size

        logger.info(f"Recompute complete: {updated} incidents updated")

    await engine.dispose()


async def update_embeddings(in_seed_data=False):
    azure_credential = await get_azure_credential()
    engine = await create_postgres_engine_from_env(azure_credential)
    openai_embed_client = await create_openai_embed_client(azure_credential)
    common_params = await common_parameters()

    embedding_column = _get_embedding_column()
    logger.info(f"Updating embeddings in column: {embedding_column}")
    if in_seed_data:
        current_dir = os.path.dirname(os.path.realpath(__file__))
        rows = []
        with open(os.path.join(current_dir, "seed_data.json")) as f:
            seed_data_objects = json.load(f)
            for seed_data_object in seed_data_objects:
                # for each column in the JSON, store it in the same named attribute in the object
                attrs = {key: value for key, value in seed_data_object.items()}
                row = Item(**attrs)
                embedding = await compute_text_embedding(
                    row.to_str_for_embedding(),
                    openai_client=openai_embed_client,
                    embed_model=common_params.openai_embed_model,
                    embed_deployment=common_params.openai_embed_deployment,
                    embedding_dimensions=common_params.openai_embed_dimensions,
                )
                setattr(row, embedding_column, embedding)
                rows.append(row)
            # Write updated seed data to the file
            with open(os.path.join(current_dir, "seed_data.json"), "w") as f:
                json.dump([row.to_dict(include_embedding=True) for row in rows], f, indent=4)
        return

    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        async with session.begin():
            rows_to_update = (await session.scalars(select(Item))).all()

            for row_model in rows_to_update:
                setattr(
                    row_model,
                    embedding_column,
                    await compute_text_embedding(
                        row_model.to_str_for_embedding(),
                        openai_client=openai_embed_client,
                        embed_model=common_params.openai_embed_model,
                        embed_deployment=common_params.openai_embed_deployment,
                        embedding_dimensions=common_params.openai_embed_dimensions,
                    ),
                )
            await session.commit()


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    logger.setLevel(logging.INFO)
    load_dotenv(override=True)

    parser = argparse.ArgumentParser()
    parser.add_argument("--in_seed_data", action="store_true")
    parser.add_argument(
        "--recompute",
        action="store_true",
        help="Recompute embeddings for all incidents using current model/dimensions config",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=BATCH_SIZE,
        help=f"Batch size for recompute (default: {BATCH_SIZE})",
    )
    args = parser.parse_args()

    if args.recompute:
        asyncio.run(recompute_incident_embeddings(batch_size=args.batch_size))
    else:
        asyncio.run(update_embeddings(args.in_seed_data))
