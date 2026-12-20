from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.adapters.postgres_queue import PostgresTaskQueue
from app.adapters.postgres_repo import PostgresPaymentRepository
from app.api.routes_bot import router as bot_router
from app.api.routes_health import HealthCheckPort
from app.api.routes_health import router as health_router
from app.api.routes_webhooks import router as webhooks_router
from app.config import Settings, get_settings
from app.domain.ports import PaymentRepositoryPort, TaskQueuePort


class PostgresReadinessChecker(HealthCheckPort):
    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    async def check_ready(self) -> tuple[bool, str]:
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute("SELECT 1, extname FROM pg_extension WHERE extname = 'vector'")
            row = await cur.fetchone()
            if row is None:
                return False, "pgvector extension not installed"
        return True, "postgres+pgvector ready"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    manage_pool: bool = getattr(app.state, "manage_pool", False)
    pool: AsyncConnectionPool | None = getattr(app.state, "db_pool", None)
    if manage_pool and pool is not None:
        await pool.open()
    try:
        yield
    finally:
        if manage_pool and pool is not None:
            await pool.close()


def create_app(
    settings: Settings | None = None,
    *,
    db_pool: AsyncConnectionPool | None = None,
    readiness_checker: HealthCheckPort | None = None,
    payment_repo: PaymentRepositoryPort | None = None,
    task_queue: TaskQueuePort | None = None,
) -> FastAPI:
    resolved_settings = settings or get_settings()
    app = FastAPI(
        title=resolved_settings.app_name,
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.settings = resolved_settings
    manage_pool = db_pool is None and resolved_settings.app_env != "test"
    resolved_pool = (
        AsyncConnectionPool(
            conninfo=resolved_settings.database_url,
            min_size=resolved_settings.db_pool_min_size,
            max_size=resolved_settings.db_pool_max_size,
            open=False,
            kwargs={"autocommit": True, "row_factory": dict_row},
        )
        if manage_pool
        else db_pool
    )
    app.state.db_pool = resolved_pool
    app.state.manage_pool = manage_pool
    if readiness_checker is not None:
        app.state.readiness_checker = readiness_checker
    elif resolved_pool is not None:
        app.state.readiness_checker = PostgresReadinessChecker(resolved_pool)
    else:
        app.state.readiness_checker = None

    if payment_repo is not None:
        app.state.payment_repo = payment_repo
    elif resolved_pool is not None:
        app.state.payment_repo = PostgresPaymentRepository(resolved_pool)
    else:
        app.state.payment_repo = None

    if task_queue is not None:
        app.state.task_queue = task_queue
    elif resolved_pool is not None:
        app.state.task_queue = PostgresTaskQueue(resolved_pool)
    else:
        app.state.task_queue = None

    app.include_router(health_router)
    app.include_router(webhooks_router)
    app.include_router(bot_router)
    return app


app = create_app()
