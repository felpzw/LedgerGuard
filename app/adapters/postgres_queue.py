from __future__ import annotations

from datetime import datetime
from typing import Literal, cast
from uuid import UUID

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from app.domain.ports import AsyncJobRecord


def _row_to_job(row: dict[str, object]) -> AsyncJobRecord:
    raw_payload = row["payload"]
    payload: dict[str, object] = (
        dict(cast(dict[str, object], raw_payload)) if isinstance(raw_payload, dict) else {}
    )
    return AsyncJobRecord(
        id=cast(UUID, row["id"]),
        job_type=cast(Literal["PROCESS_CHARGE", "RESUME_HITL"], row["job_type"]),
        payload=payload,
        status=cast(Literal["PENDING", "PROCESSING", "DONE", "DEAD_LETTER"], row["status"]),
        attempts=int(cast(int, row["attempts"])),
        max_attempts=int(cast(int, row["max_attempts"])),
        available_at=cast(datetime, row["available_at"]),
        last_error=str(row["last_error"]) if row["last_error"] is not None else None,
    )


class PostgresTaskQueue:
    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    async def enqueue(
        self,
        *,
        job_type: Literal["PROCESS_CHARGE", "RESUME_HITL"],
        payload: dict[str, object],
        max_attempts: int = 5,
    ) -> UUID:
        async with (
            self._pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                """
                INSERT INTO async_jobs (job_type, payload, max_attempts)
                VALUES (%s, %s, %s)
                RETURNING id
                """,
                (job_type, Jsonb(payload), max_attempts),
            )
            row = await cur.fetchone()
            if row is None:
                raise RuntimeError("Failed to enqueue job")
            return cast(UUID, row["id"])

    async def dequeue_batch(self, *, limit: int = 10) -> list[AsyncJobRecord]:
        async with (
            self._pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                """
                WITH next_jobs AS (
                    SELECT id
                    FROM async_jobs
                    WHERE status = 'PENDING'
                      AND available_at <= NOW()
                    ORDER BY created_at ASC, id ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT %s
                )
                UPDATE async_jobs AS j
                SET status = 'PROCESSING',
                    attempts = j.attempts + 1,
                    locked_at = NOW(),
                    updated_at = NOW()
                FROM next_jobs
                WHERE j.id = next_jobs.id
                RETURNING j.*
                """,
                (limit,),
            )
            rows = await cur.fetchall()
            return [_row_to_job(row) for row in rows]

    async def ack(self, job_id: UUID) -> None:
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE async_jobs
                SET status = 'DONE',
                    locked_at = NULL,
                    updated_at = NOW()
                WHERE id = %s
                """,
                (job_id,),
            )

    async def nack(self, job_id: UUID, *, error: str) -> None:
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE async_jobs
                SET status = CASE
                        WHEN attempts >= max_attempts THEN 'DEAD_LETTER'
                        ELSE 'PENDING'
                    END,
                    available_at = CASE
                        WHEN attempts >= max_attempts THEN available_at
                        ELSE NOW() + make_interval(secs => LEAST(300, (1 << attempts)))
                    END,
                    locked_at = NULL,
                    last_error = %s,
                    updated_at = NOW()
                WHERE id = %s
                """,
                (error[:1000], job_id),
            )
