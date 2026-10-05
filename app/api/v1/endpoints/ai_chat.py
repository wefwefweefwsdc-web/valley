import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import ActiveUser
from app.schemas.ai_chat import (
    QuestionCompanionRequest,
    QuestionCompanionResponse,
    ScorePredictionRequest,
    ScorePredictionResponse,
    SiteAssistantRequest,
    SiteAssistantResponse,
)
from app.services.analytics_service import AnalyticsService
from app.services.groq_service import GroqServiceError, chat_completion

router = APIRouter(prefix="/ai", tags=["AI"])

MAX_HISTORY_MESSAGES = 10

SITE_ASSISTANT_SYSTEM_PROMPT = """You are the SAT VALLEY SAT Assistant, a friendly, concise helper embedded on the \
SAT VALLEY SAT-prep website (tagline: "SAT prep for students worldwide"). You help visitors and students with questions about \
the platform: courses (online/offline), practice tests, mock tests (started via a teacher-issued code), the Score \
Calculator, the Vocabulary section (Flashcard/Learn/Match modes), drill practice, and general SAT exam structure \
(Reading & Writing and Math sections, each with 2 adaptive modules). You can also answer general SAT prep questions. \
Keep answers short (2-4 sentences unless more detail is truly needed), friendly, and encouraging. If you don't know \
something specific about the platform, say so honestly rather than inventing details."""


@router.post("/assistant", response_model=SiteAssistantResponse)
async def site_assistant(body: SiteAssistantRequest, current_user: ActiveUser):
    messages = [{"role": "system", "content": SITE_ASSISTANT_SYSTEM_PROMPT}]
    for m in body.history[-MAX_HISTORY_MESSAGES:]:
        messages.append({"role": m.role, "content": m.content})
    messages.append({"role": "user", "content": body.message})

    try:
        reply = await chat_completion(messages)
    except GroqServiceError as e:
        raise HTTPException(status_code=502, detail=str(e))

    return SiteAssistantResponse(reply=reply)


@router.post("/question-companion", response_model=QuestionCompanionResponse)
async def question_companion(body: QuestionCompanionRequest, current_user: ActiveUser):
    ctx = body.context
    options_text = (
        "\n".join(f"{o.id}: {o.text or '[image option]'}" for o in ctx.options)
        if ctx.options
        else "N/A"
    )

    system_prompt = f"""You are the AI Companion, helping a student review a SAT question they just answered on a \
practice or mock test. Answer the student's question about THIS SPECIFIC question clearly and helpfully. Keep \
responses focused and concise (2-4 short paragraphs max). Use the official explanation as ground truth, but explain \
it in a more approachable, step-by-step way when asked. Never reveal the correct answer letter unless the student \
already got it wrong or explicitly asks for it.

Question: {ctx.question_text}
{"Passage: " + ctx.passage_content if ctx.passage_content else ""}
Options:
{options_text}
Correct answer: {", ".join(ctx.correct_answer) if ctx.correct_answer else "N/A"}
Student's answer: {ctx.user_answer or "skipped"}
Was the student correct: {ctx.is_correct}
Official explanation: {ctx.explanation or "N/A"}
Domain: {ctx.domain or "N/A"}"""

    messages = [{"role": "system", "content": system_prompt}]
    for m in body.history[-MAX_HISTORY_MESSAGES:]:
        messages.append({"role": m.role, "content": m.content})
    messages.append({"role": "user", "content": body.message})

    try:
        reply = await chat_completion(messages)
    except GroqServiceError as e:
        raise HTTPException(status_code=502, detail=str(e))

    return QuestionCompanionResponse(reply=reply)


SCORE_PREDICTOR_SYSTEM_PROMPT = """You are the SAT VALLEY AI Score Predictor. Given a student's practice test \
history, estimate their percentage chance of reaching their target SAT score if they keep practicing consistently. \
Be encouraging but realistic - don't inflate the number just to be nice, and don't be needlessly discouraging either.

Respond with ONLY a JSON object (no markdown, no extra text) matching this exact shape:
{"probability": <integer 0-100>, "verdict": "<short 3-6 word headline>", "summary": "<2-3 sentence explanation \
referencing their actual stats>", "focus_areas": ["<short focus tip>", "<short focus tip>", "<short focus tip>"]}"""


@router.post("/score-predictor", response_model=ScorePredictionResponse)
async def score_predictor(
    body: ScorePredictionRequest,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    service = AnalyticsService(db)
    stats = await service.get_student_dashboard_stats(current_user.id)
    analytics = stats["analytics"]

    if not analytics or not analytics.total_tests_taken:
        raise HTTPException(
            status_code=400,
            detail="Complete at least one full practice test to get an AI prediction.",
        )

    def fmt_domains(domains: list[str] | None) -> str:
        return ", ".join(d.replace("_", " ") for d in domains) if domains else "not enough data yet"

    user_prompt = f"""Student stats:
- Target score: {body.target_score}
- Full tests completed: {analytics.total_tests_taken}
- First score: {analytics.first_score or "N/A"}
- Latest score: {analytics.latest_score or "N/A"}
- Highest score: {analytics.highest_score or "N/A"}
- Average score: {round(analytics.average_score) if analytics.average_score else "N/A"}
- Score change (first to latest test): {analytics.score_improvement if analytics.score_improvement is not None else "N/A"}
- Weak domains: {fmt_domains(analytics.weak_domains)}
- Strong domains: {fmt_domains(analytics.strong_domains)}
- Current daily study streak: {analytics.current_streak_days or 0} days"""

    messages = [
        {"role": "system", "content": SCORE_PREDICTOR_SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]

    try:
        raw = await chat_completion(
            messages,
            temperature=0.3,
            max_tokens=400,
            response_format={"type": "json_object"},
        )
        parsed = json.loads(raw)
        probability = max(0, min(100, int(parsed["probability"])))
        verdict = str(parsed["verdict"])[:80]
        summary = str(parsed["summary"])[:600]
        focus_areas = [str(x)[:80] for x in (parsed.get("focus_areas") or [])][:3]
    except GroqServiceError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except (json.JSONDecodeError, KeyError, ValueError, TypeError):
        raise HTTPException(status_code=502, detail="AI prediction could not be generated. Please try again.")

    trend_note = None
    if analytics.score_improvement is not None:
        sign = "+" if analytics.score_improvement >= 0 else ""
        trend_note = f"{sign}{analytics.score_improvement} pts since your first test"

    return ScorePredictionResponse(
        probability=probability,
        verdict=verdict,
        summary=summary,
        focus_areas=focus_areas,
        trend_note=trend_note,
    )
