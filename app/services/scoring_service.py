"""
SAT Scoring Service

Simple scoring: 800 - (wrong_answers * points_per_wrong)
Each wrong answer deducts points proportionally across the 200-800 range.
"""

from dataclasses import dataclass

from app.models.enums import SATSection


@dataclass
class SectionScore:
    raw_score: int
    max_raw_score: int
    scaled_score: int
    percentile: float | None = None


@dataclass
class TotalScore:
    reading_writing: SectionScore
    math: SectionScore
    total_scaled: int
    percentile: float | None = None


def calculate_scaled_score(correct: int, total: int) -> int:
    """Calculate scaled score: 800 minus penalty per wrong answer."""
    if total == 0:
        return 200
    wrong = total - correct
    points_per_wrong = 600 / total  # 600 = range from 200 to 800
    scaled = 800 - (wrong * points_per_wrong)
    scaled = round(scaled / 10) * 10  # SAT scores are multiples of 10
    return max(200, min(800, scaled))


def calculate_section_score(
    raw_score: int,
    max_raw_score: int,
    section: SATSection,
) -> SectionScore:
    """Calculate scaled score for a section."""
    return SectionScore(
        raw_score=raw_score,
        max_raw_score=max_raw_score,
        scaled_score=calculate_scaled_score(raw_score, max_raw_score),
    )


def calculate_total_score(
    rw_raw: int,
    rw_max: int,
    math_raw: int,
    math_max: int,
) -> TotalScore:
    """Calculate complete SAT score."""
    rw_score = calculate_section_score(rw_raw, rw_max, SATSection.READING_WRITING)
    math_score = calculate_section_score(math_raw, math_max, SATSection.MATH)

    total = rw_score.scaled_score + math_score.scaled_score

    return TotalScore(
        reading_writing=rw_score,
        math=math_score,
        total_scaled=total,
    )


# Percentile lookup (approximate, from College Board data)
PERCENTILE_TABLE = {
    400: 1,
    500: 5,
    600: 15,
    700: 25,
    800: 40,
    900: 50,
    1000: 60,
    1100: 70,
    1200: 80,
    1300: 90,
    1400: 95,
    1500: 99,
    1600: 99.9,
}


def get_percentile(total_score: int) -> float:
    """Get approximate percentile for a total score."""
    sorted_scores = sorted(PERCENTILE_TABLE.keys())

    if total_score <= sorted_scores[0]:
        return 1.0

    if total_score >= sorted_scores[-1]:
        return 99.9

    for i, score in enumerate(sorted_scores[:-1]):
        next_score = sorted_scores[i + 1]
        if score <= total_score < next_score:
            ratio = (total_score - score) / (next_score - score)
            percentile_range = PERCENTILE_TABLE[next_score] - PERCENTILE_TABLE[score]
            return PERCENTILE_TABLE[score] + ratio * percentile_range

    return 50.0
