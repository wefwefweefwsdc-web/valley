"""Staff side of a mock sitting: launch, close, the queue and its actions (mock-test-prompt.md
R15, R19, R20, R30).

Launch and close are for admins. The queue is for admins and the teacher who owns the
paper; anyone else is told the paper doesn't exist.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.core.deps import AdminUser, TeacherOrAdmin, is_admin
from app.models import Test, User
from app.schemas.mock_queue import (
    BulkApproveRequest,
    BulkApproveResponse,
    CloseResponse,
    ExtendRequest,
    LaunchRequest,
    LaunchResponse,
    QueueResponse,
    QueueRow,
    QueueTab,
    RefuseRequest,
)
from app.services import mock_queue
from app.services.mock_gate import MOCK_DRAFT

router = APIRouter(prefix="/tests", tags=["Mock queue"])


def _not_found() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Test not found")


async def _paper(db: AsyncSession, test_id: int, user: User, *, lock: str | None) -> Test:
    """The mock, locked as asked ("update", "share" or None), if this user may run it."""
    if lock is None:
        test = (
            await db.execute(
                select(Test)
                .where(Test.id == test_id)
                .options(selectinload(Test.modules))
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
    else:
        test = await mock_queue.lock_paper(db, test_id, share=lock == "share")
    if test is None or not test.is_mock:
        raise _not_found()
    if not is_admin(user) and test.owner_id != user.id:
        raise _not_found()
    return test


@router.post("/{test_id}/launch", response_model=LaunchResponse)
async def launch_mock(
    test_id: int,
    data: LaunchRequest,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> LaunchResponse:
    """R15: open the paper to students. On an open paper, change the call link."""
    test = await _paper(db, test_id, admin, lock="update")
    notes = await mock_queue.launch(db, test, data.meeting_url, admin)
    await db.commit()
    return LaunchResponse(
        mock_status=test.mock_status or MOCK_DRAFT,
        launched_at=mock_queue.utc_or_none(test.launched_at),
        meeting_url=test.meeting_url,
        mock_code=test.mock_code,
        notes=notes,
    )


@router.post("/{test_id}/close", response_model=CloseResponse)
async def close_mock(
    test_id: int,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> CloseResponse:
    """R20: close the paper for good. Everyone still writing is handed in and scored on
    what they finished; everyone not started is marked expired."""
    test = await _paper(db, test_id, admin, lock="update")
    result = await mock_queue.close(db, test, admin)
    await db.commit()
    return CloseResponse(
        mock_status=test.mock_status or MOCK_DRAFT,
        closed_at=mock_queue.utc_or_none(test.closed_at),
        handed_in=result.handed_in,
        expired=result.expired,
    )


@router.get("/{test_id}/queue", response_model=QueueResponse)
async def get_queue(
    test_id: int,
    user: TeacherOrAdmin,
    db: Annotated[AsyncSession, Depends(get_db)],
    tab: Annotated[QueueTab, Query()] = "all",
    q: Annotated[str | None, Query(max_length=50)] = None,
) -> QueueResponse:
    """R19: the paper's entries. The counts cover the whole paper; a search overrides
    the tab."""
    test = await _paper(db, test_id, user, lock=None)
    await mock_queue.settle_paper(db, test)
    # Walking the clocks writes: it is durable before staff see it, and the sittings'
    # locks are let go before the list is built
    await db.commit()
    return await mock_queue.queue(db, test, tab, q)


# Before the /entries/{entry_id}/... routes, so "approve" is never read as an id
@router.post("/{test_id}/entries/approve", response_model=BulkApproveResponse)
async def approve_entries(
    test_id: int,
    data: BulkApproveRequest,
    user: TeacherOrAdmin,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> BulkApproveResponse:
    """Let in several waiting students at once. Any other entry is skipped."""
    test = await _paper(db, test_id, user, lock="share")
    approved, skipped = await mock_queue.bulk_approve(db, test, data.entry_ids, user)
    await db.commit()
    return BulkApproveResponse(approved=approved, skipped=skipped)


@router.post("/{test_id}/entries/{entry_id}/approve", response_model=QueueRow)
async def approve_entry(
    test_id: int,
    entry_id: int,
    user: TeacherOrAdmin,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> QueueRow:
    test = await _paper(db, test_id, user, lock="share")
    entry = await mock_queue.entry_of_test(db, test.id, entry_id)
    await mock_queue.approve(db, test, entry, user)
    await db.commit()
    return await mock_queue.queue_row(db, test, entry)


@router.post("/{test_id}/entries/{entry_id}/refuse", response_model=QueueRow)
async def refuse_entry(
    test_id: int,
    entry_id: int,
    data: RefuseRequest,
    user: TeacherOrAdmin,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> QueueRow:
    """Turn a student away. The reason, if any, is shown to them."""
    test = await _paper(db, test_id, user, lock="share")
    entry = await mock_queue.entry_of_test(db, test.id, entry_id)
    await mock_queue.refuse(db, test, entry, data.reason, user)
    await db.commit()
    return await mock_queue.queue_row(db, test, entry)


@router.post("/{test_id}/entries/{entry_id}/reopen", response_model=QueueRow)
async def reopen_entry(
    test_id: int,
    entry_id: int,
    user: TeacherOrAdmin,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> QueueRow:
    """Put a refused student back in the waiting queue."""
    test = await _paper(db, test_id, user, lock="share")
    entry = await mock_queue.entry_of_test(db, test.id, entry_id)
    await mock_queue.reopen(db, test, entry, user)
    await db.commit()
    return await mock_queue.queue_row(db, test, entry)


@router.post("/{test_id}/entries/{entry_id}/extend", response_model=QueueRow)
async def extend_entry(
    test_id: int,
    entry_id: int,
    data: ExtendRequest,
    user: TeacherOrAdmin,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> QueueRow:
    """Extra time for one student, before or during their sitting."""
    test = await _paper(db, test_id, user, lock="share")
    entry = await mock_queue.entry_of_test(db, test.id, entry_id)
    await mock_queue.extend(db, test, entry, data.minutes, data.reason, user)
    await db.commit()
    return await mock_queue.queue_row(db, test, entry)
