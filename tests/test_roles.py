"""
Tests for the super admin and marketing roles: who may manage whom, and who sees phone numbers.
"""

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import create_access_token, hash_password
from app.models import User
from app.models.enums import UserRole
from tests.conftest import auth_headers

PRIVILEGED_ONLY = "Only the super admin can manage admin and marketing accounts"


@pytest_asyncio.fixture
async def session(db_session: AsyncSession) -> AsyncSession:
    # Production sessions don't autoflush; make the tests just as strict
    db_session.sync_session.autoflush = False
    return db_session


async def make_user(session: AsyncSession, email: str, role: UserRole, **fields) -> User:
    user = User(
        email=email,
        password_hash=hash_password("Test1234!"),
        full_name=email.split("@")[0].title(),
        role=role,
        **{"is_active": True, "is_verified": True, **fields},
    )
    session.add(user)
    await session.commit()
    return user


async def reload(session: AsyncSession, user: User) -> None:
    # The app's get_db commits after every request; the test override doesn't
    await session.commit()
    await session.refresh(user)


def token_for(user: User) -> str:
    return create_access_token(subject=user.id, additional_claims={"role": user.role.value})


class TestAccess:
    async def test_super_admin_passes_admin_only_routes(
        self, client: AsyncClient, super_admin_token
    ):
        h = auth_headers(super_admin_token)
        for url in ["/api/v1/users", "/api/v1/analytics/admin/users", "/api/v1/tests/admin/all"]:
            r = await client.get(url, headers=h)
            assert r.status_code == 200, url

    async def test_marketing_cannot_use_admin_routes(self, client: AsyncClient, marketing_token):
        h = auth_headers(marketing_token)
        for url in ["/api/v1/users", "/api/v1/analytics/admin/users", "/api/v1/tests/admin/all"]:
            r = await client.get(url, headers=h)
            assert r.status_code == 403, url

    async def test_admin_cannot_use_marketing_area(
        self, client: AsyncClient, admin_token, test_user
    ):
        h = auth_headers(admin_token)
        for url in [
            "/api/v1/marketing/overview",
            "/api/v1/marketing/students",
            "/api/v1/marketing/students/export.csv",
            f"/api/v1/marketing/students/{test_user.id}",
            "/api/v1/referrals/admin/campaigns",
        ]:
            r = await client.get(url, headers=h)
            assert r.status_code == 403, url
        r = await client.patch(
            f"/api/v1/marketing/students/{test_user.id}",
            json={"marketing_status": "contacted"},
            headers=h,
        )
        assert r.status_code == 403

    async def test_marketing_and_super_admin_use_referral_admin(
        self, client: AsyncClient, marketing_token, super_admin_token
    ):
        for token in (marketing_token, super_admin_token):
            r = await client.get("/api/v1/referrals/admin/campaigns", headers=auth_headers(token))
            assert r.status_code == 200

    async def test_role_distribution_counts_every_role(
        self, client: AsyncClient, admin_token, test_user, test_marketing, test_super_admin
    ):
        r = await client.get("/api/v1/analytics/admin/users", headers=auth_headers(admin_token))
        assert r.status_code == 200
        assert r.json()["role_distribution"] == {
            "student": 1,
            "teacher": 0,
            "admin": 1,
            "super_admin": 1,
            "marketing": 1,
        }


class TestCreateUsers:
    @pytest.mark.parametrize("role", ["admin", "super_admin", "marketing"])
    async def test_admin_cannot_create_privileged(
        self, client: AsyncClient, admin_token, role: str
    ):
        r = await client.post(
            "/api/v1/users",
            json={"email": f"{role}@new.com", "password": "Secure123!", "role": role},
            headers=auth_headers(admin_token),
        )
        assert r.status_code == 403
        assert r.json() == {"detail": PRIVILEGED_ONLY}

    @pytest.mark.parametrize("role", ["student", "teacher"])
    async def test_admin_creates_regular_users(self, client: AsyncClient, admin_token, role: str):
        r = await client.post(
            "/api/v1/users",
            json={"email": f"{role}@new.com", "password": "Secure123!", "role": role},
            headers=auth_headers(admin_token),
        )
        assert r.status_code == 201
        assert r.json()["role"] == role

    @pytest.mark.parametrize("role", ["admin", "super_admin", "marketing"])
    async def test_super_admin_creates_privileged(
        self, client: AsyncClient, super_admin_token, role: str
    ):
        r = await client.post(
            "/api/v1/users",
            json={
                "email": f"{role}@new.com",
                "password": "Secure123!",
                "role": role,
                "phone": "+998 90 555 44 33",
            },
            headers=auth_headers(super_admin_token),
        )
        assert r.status_code == 201
        assert r.json()["role"] == role
        assert r.json()["phone"] == "+998905554433"


class TestManagePrivilegedUsers:
    @pytest.mark.parametrize("role", [UserRole.SUPER_ADMIN, UserRole.MARKETING, UserRole.ADMIN])
    async def test_admin_cannot_touch_privileged_user(
        self, client: AsyncClient, session, admin_token, role: UserRole
    ):
        target = await make_user(session, "target@test.com", role)
        h = auth_headers(admin_token)
        url = f"/api/v1/users/{target.id}"

        for body in ({"full_name": "Renamed"}, {"is_active": False}, {"role": "student"}):
            r = await client.patch(url, json=body, headers=h)
            assert r.status_code == 403, body
            assert r.json() == {"detail": PRIVILEGED_ONLY}

        r = await client.delete(url, headers=h)
        assert r.status_code == 403
        await reload(session, target)
        assert target.role == role
        assert target.is_active is True
        assert target.full_name == "Target"

    async def test_admin_cannot_edit_self_through_admin_route(
        self, client: AsyncClient, admin_token, test_admin
    ):
        r = await client.patch(
            f"/api/v1/users/{test_admin.id}",
            json={"role": "super_admin"},
            headers=auth_headers(admin_token),
        )
        assert r.status_code == 403

    @pytest.mark.parametrize("role", ["admin", "marketing", "super_admin"])
    async def test_admin_cannot_promote(
        self, client: AsyncClient, admin_token, test_user, role: str
    ):
        r = await client.patch(
            f"/api/v1/users/{test_user.id}",
            json={"role": role},
            headers=auth_headers(admin_token),
        )
        assert r.status_code == 403

    async def test_admin_manages_students(self, client: AsyncClient, admin_token, test_user):
        h = auth_headers(admin_token)
        r = await client.patch(
            f"/api/v1/users/{test_user.id}",
            json={"full_name": "Renamed", "role": "teacher"},
            headers=h,
        )
        assert r.status_code == 200
        assert r.json()["role"] == "teacher"
        assert (await client.delete(f"/api/v1/users/{test_user.id}", headers=h)).status_code == 204

    async def test_super_admin_manages_privileged_users(
        self, client: AsyncClient, session, super_admin_token, test_marketing, test_admin
    ):
        h = auth_headers(super_admin_token)
        r = await client.patch(
            f"/api/v1/users/{test_marketing.id}", json={"full_name": "Sales"}, headers=h
        )
        assert r.status_code == 200
        assert r.json()["full_name"] == "Sales"

        r = await client.patch(
            f"/api/v1/users/{test_admin.id}", json={"role": "teacher"}, headers=h
        )
        assert r.status_code == 200
        assert r.json()["role"] == "teacher"

        r = await client.delete(f"/api/v1/users/{test_marketing.id}", headers=h)
        assert r.status_code == 204
        await reload(session, test_marketing)
        assert test_marketing.is_active is False


class TestLastSuperAdmin:
    @pytest.mark.parametrize("body", [{"role": "admin"}, {"is_active": False}])
    async def test_last_super_admin_is_protected(
        self, client: AsyncClient, session, super_admin_token, test_super_admin, body
    ):
        r = await client.patch(
            f"/api/v1/users/{test_super_admin.id}",
            json=body,
            headers=auth_headers(super_admin_token),
        )
        assert r.status_code == 409
        assert "last active super admin" in r.json()["detail"]
        await reload(session, test_super_admin)
        assert test_super_admin.role == UserRole.SUPER_ADMIN
        assert test_super_admin.is_active is True

    async def test_inactive_super_admin_does_not_count(
        self, client: AsyncClient, session, super_admin_token, test_super_admin
    ):
        await make_user(session, "old@test.com", UserRole.SUPER_ADMIN, is_active=False)
        r = await client.patch(
            f"/api/v1/users/{test_super_admin.id}",
            json={"role": "admin"},
            headers=auth_headers(super_admin_token),
        )
        assert r.status_code == 409

    async def test_can_step_down_when_another_exists(
        self, client: AsyncClient, session, super_admin_token, test_super_admin
    ):
        other = await make_user(session, "second@test.com", UserRole.SUPER_ADMIN)
        h = auth_headers(super_admin_token)

        r = await client.patch(
            f"/api/v1/users/{test_super_admin.id}", json={"full_name": "Still Owner"}, headers=h
        )
        assert r.status_code == 200

        r = await client.delete(f"/api/v1/users/{other.id}", headers=h)
        assert r.status_code == 204
        await reload(session, other)

        # `other` is inactive now, so the owner is the last one again
        r = await client.patch(
            f"/api/v1/users/{test_super_admin.id}", json={"role": "admin"}, headers=h
        )
        assert r.status_code == 409

    async def test_second_super_admin_can_demote_first(
        self, client: AsyncClient, session, test_super_admin
    ):
        other = await make_user(session, "second@test.com", UserRole.SUPER_ADMIN)
        r = await client.patch(
            f"/api/v1/users/{test_super_admin.id}",
            json={"role": "admin"},
            headers=auth_headers(token_for(other)),
        )
        assert r.status_code == 200
        assert r.json()["role"] == "admin"

    async def test_cannot_delete_self(
        self, client: AsyncClient, super_admin_token, test_super_admin
    ):
        r = await client.delete(
            f"/api/v1/users/{test_super_admin.id}", headers=auth_headers(super_admin_token)
        )
        assert r.status_code == 400


class TestUserList:
    async def test_bad_role_filter_is_422(self, client: AsyncClient, admin_token):
        r = await client.get(
            "/api/v1/users", params={"role": "owner"}, headers=auth_headers(admin_token)
        )
        assert r.status_code == 422

    async def test_role_filter(
        self, client: AsyncClient, admin_token, test_user, test_marketing, test_super_admin
    ):
        r = await client.get(
            "/api/v1/users", params={"role": "marketing"}, headers=auth_headers(admin_token)
        )
        assert r.status_code == 200
        assert [u["email"] for u in r.json()["items"]] == ["marketing@test.com"]

    async def test_phones_hidden_from_admin(
        self, client: AsyncClient, session, admin_token, test_admin, test_user
    ):
        test_admin.phone = "+998907770000"
        await session.commit()
        h = auth_headers(admin_token)

        r = await client.get("/api/v1/users", headers=h)
        items = {u["email"]: u for u in r.json()["items"]}
        assert items["student@test.com"]["phone"] is None
        assert items["admin@test.com"]["phone"] == "+998907770000"  # their own

        r = await client.get(f"/api/v1/users/{test_user.id}", headers=h)
        assert r.json()["phone"] is None

        r = await client.patch(f"/api/v1/users/{test_user.id}", json={"full_name": "X"}, headers=h)
        assert r.json()["phone"] is None
        await reload(session, test_user)
        assert test_user.phone == "+998901234567"  # hidden, not erased

    async def test_phones_shown_to_super_admin(
        self, client: AsyncClient, super_admin_token, test_user
    ):
        h = auth_headers(super_admin_token)
        items = (await client.get("/api/v1/users", headers=h)).json()["items"]
        assert {u["email"]: u["phone"] for u in items}["student@test.com"] == "+998901234567"
        r = await client.get(f"/api/v1/users/{test_user.id}", headers=h)
        assert r.json()["phone"] == "+998901234567"

    async def test_phones_shown_to_marketing(
        self, client: AsyncClient, marketing_token, test_user
    ):
        r = await client.get(
            f"/api/v1/marketing/students/{test_user.id}", headers=auth_headers(marketing_token)
        )
        assert r.status_code == 200
        assert r.json()["phone"] == "+998901234567"
        assert r.json()["father_phone"] == "+998901112233"


class TestMe:
    async def test_student_with_profile(self, client: AsyncClient, user_token):
        r = await client.get("/api/v1/users/me", headers=auth_headers(user_token))
        assert r.status_code == 200
        body = r.json()
        assert body["profile_completed"] is True
        assert body["phone"] == "+998901234567"
        assert body["subscription"] is not None

    async def test_student_without_profile(self, client: AsyncClient, session):
        student = await make_user(session, "new@test.com", UserRole.STUDENT)
        r = await client.get("/api/v1/users/me", headers=auth_headers(token_for(student)))
        assert r.json()["profile_completed"] is False

    @pytest.mark.parametrize(
        "role", [UserRole.TEACHER, UserRole.ADMIN, UserRole.SUPER_ADMIN, UserRole.MARKETING]
    )
    async def test_other_roles_never_need_a_profile(
        self, client: AsyncClient, session, role: UserRole
    ):
        user = await make_user(session, "staff@test.com", role)
        r = await client.get("/api/v1/users/me", headers=auth_headers(token_for(user)))
        assert r.json()["profile_completed"] is True
        assert r.json()["role"] == role.value

    async def test_patch_me_normalises_phone(self, client: AsyncClient, user_token):
        r = await client.patch(
            "/api/v1/users/me",
            json={"phone": "00 998 91 222 33 44"},
            headers=auth_headers(user_token),
        )
        assert r.status_code == 200
        assert r.json()["phone"] == "+998912223344"
        assert r.json()["profile_completed"] is True

    async def test_patch_me_rejects_bad_phone(self, client: AsyncClient, user_token):
        r = await client.patch(
            "/api/v1/users/me", json={"phone": "12-34"}, headers=auth_headers(user_token)
        )
        assert r.status_code == 422


class TestExplicitNulls:
    async def test_nulls_on_non_nullable_fields_are_ignored(
        self, client: AsyncClient, session, super_admin_token, test_user
    ):
        r = await client.patch(
            f"/api/v1/users/{test_user.id}",
            json={"email": None, "role": None, "is_active": None, "is_verified": None},
            headers=auth_headers(super_admin_token),
        )
        assert r.status_code == 200, r.text
        await reload(session, test_user)
        assert test_user.role == UserRole.STUDENT
        assert test_user.is_active is True


def _load_bootstrap():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts" / "bootstrap_admin.py"
    spec = importlib.util.spec_from_file_location("bootstrap_admin_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.bootstrap


class TestBootstrap:
    async def test_creates_owner_on_empty_db(self, session):
        bootstrap = _load_bootstrap()
        message = await bootstrap(session, "owner@test.com", "OwnerSecret1", "Owner")
        assert message.startswith("Created")

    async def test_does_not_promote_account_registered_by_someone_else(self, session):
        bootstrap = _load_bootstrap()
        squatter = await make_user(session, "owner@test.com", UserRole.STUDENT)
        message = await bootstrap(session, "owner@test.com", "OwnerSecret1", "Owner")
        assert "not promoting" in message
        await reload(session, squatter)
        assert squatter.role == UserRole.STUDENT

    async def test_promotes_when_password_matches(self, session):
        bootstrap = _load_bootstrap()
        # make_user's password is "Test1234!": the env secret matches, so this is the owner
        owner = await make_user(session, "owner@test.com", UserRole.STUDENT, is_active=False)
        assert (await bootstrap(session, "owner@test.com", "Test1234!", "Owner")).startswith(
            "Promoted"
        )
        await reload(session, owner)
        assert owner.role == UserRole.SUPER_ADMIN and owner.is_active is True

    async def test_promotes_existing_active_admin(self, session):
        bootstrap = _load_bootstrap()
        admin = await make_user(session, "owner@test.com", UserRole.ADMIN)
        assert (await bootstrap(session, "owner@test.com", "Different1", "Owner")).startswith(
            "Promoted"
        )
        await reload(session, admin)
        assert admin.role == UserRole.SUPER_ADMIN

    async def test_inactive_super_admin_does_not_block_recovery(self, session):
        bootstrap = _load_bootstrap()
        await make_user(session, "old@test.com", UserRole.SUPER_ADMIN, is_active=False)
        admin = await make_user(session, "owner@test.com", UserRole.ADMIN)
        assert (await bootstrap(session, "owner@test.com", "Different1", "Owner")).startswith(
            "Promoted"
        )
        await reload(session, admin)
        assert admin.role == UserRole.SUPER_ADMIN

    async def test_skips_when_active_super_admin_exists(self, session, test_super_admin):
        bootstrap = _load_bootstrap()
        message = await bootstrap(session, "owner@test.com", "OwnerSecret1", "Owner")
        assert "already exist" in message
