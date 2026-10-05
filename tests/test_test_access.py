"""
Tests that students never see answers or mock access codes, and that a mock
test can only be started with its access code.
"""

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Test
from tests.conftest import auth_headers

MOCK_CODE = "ABCD2345"


@pytest.fixture
async def mock_sat(db_session: AsyncSession, test_full_sat: Test) -> Test:
    """The full SAT fixture turned into an active mock test."""
    test_full_sat.is_mock = True
    test_full_sat.mock_code = MOCK_CODE
    test_full_sat.mock_status = "active"
    await db_session.commit()
    return test_full_sat


def _start_body(test_id: int, access_code: str | None = None) -> dict:
    return {
        "test_id": test_id,
        "access_code": access_code,
        "config": {"time_multiplier": 1, "scope": "full", "selected_module_id": None},
    }


class TestNoAnswerLeak:
    @pytest.mark.asyncio
    async def test_student_detail_has_no_questions(
        self, client: AsyncClient, test_user, user_token, test_full_sat
    ):
        response = await client.get(
            f"/api/v1/tests/{test_full_sat.id}", headers=auth_headers(user_token)
        )

        assert response.status_code == 200
        body = response.text
        assert "correct_answer" not in body
        assert "explanation" not in body
        data = response.json()
        assert data["mock_code"] is None
        assert data["modules"]
        for module in data["modules"]:
            assert "questions" not in module
            assert module["question_count"] > 0
        assert data["total_questions"] == sum(m["question_count"] for m in data["modules"])

    @pytest.mark.asyncio
    async def test_admin_detail_keeps_questions(
        self, client: AsyncClient, test_admin, admin_token, test_full_sat
    ):
        response = await client.get(
            f"/api/v1/tests/{test_full_sat.id}", headers=auth_headers(admin_token)
        )

        assert response.status_code == 200
        modules = response.json()["modules"]
        assert any(m["questions"] for m in modules)
        assert "correct_answer" in modules[0]["questions"][0]

    @pytest.mark.asyncio
    async def test_student_list_hides_mocks(
        self, client: AsyncClient, test_user, user_token, mock_sat
    ):
        response = await client.get("/api/v1/tests", headers=auth_headers(user_token))

        assert response.status_code == 200
        assert MOCK_CODE not in response.text
        assert all(item["id"] != mock_sat.id for item in response.json()["items"])

    @pytest.mark.asyncio
    async def test_access_by_code_does_not_echo_code(
        self, client: AsyncClient, test_user, user_token, mock_sat
    ):
        response = await client.post(
            "/api/v1/tests/access-by-code",
            headers=auth_headers(user_token),
            json={"code": MOCK_CODE},
        )

        assert response.status_code == 200
        assert response.json()["id"] == mock_sat.id
        assert response.json()["mock_code"] is None

    @pytest.mark.asyncio
    async def test_access_by_code_to_unpublished_mock(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, mock_sat
    ):
        mock_sat.is_published = False
        await db_session.commit()

        response = await client.post(
            "/api/v1/tests/access-by-code",
            headers=auth_headers(user_token),
            json={"code": MOCK_CODE},
        )

        # Same answer as a wrong code, so the endpoint never confirms that a code exists
        assert response.status_code == 404
        assert response.json()["detail"] == "Invalid or expired code"


class TestMockAccessCode:
    @pytest.mark.asyncio
    async def test_start_without_code_is_not_found(
        self, client: AsyncClient, test_user, user_token, mock_sat
    ):
        by_query = await client.post(
            "/api/v1/attempts",
            headers=auth_headers(user_token),
            params={"test_id": mock_sat.id},
        )
        by_body = await client.post(
            "/api/v1/attempts", headers=auth_headers(user_token), json=_start_body(mock_sat.id)
        )

        # The same answer as a test that does not exist
        assert by_query.status_code == 404
        assert by_body.status_code == 404

    @pytest.mark.asyncio
    async def test_start_with_wrong_code_is_not_found(
        self, client: AsyncClient, test_user, user_token, mock_sat
    ):
        response = await client.post(
            "/api/v1/attempts",
            headers=auth_headers(user_token),
            json=_start_body(mock_sat.id, "WRONG999"),
        )

        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_start_with_code_on_inactive_mock_is_forbidden(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, mock_sat
    ):
        mock_sat.mock_status = "draft"
        await db_session.commit()

        response = await client.post(
            "/api/v1/attempts",
            headers=auth_headers(user_token),
            json=_start_body(mock_sat.id, MOCK_CODE),
        )

        assert response.status_code == 403

    @pytest.mark.asyncio
    async def test_start_with_code_then_resume_without_it(
        self, client: AsyncClient, test_user, user_token, mock_sat
    ):
        # A mock with no queue lets the student in on joining
        joined = await client.post(
            "/api/v1/mock/join", headers=auth_headers(user_token), json={"code": MOCK_CODE}
        )
        assert joined.status_code == 200, joined.text
        started = await client.post(
            "/api/v1/attempts",
            headers=auth_headers(user_token),
            json=_start_body(mock_sat.id, MOCK_CODE.lower()),
        )
        assert started.status_code == 201

        resumed = await client.post(
            "/api/v1/attempts",
            headers=auth_headers(user_token),
            params={"test_id": mock_sat.id},
        )
        assert resumed.status_code == 201
        assert resumed.json()["id"] == started.json()["id"]

    @pytest.mark.asyncio
    async def test_admin_starts_mock_without_code(
        self, client: AsyncClient, test_admin, admin_token, mock_sat
    ):
        response = await client.post(
            "/api/v1/attempts",
            headers=auth_headers(admin_token),
            params={"test_id": mock_sat.id},
        )

        assert response.status_code == 201
