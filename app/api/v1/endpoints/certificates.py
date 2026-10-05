"""Public score-report certificate verification (the QR code on a report links here)."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.models import TestAttempt
from app.schemas.test import CertificateVerification
from app.services.certificate_ids import parse_certificate_id
from app.services.score_report_service import (
    certificate_verification,
    is_score_report_eligible,
)

router = APIRouter(prefix="/certificates", tags=["Certificates"])


@router.get("/{certificate_id}", response_model=CertificateVerification)
async def verify_certificate(
    certificate_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Confirm a certificate is genuine (no auth required).

    Malformed, forged, deleted and no-longer-eligible IDs all get the same 404.
    """
    attempt_id = parse_certificate_id(certificate_id)
    attempt = None
    if attempt_id is not None:
        attempt = await db.scalar(
            select(TestAttempt)
            .options(selectinload(TestAttempt.test), selectinload(TestAttempt.user))
            .where(TestAttempt.id == attempt_id)
        )

    if attempt is None or not is_score_report_eligible(attempt):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Certificate not found")

    return certificate_verification(attempt, attempt.user)
