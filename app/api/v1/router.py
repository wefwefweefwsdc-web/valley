from fastapi import APIRouter

from app.api.v1.endpoints import (
    ai_chat,
    analytics,
    attempts,
    auth,
    certificates,
    classes,
    codes,
    content,
    courses,
    drills,
    import_json,
    marketing,
    mock_builder,
    mock_queue,
    mock_sitting,
    my_classes,
    ocr,
    organizations,
    passages,
    polls,
    questions,
    referrals,
    student_profile,
    tests,
    uploads,
    users,
    vocab_levels,
    vocabulary,
)

api_router = APIRouter()

api_router.include_router(auth.router)
api_router.include_router(users.router)
api_router.include_router(tests.router)
api_router.include_router(mock_builder.router)
api_router.include_router(mock_builder.figures_router)
api_router.include_router(mock_queue.router)
api_router.include_router(mock_sitting.router)
api_router.include_router(codes.router)
api_router.include_router(passages.router)
api_router.include_router(attempts.router)
api_router.include_router(content.router)
api_router.include_router(analytics.router)
api_router.include_router(organizations.router)
api_router.include_router(questions.router)
api_router.include_router(drills.router)
api_router.include_router(uploads.router)
api_router.include_router(ocr.router)
api_router.include_router(vocabulary.router)
api_router.include_router(vocab_levels.router)
api_router.include_router(import_json.router)
api_router.include_router(courses.router)
api_router.include_router(polls.router)
api_router.include_router(ai_chat.router)
api_router.include_router(referrals.router)
api_router.include_router(student_profile.router)
api_router.include_router(marketing.router)
api_router.include_router(certificates.router)
api_router.include_router(classes.router)
api_router.include_router(my_classes.router)
