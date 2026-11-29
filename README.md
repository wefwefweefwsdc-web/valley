# SAT VALLEY — platform backend & SAT USTAMA bot

The backend for **SAT VALLEY**, a Digital SAT prep platform for students in Uzbekistan and beyond,
and the Telegram referral bot that grows its audience. One FastAPI app serves the API, the built web
client and an admin panel. The same codebase also runs **SAT USTAMA**, an Uzbek-language bot for math
teachers aiming for the 750+ SAT Math score that earns a 50% salary supplement.

## What it does

### Practice tests and full mock exams
- **Adaptive two-module sections, like the real Digital SAT.** Module 2 (easier or harder) is chosen
  from the Module 1 result, using exact fractions so the same answers always route the same way.
- **Scaled 200–800 scoring** with deterministic rounding. Answer marking accepts every listed form of
  an answer, and the score, review, domain breakdown and results table all use one `is_correct`
  function, so they can never disagree.
- **Live mock sittings.** Students join a paper with a code and wait in a queue that staff admit them
  from. Staff can close the paper and hand in everyone still writing. Every state change is a
  conditional update with a fixed lock order, so racing clicks settle on one outcome, and each move
  is logged as an event.
- **Score-report certificates** with tamper-evident public IDs (base36 attempt ID plus an HMAC tag),
  so anyone can verify a certificate but nobody can forge one.

### Content pipeline
- **PDF to question bank with AI OCR.** Overlapping page windows are sent to Gemini for structured
  extraction, then de-duplicated and merged, answered and explained, and validated before approval.
  If one window fails, it is skipped instead of failing the whole batch. Long imports run as Celery
  jobs.
- Question, passage, vocabulary and course management, JSON import, and a mock-paper builder and
  editor.

### Learning and teaching
- Classes, organisations and roles (student, teacher, admin, marketing, owner), student profiles and analytics,
  vocabulary levels, polls and an AI study chat.

### Growth: the referral bot (aiogram 3)
- Users get a personal invite link. An invite counts only when a **new** Telegram user starts the bot
  through it and joins every required channel. Leaving a channel takes the credit away, and
  re-joining gets a fresh timestamp, so it can't be used to win a tie.
- Reaching the target number of invites unlocks a private group, and the bot approves the join
  request automatically. A public leaderboard page (`/reyting`) shows the live ranking.
- Campaigns (required channels, invite target, prizes, dates) are set up from the admin panel.

## Stack

| | |
| --- | --- |
| **API** | Python 3.11, FastAPI, Pydantic v2, SQLAlchemy 2 (async) + asyncpg, Alembic |
| **Infra** | PostgreSQL, Redis, Celery (+ Flower), S3-compatible storage (boto3), Docker |
| **AI / OCR** | Google Gemini (with fallback models), Groq, PyMuPDF, Pillow |
| **Bot** | aiogram 3 (long polling) |
| **Auth & security** | JWT (python-jose), bcrypt, rate limiting and security-header middleware |
| **Quality** | pytest + pytest-asyncio (**~710 tests**), Ruff, mypy (strict) |
| **Deploy** | Railway (`Dockerfile.prod`), docker-compose for local and VPS |

## Layout

```
app/
  api/v1/endpoints/   auth, tests, attempts, mock_queue / mock_sitting / mock_builder,
                      questions, passages, ocr, vocabulary, courses, classes, analytics,
                      certificates, referrals, marketing, ai_chat, …
  services/           routing, scoring, marking, mock queue & sitting, OCR pipeline,
                      referral rules, certificates, analytics, storage
  models/ schemas/    SQLAlchemy models and Pydantic schemas
  bot/                the Telegram referral bot (handlers, flow, texts, keyboards)
  tasks/              Celery tasks (OCR)
  middleware/         logging, rate limiting, security headers
migrations/           Alembic revisions
static/dist/          the built web client, served by the API
tests/                pytest suite
docs/                 SAT USTAMA notes and research
deploy/bot/           the bot's Railway service
```

## Running locally

```bash
docker compose up -d db redis         # Postgres + Redis (or `docker compose up` for the whole stack)
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]" -c constraints.txt
# create .env with DATABASE_URL, JWT_SECRET_KEY, the Gemini key, the bot token…
# every setting and its default is in app/core/config.py
alembic upgrade head
python create_admin.py
uvicorn app.main:app --reload         # API at http://localhost:8000
python -m app.bot                     # the Telegram bot (optional)
pytest
```

More on the bot and its deployment is in [docs/USTAMA.md](docs/USTAMA.md).
