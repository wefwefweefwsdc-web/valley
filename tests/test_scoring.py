"""
Tests for SAT scoring service.
"""

from app.models.enums import SATSection
from app.services.scoring_service import (
    calculate_scaled_score,
    calculate_section_score,
    calculate_total_score,
    get_percentile,
)


class TestScaledScore:
    """Tests for the core scoring formula: 800 - (wrong * points_per_wrong)."""

    def test_perfect_score(self):
        assert calculate_scaled_score(44, 44) == 800

    def test_zero_correct(self):
        assert calculate_scaled_score(0, 44) == 200

    def test_half_correct(self):
        assert calculate_scaled_score(22, 44) == 500

    def test_one_wrong(self):
        # 44 questions, 1 wrong: 800 - (1 * 600/44) = 800 - 13.6 → round to 790
        score = calculate_scaled_score(43, 44)
        assert score == 790

    def test_empty_total(self):
        assert calculate_scaled_score(0, 0) == 200

    def test_different_totals_same_ratio(self):
        # Same % correct should give same score regardless of question count
        score_20 = calculate_scaled_score(10, 20)
        score_40 = calculate_scaled_score(20, 40)
        assert score_20 == score_40 == 500


class TestSectionScoring:
    """Tests for section score calculation."""

    def test_reading_writing_perfect_score(self):
        score = calculate_section_score(
            raw_score=54, max_raw_score=54, section=SATSection.READING_WRITING,
        )
        assert score.raw_score == 54
        assert score.scaled_score == 800

    def test_reading_writing_zero_score(self):
        score = calculate_section_score(
            raw_score=0, max_raw_score=54, section=SATSection.READING_WRITING,
        )
        assert score.raw_score == 0
        assert score.scaled_score == 200

    def test_math_perfect_score(self):
        score = calculate_section_score(
            raw_score=44, max_raw_score=44, section=SATSection.MATH,
        )
        assert score.raw_score == 44
        assert score.scaled_score == 800

    def test_math_average_score(self):
        score = calculate_section_score(
            raw_score=22, max_raw_score=44, section=SATSection.MATH,
        )
        assert score.raw_score == 22
        assert score.scaled_score == 500


class TestTotalScoring:
    """Tests for total score calculation."""

    def test_total_score_perfect(self):
        score = calculate_total_score(rw_raw=54, rw_max=54, math_raw=44, math_max=44)
        assert score.total_scaled == 1600

    def test_total_score_minimum(self):
        score = calculate_total_score(rw_raw=0, rw_max=54, math_raw=0, math_max=44)
        assert score.total_scaled == 400

    def test_total_score_average(self):
        score = calculate_total_score(rw_raw=27, rw_max=54, math_raw=22, math_max=44)
        assert score.total_scaled == 1000


class TestPercentile:
    """Tests for percentile calculation."""

    def test_percentile_perfect_score(self):
        assert get_percentile(1600) >= 99

    def test_percentile_average_score(self):
        percentile = get_percentile(1000)
        assert 50 <= percentile <= 70

    def test_percentile_low_score(self):
        assert get_percentile(500) <= 10

    def test_percentile_interpolation(self):
        p_lower = get_percentile(1000)
        p_middle = get_percentile(1050)
        p_upper = get_percentile(1100)
        assert p_lower <= p_middle <= p_upper


class TestScoreConsistency:
    """Tests for score consistency and edge cases."""

    def test_score_increases_with_raw(self):
        previous_score = 0
        for raw in range(0, 55, 5):
            score = calculate_section_score(
                raw_score=raw, max_raw_score=54, section=SATSection.READING_WRITING,
            )
            assert score.scaled_score >= previous_score
            previous_score = score.scaled_score

    def test_score_bounds(self):
        for raw in range(0, 55):
            score = calculate_section_score(
                raw_score=raw, max_raw_score=54, section=SATSection.READING_WRITING,
            )
            assert 200 <= score.scaled_score <= 800

        for raw in range(0, 45):
            score = calculate_section_score(
                raw_score=raw, max_raw_score=44, section=SATSection.MATH,
            )
            assert 200 <= score.scaled_score <= 800

    def test_total_score_bounds(self):
        score = calculate_total_score(rw_raw=54, rw_max=54, math_raw=44, math_max=44)
        assert 400 <= score.total_scaled <= 1600

        score = calculate_total_score(rw_raw=0, rw_max=54, math_raw=0, math_max=44)
        assert 400 <= score.total_scaled <= 1600
