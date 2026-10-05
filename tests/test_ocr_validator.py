"""Tests for OCR question validation rules."""
import pytest
from app.services.ocr_validator import validate_question


class TestValidateQuestion:

    def test_valid_mcq_passes(self):
        q = {
            "question_text": "What is $2 + 2$?",
            "question_type": "multiple_choice",
            "options": [
                {"id": "A", "text": "3"},
                {"id": "B", "text": "4"},
                {"id": "C", "text": "5"},
                {"id": "D", "text": "6"},
            ],
            "correct_answer": ["B"],
            "confidence": 0.95,
        }
        errors = validate_question(q)
        assert errors == []

    def test_mcq_missing_options(self):
        q = {
            "question_text": "What is $x$?",
            "question_type": "multiple_choice",
            "options": [
                {"id": "A", "text": "1"},
                {"id": "B", "text": "2"},
            ],
            "correct_answer": ["A"],
            "confidence": 0.9,
        }
        errors = validate_question(q)
        assert any("4 options" in e for e in errors)

    def test_empty_question_text(self):
        q = {
            "question_text": "",
            "question_type": "multiple_choice",
            "options": [{"id": "A", "text": "1"}, {"id": "B", "text": "2"},
                        {"id": "C", "text": "3"}, {"id": "D", "text": "4"}],
            "correct_answer": ["A"],
            "confidence": 0.9,
        }
        errors = validate_question(q)
        assert any("empty" in e.lower() for e in errors)

    def test_unbalanced_latex(self):
        q = {
            "question_text": "If $x + 3 = 7, what is x?",
            "question_type": "multiple_choice",
            "options": [{"id": "A", "text": "1"}, {"id": "B", "text": "2"},
                        {"id": "C", "text": "3"}, {"id": "D", "text": "4"}],
            "correct_answer": ["D"],
            "confidence": 0.9,
        }
        errors = validate_question(q)
        assert any("LaTeX" in e for e in errors)

    def test_correct_answer_not_in_options(self):
        q = {
            "question_text": "Choose one:",
            "question_type": "multiple_choice",
            "options": [{"id": "A", "text": "1"}, {"id": "B", "text": "2"},
                        {"id": "C", "text": "3"}, {"id": "D", "text": "4"}],
            "correct_answer": ["E"],
            "confidence": 0.9,
        }
        errors = validate_question(q)
        assert any("not in options" in e.lower() for e in errors)

    def test_rw_domain_missing_passage(self):
        q = {
            "question_text": "What does the author imply?",
            "question_type": "multiple_choice",
            "options": [{"id": "A", "text": "1"}, {"id": "B", "text": "2"},
                        {"id": "C", "text": "3"}, {"id": "D", "text": "4"}],
            "correct_answer": ["A"],
            "domain": "craft_and_structure",
            "passage_text": None,
            "confidence": 0.9,
        }
        errors = validate_question(q)
        assert any("passage" in e.lower() for e in errors)

    def test_spr_valid_without_options(self):
        q = {
            "question_text": "What is the value of $x$?",
            "question_type": "student_produced_response",
            "options": None,
            "correct_answer": ["4", "4.0"],
            "confidence": 0.9,
        }
        errors = validate_question(q)
        assert errors == []

    def test_duplicate_options(self):
        q = {
            "question_text": "Choose:",
            "question_type": "multiple_choice",
            "options": [{"id": "A", "text": "Same"}, {"id": "B", "text": "Same"},
                        {"id": "C", "text": "Other"}, {"id": "D", "text": "More"}],
            "correct_answer": ["A"],
            "confidence": 0.9,
        }
        errors = validate_question(q)
        assert any("duplicate" in e.lower() for e in errors)

    def test_low_confidence(self):
        q = {
            "question_text": "What?",
            "question_type": "multiple_choice",
            "options": [{"id": "A", "text": "1"}, {"id": "B", "text": "2"},
                        {"id": "C", "text": "3"}, {"id": "D", "text": "4"}],
            "correct_answer": ["A"],
            "confidence": 0.3,
        }
        errors = validate_question(q)
        assert any("confidence" in e.lower() for e in errors)
