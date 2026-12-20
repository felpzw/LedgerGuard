from __future__ import annotations

import hmac

from fastapi import APIRouter, Header, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict

from app.adapters.postgres_repo import PostgresPaymentRepository
from app.config import Settings
from app.domain.models import VendorRecord
from app.rag.ingestion import PolicyIngestor
from app.rag.schemas import PolicyClauseInput

router = APIRouter(prefix="/v1/admin", tags=["admin"])


class VendorUpsertResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: str = "upserted"
    vendor_id: str


class PolicyIngestResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: str = "ingested"
    count: int


def _require_admin_key(settings: Settings, provided: str | None) -> None:
    if not provided or not hmac.compare_digest(settings.admin_api_key, provided):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-Admin-Api-Key header",
        )


@router.post("/vendors", response_model=VendorUpsertResponse, status_code=status.HTTP_200_OK)
async def upsert_vendor_admin(
    vendor: VendorRecord,
    request: Request,
    x_admin_api_key: str | None = Header(default=None),
) -> VendorUpsertResponse:
    settings: Settings = request.app.state.settings
    _require_admin_key(settings, x_admin_api_key)

    repo: PostgresPaymentRepository | None = getattr(request.app.state, "payment_repo", None)
    if repo is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payment repository not configured",
        )
    await repo.upsert_vendor(vendor)
    return VendorUpsertResponse(vendor_id=vendor.vendor_id)


@router.post("/policies", response_model=PolicyIngestResponse, status_code=status.HTTP_200_OK)
async def ingest_policies_admin(
    clauses: list[PolicyClauseInput],
    request: Request,
    x_admin_api_key: str | None = Header(default=None),
) -> PolicyIngestResponse:
    settings: Settings = request.app.state.settings
    _require_admin_key(settings, x_admin_api_key)

    ingestor: PolicyIngestor | None = getattr(request.app.state, "policy_ingestor", None)
    if ingestor is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Policy ingestor not configured",
        )
    count = await ingestor.upsert_many(clauses)
    return PolicyIngestResponse(count=count)
