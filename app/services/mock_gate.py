"""What a student may see of a mock sitting, and when.

Decision D3 (mock-test-prompt.md): the scaled score is shown right after hand-in;
the answer review, domain bars, module tallies and percentiles stay hidden until
staff close the mock and release the review (or the mock opens its review on
hand-in). Difficulty words are never shown for a mock.
"""

from app.core.deps import is_admin
from app.models import Test, User

MOCK_DRAFT = "draft"
MOCK_OPEN = "active"
MOCK_CLOSED = "expired"
MOCK_STATUSES = (MOCK_DRAFT, MOCK_OPEN, MOCK_CLOSED)

RESULTS_HELD_DETAIL = (
    "Answers and explanations for this mock open once it closes and the review is released."
)


def is_student_view_of_mock(test: Test, user: User) -> bool:
    """A non-admin looking at a mock: difficulty and answer keys are never shown."""
    return bool(test.is_mock) and not is_admin(user)


def review_opens_on_submit(test: Test) -> bool:
    """NULL means the default: instant review for practice tests, held for mocks."""
    if test.review_on_submit is None:
        return not test.is_mock
    return test.review_on_submit


def review_open(test: Test) -> bool:
    """Whether finished students may see the review of this test."""
    if review_opens_on_submit(test):
        return True
    return test.mock_status == MOCK_CLOSED and test.review_released


def cohort_held(test: Test, user: User) -> bool:
    """True while percentiles and the taker count of a mock stay hidden from this user.

    They wait for the close even when the review opens at hand-in (R28, H16): while a
    mock is open, each shift in them would tell a student how the latest finisher did.
    """
    if not is_student_view_of_mock(test, user):
        return False
    return test.mock_status != MOCK_CLOSED or not review_open(test)


def results_held(test: Test, user: User, *, finished: bool = True) -> bool:
    """True while this user must not see the review, domain bars or percentiles of a mock.

    `finished` is whether the user's own attempt is over; mid-mock nothing is shown.
    """
    if not is_student_view_of_mock(test, user):
        return False
    return not finished or not review_open(test)
