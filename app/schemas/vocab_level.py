from datetime import datetime

from pydantic import BaseModel, Field


# ---- Levels ----

class VocabLevelCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=500)


class VocabLevelUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=500)


class VocabLevelResponse(BaseModel):
    id: int
    name: str
    description: str | None = None
    created_at: datetime
    word_count: int = 0

    model_config = {"from_attributes": True}


# ---- Words ----

class VocabWordSuggestRequest(BaseModel):
    word: str = Field(min_length=1, max_length=100)
    context_sentence: str | None = Field(default=None, max_length=500)


class VocabWordSuggestResponse(BaseModel):
    definition: str
    synonym: str | None = None
    antonym: str | None = None
    example_sentence: str | None = None
    context_passage: str | None = None
    context_answer: str | None = None


class VocabWordCreate(BaseModel):
    word: str = Field(min_length=1, max_length=100)
    definition: str = Field(min_length=1, max_length=2000)
    synonym: str | None = Field(default=None, max_length=200)
    antonym: str | None = Field(default=None, max_length=200)
    example_sentence: str | None = Field(default=None, max_length=1000)
    context_passage: str | None = Field(default=None, max_length=2000)
    context_answer: str | None = Field(default=None, max_length=200)


class VocabWordUpdate(BaseModel):
    word: str | None = Field(default=None, min_length=1, max_length=100)
    definition: str | None = Field(default=None, min_length=1, max_length=2000)
    synonym: str | None = Field(default=None, max_length=200)
    antonym: str | None = Field(default=None, max_length=200)
    example_sentence: str | None = Field(default=None, max_length=1000)


class VocabWordResponse(BaseModel):
    id: int
    level_id: int
    word: str
    definition: str
    synonym: str | None = None
    antonym: str | None = None
    example_sentence: str | None = None
    context_passage: str | None = None
    context_answer: str | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


class VocabLevelWithWords(VocabLevelResponse):
    words: list[VocabWordResponse] = Field(default_factory=list)


# ---- Quiz ----

class VocabQuizQuestion(BaseModel):
    word_id: int
    question_type: str  # VocabQuestionType value
    word: str | None = None  # shown for definition/synonym/antonym/sentence prompts
    passage: str | None = None  # shown for context questions
    choices: list[str] | None = None  # MCQ types only, shuffled, no correct-answer flag


class VocabQuizSession(BaseModel):
    level_id: int
    questions: list[VocabQuizQuestion]


class VocabQuizAnswer(BaseModel):
    word_id: int
    question_type: str
    answer: str = Field(max_length=1000)


class VocabQuizSubmitRequest(BaseModel):
    answers: list[VocabQuizAnswer] = Field(min_length=1, max_length=50)


class VocabQuizQuestionResult(BaseModel):
    word_id: int
    question_type: str
    word: str
    user_answer: str
    correct_answer: str
    is_correct: bool
    ai_feedback: str | None = None


class VocabQuizSubmitResponse(BaseModel):
    score: int
    total: int
    accuracy: float
    results: list[VocabQuizQuestionResult]


class VocabQuizAttemptSummary(BaseModel):
    id: int
    level_id: int
    score: int
    total: int
    created_at: datetime

    model_config = {"from_attributes": True}
