"""
Celery tasks for OCR processing pipeline (v2 — sliding window).

Main workflow:
1. process_pdf_job - Orchestrates the entire pipeline
2. Sliding-window extraction with dedup and parallel answer generation
3. Local validation and persist to DB

Reliability features:
- PDF data retained until pipeline completes successfully
- Page images stored independently for review UI
- GeminiClient lifecycle managed with try/finally
"""

import asyncio
import base64
import logging
from datetime import UTC, datetime

logger = logging.getLogger(__name__)

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload

from app.core.celery_config import celery_app
from app.core.config import settings
from app.core.database import clean_db_url, get_ssl_connect_args
from app.models.enums import OCRJobStatus, QuestionReviewStatus, QuestionType
from app.models.ocr import ExtractedQuestion, OCRJob, OCRJobPage
from app.services.gemini_client import GeminiClient
from app.services.ocr_pipeline import (
    build_sliding_windows,
    extract_window,
    dedup_merge_questions,
    generate_answers_parallel,
    validate_questions,
    crop_figure,
)


def _sanitize_text(value):
    """Strip null bytes and other chars that PostgreSQL rejects in text columns."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    return value


def _sanitize_question_dict(q: dict) -> dict:
    """Sanitize all text fields in a question dict before DB insert."""
    text_keys = [
        "question_text", "passage_text", "explanation",
        "chart_title", "chart_data", "table_data", "image_in",
    ]
    for key in text_keys:
        if key in q and isinstance(q[key], str):
            q[key] = _sanitize_text(q[key])

    # Sanitize option text
    options = q.get("options")
    if isinstance(options, list):
        for opt in options:
            if isinstance(opt, dict) and "text" in opt:
                opt["text"] = _sanitize_text(opt["text"])

    # Sanitize correct_answer entries
    answer = q.get("correct_answer")
    if isinstance(answer, list):
        q["correct_answer"] = [_sanitize_text(a) for a in answer]

    return q


# Common R&W question stems — if question_text starts with passage content
# and contains one of these, split at this point
_RW_QUESTION_STEMS = [
    "Which choice completes the text",
    "Which choice most effectively",
    "Which finding, if true",
    "Which quotation",
    "As used in the text",
    "What does the text",
    "Based on the text",
    "According to the text",
    "What is the main",
    "What can most reasonably",
    "Which choice best states",
    "Which choice best describes",
    "The text most strongly suggests",
    "What function does the",
    "Which choice most logically",
]


def _split_passage_from_question(q: dict) -> dict:
    """
    Post-process: if Gemini merged the passage into question_text,
    split them apart. Only applies to R&W questions (MCQ with no passage_text).

    Handles both orderings:
      1. [passage...] [question stem?]  → passage before question
      2. [question stem?] [passage...]  → question before passage
    """
    if q.get("passage_text"):
        return q  # Already has passage
    if q.get("question_type") == "student_produced_response":
        return q  # Math SPR, no passage expected

    text = q.get("question_text", "")
    if len(text) < 100:
        return q  # Too short to contain a merged passage

    text_lower = text.lower()

    # Find the LAST occurrence of any stem (the actual question is always at the end
    # when passage comes first, and at the start when passage comes after)
    best_idx = -1
    best_stem_len = 0
    for stem in _RW_QUESTION_STEMS:
        stem_lower = stem.lower()
        # Search for last occurrence
        idx = text_lower.rfind(stem_lower)
        if idx >= 0 and idx > best_idx:
            best_idx = idx
            best_stem_len = len(stem)

    if best_idx < 0:
        return q  # No stem found

    # Case 1: Passage BEFORE question — stem found after 50+ chars of passage
    if best_idx > 50:
        q["passage_text"] = text[:best_idx].strip()
        q["question_text"] = text[best_idx:].strip()
        return q

    # Case 2: Question BEFORE passage — stem is near the start
    # Find where the question ends (first ? or . after the stem) and passage begins
    question_end_zone = text[best_idx:best_idx + 200]  # search within 200 chars
    # Look for the question mark that ends the question stem
    qmark_idx = question_end_zone.find("?")
    if qmark_idx > 0:
        split_at = best_idx + qmark_idx + 1
        remaining = text[split_at:].strip()
        if len(remaining) > 50:  # Must have substantial text after ? to be a passage
            q["question_text"] = text[:split_at].strip()
            q["passage_text"] = remaining
            return q

    return q


def run_async(coro):
    """Helper to run async code in sync context."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def get_task_session_maker():
    """Create a fresh async engine and session maker for Celery tasks.

    This avoids event loop conflicts by creating a new engine for each task.
    """
    connect_args, strip_params = get_ssl_connect_args(settings.database_url)
    db_url = clean_db_url(settings.database_url, strip_params)

    engine = create_async_engine(
        db_url,
        echo=False,
        pool_size=5,
        max_overflow=5,
        pool_pre_ping=True,
        connect_args=connect_args,
    )
    return async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )


@celery_app.task(bind=True, max_retries=3)
def process_pdf_job(self, job_id: int, quality: str = "fast"):
    """
    Main orchestrator task for PDF processing.

    Steps:
    1. Download PDF from S3
    2. Split into pages
    3. Process pages in batches (OCR + structure)
    4. Save extracted questions
    5. Update job status

    Args:
        job_id: OCRJob database ID
        quality: "fast" (32B) or "quality" (72B) for OpenRouter vision model
    """
    return run_async(_process_pdf_job_async(self, job_id, quality))


async def _process_pdf_job_async(task, job_id: int, quality: str = "fast"):
    """V2 sliding-window OCR pipeline.

    Stages:
      1. GUARD   – Skip if already REVIEW/COMPLETED
      2. CLEANUP – Delete old questions/pages from prior run
      3. RENDER  – Single 2.5x pass per page, create OCRJobPage records
      4. EXTRACT – Sliding window, parallel via asyncio.gather + Semaphore
      5. DEDUP   – Merge overlapping questions
      6. ANSWER  – Generate answers in parallel
      7. VALIDATE – Local validation (set auto_approved)
      8. PERSIST – Save ExtractedQuestion rows to DB
      9. CLEANUP – Close GeminiClient

    Args:
        task: Celery task object (optional — pass None when called from FastAPI background).
        job_id: OCR job ID.
        quality: "fast" or "quality".
    """
    import fitz  # PyMuPDF

    RENDER_SCALE = 2.5

    logger.info(f"Starting v2 sliding-window pipeline for job {job_id}")

    client = GeminiClient()
    try:
        async with get_task_session_maker()() as db:
            result = await db.execute(
                select(OCRJob)
                .where(OCRJob.id == job_id)
                .options(selectinload(OCRJob.pages))
            )
            job = result.scalar_one_or_none()
            if not job:
                return {"error": f"Job {job_id} not found"}

            try:
                # ── 1. GUARD ──────────────────────────────────────────────
                if job.status in (OCRJobStatus.REVIEW, OCRJobStatus.COMPLETED):
                    logger.info(f"Job {job_id} already in {job.status.value}, skipping")
                    return {"status": "already_done", "job_id": job_id}

                # ── 2. CLEANUP ────────────────────────────────────────────
                old_q_count = (await db.execute(
                    select(func.count()).select_from(ExtractedQuestion).where(ExtractedQuestion.job_id == job_id)
                )).scalar() or 0
                if old_q_count > 0 or job.pages:
                    logger.info(f"Job {job_id}: clearing {old_q_count} old questions and {len(job.pages)} pages from previous run")
                    await db.execute(delete(ExtractedQuestion).where(ExtractedQuestion.job_id == job_id))
                    await db.execute(delete(OCRJobPage).where(OCRJobPage.job_id == job_id))
                    job.extracted_questions = 0
                    job.processed_pages = 0
                    await db.flush()

                if not job.pdf_data:
                    raise ValueError(f"PDF data not found for job {job_id}")

                doc = fitz.open(stream=job.pdf_data, filetype="pdf")
                total_pages = len(doc)
                job.total_pages = total_pages
                job.status = OCRJobStatus.ANALYZING
                job.started_at = datetime.now(UTC)
                if task:
                    job.celery_task_id = task.request.id
                await db.commit()

                # ── 3. RENDER ─────────────────────────────────────────────
                page_data = {}

                for page_idx in range(total_pages):
                    page_num = page_idx + 1
                    page = doc.load_page(page_idx)
                    pix = page.get_pixmap(matrix=fitz.Matrix(RENDER_SCALE, RENDER_SCALE))
                    img_bytes = pix.tobytes("jpeg")
                    img_b64 = base64.b64encode(img_bytes).decode("utf-8")
                    extracted_text = page.get_text("text").strip()

                    page_data[page_num] = {
                        "text": extracted_text if len(extracted_text) > 200 else None,
                        "image_b64": img_b64,
                        "image_bytes": img_bytes,
                    }

                    page_record = OCRJobPage(
                        job_id=job.id,
                        page_number=page_num,
                        page_image_data=img_bytes,
                        ocr_completed=False,
                        ocr_markdown="",
                        is_question_page=False,
                    )
                    db.add(page_record)

                await db.flush()
                await db.commit()

                if task:
                    task.update_state(state="PROGRESS", meta={
                        "phase": "rendering", "current": total_pages, "total": total_pages,
                    })

                # ── 4. EXTRACT ────────────────────────────────────────────
                job.status = OCRJobStatus.EXTRACTING
                await db.commit()

                windows = build_sliding_windows(total_pages, window_size=3, overlap=1)
                semaphore = asyncio.Semaphore(settings.ocr_extract_concurrency)
                all_questions: list[dict] = []

                async def process_window(window):
                    async with semaphore:
                        return await extract_window(window, page_data, client=client)

                tasks_list = [process_window(w) for w in windows]
                results = await asyncio.gather(*tasks_list, return_exceptions=True)

                for i, res in enumerate(results):
                    if isinstance(res, Exception):
                        logger.error("Window %s failed: %s", windows[i], res)
                        continue
                    all_questions.extend(res)

                logger.info(f"Job {job_id}: extracted {len(all_questions)} raw questions from {len(windows)} windows")

                if task:
                    task.update_state(state="PROGRESS", meta={
                        "phase": "extracting", "current": len(windows), "total": len(windows),
                        "questions": len(all_questions),
                    })

                # ── 5. DEDUP ──────────────────────────────────────────────
                merged = dedup_merge_questions(all_questions)
                logger.info(f"Job {job_id}: {len(merged)} questions after dedup (from {len(all_questions)} raw)")

                # ── 5b. POST-PROCESS: split merged passage/question text ──
                for q in merged:
                    _split_passage_from_question(q)

                # ── 6. ANSWER ─────────────────────────────────────────────
                job.status = OCRJobStatus.VALIDATING  # reuse for answer phase
                await db.commit()

                answered = await generate_answers_parallel(merged, client, settings.ocr_extract_concurrency)
                logger.info(f"Job {job_id}: answer generation complete for {len(answered)} questions")

                # ── 7. VALIDATE ───────────────────────────────────────────
                validated = validate_questions(answered)

                # Sort by question_number from the PDF (Gemini extracts this)
                validated.sort(key=lambda q: q.get("question_number", 999))

                logger.info(f"Job {job_id}: {len(validated)} questions after validation, saving to DB")

                # ── 8. PERSIST ────────────────────────────────────────────
                # Refresh pages from DB for source_page_id lookup
                await db.refresh(job, ["pages"])
                page_id_map = {p.page_number: p.id for p in job.pages}

                # Default to first page if no source tracking
                first_page_id = job.pages[0].id if job.pages else None

                for q in validated:
                    _sanitize_question_dict(q)

                    # Resolve source page: prefer Gemini's source_page, then
                    # middle of window, then any page in window
                    source_pages = q.get("source_pages", [])
                    source_page_id = None

                    # Best: Gemini told us which page this question is on
                    gemini_page = q.get("source_page")
                    if gemini_page and gemini_page in page_id_map:
                        source_page_id = page_id_map[gemini_page]

                    # Fallback: middle page of the sliding window
                    if source_page_id is None and source_pages:
                        mid = source_pages[len(source_pages) // 2]
                        if mid in page_id_map:
                            source_page_id = page_id_map[mid]

                    # Last fallback
                    if source_page_id is None:
                        for sp in source_pages:
                            if sp in page_id_map:
                                source_page_id = page_id_map[sp]
                                break
                    if source_page_id is None:
                        source_page_id = first_page_id

                    # Auto-crop figures
                    cropped_data = None
                    bbox = None
                    figures = q.get("figures", [])
                    if figures and source_pages:
                        fig = figures[0]
                        bbox = fig.get("bbox")
                        if bbox and source_pages[0] in page_data:
                            try:
                                cropped_data = crop_figure(
                                    page_data[source_pages[0]]["image_bytes"], bbox
                                )
                            except Exception:
                                pass

                    question = ExtractedQuestion(
                        job_id=job.id,
                        source_page_id=source_page_id,
                        pdf_question_number=q.get("question_number"),
                        review_status=QuestionReviewStatus.APPROVED if q.get("auto_approved") else QuestionReviewStatus.PENDING,
                        extraction_confidence=q.get("confidence", 0.8),
                        answer_confidence=q.get("confidence", 0.8) if q.get("correct_answer") else 0.0,
                        question_text=q.get("question_text", ""),
                        question_type=_map_question_type(q.get("question_type")),
                        passage_text=q.get("passage_text"),
                        options=q.get("options"),
                        correct_answer=q.get("correct_answer"),
                        needs_answer=q.get("needs_answer", not bool(q.get("correct_answer"))),
                        explanation=q.get("explanation"),
                        difficulty=_map_difficulty(q.get("difficulty")),
                        domain=_map_domain(q.get("domain")),
                        needs_image=q.get("needs_image", False),
                        skill_tags=q.get("skill_tags"),
                        cropped_figure_data=cropped_data,
                        figure_bbox=bbox,
                        validation_errors=q.get("validation_errors", []),
                    )
                    db.add(question)

                doc.close()

                # Finalize
                job.status = OCRJobStatus.REVIEW
                job.completed_at = datetime.now(UTC)
                job.extracted_questions = len(validated)
                job.processed_pages = total_pages
                job.question_pages = total_pages  # all pages go through windows
                job.skipped_pages = 0
                job.pdf_data = None  # Clear PDF to save space

                # Store real cost from token tracking
                cost_summary = client.usage.summary()
                job.actual_cost_cents = int(cost_summary["total_cost_cents"])
                logger.info(
                    f"Job {job_id} cost: ${cost_summary['total_cost_usd']:.4f} "
                    f"({cost_summary['total_input_tokens']} in + {cost_summary['total_output_tokens']} out, "
                    f"{cost_summary['call_count']} API calls)"
                )

                await db.commit()

                return {
                    "status": "success",
                    "job_id": job_id,
                    "total_pages": total_pages,
                    "extracted_questions": len(validated),
                }

            except Exception as e:
                logger.error(f"Pipeline failed for job {job_id}: {e}", exc_info=True)
                try:
                    await db.rollback()
                    job.status = OCRJobStatus.FAILED
                    job.error_message = str(e)[:1000]
                    job.retry_count += 1
                    await db.commit()
                except Exception as commit_err:
                    logger.error(f"Failed to update job {job_id} status to FAILED: {commit_err}")

                if task and job.retry_count < 3:
                    raise task.retry(exc=e, countdown=60 * job.retry_count)

                return {"error": str(e), "job_id": job_id}
    finally:
        await client.close()


async def run_pipeline_background(job_id: int, quality: str = "fast"):
    """Run the OCR pipeline as a FastAPI background task (no Celery)."""
    try:
        await _process_pdf_job_async(None, job_id, quality)
    except Exception as e:
        logger.error(f"Background pipeline failed for job {job_id}: {e}", exc_info=True)
        # Last-resort: open a fresh session to mark job as FAILED
        try:
            async with get_task_session_maker()() as db:
                result = await db.execute(
                    select(OCRJob).where(OCRJob.id == job_id)
                )
                job = result.scalar_one_or_none()
                if job and job.status not in (OCRJobStatus.FAILED, OCRJobStatus.CANCELLED):
                    job.status = OCRJobStatus.FAILED
                    job.error_message = str(e)[:1000]
                    await db.commit()
                    logger.info(f"Marked job {job_id} as FAILED via background fallback")
        except Exception as fallback_err:
            logger.error(f"Failed to mark job {job_id} as FAILED: {fallback_err}")



def _map_question_type(type_str: str | None) -> QuestionType:
    """Map string to QuestionType enum."""
    if not type_str:
        return QuestionType.MULTIPLE_CHOICE

    type_lower = type_str.lower()
    if "student" in type_lower or "produced" in type_lower or "grid" in type_lower:
        return QuestionType.STUDENT_PRODUCED_RESPONSE
    return QuestionType.MULTIPLE_CHOICE


def _map_difficulty(diff_str: str | None):
    """Map string to QuestionDifficulty enum."""
    from app.models.enums import QuestionDifficulty

    if not diff_str:
        return QuestionDifficulty.MEDIUM

    diff_lower = diff_str.lower()
    if "easy" in diff_lower:
        return QuestionDifficulty.EASY
    elif "hard" in diff_lower:
        return QuestionDifficulty.HARD
    return QuestionDifficulty.MEDIUM


def _map_domain(domain_str: str | None):
    """Map string to QuestionDomain enum."""
    from app.models.enums import QuestionDomain

    if not domain_str:
        return None

    # Normalize: lowercase + strip + convert various separators
    domain_lower = domain_str.lower().strip().replace(" ", "_").replace("-", "_")
    # Handle "and" variants: "problem_solving_and_data_analysis" → "problem_solving_data_analysis"
    domain_lower = domain_lower.replace("_and_", "_")

    mapping = {
        "algebra": QuestionDomain.ALGEBRA,
        "advanced_math": QuestionDomain.ADVANCED_MATH,
        "geometry_trigonometry": QuestionDomain.GEOMETRY_TRIGONOMETRY,
        "problem_solving_data_analysis": QuestionDomain.PROBLEM_SOLVING_DATA_ANALYSIS,
        "craft_structure": QuestionDomain.CRAFT_AND_STRUCTURE,
        "craft_and_structure": QuestionDomain.CRAFT_AND_STRUCTURE,
        "information_ideas": QuestionDomain.INFORMATION_AND_IDEAS,
        "information_and_ideas": QuestionDomain.INFORMATION_AND_IDEAS,
        "expression_ideas": QuestionDomain.EXPRESSION_OF_IDEAS,
        "expression_of_ideas": QuestionDomain.EXPRESSION_OF_IDEAS,
        "standard_english_conventions": QuestionDomain.STANDARD_ENGLISH_CONVENTIONS,
    }

    result = mapping.get(domain_lower)
    if result:
        return result

    # Substring fallback for unexpected formats (e.g. "reading_&_writing:_craft_structure")
    substring_map = {
        "algebra": QuestionDomain.ALGEBRA,
        "advanced_math": QuestionDomain.ADVANCED_MATH,
        "geometry": QuestionDomain.GEOMETRY_TRIGONOMETRY,
        "trigonometry": QuestionDomain.GEOMETRY_TRIGONOMETRY,
        "problem_solving": QuestionDomain.PROBLEM_SOLVING_DATA_ANALYSIS,
        "data_analysis": QuestionDomain.PROBLEM_SOLVING_DATA_ANALYSIS,
        "craft": QuestionDomain.CRAFT_AND_STRUCTURE,
        "information": QuestionDomain.INFORMATION_AND_IDEAS,
        "expression": QuestionDomain.EXPRESSION_OF_IDEAS,
        "convention": QuestionDomain.STANDARD_ENGLISH_CONVENTIONS,
    }
    for key, val in substring_map.items():
        if key in domain_lower:
            return val

    return None


def _validate_question(question) -> list[str]:
    """
    Validate an ExtractedQuestion and return list of validation errors.

    Checks:
    - R&W questions should have a passage (SAT R&W always includes passages)
    """
    from app.models.enums import QuestionDomain

    # Reading & Writing domains that require a passage
    rw_domains = {
        QuestionDomain.CRAFT_AND_STRUCTURE,
        QuestionDomain.INFORMATION_AND_IDEAS,
        QuestionDomain.EXPRESSION_OF_IDEAS,
        QuestionDomain.STANDARD_ENGLISH_CONVENTIONS,
    }

    errors = []

    # Check if R&W question is missing passage
    if question.domain in rw_domains and not question.passage_text:
        errors.append("Reading & Writing question missing passage text")

    # Check if domain looks like R&W based on keywords but is missing passage
    if not question.domain and question.question_text:
        text_lower = question.question_text.lower()
        rw_indicators = [
            "underlined", "sentence", "paragraph", "author", "passage",
            "which choice", "best completes", "text", "punctuation",
        ]
        if any(indicator in text_lower for indicator in rw_indicators) and not question.passage_text:
            errors.append("Question appears to be Reading & Writing but is missing passage")

    return errors


@celery_app.task(bind=True)
def cancel_ocr_job(self, job_id: int):
    """Cancel a running OCR job."""
    return run_async(_cancel_ocr_job_async(job_id))


async def _cancel_ocr_job_async(job_id: int):
    """Async implementation of cancel_ocr_job."""
    async with get_task_session_maker()() as db:
        result = await db.execute(
            select(OCRJob).where(OCRJob.id == job_id)
        )
        job = result.scalar_one_or_none()

        if not job:
            return {"error": f"Job {job_id} not found"}

        cancellable = [
            OCRJobStatus.PENDING, OCRJobStatus.PROCESSING,
            OCRJobStatus.ANALYZING, OCRJobStatus.EXTRACTING, OCRJobStatus.VALIDATING,
        ]
        if job.status not in cancellable:
            return {"error": f"Job {job_id} cannot be cancelled (status: {job.status})"}

        # Revoke celery task if running
        if job.celery_task_id:
            celery_app.control.revoke(job.celery_task_id, terminate=True)

        job.status = OCRJobStatus.CANCELLED
        await db.commit()

        return {"status": "cancelled", "job_id": job_id}


