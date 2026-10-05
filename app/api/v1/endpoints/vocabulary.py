from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.core.deps import ActiveUser, AdminUser
from app.models.vocabulary import VocabularyBook, VocabularyProgress, VocabularySet, VocabularyWord
from app.schemas.vocabulary import (
    BookImport,
    ProgressUpdate,
    VocabularyBookResponse,
    VocabularyBookWithSets,
    VocabularySetResponse,
    VocabularySetWithWords,
)

router = APIRouter(prefix="/vocabulary", tags=["vocabulary"])


@router.get("/books", response_model=list[VocabularyBookResponse])
async def list_books(
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    result = await db.execute(
        select(VocabularyBook)
        .where(VocabularyBook.is_published == True)
        .options(selectinload(VocabularyBook.sets))
        .order_by(VocabularyBook.order_index)
    )
    books = result.scalars().all()
    out = []
    for book in books:
        b = VocabularyBookResponse.model_validate(book)
        b.set_count = len(book.sets)
        out.append(b)
    return out


@router.get("/books/{book_id}", response_model=VocabularyBookWithSets)
async def get_book(
    book_id: int,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    result = await db.execute(
        select(VocabularyBook)
        .where(VocabularyBook.id == book_id, VocabularyBook.is_published == True)
        .options(selectinload(VocabularyBook.sets).selectinload(VocabularySet.words))
    )
    book = result.scalar_one_or_none()
    if not book:
        raise HTTPException(status_code=404, detail="Book not found")

    b = VocabularyBookWithSets.model_validate(book)
    b.set_count = len(book.sets)
    b.sets = []
    for s in book.sets:
        sr = VocabularySetResponse.model_validate(s)
        sr.word_count = len(s.words)
        b.sets.append(sr)
    return b


@router.get("/sets/{set_id}", response_model=VocabularySetWithWords)
async def get_set(
    set_id: int,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    result = await db.execute(
        select(VocabularySet)
        .where(VocabularySet.id == set_id)
        .options(selectinload(VocabularySet.words))
    )
    s = result.scalar_one_or_none()
    if not s:
        raise HTTPException(status_code=404, detail="Set not found")

    sr = VocabularySetWithWords.model_validate(s)
    sr.word_count = len(s.words)
    return sr


@router.post("/sets/{set_id}/progress")
async def update_progress(
    set_id: int,
    data: ProgressUpdate,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    result = await db.execute(
        select(VocabularyProgress).where(
            VocabularyProgress.user_id == current_user.id,
            VocabularyProgress.set_id == set_id,
        )
    )
    progress = result.scalar_one_or_none()
    if progress:
        progress.words_mastered = data.words_mastered
        progress.last_studied_at = datetime.now(UTC)
    else:
        progress = VocabularyProgress(
            user_id=current_user.id,
            set_id=set_id,
            words_mastered=data.words_mastered,
            last_studied_at=datetime.now(UTC),
        )
        db.add(progress)
    await db.commit()
    return {"status": "ok"}


@router.post("/import", status_code=status.HTTP_201_CREATED)
async def import_book(
    data: BookImport,
    current_user: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    book = VocabularyBook(
        title=data.title,
        description=data.description,
        cover_color=data.cover_color,
        is_published=True,
    )
    db.add(book)
    await db.flush()

    for set_idx, set_data in enumerate(data.sets):
        vocab_set = VocabularySet(
            book_id=book.id,
            title=set_data.title,
            order_index=set_idx,
        )
        db.add(vocab_set)
        await db.flush()

        for word_idx, word_data in enumerate(set_data.words):
            word = VocabularyWord(
                set_id=vocab_set.id,
                word=word_data.word,
                definition=word_data.definition,
                example_sentence=word_data.example_sentence,
                part_of_speech=word_data.part_of_speech,
                order_index=word_idx,
            )
            db.add(word)

    await db.commit()
    return {"status": "imported", "book_id": book.id, "sets": len(data.sets)}
