import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from app.core.config import settings
from app.core.database import Base, clean_db_url, get_ssl_connect_args

# Import all models to ensure they're registered with Base.metadata
# NOTE: OCR models are imported separately to avoid enum conflicts during migration
from app.models import (  # noqa: F401
    Achievement,
    Assignment,
    AssignmentSubmission,
    AttemptAnswer,
    Class,
    ClassStudent,
    Content,
    ContentCategory,
    ContentProgress,
    DomainProgress,
    Leaderboard,
    ModuleResult,
    Notification,
    Organization,
    OrganizationMember,
    Passage,
    PlatformAnalytics,
    Question,
    RefreshToken,
    ScoreHistory,
    StudentAnalytics,
    StudentAssignment,
    StudyPlan,
    StudyPlanTask,
    StudySession,
    Subscription,
    Test,
    TestAttempt,
    TestModule,
    User,
    UserAchievement,
)

# OCR models (ExtractedQuestion, OCRJob, OCRJobPage) are NOT imported here
# to avoid auto-creating enum types before the migration runs.
# They are created in the 001_add_ocr_tables migration.

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def get_url() -> str:
    return settings.database_url


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = get_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Run migrations in 'online' mode with async engine."""
    url = get_url()
    connect_args, strip_params = get_ssl_connect_args(url)
    url = clean_db_url(url, strip_params)

    configuration = config.get_section(config.config_ini_section) or {}
    configuration["sqlalchemy.url"] = url

    connectable = async_engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        connect_args=connect_args,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
