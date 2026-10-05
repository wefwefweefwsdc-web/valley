"""Tests for the v2 sliding-window OCR pipeline."""

import asyncio
import io
import json

import pytest
from unittest.mock import AsyncMock, patch, MagicMock

from app.services.ocr_pipeline import (
    build_sliding_windows,
    dedup_merge_questions,
    validate_questions,
    crop_figure,
    EXTRACT_USER_PROMPT,
    ANSWER_GENERATION_PROMPT,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_client_mock(return_value: dict) -> AsyncMock:
    """Create a mock GeminiClient whose generate_json returns the given dict."""
    client = AsyncMock()
    client.generate_json = AsyncMock(return_value=return_value)
    return client


def _valid_mcq(
    num: int = 1,
    text: str = "What is $2+2$?",
    answer: str = "B",
    confidence: float = 0.95,
    passage: str | None = None,
    source_pages: list[int] | None = None,
) -> dict:
    q = {
        "question_number": num,
        "question_text": text,
        "question_type": "multiple_choice",
        "source_pages": source_pages or [1, 2, 3],
        "options": [
            {"id": "A", "text": "3"},
            {"id": "B", "text": "4"},
            {"id": "C", "text": "5"},
            {"id": "D", "text": "6"},
        ],
        "correct_answer": [answer],
        "confidence": confidence,
    }
    if passage:
        q["passage_text"] = passage
    return q


def _spr_question(num: int = 2, text: str = "What is $x$?") -> dict:
    return {
        "question_number": num,
        "question_text": text,
        "question_type": "student_produced_response",
        "options": None,
        "correct_answer": ["7"],
        "confidence": 0.9,
    }


# ---------------------------------------------------------------------------
# TestBuildSlidingWindows
# ---------------------------------------------------------------------------

class TestBuildSlidingWindows:

    def test_basic_windows(self):
        """3 pages with window_size=3 -> 1 window."""
        windows = build_sliding_windows(3, window_size=3, overlap=1)
        assert windows == [[1, 2, 3]]

    def test_five_pages(self):
        """5 pages -> 2 windows."""
        windows = build_sliding_windows(5, window_size=3, overlap=1)
        assert windows == [[1, 2, 3], [3, 4, 5]]

    def test_ten_pages(self):
        """10 pages -> 5 windows."""
        windows = build_sliding_windows(10, window_size=3, overlap=1)
        assert windows == [[1, 2, 3], [3, 4, 5], [5, 6, 7], [7, 8, 9], [9, 10]]

    def test_single_page(self):
        """1 page -> [[1]]."""
        windows = build_sliding_windows(1, window_size=3, overlap=1)
        assert windows == [[1]]

    def test_two_pages(self):
        """2 pages -> [[1, 2]]."""
        windows = build_sliding_windows(2, window_size=3, overlap=1)
        assert windows == [[1, 2]]

    def test_large_pdf(self):
        """50 pages -> 25 windows, every page covered."""
        windows = build_sliding_windows(50, window_size=3, overlap=1)
        assert len(windows) == 25

        # Every page from 1 to 50 must appear in at least one window
        all_pages = set()
        for w in windows:
            all_pages.update(w)
        assert all_pages == set(range(1, 51))

    def test_overlap_pages_appear_in_two_windows(self):
        """Overlap pages should appear in at least two windows."""
        windows = build_sliding_windows(10, window_size=3, overlap=1)
        # Overlap pages: 3, 5, 7, 9
        for overlap_page in [3, 5, 7, 9]:
            count = sum(1 for w in windows if overlap_page in w)
            assert count >= 2, f"Page {overlap_page} should appear in >= 2 windows, got {count}"


# ---------------------------------------------------------------------------
# TestDedupMergeQuestions
# ---------------------------------------------------------------------------

class TestDedupMergeQuestions:

    def test_no_duplicates(self):
        """Unique questions pass through unchanged."""
        questions = [_valid_mcq(num=1), _valid_mcq(num=2, text="Other Q")]
        result = dedup_merge_questions(questions)
        assert len(result) == 2
        assert result[0]["question_number"] == 1
        assert result[1]["question_number"] == 2

    def test_dedup_keeps_longer_passage(self):
        """Among duplicates, keeps the one with the longer passage_text."""
        q1 = _valid_mcq(num=5, passage="Short.")
        q2 = _valid_mcq(num=5, passage="A much longer passage text for context.")
        result = dedup_merge_questions([q1, q2])
        assert len(result) == 1
        assert result[0]["passage_text"] == "A much longer passage text for context."

    def test_dedup_keeps_one_with_answer(self):
        """Among duplicates, keeps the one that has correct_answer."""
        q_with_answer = _valid_mcq(num=3)
        q_no_answer = _valid_mcq(num=3)
        q_no_answer["correct_answer"] = None
        result = dedup_merge_questions([q_no_answer, q_with_answer])
        assert len(result) == 1
        assert result[0]["correct_answer"] == ["B"]

    def test_dedup_keeps_higher_confidence(self):
        """Among duplicates, keeps the one with higher confidence."""
        q_low = _valid_mcq(num=7, confidence=0.7)
        q_high = _valid_mcq(num=7, confidence=0.98)
        result = dedup_merge_questions([q_low, q_high])
        assert len(result) == 1
        assert result[0]["confidence"] == 0.98

    def test_dedup_keeps_complete_options(self):
        """Among duplicates, keeps the one with all 4 options over fewer."""
        q_complete = _valid_mcq(num=4)
        q_incomplete = _valid_mcq(num=4)
        q_incomplete["options"] = [
            {"id": "A", "text": "3"},
            {"id": "B", "text": "4"},
        ]
        result = dedup_merge_questions([q_incomplete, q_complete])
        assert len(result) == 1
        assert len(result[0]["options"]) == 4

    def test_sorted_by_question_number(self):
        """Output is sorted by question_number."""
        questions = [_valid_mcq(num=5), _valid_mcq(num=1, text="Q1"), _valid_mcq(num=3, text="Q3")]
        result = dedup_merge_questions(questions)
        assert [q["question_number"] for q in result] == [1, 3, 5]

    def test_questions_without_number_get_999(self):
        """Questions missing question_number sort to end with 999."""
        q_no_num = _valid_mcq(num=1)
        q_no_num.pop("question_number")
        q_normal = _valid_mcq(num=2, text="Normal Q")
        result = dedup_merge_questions([q_no_num, q_normal])
        # Normal question should come first
        assert result[0]["question_number"] == 2
        # Question without number gets 999
        assert result[1]["question_number"] == 999

    def test_same_number_different_modules_not_deduped(self):
        """Q1 from module 1 (pages 3-5) and Q1 from module 2 (pages 30-32) are DIFFERENT questions."""
        q1_mod1 = _valid_mcq(num=1, text="Module 1 Q1", source_pages=[3, 4, 5])
        q1_mod2 = _valid_mcq(num=1, text="Module 2 Q1", source_pages=[30, 31, 32])
        result = dedup_merge_questions([q1_mod1, q1_mod2])
        assert len(result) == 2  # NOT deduped — different pages

    def test_same_number_overlapping_pages_deduped(self):
        """Q5 from window [3,4,5] and Q5 from window [5,6,7] ARE the same question."""
        q1 = _valid_mcq(num=5, text="Same Q", passage="Short.", source_pages=[3, 4, 5])
        q2 = _valid_mcq(num=5, text="Same Q", passage="Longer passage here.", source_pages=[5, 6, 7])
        result = dedup_merge_questions([q1, q2])
        assert len(result) == 1  # Deduped — overlapping pages
        assert "Longer" in result[0]["passage_text"]  # Keeps longer passage


# ---------------------------------------------------------------------------
# TestPrompts
# ---------------------------------------------------------------------------

class TestPrompts:

    def test_extract_prompt_has_correct_domain_strings(self):
        """EXTRACT_USER_PROMPT must use correct domain strings (no 'and')."""
        assert "problem_solving_data_analysis" in EXTRACT_USER_PROMPT
        assert "problem_solving_and_data_analysis" not in EXTRACT_USER_PROMPT
        assert "geometry_trigonometry" in EXTRACT_USER_PROMPT
        assert "geometry_and_trigonometry" not in EXTRACT_USER_PROMPT

    def test_answer_prompt_exists(self):
        """ANSWER_GENERATION_PROMPT must be defined and non-empty."""
        assert ANSWER_GENERATION_PROMPT
        assert len(ANSWER_GENERATION_PROMPT) > 100
        assert "correct answer" in ANSWER_GENERATION_PROMPT.lower() or "correct_answer" in ANSWER_GENERATION_PROMPT


# ---------------------------------------------------------------------------
# TestValidateQuestions
# ---------------------------------------------------------------------------

class TestValidateQuestions:

    def test_auto_approved_when_perfect(self):
        """A valid question with answer and high confidence gets auto_approved=True."""
        q = _valid_mcq(num=1, confidence=0.98)
        result = validate_questions([q])
        assert len(result) == 1
        assert result[0]["auto_approved"] is True
        assert result[0]["validation_errors"] == []

    def test_not_auto_approved_low_confidence(self):
        """A question with low confidence does not get auto_approved."""
        q = _valid_mcq(num=1, confidence=0.8)
        result = validate_questions([q])
        assert len(result) == 1
        assert result[0]["auto_approved"] is False

    def test_not_auto_approved_no_answer(self):
        """A question without correct_answer does not get auto_approved."""
        q = _valid_mcq(num=1)
        q["correct_answer"] = None
        result = validate_questions([q])
        assert len(result) == 1
        assert result[0]["auto_approved"] is False

    def test_validation_errors_set(self):
        """Validation errors are populated from the validator."""
        q = {
            "question_number": 1,
            "question_text": "",  # empty -> error
            "question_type": "multiple_choice",
            "options": [
                {"id": "A", "text": "1"},
                {"id": "B", "text": "2"},
                {"id": "C", "text": "3"},
                {"id": "D", "text": "4"},
            ],
            "correct_answer": ["A"],
            "confidence": 0.95,
        }
        result = validate_questions([q])
        assert len(result) == 1
        assert len(result[0]["validation_errors"]) > 0
        assert result[0]["auto_approved"] is False


# ---------------------------------------------------------------------------
# crop_figure tests
# ---------------------------------------------------------------------------

class TestCropFigure:

    def test_crop_returns_bytes(self):
        """crop_figure returns JPEG bytes for a valid image and bbox."""
        from PIL import Image
        img = Image.new("RGB", (200, 100), color=(128, 128, 128))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        jpeg_bytes = buf.getvalue()

        result = crop_figure(jpeg_bytes, [0.1, 0.1, 0.9, 0.9])
        assert isinstance(result, bytes)
        assert len(result) > 0

    def test_crop_clamps_bbox(self):
        """Bbox values at boundary are handled without error."""
        from PIL import Image
        img = Image.new("RGB", (100, 100), color=(255, 0, 0))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        jpeg_bytes = buf.getvalue()

        result = crop_figure(jpeg_bytes, [0.0, 0.0, 1.0, 1.0])
        assert isinstance(result, bytes)
