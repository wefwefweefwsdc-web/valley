"""
Run on every deploy before starting uvicorn.
Applies additive SQL migrations that are safe to re-run (CREATE TABLE IF NOT EXISTS).
"""
import sys
from sqlalchemy import create_engine, text

from app.core.config import settings


def run():
    print("[MIGRATE] Connecting to database...")
    engine = create_engine(settings.database_url_sync, echo=False)

    migrations = [
        # password_reset_tokens — added for forgot-password flow
        """
        CREATE TABLE IF NOT EXISTS password_reset_tokens (
            id          SERIAL PRIMARY KEY,
            token       VARCHAR(64) UNIQUE NOT NULL,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            expires_at  TIMESTAMPTZ NOT NULL,
            used_at     TIMESTAMPTZ,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_prt_token ON password_reset_tokens(token)",
        "CREATE INDEX IF NOT EXISTS ix_prt_user_id ON password_reset_tokens(user_id)",

        # mock test columns on tests table
        "ALTER TABLE tests ADD COLUMN IF NOT EXISTS is_mock BOOLEAN NOT NULL DEFAULT false",
        "ALTER TABLE tests ADD COLUMN IF NOT EXISTS mock_code VARCHAR(20)",
        "ALTER TABLE tests ADD COLUMN IF NOT EXISTS mock_status VARCHAR(20)",
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_tests_mock_code ON tests(mock_code) WHERE mock_code IS NOT NULL",

        # course system
        """
        CREATE TABLE IF NOT EXISTS courses (
            id          SERIAL PRIMARY KEY,
            title       VARCHAR(255) NOT NULL,
            description TEXT,
            cover_color VARCHAR(20) NOT NULL DEFAULT '#4F46E5',
            order_index INTEGER NOT NULL DEFAULT 0,
            is_published BOOLEAN NOT NULL DEFAULT true,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS course_topics (
            id          SERIAL PRIMARY KEY,
            course_id   INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
            title       VARCHAR(255) NOT NULL,
            description TEXT,
            order_index INTEGER NOT NULL DEFAULT 0,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_course_topics_course_id ON course_topics(course_id)",
        """
        CREATE TABLE IF NOT EXISTS topic_lessons (
            id               SERIAL PRIMARY KEY,
            topic_id         INTEGER NOT NULL REFERENCES course_topics(id) ON DELETE CASCADE,
            title            VARCHAR(255) NOT NULL,
            video_url        VARCHAR(500),
            description      TEXT,
            duration_minutes INTEGER,
            order_index      INTEGER NOT NULL DEFAULT 0,
            is_published     BOOLEAN NOT NULL DEFAULT true,
            created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_topic_lessons_topic_id ON topic_lessons(topic_id)",
        """
        CREATE TABLE IF NOT EXISTS homework_pool (
            id          SERIAL PRIMARY KEY,
            topic_id    INTEGER NOT NULL REFERENCES course_topics(id) ON DELETE CASCADE,
            question_id INTEGER NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
            order_index INTEGER NOT NULL DEFAULT 0
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_homework_pool_topic_id ON homework_pool(topic_id)",
        "CREATE INDEX IF NOT EXISTS ix_homework_pool_question_id ON homework_pool(question_id)",
        """
        CREATE TABLE IF NOT EXISTS homework_attempts (
            id               SERIAL PRIMARY KEY,
            user_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            topic_id         INTEGER NOT NULL REFERENCES course_topics(id) ON DELETE CASCADE,
            started_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            completed_at     TIMESTAMPTZ,
            score_correct    INTEGER,
            score_total      INTEGER,
            question_ids_used JSONB NOT NULL DEFAULT '[]'
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_homework_attempts_user_id ON homework_attempts(user_id)",
        "CREATE INDEX IF NOT EXISTS ix_homework_attempts_topic_id ON homework_attempts(topic_id)",
        """
        CREATE TABLE IF NOT EXISTS homework_answers (
            id          SERIAL PRIMARY KEY,
            attempt_id  INTEGER NOT NULL REFERENCES homework_attempts(id) ON DELETE CASCADE,
            question_id INTEGER NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
            user_answer VARCHAR(500),
            is_correct  BOOLEAN NOT NULL DEFAULT false
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_homework_answers_attempt_id ON homework_answers(attempt_id)",
        """
        CREATE TABLE IF NOT EXISTS course_enrollments (
            id                  SERIAL PRIMARY KEY,
            user_id             INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            course_id           INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
            enrolled_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            enrolled_by_admin_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            UNIQUE(user_id, course_id)
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_course_enrollments_user_id ON course_enrollments(user_id)",
        "CREATE INDEX IF NOT EXISTS ix_course_enrollments_course_id ON course_enrollments(course_id)",
    ]

    with engine.begin() as conn:
        for sql in migrations:
            conn.execute(text(sql))

    print("[MIGRATE] Done.")


if __name__ == "__main__":
    try:
        run()
    except Exception as e:
        print(f"[MIGRATE] FAILED: {e}", file=sys.stderr)
        sys.exit(1)
