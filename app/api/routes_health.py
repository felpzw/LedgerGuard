from __future__ import annotations

from typing import Literal, Protocol

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

router = APIRouter(tags=["health"])


class HealthCheckPort(Protocol):
    async def check_ready(self) -> tuple[bool, str]: ...


class HealthResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["ok", "ready", "not_ready"]
    detail: str


@router.get("/healthz", response_model=HealthResponse, status_code=status.HTTP_200_OK)
async def healthz() -> HealthResponse:
    return HealthResponse(status="ok", detail="alive")


@router.get("/readyz", response_model=HealthResponse)
async def readyz(request: Request) -> JSONResponse:
    checker: HealthCheckPort | None = getattr(request.app.state, "readiness_checker", None)
    if checker is None:
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=HealthResponse(status="ready", detail="no database configured").model_dump(),
        )

    try:
        is_ready, detail = await checker.check_ready()
    except Exception as exc:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=HealthResponse(status="not_ready", detail=str(exc)).model_dump(),
        )

    if not is_ready:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=HealthResponse(status="not_ready", detail=detail).model_dump(),
        )

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=HealthResponse(status="ready", detail=detail).model_dump(),
    )
