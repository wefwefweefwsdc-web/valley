"""
Phase 0 of the mock brief: what a student can see and do while a mock is open, plus
the upload, header and escaping hotfixes that shipped with it.
"""

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.endpoints import attempts as attempts_endpoints
from app.api.v1.endpoints import uploads as uploads_endpoints
from app.core.images import MAX_IMAGE_BYTES
from app.models import Test, TestAttempt, User
from app.models.enums import AttemptStatus, TestType, UserRole
from app.schemas.mock_sitting import MockPaper
from app.services import email_service
from app.services.mock_gate import RESULTS_HELD_DETAIL
from tests.conftest import auth_headers

MOCK_CODE = "ABCD2345"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 32
# All a student's hand-in answers with: the paper, and no tally
PAPER_KEYS = set(MockPaper.model_fields)


@pytest.fixture
async def mock_sat(db_session: AsyncSession, test_full_sat: Test) -> Test:
    """The full SAT fixture turned into an open mock test."""
    test_full_sat.is_mock = True
    test_full_sat.mock_code = MOCK_CODE
    test_full_sat.mock_status = "active"
    await db_session.commit()
    return test_full_sat


async def close_mock(db_session: AsyncSession, test: Test, *, release: bool = True) -> None:
    """Close the mock and, by default, release its review as staff would."""
    test.mock_status = "expired"
    test.review_released = release
    await db_session.commit()


async def start(client: AsyncClient, token: str, test_id: int, **body) -> dict:
    """Join with the code, as a student does first, then start. The mocks here have no
    queue, so joining lets the student in; a join that fails leaves the start to answer."""
    await client.post(
        "/api/v1/mock/join", headers=auth_headers(token), json={"code": MOCK_CODE}
    )
    response = await client.post(
        "/api/v1/attempts",
        headers=auth_headers(token),
        json={"test_id": test_id, "access_code": MOCK_CODE, **body},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def submit_current_module(client: AsyncClient, token: str, attempt_id: int) -> dict:
    """A hand-in through the attempt routes: practice tests, and staff checking a mock."""
    module = await client.get(
        f"/api/v1/attempts/{attempt_id}/current-module", headers=auth_headers(token)
    )
    assert module.status_code == 200, module.text
    module = module.json()
    response = await client.post(
        f"/api/v1/attempts/{attempt_id}/submit-module",
        headers=auth_headers(token),
        json={
            "module_id": module["id"],
            "answers": [
                {"question_id": q["id"], "answer": "B", "time_spent_seconds": 20}
                for q in module["questions"]
            ],
            "time_spent_seconds": 600,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


async def get_paper(client: AsyncClient, token: str, test_id: int) -> dict:
    response = await client.get(f"/api/v1/mock/{test_id}/paper", headers=auth_headers(token))
    assert response.status_code == 200, response.text
    return response.json()


async def hand_in_paper(client: AsyncClient, token: str, test_id: int, answer: str = "B") -> dict:
    """A student's hand-in through the exam page: answer every question of the open module,
    save, then hand it in. A break on the way is cut short first."""
    paper = await get_paper(client, token, test_id)
    if paper["phase"] == "break":
        resumed = await client.post(
            f"/api/v1/mock/{test_id}/end-break", headers=auth_headers(token)
        )
        assert resumed.status_code == 200, resumed.text
        paper = resumed.json()
    assert paper["phase"] == "module", paper
    saved = await client.put(
        f"/api/v1/mock/{test_id}/answers",
        headers=auth_headers(token),
        json={
            "step": paper["step"],
            "answers": {str(q["position"]): answer for q in paper["questions"]},
        },
    )
    assert saved.status_code == 200, saved.text
    response = await client.post(
        f"/api/v1/mock/{test_id}/submit",
        headers=auth_headers(token),
        params={"step": paper["step"]},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def sit_whole_test(
    client: AsyncClient, token: str, test_id: int, *, staff: bool = False
) -> int:
    """Start and hand in every module: a student on the exam page, staff through the
    attempt routes."""
    attempt_id = (await start(client, token, test_id))["id"]
    for _ in range(4):
        if staff:
            done = (await submit_current_module(client, token, attempt_id))["test_completed"]
        else:
            done = (await hand_in_paper(client, token, test_id))["phase"] == "finished"
        if done:
            break
    else:
        pytest.fail("the test didn't finish after four modules")
    return attempt_id


async def get_attempt(client: AsyncClient, token: str, attempt_id: int) -> dict:
    response = await client.get(f"/api/v1/attempts/{attempt_id}", headers=auth_headers(token))
    assert response.status_code == 200, response.text
    return response.json()


# ===== Mid-mock: nothing that tells the student how they are doing =====


class TestMidMock:
    async def test_module_difficulty_is_hidden(
        self, client: AsyncClient, test_user, user_token, mock_sat
    ):
        await start(client, user_token, mock_sat.id)

        paper = await get_paper(client, user_token, mock_sat.id)
        assert paper["phase"] == "module"
        assert "difficulty" not in paper["module"]

        detail = await client.get(f"/api/v1/tests/{mock_sat.id}", headers=auth_headers(user_token))
        assert detail.status_code == 200
        assert {m["difficulty"] for m in detail.json()["modules"]} == {None}

    async def test_admin_and_practice_tests_still_see_difficulty(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
        test_full_sat,
    ):
        practice = await client.get(
            f"/api/v1/tests/{test_full_sat.id}", headers=auth_headers(user_token)
        )
        assert None not in {m["difficulty"] for m in practice.json()["modules"]}

        test_full_sat.is_mock = True
        test_full_sat.mock_code = MOCK_CODE
        test_full_sat.mock_status = "active"
        await db_session.commit()
        admin_view = await client.get(
            f"/api/v1/tests/{test_full_sat.id}", headers=auth_headers(admin_token)
        )
        assert None not in {m["difficulty"] for m in admin_view.json()["modules"]}

    async def test_submit_module_returns_no_tally(
        self, client: AsyncClient, test_user, user_token, mock_sat
    ):
        await start(client, user_token, mock_sat.id)

        submitted = await hand_in_paper(client, user_token, mock_sat.id)

        assert set(submitted) == PAPER_KEYS
        assert submitted["phase"] == "module"
        assert submitted["step"] == 1
        assert submitted["total_score"] is None

    async def test_admin_checking_a_mock_still_gets_the_tally(
        self, client: AsyncClient, test_admin, admin_token, mock_sat
    ):
        attempt_id = (await start(client, admin_token, mock_sat.id))["id"]

        submitted = await submit_current_module(client, admin_token, attempt_id)

        assert "module_score" in submitted
        assert "question_results" in submitted

    async def test_scope_and_extra_time_are_ignored(
        self, client: AsyncClient, test_user, user_token, mock_sat
    ):
        started = await start(
            client,
            user_token,
            mock_sat.id,
            config={"time_multiplier": 2, "scope": "math_only", "selected_module_id": None},
        )

        attempt = await get_attempt(client, user_token, started["id"])
        assert attempt["scope"] == "full"
        module = (await get_paper(client, user_token, mock_sat.id))["module"]
        assert module["section"] == "reading_writing"
        assert module["minutes"] == 32

    async def test_the_attempt_routes_send_a_student_to_the_paper(
        self, client: AsyncClient, test_user, user_token, mock_sat
    ):
        started = await start(client, user_token, mock_sat.id)
        moved = {"code": "use_mock_paper", "test_id": mock_sat.id}

        module = await client.get(
            f"/api/v1/attempts/{started['id']}/current-module", headers=auth_headers(user_token)
        )
        submitted = await client.post(
            f"/api/v1/attempts/{started['id']}/submit-module",
            headers=auth_headers(user_token),
            json={
                "module_id": started["current_module_id"],
                "answers": [],
                "time_spent_seconds": 60,
            },
        )

        assert module.status_code == submitted.status_code == 409
        assert module.json()["detail"] == submitted.json()["detail"] == moved
        # Nothing was handed in
        assert (await get_paper(client, user_token, mock_sat.id))["step"] == 0

    async def test_an_old_exam_link_to_a_finished_sitting_goes_to_the_paper(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, mock_sat
    ):
        started = await start(client, user_token, mock_sat.id)
        sitting = await db_session.get(TestAttempt, started["id"])
        sitting.status = AttemptStatus.COMPLETED
        await db_session.commit()

        module = await client.get(
            f"/api/v1/attempts/{sitting.id}/current-module", headers=auth_headers(user_token)
        )

        assert module.status_code == 409
        assert module.json()["detail"] == {"code": "use_mock_paper", "test_id": mock_sat.id}

    async def test_a_finished_practice_attempt_is_still_not_found(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, test_full_sat
    ):
        response = await client.post(
            "/api/v1/attempts", headers=auth_headers(user_token), json={"test_id": test_full_sat.id}
        )
        attempt = await db_session.get(TestAttempt, response.json()["id"])
        attempt.status = AttemptStatus.COMPLETED
        await db_session.commit()

        module = await client.get(
            f"/api/v1/attempts/{attempt.id}/current-module", headers=auth_headers(user_token)
        )

        assert module.status_code == 404

    async def test_a_practice_test_still_uses_the_attempt_routes(
        self, client: AsyncClient, test_user, user_token, test_full_sat
    ):
        response = await client.post(
            "/api/v1/attempts", headers=auth_headers(user_token), json={"test_id": test_full_sat.id}
        )
        assert response.status_code == 201, response.text
        assert response.json()["is_mock"] is False

        submitted = await submit_current_module(client, user_token, response.json()["id"])

        assert submitted["test_completed"] is False
        assert "module_score" in submitted

    async def test_cannot_abandon_or_delete_a_sitting(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, mock_sat
    ):
        attempt_id = (await start(client, user_token, mock_sat.id))["id"]

        abandoned = await client.post(
            f"/api/v1/attempts/{attempt_id}/abandon", headers=auth_headers(user_token)
        )
        deleted = await client.delete(
            f"/api/v1/attempts/{attempt_id}", headers=auth_headers(user_token)
        )

        assert abandoned.status_code == 409
        assert deleted.status_code == 409
        attempt = await db_session.get(TestAttempt, attempt_id)
        assert attempt is not None
        assert attempt.status == AttemptStatus.IN_PROGRESS


# ===== After hand-in: the score now, everything else once the mock closes =====


class TestResultsHeld:
    async def test_open_mock_shows_the_score_only(
        self, client: AsyncClient, test_user, user_token, mock_sat
    ):
        attempt_id = await sit_whole_test(client, user_token, mock_sat.id)

        attempt = await get_attempt(client, user_token, attempt_id)
        assert attempt["status"] == "completed"
        assert attempt["total_score"] is not None
        assert attempt["reading_writing_scaled_score"] is not None
        assert attempt["math_scaled_score"] is not None
        assert attempt["reading_writing_raw_score"] is None
        assert attempt["math_raw_score"] is None
        assert attempt["domain_breakdown"] is None
        assert attempt["module_results"] == []
        assert attempt["review_available"] is False

        review = await client.get(
            f"/api/v1/attempts/{attempt_id}/review", headers=auth_headers(user_token)
        )
        assert review.status_code == 403
        assert review.json()["detail"] == RESULTS_HELD_DETAIL

        practice = await client.post(
            f"/api/v1/attempts/{attempt_id}/practice-wrong", headers=auth_headers(user_token)
        )
        assert practice.status_code == 403

    async def test_everything_opens_when_the_mock_closes(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, mock_sat
    ):
        attempt_id = await sit_whole_test(client, user_token, mock_sat.id)

        # Closing alone keeps everything held until staff release the review
        await close_mock(db_session, mock_sat, release=False)
        attempt = await get_attempt(client, user_token, attempt_id)
        assert attempt["review_available"] is False
        assert attempt["domain_breakdown"] is None
        review = await client.get(
            f"/api/v1/attempts/{attempt_id}/review", headers=auth_headers(user_token)
        )
        assert review.status_code == 403

        await close_mock(db_session, mock_sat)
        attempt = await get_attempt(client, user_token, attempt_id)
        assert attempt["review_available"] is True
        assert attempt["domain_breakdown"]
        assert len(attempt["module_results"]) == 4
        # Students are never told which module 2 they were routed to
        assert all(mr.get("next_module_difficulty") is None for mr in attempt["module_results"])

        review = await client.get(
            f"/api/v1/attempts/{attempt_id}/review", headers=auth_headers(user_token)
        )
        assert review.status_code == 200
        modules = review.json()["modules"]
        assert {m["difficulty"] for m in modules} == {None}
        assert {q["difficulty"] for m in modules for q in m["questions"]} == {None}

    async def test_admin_reviews_while_open(
        self, client: AsyncClient, test_admin, admin_token, mock_sat
    ):
        attempt_id = await sit_whole_test(client, admin_token, mock_sat.id, staff=True)

        attempt = await get_attempt(client, admin_token, attempt_id)
        assert attempt["review_available"] is True
        review = await client.get(
            f"/api/v1/attempts/{attempt_id}/review", headers=auth_headers(admin_token)
        )
        assert review.status_code == 200

    async def test_one_sitting_per_student(
        self, client: AsyncClient, test_user, user_token, mock_sat
    ):
        await sit_whole_test(client, user_token, mock_sat.id)

        again = await client.post(
            "/api/v1/attempts",
            headers=auth_headers(user_token),
            json={"test_id": mock_sat.id, "access_code": MOCK_CODE},
        )

        assert again.status_code == 409

    async def test_score_email_holds_domains_and_skips_metadata(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        monkeypatch,
        test_user,
        user_token,
        mock_sat,
    ):
        sent: list[dict] = []

        async def fake_send(**kwargs):
            sent.append(kwargs)

        monkeypatch.setattr(attempts_endpoints, "send_score_report_html_email", fake_send)
        attempt_id = await sit_whole_test(client, user_token, mock_sat.id)
        # The row's JSON holds "_config" next to any per-domain tallies
        attempt = await db_session.get(TestAttempt, attempt_id)
        attempt.domain_breakdown = {
            **attempt.domain_breakdown,
            "algebra": {"correct": 3, "total": 4},
            "_note": "metadata",
        }
        await db_session.commit()

        async def email() -> dict:
            response = await client.post(
                f"/api/v1/attempts/{attempt_id}/report/email",
                headers=auth_headers(user_token),
                json={"email": "parent@example.com"},
            )
            assert response.status_code == 200, response.text
            return sent[-1]

        held = await email()
        assert held["domain_breakdown"] == []
        assert held["percentile"] is None

        await close_mock(db_session, mock_sat)
        released = await email()
        assert released["domain_breakdown"] == [{"domain": "algebra", "correct": 3, "total": 4}]


# ===== Admin and access-code rules =====


class TestMockAdmin:
    async def test_a_sat_mock_cannot_be_deleted(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token,
        test_admin, admin_token, mock_sat,
    ):
        await start(client, user_token, mock_sat.id)

        response = await client.delete(
            f"/api/v1/tests/{mock_sat.id}", headers=auth_headers(admin_token)
        )

        assert response.status_code == 409
        assert await db_session.get(Test, mock_sat.id) is not None

    async def test_an_unsat_mock_can_be_deleted(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token, mock_sat
    ):
        response = await client.delete(
            f"/api/v1/tests/{mock_sat.id}", headers=auth_headers(admin_token)
        )

        assert response.status_code in (200, 204)
        found = await db_session.execute(select(Test.id).where(Test.id == mock_sat.id))
        assert found.first() is None

    @pytest.mark.parametrize("change", ["draft", "expired", "unpublished", "not_mock", "wrong"])
    async def test_every_code_miss_looks_the_same(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, mock_sat,
        change,
    ):
        code = MOCK_CODE
        if change in ("draft", "expired"):
            mock_sat.mock_status = change
        elif change == "unpublished":
            mock_sat.is_published = False
        elif change == "not_mock":
            mock_sat.is_mock = False
        else:
            code = "ZZZZ9999"
        await db_session.commit()

        response = await client.post(
            "/api/v1/tests/access-by-code", headers=auth_headers(user_token), json={"code": code}
        )

        assert response.status_code == 404
        assert response.json()["detail"] == "Invalid or expired code"


# ===== Uploads, headers and escaping =====


class TestImageUploads:
    @pytest.fixture(autouse=True)
    def _upload_dir(self, monkeypatch, tmp_path):
        monkeypatch.setattr(uploads_endpoints, "UPLOAD_DIR", str(tmp_path))
        self.upload_dir = tmp_path

    async def upload(self, client: AsyncClient, token: str, content: bytes, name: str, kind: str):
        return await client.post(
            "/api/v1/uploads/image",
            headers=auth_headers(token),
            files={"file": (name, content, kind)},
        )

    @pytest.mark.parametrize(
        ("content", "ext"), [(PNG, "png"), (JPEG, "jpg"), (WEBP, "webp")]
    )
    async def test_images_keep_a_server_chosen_extension(
        self, client: AsyncClient, test_admin, admin_token, content, ext
    ):
        # The client's name and type are ignored: only the bytes decide
        response = await self.upload(client, admin_token, content, "evil.svg", "image/svg+xml")

        assert response.status_code == 200, response.text
        url = response.json()["url"]
        assert url.startswith("/static/uploads/")
        assert url.endswith(f".{ext}")
        saved = self.upload_dir / url.rsplit("/", 1)[1]
        assert saved.read_bytes() == content

    @pytest.mark.parametrize(
        ("content", "name", "kind"),
        [
            (b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
             "a.svg", "image/svg+xml"),
            (b"<html><script>alert(1)</script></html>", "a.png", "image/png"),
            (b"GIF89a" + b"\x00" * 16, "a.gif", "image/gif"),
            (b"", "a.png", "image/png"),
        ],
    )
    async def test_anything_else_is_refused(
        self, client: AsyncClient, test_admin, admin_token, content, name, kind
    ):
        response = await self.upload(client, admin_token, content, name, kind)

        assert response.status_code == 400
        assert list(self.upload_dir.iterdir()) == []

    async def test_oversize_is_refused(self, client: AsyncClient, test_admin, admin_token):
        content = PNG + b"\x00" * MAX_IMAGE_BYTES

        response = await self.upload(client, admin_token, content, "big.png", "image/png")

        assert response.status_code == 400
        assert "too large" in response.json()["detail"]
        assert list(self.upload_dir.iterdir()) == []

    async def test_students_cannot_upload(self, client: AsyncClient, test_user, user_token):
        response = await self.upload(client, user_token, PNG, "a.png", "image/png")

        assert response.status_code == 403


class TestSecurityHeaders:
    async def test_nosniff_everywhere(self, client: AsyncClient):
        response = await client.get("/health")

        assert response.headers["x-content-type-options"] == "nosniff"
        assert "content-security-policy" not in response.headers

    @pytest.mark.parametrize(
        "path",
        [
            "/static/uploads/missing.png",
            "/static/ocr/missing.png",
            # The generic /static mount also reaches uploads
            "/static//uploads/missing.png",
            "/static/other.svg",
        ],
    )
    async def test_user_content_is_sandboxed(self, client: AsyncClient, path):
        response = await client.get(path)

        assert response.headers["x-content-type-options"] == "nosniff"
        csp = response.headers["content-security-policy"]
        assert "sandbox" in csp
        assert "default-src 'none'" in csp


class TestEscaping:
    async def test_score_export_escapes_names_and_titles(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token
    ):
        student = User(
            email="x@example.com",
            password_hash="x",
            full_name="<img src=x onerror=alert(1)>",
            role=UserRole.STUDENT,
            is_active=True,
        )
        test = Test(
            title="<script>alert(2)</script>", test_type=TestType.FULL_TEST, is_published=True
        )
        db_session.add_all([student, test])
        await db_session.flush()
        finished = datetime.now(UTC)
        db_session.add(
            TestAttempt(
                user_id=student.id,
                test_id=test.id,
                status=AttemptStatus.COMPLETED,
                started_at=finished - timedelta(hours=2),
                completed_at=finished,
                total_score=1200,
                reading_writing_scaled_score=600,
                math_scaled_score=600,
            )
        )
        await db_session.commit()

        response = await client.get(
            "/api/v1/analytics/admin/score-analytics/export",
            headers=auth_headers(admin_token),
            params={"format": "pdf"},
        )

        assert response.status_code == 200, response.text
        assert "<img src=x" not in response.text
        assert "<script>alert(2)" not in response.text
        assert "&lt;img src=x onerror=alert(1)&gt;" in response.text
        assert "&lt;script&gt;alert(2)&lt;/script&gt;" in response.text

    async def test_score_email_escapes_the_student_name(self, monkeypatch):
        sent: list[str] = []

        async def fake_send(to: str, subject: str, html_body: str) -> None:
            sent.append(html_body)

        monkeypatch.setattr(email_service, "_send_email", fake_send)

        await email_service.send_score_report_html_email(
            to="parent@example.com",
            attempt_id=1,
            student_name='<a href="https://evil.example">Claim prize</a>',
            test_title="<b>Mock</b>",
            completed_at="September 28, 2026",
            total_score=1200,
            rw_score=600,
            math_score=600,
            percentile=None,
            domain_breakdown=[],
        )

        assert len(sent) == 1
        assert "&lt;a href=&quot;https://evil.example&quot;&gt;Claim prize&lt;/a&gt;" in sent[0]
        assert '<a href="https://evil.example">' not in sent[0]
        assert "<b>Mock</b>" not in sent[0]
