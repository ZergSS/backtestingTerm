"""Async migrations against the same settings as FastAPI."""
import asyncio
from alembic import context
from sqlalchemy.ext.asyncio import create_async_engine
from app.config import Settings
from app.strategies.store import metadata
from app.market_data.archive import metadata as archive_metadata
import app.market_data.archive_jobs  # register archive job tables
import app.market_data.archive_quality  # register versioned calendar table
import app.market_data.datasets  # register immutable selections


def migrate(connection):
    context.configure(connection=connection,target_metadata=[metadata, archive_metadata])
    with context.begin_transaction():
        context.run_migrations()


async def online():
    engine=create_async_engine(Settings().database_url)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(migrate)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    context.configure(url=Settings().database_url,target_metadata=[metadata, archive_metadata],
                      literal_binds=True,dialect_opts={"paramstyle":"named"})
    with context.begin_transaction():
        context.run_migrations()
else:
    asyncio.run(online())
