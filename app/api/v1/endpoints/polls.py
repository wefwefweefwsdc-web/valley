from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.codes import normalise_code
from app.core.database import get_db
from app.core.deps import ActiveUser, AdminUser
from app.models import Poll, PollAnswer, PollAttempt, PollQuestion
from app.schemas.poll import (
    PollAttemptResponse,
    PollCreate,
    PollDetailResponse,
    PollListResponse,
    PollQuestionCreate,
    PollQuestionResponse,
    PollQuestionUpdate,
    PollResponse,
    PollResultsResponse,
    PollSubmitRequest,
    PollUpdate,
    QuestionResultView,
    StudentAnswerView,
    StudentResultView,
)
from app.services.codes import new_access_code

router = APIRouter(prefix="/polls", tags=["Polls"])

DB = Annotated[AsyncSession, Depends(get_db)]


async def _get_poll_or_404(poll_id: int, db: AsyncSession) -> Poll:
    result = await db.execute(
        select(Poll).where(Poll.id == poll_id).options(selectinload(Poll.questions))
    )
    poll = result.scalar_one_or_none()
    if not poll:
        raise HTTPException(status_code=404, detail="Poll not found")
    return poll


# ── Admin: CRUD ────────────────────────────────────────────────────────────────

@router.post("", response_model=PollDetailResponse, status_code=201)
async def create_poll(body: PollCreate, current_user: AdminUser, db: DB):
    poll = Poll(
        title=body.title,
        description=body.description,
        time_limit_minutes=body.time_limit_minutes,
        created_by_id=current_user.id,
        access_code=await new_access_code(db),
    )
    db.add(poll)
    await db.flush()

    for idx, q in enumerate(body.questions):
        db.add(PollQuestion(
            poll_id=poll.id,
            question_text=q.question_text,
            options=[o.model_dump() for o in q.options] if q.options else None,
            order_index=q.order_index if q.order_index else idx,
            correct_answer=q.correct_answer,
            explanation=q.explanation,
        ))

    await db.commit()
    await db.refresh(poll)
    result = await db.execute(
        select(Poll).where(Poll.id == poll.id).options(selectinload(Poll.questions))
    )
    return result.scalar_one()


@router.get("", response_model=PollListResponse)
async def list_polls(current_user: AdminUser, db: DB):
    result = await db.execute(select(Poll).order_by(Poll.created_at.desc()))
    polls = result.scalars().all()

    items = []
    for p in polls:
        q_count = (await db.execute(
            select(func.count()).where(PollQuestion.poll_id == p.id)
        )).scalar() or 0
        a_count = (await db.execute(
            select(func.count()).where(PollAttempt.poll_id == p.id).where(PollAttempt.is_completed == True)  # noqa: E712
        )).scalar() or 0
        r = PollResponse.model_validate(p)
        r.question_count = q_count
        r.attempt_count = a_count
        items.append(r)

    return PollListResponse(items=items, total=len(items))


@router.get("/results/all", response_model=PollListResponse)
async def list_polls_for_results(current_user: AdminUser, db: DB):
    """Alias for admin results overview – same as list."""
    return await list_polls(current_user, db)


@router.get("/{poll_id}", response_model=PollDetailResponse)
async def get_poll(poll_id: int, current_user: AdminUser, db: DB):
    return await _get_poll_or_404(poll_id, db)


@router.put("/{poll_id}", response_model=PollDetailResponse)
async def update_poll(poll_id: int, body: PollUpdate, current_user: AdminUser, db: DB):
    poll = await _get_poll_or_404(poll_id, db)
    for field, val in body.model_dump(exclude_none=True).items():
        setattr(poll, field, val)
    await db.commit()
    await db.refresh(poll)
    result = await db.execute(
        select(Poll).where(Poll.id == poll_id).options(selectinload(Poll.questions))
    )
    return result.scalar_one()


@router.delete("/{poll_id}", status_code=204)
async def delete_poll(poll_id: int, current_user: AdminUser, db: DB):
    poll = await _get_poll_or_404(poll_id, db)
    await db.delete(poll)
    await db.commit()


@router.post("/{poll_id}/regenerate-code", response_model=PollDetailResponse)
async def regenerate_code(poll_id: int, current_user: AdminUser, db: DB):
    poll = await _get_poll_or_404(poll_id, db)
    poll.access_code = await new_access_code(db)
    await db.commit()
    result = await db.execute(
        select(Poll).where(Poll.id == poll_id).options(selectinload(Poll.questions))
    )
    return result.scalar_one()


# ── Admin: Questions ───────────────────────────────────────────────────────────

@router.post("/{poll_id}/questions", response_model=PollQuestionResponse, status_code=201)
async def add_question(poll_id: int, body: PollQuestionCreate, current_user: AdminUser, db: DB):
    await _get_poll_or_404(poll_id, db)
    q = PollQuestion(
        poll_id=poll_id,
        question_text=body.question_text,
        options=[o.model_dump() for o in body.options] if body.options else None,
        order_index=body.order_index,
        correct_answer=body.correct_answer,
        explanation=body.explanation,
    )
    db.add(q)
    await db.commit()
    await db.refresh(q)
    return q


@router.put("/{poll_id}/questions/{question_id}", response_model=PollQuestionResponse)
async def update_question(
    poll_id: int, question_id: int, body: PollQuestionUpdate,
    current_user: AdminUser, db: DB
):
    result = await db.execute(
        select(PollQuestion).where(PollQuestion.id == question_id, PollQuestion.poll_id == poll_id)
    )
    q = result.scalar_one_or_none()
    if not q:
        raise HTTPException(status_code=404, detail="Question not found")
    data = body.model_dump(exclude_none=True)
    if "options" in data:
        data["options"] = [o.model_dump() for o in body.options] if body.options else None
    for field, val in data.items():
        setattr(q, field, val)
    await db.commit()
    await db.refresh(q)
    return q


@router.delete("/{poll_id}/questions/{question_id}", status_code=204)
async def delete_question(poll_id: int, question_id: int, current_user: AdminUser, db: DB):
    result = await db.execute(
        select(PollQuestion).where(PollQuestion.id == question_id, PollQuestion.poll_id == poll_id)
    )
    q = result.scalar_one_or_none()
    if not q:
        raise HTTPException(status_code=404, detail="Question not found")
    await db.delete(q)
    await db.commit()


# ── Admin: Results ─────────────────────────────────────────────────────────────

@router.get("/{poll_id}/results", response_model=PollResultsResponse)
async def get_poll_results(poll_id: int, current_user: AdminUser, db: DB):
    poll = await _get_poll_or_404(poll_id, db)

    attempts_result = await db.execute(
        select(PollAttempt)
        .where(PollAttempt.poll_id == poll_id, PollAttempt.is_completed == True)  # noqa: E712
        .options(selectinload(PollAttempt.answers), selectinload(PollAttempt.user))
    )
    attempts = attempts_result.scalars().all()

    total_attempts = (await db.execute(
        select(func.count()).where(PollAttempt.poll_id == poll_id)
    )).scalar() or 0

    # Per-question aggregation
    per_question: list[QuestionResultView] = []
    for q in sorted(poll.questions, key=lambda x: x.order_index):
        answers_result = await db.execute(
            select(PollAnswer)
            .join(PollAttempt)
            .where(PollAnswer.question_id == q.id, PollAttempt.is_completed == True)  # noqa: E712
        )
        all_answers = answers_result.scalars().all()

        if q.options:
            counts: dict[str, int] = {}
            for a in all_answers:
                counts[a.answer] = counts.get(a.answer, 0) + 1
            per_question.append(QuestionResultView(
                question_id=q.id,
                question_text=q.question_text,
                options=q.options,
                answer_counts=counts,
                total_responses=len(all_answers),
            ))
        else:
            per_question.append(QuestionResultView(
                question_id=q.id,
                question_text=q.question_text,
                text_answers=[a.answer for a in all_answers],
                total_responses=len(all_answers),
            ))

    # Per-student results
    student_results: list[StudentResultView] = []
    for attempt in attempts:
        student_answers = []
        for ans in attempt.answers:
            q_map = {q.id: q for q in poll.questions}
            if ans.question_id in q_map:
                student_answers.append(StudentAnswerView(
                    question_id=ans.question_id,
                    question_text=q_map[ans.question_id].question_text,
                    answer=ans.answer,
                ))
        student_results.append(StudentResultView(
            user_id=attempt.user_id,
            user_name=attempt.user.full_name,
            user_email=attempt.user.email,
            attempt_id=attempt.id,
            completed_at=attempt.updated_at,
            answers=student_answers,
        ))

    return PollResultsResponse(
        poll_id=poll.id,
        poll_title=poll.title,
        total_attempts=total_attempts,
        completed_attempts=len(attempts),
        per_question=per_question,
        student_results=student_results,
    )


# ── Student: join by code ──────────────────────────────────────────────────────

@router.get("/join/{code}", response_model=PollDetailResponse)
async def join_by_code(code: str, current_user: ActiveUser, db: DB):
    result = await db.execute(
        select(Poll)
        .where(Poll.access_code == normalise_code(code), Poll.is_active == True)  # noqa: E712
        .options(selectinload(Poll.questions))
    )
    poll = result.scalar_one_or_none()
    if not poll:
        raise HTTPException(status_code=404, detail="Poll not found or inactive")
    return poll


# ── Student: get poll detail (questions only, no answers) ─────────────────────

@router.get("/{poll_id}/attend")
async def get_poll_student(poll_id: int, current_user: ActiveUser, db: DB):
    result = await db.execute(
        select(Poll)
        .where(Poll.id == poll_id, Poll.is_active == True)  # noqa: E712
        .options(selectinload(Poll.questions))
    )
    poll = result.scalar_one_or_none()
    if not poll:
        raise HTTPException(status_code=404, detail="Poll not found or inactive")
    questions_data = []
    for q in sorted(poll.questions, key=lambda x: x.order_index):
        questions_data.append({
            "id": q.id,
            "poll_id": q.poll_id,
            "order_index": q.order_index,
            "question_text": q.question_text,
            "options": q.options,
            "correct_answer": None,
            "explanation": None,
        })
    return {
        "id": poll.id,
        "title": poll.title,
        "description": poll.description,
        "access_code": poll.access_code,
        "is_active": poll.is_active,
        "time_limit_minutes": poll.time_limit_minutes,
        "created_at": poll.created_at,
        "questions": questions_data,
    }


# ── Student: start & submit attempt ───────────────────────────────────────────

@router.post("/{poll_id}/start", response_model=PollAttemptResponse, status_code=201)
async def start_attempt(poll_id: int, current_user: ActiveUser, db: DB):
    # Check poll exists and is active
    result = await db.execute(select(Poll).where(Poll.id == poll_id, Poll.is_active == True))  # noqa: E712
    poll = result.scalar_one_or_none()
    if not poll:
        raise HTTPException(status_code=404, detail="Poll not found or inactive")

    # Check if student already completed it
    existing = await db.execute(
        select(PollAttempt).where(
            PollAttempt.poll_id == poll_id,
            PollAttempt.user_id == current_user.id,
            PollAttempt.is_completed == True,  # noqa: E712
        )
    )
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="You have already completed this poll")

    # Return in-progress attempt if exists
    in_progress = await db.execute(
        select(PollAttempt).where(
            PollAttempt.poll_id == poll_id,
            PollAttempt.user_id == current_user.id,
            PollAttempt.is_completed == False,  # noqa: E712
        )
    )
    existing_attempt = in_progress.scalar_one_or_none()
    if existing_attempt:
        return existing_attempt

    attempt = PollAttempt(poll_id=poll_id, user_id=current_user.id)
    db.add(attempt)
    await db.commit()
    await db.refresh(attempt)
    return attempt


@router.post("/attempts/{attempt_id}/submit", response_model=PollAttemptResponse)
async def submit_attempt(attempt_id: int, body: PollSubmitRequest, current_user: ActiveUser, db: DB):
    result = await db.execute(
        select(PollAttempt).where(
            PollAttempt.id == attempt_id,
            PollAttempt.user_id == current_user.id,
        )
    )
    attempt = result.scalar_one_or_none()
    if not attempt:
        raise HTTPException(status_code=404, detail="Attempt not found")
    if attempt.is_completed:
        raise HTTPException(status_code=400, detail="Attempt already submitted")

    # Delete any existing partial answers then bulk-insert
    existing_answers = await db.execute(
        select(PollAnswer).where(PollAnswer.attempt_id == attempt_id)
    )
    for ans in existing_answers.scalars().all():
        await db.delete(ans)

    for item in body.answers:
        db.add(PollAnswer(
            attempt_id=attempt_id,
            question_id=item.question_id,
            answer=item.answer,
        ))

    attempt.is_completed = True
    await db.commit()
    await db.refresh(attempt)
    return attempt


# ── Student: review attempt (with correct answers + explanations) ──────────────

class ReviewAnswerItem(BaseModel):
    question_id: int
    order_index: int
    question_text: str
    options: list | None
    your_answer: str
    correct_answer: str | None
    is_correct: bool | None          # None when question has no correct_answer set
    explanation: str | None


class PollReviewResponse(BaseModel):
    attempt_id: int
    poll_id: int
    poll_title: str
    total: int
    correct_count: int | None        # None when no correct answers were set
    items: list[ReviewAnswerItem]


@router.get("/attempts/{attempt_id}/review", response_model=PollReviewResponse)
async def review_attempt(attempt_id: int, current_user: ActiveUser, db: DB):
    result = await db.execute(
        select(PollAttempt)
        .where(PollAttempt.id == attempt_id, PollAttempt.user_id == current_user.id)
        .options(selectinload(PollAttempt.answers), selectinload(PollAttempt.poll).selectinload(Poll.questions))
    )
    attempt = result.scalar_one_or_none()
    if not attempt:
        raise HTTPException(status_code=404, detail="Attempt not found")
    if not attempt.is_completed:
        raise HTTPException(status_code=400, detail="Poll not yet submitted")

    answer_map = {a.question_id: a.answer for a in attempt.answers}
    items: list[ReviewAnswerItem] = []
    correct_count = 0
    has_any_correct = False

    for q in sorted(attempt.poll.questions, key=lambda x: x.order_index):
        your_answer = answer_map.get(q.id, "")
        is_correct: bool | None = None
        if q.correct_answer:
            has_any_correct = True
            is_correct = your_answer.strip().upper() == q.correct_answer.strip().upper()
            if is_correct:
                correct_count += 1
        items.append(ReviewAnswerItem(
            question_id=q.id,
            order_index=q.order_index,
            question_text=q.question_text,
            options=q.options,
            your_answer=your_answer,
            correct_answer=q.correct_answer,
            is_correct=is_correct,
            explanation=q.explanation,
        ))

    return PollReviewResponse(
        attempt_id=attempt.id,
        poll_id=attempt.poll_id,
        poll_title=attempt.poll.title,
        total=len(items),
        correct_count=correct_count if has_any_correct else None,
        items=items,
    )


# ── Student: my polls ──────────────────────────────────────────────────────────

@router.get("/my/attempts", response_model=list[PollAttemptResponse])
async def my_attempts(current_user: ActiveUser, db: DB):
    result = await db.execute(
        select(PollAttempt)
        .where(PollAttempt.user_id == current_user.id)
        .order_by(PollAttempt.created_at.desc())
    )
    return result.scalars().all()
