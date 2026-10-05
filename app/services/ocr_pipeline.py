"""
V2 sliding-window OCR pipeline for SAT PDF extraction.

Pipeline stages:
  1. build_sliding_windows  – Create overlapping page windows
  2. extract_window          – Send each window to Gemini for structured extraction
  3. dedup_merge_questions   – Merge overlapping extractions, keep best version
  4. generate_answers_parallel – Generate answers/explanations for all questions
  5. validate_questions      – Run local validation, set auto_approved

The pipeline degrades gracefully: individual window or answer failures
are logged and skipped without crashing the whole batch.
"""

import asyncio
import base64
import io
import json
import logging
from collections import defaultdict
from typing import Any

from app.services.gemini_client import GeminiClient
from app.services.ocr_validator import validate_question

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Gemini response schemas (structured output guarantees)
# ---------------------------------------------------------------------------

EXTRACT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "questions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "question_number": {"type": "integer"},
                    "question_text": {"type": "string"},
                    "question_type": {
                        "type": "string",
                        "enum": ["multiple_choice", "student_produced_response"],
                    },
                    "options": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "text": {"type": "string"},
                                "has_image": {"type": "boolean"},
                            },
                            "required": ["id", "text"],
                        },
                        "nullable": True,
                    },
                    "correct_answer": {
                        "type": "array",
                        "items": {"type": "string"},
                        "nullable": True,
                    },
                    "explanation": {"type": "string", "nullable": True},
                    "passage_text": {"type": "string", "nullable": True},
                    "needs_image": {"type": "boolean"},
                    "image_description": {"type": "string", "nullable": True},
                    "domain": {"type": "string", "nullable": True},
                    "difficulty": {
                        "type": "string",
                        "enum": ["easy", "medium", "hard"],
                        "nullable": True,
                    },
                    "confidence": {"type": "number"},
                    "source_page": {
                        "type": "integer",
                        "description": "The page number where this question appears (from the pages provided)",
                    },
                },
                "required": [
                    "question_number",
                    "question_text",
                    "question_type",
                    "confidence",
                ],
            },
        },
    },
    "required": ["questions"],
}

ANSWER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "correct_answer": {"type": "array", "items": {"type": "string"}},
        "explanation": {"type": "string"},
        "difficulty": {"type": "string", "enum": ["easy", "medium", "hard"]},
        "domain": {"type": "string"},
        "skill_tags": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["correct_answer", "explanation", "difficulty", "domain", "skill_tags"],
}

# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------

EXTRACT_SYSTEM_PROMPT = (
    "You are a world-class SAT question extraction engine. "
    "You convert scanned test pages into perfectly structured JSON."
)

EXTRACT_USER_PROMPT = """\
Extract ALL SAT questions from the provided pages.

## Rules

### Question number
- question_number is the number PRINTED on the page (e.g. "12" from "12." or "Question 12").
- Do NOT invent or renumber questions. Use the exact number shown.

### Question text
- Reproduce the EXACT wording from the page.
- Wrap all math expressions in LaTeX: use $...$ for inline math.
  - Fractions: $\\frac{{a}}{{b}}$
  - Exponents: $x^{{2}}$, $x^{{n+1}}$
  - Square roots: $\\sqrt{{x}}$
  - Greek letters: $\\theta$, $\\pi$
  - Subscripts: $a_{{1}}$
- Preserve any question numbering (e.g. "12." or "Question 12").

### Tables
- Represent ALL tables (in questions, passages, or options) using Markdown table format.
- Use LaTeX inside table headers and cells where math appears.
- Example:
  | $x$ | $f(x)$ |
  |---|---|
  | $1$ | $3$ |
  | $2$ | $7$ |

### Multiple choice (MCQ)
- Exactly 4 options labeled A, B, C, D.
- Each option's "id" is the uppercase letter, "text" is the full option content.
- Do NOT include the letter label inside the text (e.g. text should be "42" not "A) 42").
- If an option contains a table, use Markdown table format in the text field.

### Student-produced response (SPR / grid-in)
- question_type = "student_produced_response"
- options = null
- correct_answer = list of acceptable string forms (e.g. ["4", "4.0", "4/1"])

### Passages — CRITICAL
- EVERY Reading & Writing question has a passage. You MUST put it in passage_text, NOT in question_text.
- passage_text = the text/paragraph that the question asks about. This is SEPARATE from the question itself.
- question_text = ONLY the actual question being asked (e.g., "Which choice completes the text with the most logical transition?")
- DO NOT merge the passage into question_text. They are separate fields.
- Include the FULL passage text in passage_text. Preserve paragraph breaks as \\n.
- Example:
  - passage_text: "The Hornbostel-Sachs system classifies musical instruments by how they produce sound..."
  - question_text: "Which choice completes the text with the most logical transition?"
  - NOT question_text: "Which choice completes the text with the most logical transition? The Hornbostel-Sachs system..."

### Correct answer
- If an answer key is visible, include correct_answer.
- If no answer is visible, set correct_answer = null.

### Domain classification
Choose one:
  Math: algebra, advanced_math, problem_solving_data_analysis, geometry_trigonometry
  R&W: craft_and_structure, information_and_ideas, expression_of_ideas, standard_english_conventions

### Difficulty
Estimate: easy, medium, or hard based on SAT difficulty norms.

### Images / Figures
- If a question requires a figure/diagram/graph/chart to solve, set needs_image = true.
- image_description: describe the figure briefly if one exists (e.g. "bar chart showing sales by quarter").
  Set to null if no figure is present.

### Options with images or tables
- If an option contains a graph, table, or image instead of plain text,
  set has_image = true on that option and describe the visual in the text field.
- If an option contains a table, represent it in the text using Markdown table format.
- Example: {"id": "A", "text": "| x | y |\\n|---|---|\\n| 1 | 2 |", "has_image": false}
- Example: {"id": "B", "text": "[Graph showing y = 2x + 1]", "has_image": true}

### Confidence
Rate your extraction confidence 0.0 - 1.0:
  1.0 = text is crystal clear, perfect extraction
  0.7 = some characters uncertain but structure is intact
  <0.5 = significant ambiguity

Return JSON matching the provided schema exactly.
"""

ANSWER_SYSTEM_PROMPT = (
    "You are an expert SAT tutor who has helped thousands of students score 1500+. "
    "You solve questions with perfect accuracy and provide clear explanations."
)

ANSWER_GENERATION_PROMPT = """\
You are an expert SAT tutor who has helped thousands of students score 1500+.

## Task
Solve the following SAT question. Show your reasoning step by step.

## Question
{question_text}

{passage_section}

{options_section}

## Instructions
1. Read the question and passage carefully
2. Work through the problem step by step
3. Select the correct answer
4. Explain WHY the correct answer is right (2-3 sentences)
5. Briefly explain why EACH wrong answer is wrong (1 sentence each)
6. Classify difficulty (easy/medium/hard) based on SAT norms
7. Classify domain (choose one):
   - Math: algebra, advanced_math, problem_solving_data_analysis, geometry_trigonometry
   - R&W: craft_and_structure, information_and_ideas, expression_of_ideas, standard_english_conventions
8. Assign 1-3 skill tags (e.g., "linear-equations", "vocabulary-in-context")

Return JSON matching the provided schema.
"""


# ---------------------------------------------------------------------------
# 1. Sliding window builder
# ---------------------------------------------------------------------------

def build_sliding_windows(
    total_pages: int,
    window_size: int = 3,
    overlap: int = 1,
) -> list[list[int]]:
    """
    Build overlapping page windows (1-indexed).

    Args:
        total_pages: Total number of pages in the PDF.
        window_size: Number of pages per window.
        overlap: Number of pages shared between consecutive windows.

    Returns:
        List of page-number lists, e.g. [[1,2,3], [3,4,5], ...].
        Every page appears in at least one window.
    """
    if total_pages <= 0:
        return []

    if total_pages <= window_size:
        return [list(range(1, total_pages + 1))]

    step = window_size - overlap
    windows: list[list[int]] = []

    start = 1
    while start <= total_pages:
        end = min(start + window_size - 1, total_pages)
        windows.append(list(range(start, end + 1)))
        if end == total_pages:
            break
        start += step

    return windows


# ---------------------------------------------------------------------------
# 2. Extract questions from a single window
# ---------------------------------------------------------------------------

async def extract_window(
    window: list[int],
    page_data: dict[int, dict],
    client: GeminiClient,
) -> list[dict]:
    """
    Extract structured SAT questions from a window of pages.

    Args:
        window: List of 1-indexed page numbers in this window.
        page_data: {page_num: {"text": str|None, "image_b64": str|None}}.
        client: GeminiClient instance.

    Returns:
        List of question dicts with source_pages injected.
        Returns [] on failure (never crashes the pipeline).
    """
    images: list[str] = []
    text_parts: list[str] = []

    for pn in sorted(window):
        pinfo = page_data.get(pn, {})
        img_b64 = pinfo.get("image_b64")
        if img_b64:
            images.append(img_b64)
        text = pinfo.get("text")
        if text:
            text_parts.append(f"--- Page {pn} (OCR text) ---\n{text}")

    prompt = EXTRACT_USER_PROMPT
    if text_parts:
        prompt += "\n\n## OCR Text (for reference — prefer the images)\n"
        prompt += "\n\n".join(text_parts)

    prompt += f"\n\nPages in this window: {window}"
    prompt += "\n\nIMPORTANT: For each question, set source_page to the page number where the question appears."

    max_retries = 2
    for attempt in range(max_retries + 1):
        try:
            result = await client.generate_json(
                prompt=prompt,
                system_prompt=EXTRACT_SYSTEM_PROMPT,
                images=images or None,
                response_schema=EXTRACT_SCHEMA,
                max_tokens=32768,
                timeout=300,
                thinking_level="MINIMAL",
                media_resolution="MEDIA_RESOLUTION_HIGH",
            )
            questions = result.get("questions", [])
            for q in questions:
                q["source_pages"] = list(window)
            return questions
        except json.JSONDecodeError:
            if attempt < max_retries:
                logger.warning(
                    "JSON parse failed for window %s, retry %d/%d",
                    window, attempt + 1, max_retries,
                )
                continue
            logger.error(
                "Extraction failed for window %s after %d retries (bad JSON)",
                window, max_retries,
            )
            return []
        except Exception:
            logger.exception("Extraction failed for window %s", window)
            return []


# ---------------------------------------------------------------------------
# 3. Dedup and merge overlapping extractions
# ---------------------------------------------------------------------------

def dedup_merge_questions(questions: list[dict]) -> list[dict]:
    """
    Deduplicate questions extracted from overlapping windows.

    SAT tests have multiple modules that restart numbering at 1, so we
    can't group by question_number alone.  Two questions are duplicates
    only when they share the same number AND their source page windows
    overlap (meaning they were extracted from the same part of the PDF).

    For true duplicates, selects the best version based on (priority):
      a. Has correct_answer (over no answer)
      b. Has all 4 options (over fewer)
      c. Longest passage_text
      d. Highest confidence

    Returns:
        Deduplicated list sorted by first source page, then question_number.
    """
    # Assign 999 to questions missing question_number
    for q in questions:
        if "question_number" not in q or q.get("question_number") is None:
            q["question_number"] = 999

    # Build duplicate groups: two questions are duplicates only if they
    # share the same question_number AND their source_pages overlap.
    result: list[dict] = []
    used: set[int] = set()  # indices already consumed

    for i, q in enumerate(questions):
        if i in used:
            continue

        candidates = [q]
        used.add(i)
        q_pages = set(q.get("source_pages", []))
        q_num = q["question_number"]

        # Find duplicates: same number + overlapping pages
        for j in range(i + 1, len(questions)):
            if j in used:
                continue
            other = questions[j]
            if other.get("question_number", 999) != q_num:
                continue
            other_pages = set(other.get("source_pages", []))
            if q_pages & other_pages:  # overlapping pages = same question
                candidates.append(other)
                used.add(j)

        best = max(candidates, key=_dedup_score)
        result.append(best)

    # Sort by first source page, then question number
    result.sort(key=lambda q: (
        min(q.get("source_pages", [999])),
        q.get("question_number", 999),
    ))

    return result


def _dedup_score(q: dict) -> tuple:
    """
    Scoring function for dedup: higher is better.

    Returns a tuple for lexicographic comparison:
      (has_answer, option_count, passage_length, confidence)
    """
    has_answer = 1 if q.get("correct_answer") else 0
    options = q.get("options") or []
    option_count = len(options)
    passage_length = len(q.get("passage_text") or "")
    confidence = q.get("confidence", 0)
    return (has_answer, option_count, passage_length, confidence)


# ---------------------------------------------------------------------------
# 4. Answer generation
# ---------------------------------------------------------------------------

async def generate_answer(
    question: dict,
    client: GeminiClient,
) -> dict:
    """
    Generate answer + explanation for ONE question.

    Uses ANSWER_SYSTEM_PROMPT and ANSWER_GENERATION_PROMPT with
    thinking_level="MEDIUM" for step-by-step reasoning.

    Returns:
        Dict with correct_answer, explanation, difficulty, domain, skill_tags.
        Returns {} on failure.
    """
    # Build passage section
    passage = question.get("passage_text")
    passage_section = f"## Passage\n{passage}" if passage else ""

    # Build options section
    options = question.get("options")
    if options:
        lines = ["## Options"]
        for opt in options:
            lines.append(f"{opt['id']}) {opt['text']}")
        options_section = "\n".join(lines)
    else:
        options_section = "(Student-produced response — no options)"

    prompt = ANSWER_GENERATION_PROMPT.format(
        question_text=question.get("question_text", ""),
        passage_section=passage_section,
        options_section=options_section,
    )

    try:
        result = await client.generate_json(
            prompt=prompt,
            system_prompt=ANSWER_SYSTEM_PROMPT,
            response_schema=ANSWER_SCHEMA,
            max_tokens=4096,
            timeout=60,
            thinking_level="MEDIUM",
            media_resolution="MEDIA_RESOLUTION_HIGH",
        )
        return result
    except Exception:
        logger.exception(
            "Answer generation failed for question %s",
            question.get("question_number", "?"),
        )
        return {}


async def generate_answers_parallel(
    questions: list[dict],
    client: GeminiClient,
    concurrency: int = 15,
) -> list[dict]:
    """
    Generate answers for ALL questions in parallel via asyncio.gather + Semaphore.

    Merges results (correct_answer, explanation, difficulty, domain, skill_tags)
    into each question. Sets needs_answer=False when answer is generated.

    Args:
        questions: List of question dicts.
        client: GeminiClient instance.
        concurrency: Max parallel answer generation calls.

    Returns:
        The same questions list with answers merged in.
    """
    semaphore = asyncio.Semaphore(concurrency)

    async def _generate_one(idx: int, q: dict) -> tuple[int, dict]:
        async with semaphore:
            result = await generate_answer(q, client)
            return idx, result

    tasks = [_generate_one(i, q) for i, q in enumerate(questions)]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    for item in results:
        if isinstance(item, Exception):
            logger.error("Answer generation task failed: %s", item)
            continue

        idx, answer_data = item
        if not answer_data:
            continue

        q = questions[idx]
        # Merge answer fields
        for key in ("correct_answer", "explanation", "difficulty", "domain", "skill_tags"):
            if key in answer_data:
                q[key] = answer_data[key]

        q["needs_answer"] = False

    return questions


# ---------------------------------------------------------------------------
# 5. Validate questions
# ---------------------------------------------------------------------------

def validate_questions(questions: list[dict]) -> list[dict]:
    """
    Run validate_question() from ocr_validator on each question.

    Sets auto_approved=True if:
      - No validation errors AND
      - Has correct_answer AND
      - confidence >= 0.95

    Returns:
        Questions with validation_errors and auto_approved fields set.
    """
    for q in questions:
        errors = validate_question(q)
        q["validation_errors"] = errors

        has_answer = bool(q.get("correct_answer"))
        high_confidence = (q.get("confidence", 0) >= 0.95)
        q["auto_approved"] = (not errors and has_answer and high_confidence)

    return questions


# ---------------------------------------------------------------------------
# Figure cropping utility
# ---------------------------------------------------------------------------

def crop_figure(page_image_bytes: bytes, bbox: list[float]) -> bytes:
    """
    Crop a figure from a page image using a normalised bounding box.

    Args:
        page_image_bytes: JPEG bytes of the full page.
        bbox: [x1, y1, x2, y2] normalised to 0-1 (top-left origin).

    Returns:
        JPEG bytes of the cropped region.
    """
    from PIL import Image

    x1, y1, x2, y2 = bbox

    img = Image.open(io.BytesIO(page_image_bytes))
    w, h = img.size

    # Convert normalised coords to pixel coords
    px1 = int(x1 * w)
    py1 = int(y1 * h)
    px2 = int(x2 * w)
    py2 = int(y2 * h)

    # Clamp to image bounds
    px1 = max(0, min(px1, w - 1))
    py1 = max(0, min(py1, h - 1))
    px2 = max(px1 + 1, min(px2, w))
    py2 = max(py1 + 1, min(py2, h))

    cropped = img.crop((px1, py1, px2, py2))

    buf = io.BytesIO()
    cropped.save(buf, format="JPEG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Backward-compatible aliases (removed in Task 4 when ocr_tasks.py is rewritten)
# ---------------------------------------------------------------------------

async def analyze_pdf(
    page_images: dict[int, bytes],
    client: GeminiClient | None = None,
) -> dict | None:
    """Deprecated: Phase 1 analysis replaced by sliding windows. Returns None."""
    logger.warning("analyze_pdf() is deprecated — use build_sliding_windows() instead")
    return None


def build_page_groups(
    page_map: dict | None,
    total_pages: int | None = None,
) -> list[dict]:
    """Deprecated: Use build_sliding_windows() instead."""
    logger.warning("build_page_groups() is deprecated — use build_sliding_windows() instead")
    count = total_pages or 0
    return [
        {"page_numbers": [pn], "figures": []}
        for pn in range(1, count + 1)
    ]


async def extract_page_group(
    group: dict,
    page_data: dict[int, dict],
    client: GeminiClient | None = None,
) -> list[dict]:
    """Deprecated: Use extract_window() instead."""
    logger.warning("extract_page_group() is deprecated — use extract_window() instead")
    client = client or GeminiClient()
    window = group.get("page_numbers", [])
    return await extract_window(window, page_data, client)


async def validate_and_fix(
    questions: list[dict],
    page_data: dict[int, dict],
    client: GeminiClient | None = None,
) -> list[dict]:
    """Deprecated: Use validate_questions() instead."""
    logger.warning("validate_and_fix() is deprecated — use validate_questions() instead")
    return validate_questions(questions)
