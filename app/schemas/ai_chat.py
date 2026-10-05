from pydantic import BaseModel, Field


class ChatMessage(BaseModel):
    role: str  # "user" | "assistant"
    content: str


class SiteAssistantRequest(BaseModel):
    message: str
    history: list[ChatMessage] = Field(default_factory=list)


class SiteAssistantResponse(BaseModel):
    reply: str


class QuestionCompanionOption(BaseModel):
    id: str
    text: str | None = None
    image_url: str | None = None


class QuestionCompanionContext(BaseModel):
    question_text: str
    question_type: str | None = None
    options: list[QuestionCompanionOption] | None = None
    correct_answer: list[str] | None = None
    explanation: str | None = None
    user_answer: str | None = None
    is_correct: bool | None = None
    domain: str | None = None
    passage_content: str | None = None


class QuestionCompanionRequest(BaseModel):
    message: str
    context: QuestionCompanionContext
    history: list[ChatMessage] = Field(default_factory=list)


class QuestionCompanionResponse(BaseModel):
    reply: str


class ScorePredictionRequest(BaseModel):
    target_score: int = Field(ge=400, le=1600)


class ScorePredictionResponse(BaseModel):
    probability: int
    verdict: str
    summary: str
    focus_areas: list[str] = Field(default_factory=list)
    trend_note: str | None = None
