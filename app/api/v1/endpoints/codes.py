from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.codes import normalise_code
from app.core.database import get_db
from app.core.deps import ActiveUser
from app.services.codes import resolve_code

router = APIRouter(prefix="/codes", tags=["Codes"])

CODE_NOT_FOUND = "No open mock test or poll uses this code."


class ResolveCodeRequest(BaseModel):
    code: str = Field(max_length=32)


class ResolveCodeResponse(BaseModel):
    kind: Literal["mock", "poll"]
    id: int


@router.post("/resolve", response_model=ResolveCodeResponse)
async def resolve(
    data: ResolveCodeRequest,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ResolveCodeResponse:
    """What a code typed into "Have a code?" opens: a mock test or a poll."""
    found = await resolve_code(db, normalise_code(data.code))
    if found is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=CODE_NOT_FOUND)
    kind, target = found
    return ResolveCodeResponse(kind=kind, id=target.id)
