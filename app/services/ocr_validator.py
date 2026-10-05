"""
Phase 3 validation rules for extracted SAT questions.

Local validation (no API calls). Returns list of error strings.
Empty list = question is valid.
"""

import re

from app.core.config import settings

RW_DOMAINS = {
    "craft_and_structure",
    "information_and_ideas",
    "expression_of_ideas",
    "standard_english_conventions",
}


def validate_question(q: dict) -> list[str]:
    """
    Validate an extracted question dict against SAT structural rules.

    Returns list of error messages. Empty list = valid.
    """
    errors = []

    # 1. Question text must not be empty
    text = (q.get("question_text") or "").strip()
    if not text:
        errors.append("Question text is empty")

    # 2. MCQ must have exactly 4 options with IDs A-D
    qtype = q.get("question_type", "multiple_choice")
    options = q.get("options")

    if qtype == "multiple_choice":
        if not options or len(options) != 4:
            errors.append(f"MCQ must have exactly 4 options (found {len(options) if options else 0})")
        elif options:
            ids = {opt.get("id") for opt in options}
            if ids != {"A", "B", "C", "D"}:
                errors.append(f"MCQ option IDs must be A, B, C, D (found {sorted(ids)})")

            # Check for duplicate option text
            texts = [opt.get("text", "").strip() for opt in options]
            if len(set(texts)) < len(texts):
                errors.append("Duplicate option text detected")

            # Check for empty options
            empty = [opt["id"] for opt in options if not opt.get("text", "").strip()]
            if empty:
                errors.append(f"Empty option text for: {', '.join(empty)}")

    # 3. correct_answer must be present and valid
    answer = q.get("correct_answer")
    if not answer:
        errors.append("Missing correct_answer")
    elif qtype == "multiple_choice" and options:
        valid_ids = {opt.get("id") for opt in options}
        for a in answer:
            if a not in valid_ids:
                errors.append(f"correct_answer '{a}' not in options {sorted(valid_ids)}")

    # 4. LaTeX balance check (every $ has a closing $)
    all_text = text
    if options:
        all_text += " ".join(opt.get("text", "") for opt in options)

    # Count LaTeX $ pairs properly: find all $...$ blocks, remove them,
    # then check if any unpaired $ remain (ignoring currency like $50.00)
    # First remove matched $...$ pairs
    text_no_latex = re.sub(r'\$[^$]+\$', '', all_text)
    # Any remaining $ are unpaired — but ignore currency ($XX.XX)
    remaining_dollars = re.sub(r'\$\d[\d,.]*', '', text_no_latex)
    single_dollars = re.findall(r'\$', remaining_dollars)
    if len(single_dollars) % 2 != 0:
        errors.append("Unbalanced LaTeX delimiters (odd number of $ signs)")

    # 5. R&W domain must have passage
    domain = q.get("domain")
    passage = q.get("passage_text")
    if domain in RW_DOMAINS and not passage:
        errors.append("Reading & Writing question missing passage text")

    # 6. Confidence threshold
    confidence = q.get("confidence", 0)
    if confidence < settings.ocr_min_confidence:
        errors.append(f"Low confidence ({confidence:.0%}) below threshold ({settings.ocr_min_confidence:.0%})")

    return errors
