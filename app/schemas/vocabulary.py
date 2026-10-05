from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class VocabularyWordBase(BaseModel):
    word: str
    definition: str
    example_sentence: str | None = None
    part_of_speech: str | None = None
    order_index: int = 0


class VocabularyWordResponse(VocabularyWordBase):
    id: int
    set_id: int

    model_config = {"from_attributes": True}


class VocabularySetBase(BaseModel):
    title: str
    order_index: int = 0


class VocabularySetResponse(VocabularySetBase):
    id: int
    book_id: int
    created_at: datetime
    word_count: int = 0

    model_config = {"from_attributes": True}


class VocabularySetWithWords(VocabularySetResponse):
    words: list[VocabularyWordResponse] = []


class VocabularyBookBase(BaseModel):
    title: str
    description: str | None = None
    cover_color: str = "#4F46E5"
    order_index: int = 0
    is_published: bool = True


class VocabularyBookResponse(VocabularyBookBase):
    id: int
    created_at: datetime
    set_count: int = 0

    model_config = {"from_attributes": True}


class VocabularyBookWithSets(VocabularyBookResponse):
    sets: list[VocabularySetResponse] = []


# ---- Import schema ----

class WordImport(BaseModel):
    word: str
    definition: str
    example_sentence: str | None = None
    part_of_speech: str | None = None


class SetImport(BaseModel):
    title: str
    words: list[WordImport]


class BookImport(BaseModel):
    title: str
    description: str | None = None
    cover_color: str = "#4F46E5"
    sets: list[SetImport]


# ---- Progress ----

class ProgressUpdate(BaseModel):
    words_mastered: dict[str, bool] = Field(default_factory=dict)
