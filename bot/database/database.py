from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy import event, text

from bot.config import get_settings
from bot.database.models import Base


def normalize_database_url(url: str) -> str:
    """Normalize database URL for SQLAlchemy async engine compatibility (e.g. Render/Heroku postgresql)."""
    if not url:
        return "sqlite+aiosqlite:///./club_romance.db"
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql+asyncpg://", 1)
    if url.startswith("postgresql://") and not url.startswith("postgresql+asyncpg://"):
        return url.replace("postgresql://", "postgresql+asyncpg://", 1)
    if url.startswith("sqlite://") and not url.startswith("sqlite+aiosqlite://"):
        return url.replace("sqlite://", "sqlite+aiosqlite://", 1)
    return url


settings = get_settings()
db_url = normalize_database_url(settings.database_url)
engine = create_async_engine(db_url, echo=False, future=True)
AsyncSessionFactory = async_sessionmaker(engine, expire_on_commit=False)


@event.listens_for(engine.sync_engine, "connect")
def _enable_sqlite_foreign_keys(dbapi_connection, _) -> None:
    if "sqlite" in db_url:
        # Register Unicode-aware LOWER/UPPER so Cyrillic case-insensitive search works in SQLite
        dbapi_connection.create_function(
            "LOWER", 1, lambda val: val.lower() if isinstance(val, str) else val
        )
        dbapi_connection.create_function(
            "UPPER", 1, lambda val: val.upper() if isinstance(val, str) else val
        )
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


async def init_db() -> None:
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        if "sqlite" in db_url:
            columns = await connection.execute(text("PRAGMA table_info(updates)"))
            existing_columns = {row[1] for row in columns.fetchall()}
            migrations = {
                "source_name": "ALTER TABLE updates ADD COLUMN source_name VARCHAR(255)",
                "source_url": "ALTER TABLE updates ADD COLUMN source_url VARCHAR(500)",
                "game_version": "ALTER TABLE updates ADD COLUMN game_version VARCHAR(50)",
            }
            for column_name, statement in migrations.items():
                if column_name not in existing_columns:
                    await connection.execute(text(statement))

            table_migrations = {
                "stories": {
                    "guide_source_name": "ALTER TABLE stories ADD COLUMN guide_source_name VARCHAR(255)",
                    "guide_source_url": "ALTER TABLE stories ADD COLUMN guide_source_url VARCHAR(500)",
                },
                "episodes": {
                    "guide_source_name": "ALTER TABLE episodes ADD COLUMN guide_source_name VARCHAR(255)",
                    "guide_source_url": "ALTER TABLE episodes ADD COLUMN guide_source_url VARCHAR(500)",
                },
            }
            for table_name, table_columns in table_migrations.items():
                rows = await connection.execute(text(f"PRAGMA table_info({table_name})"))
                existing = {row[1] for row in rows.fetchall()}
                for column_name, statement in table_columns.items():
                    if column_name not in existing:
                        await connection.execute(text(statement))


async def get_session() -> AsyncIterator[AsyncSession]:
    async with AsyncSessionFactory() as session:
        yield session
