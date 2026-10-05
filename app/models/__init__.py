from app.models.base import Base, TimestampMixin
from app.models.enums import (
    AttemptStatus,
    ContentType,
    ModuleDifficulty,
    QuestionDifficulty,
    QuestionDomain,
    QuestionType,
    SATModule,
    SATSection,
    SubscriptionPlan,
    SubscriptionStatus,
    TestScope,
    TestType,
    UserRole,
    VocabQuestionType,
)
# OCR-specific enums: OCRJobStatus, OCRProvider, QuestionReviewStatus
# Import from app.models.enums or app.models.ocr when needed
from app.models.user import RefreshToken, Subscription, User
from app.models.test import (
    AttemptAnswer,
    ModuleResult,
    Passage,
    Question,
    Test,
    TestAttempt,
    TestModule,
)
from app.models.content import Content, ContentCategory, ContentProgress
from app.models.vocabulary import VocabularyBook, VocabularyProgress, VocabularySet, VocabularyWord
from app.models.vocab_level import VocabLevel, VocabWord, VocabQuizAttempt
from app.models.password_reset import PasswordResetToken
from app.models.courses import Course, CourseTopic, TopicLesson, HomeworkPool, HomeworkAttempt, HomeworkAnswer, CourseEnrollment
from app.models.organization import (
    Assignment,
    AssignmentSubmission,
    Class,
    ClassStudent,
    Organization,
    OrganizationMember,
    StudentAssignment,
)
from app.models.classes import ClassLesson, LessonAttendance, StudentEvaluation
from app.models.poll import Poll, PollAnswer, PollAttempt, PollQuestion
from app.models.mock import FigureBlob, MockEntry, MockEntryStatus, MockEvent, MockEventKind
from app.models.referral import ReferralCampaign, ReferralChannel, TelegramUser
from app.models.student_profile import StudentProfile
from app.models.analytics import (
    Achievement,
    DomainProgress,
    Leaderboard,
    Notification,
    PlatformAnalytics,
    ScoreHistory,
    StudentAnalytics,
    StudyPlan,
    StudyPlanTask,
    StudySession,
    UserAchievement,
)
# OCR models are imported separately to avoid circular deps and enum conflicts
# Import directly from app.models.ocr when needed
# from app.models.ocr import ExtractedQuestion, OCRJob, OCRJobPage

__all__ = [
    # Base
    "Base",
    "TimestampMixin",
    # Enums
    "AttemptStatus",
    "ContentType",
    "ModuleDifficulty",
    "QuestionDifficulty",
    "QuestionDomain",
    "QuestionType",
    "SATModule",
    "SATSection",
    "SubscriptionPlan",
    "SubscriptionStatus",
    "TestScope",
    "TestType",
    "UserRole",
    "VocabQuestionType",
    # User models
    "RefreshToken",
    "Subscription",
    "User",
    # Test models
    "AttemptAnswer",
    "ModuleResult",
    "Passage",
    "Question",
    "Test",
    "TestAttempt",
    "TestModule",
    # Content models
    "Content",
    "ContentCategory",
    "ContentProgress",
    # Vocabulary models
    "VocabularyBook",
    "VocabularySet",
    "VocabularyWord",
    "VocabularyProgress",
    "VocabLevel",
    "VocabWord",
    "VocabQuizAttempt",
    # Organization models
    "Assignment",
    "AssignmentSubmission",
    "Class",
    "ClassStudent",
    "Organization",
    "OrganizationMember",
    "StudentAssignment",
    # Class teaching records
    "ClassLesson",
    "LessonAttendance",
    "StudentEvaluation",
    # Analytics models
    "Achievement",
    "DomainProgress",
    "Leaderboard",
    "Notification",
    "PlatformAnalytics",
    "ScoreHistory",
    "StudentAnalytics",
    "StudyPlan",
    "StudyPlanTask",
    "StudySession",
    "UserAchievement",
    # Course models
    "Course",
    "CourseTopic",
    "TopicLesson",
    "HomeworkPool",
    "HomeworkAttempt",
    "HomeworkAnswer",
    "CourseEnrollment",
    # Poll models
    "Poll",
    "PollQuestion",
    "PollAttempt",
    "PollAnswer",
    # Mock sittings
    "FigureBlob",
    "MockEntry",
    "MockEntryStatus",
    "MockEvent",
    "MockEventKind",
    # Referral models
    "ReferralCampaign",
    "ReferralChannel",
    "TelegramUser",
    # Student profile
    "StudentProfile",
    # OCR models - import from app.models.ocr directly
    # "ExtractedQuestion", "OCRJob", "OCRJobPage",
    # OCR enums - import from app.models.enums directly
    # "OCRJobStatus", "OCRProvider", "QuestionReviewStatus",
]
