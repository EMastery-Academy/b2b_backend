import asyncio

import pytest

from app.core.config import get_settings
from app.core.errors import ConflictError, ValidationError
from app.modules.identity.application.passwords import PasswordHasher
from app.modules.identity.application.services import AuditService, IdentityService
from app.modules.identity.application.tokens import TokenService
from app.modules.identity.domain.models import InvalidCredentialsError, InvalidTokenError
from app.modules.identity.domain.scopes import SALES_INTAKE, SALES_READ, is_valid_grant, scope_grants
from tests.unit.identity.fakes import FakeIdentityRepository

PASSWORD = "correct horse battery"


def _service() -> tuple[IdentityService, FakeIdentityRepository]:
    repo = FakeIdentityRepository()
    return IdentityService(repo, TokenService(get_settings()), PasswordHasher(1000)), repo


def run(coro):
    return asyncio.run(coro)


def test_scope_grants_exact_area_wildcard_and_all():
    assert scope_grants({"sales:read"}, "sales:read")
    assert scope_grants({"sales:*"}, "sales:write")
    assert scope_grants({"*"}, "identity:admin")
    assert not scope_grants({"sales:*"}, "marketing:read")
    assert not scope_grants(set(), "sales:read")


def test_content_team_scopes_are_grantable():
    for grant in ("content:read", "content:write", "content:publish", "content:*"):
        assert is_valid_grant(grant)
    assert scope_grants({"content:*"}, "content:publish")
    assert not scope_grants({"content:*"}, "marketing:write")


def test_login_refresh_logout_cycle():
    service, repo = _service()
    run(service.create_user(email=" Admin@Example.com ", full_name="A", password=PASSWORD, scopes=[SALES_READ]))
    pair = run(service.login("admin@example.com", PASSWORD))
    user, session_id = run(service.authenticate_access_token(pair.access_token))
    assert user.email == "admin@example.com" and user.scopes == frozenset({SALES_READ})

    rotated = run(service.refresh(pair.refresh_token))
    assert rotated.refresh_token != pair.refresh_token
    with pytest.raises(InvalidCredentialsError):
        run(service.refresh(pair.refresh_token))  # the old refresh token is spent

    run(service.logout(session_id))
    with pytest.raises(InvalidTokenError):
        run(service.authenticate_access_token(rotated.access_token))


def test_login_rejects_wrong_password_unknown_email_and_disabled_user():
    service, _ = _service()
    user = run(service.create_user(email="a@x.com", full_name=None, password=PASSWORD, scopes=[]))
    with pytest.raises(InvalidCredentialsError):
        run(service.login("a@x.com", "wrong password!!"))
    with pytest.raises(InvalidCredentialsError):
        run(service.login("nobody@x.com", PASSWORD))
    run(service.update_user(user.admin_user_id, status="disabled"))
    with pytest.raises(InvalidCredentialsError):
        run(service.login("a@x.com", PASSWORD))


def test_create_user_validates_input():
    service, _ = _service()
    with pytest.raises(ValidationError):
        run(service.create_user(email="a@x.com", full_name=None, password="short", scopes=[]))
    with pytest.raises(ValidationError):
        run(service.create_user(email="a@x.com", full_name=None, password=PASSWORD, scopes=["nope:read"]))
    run(service.create_user(email="a@x.com", full_name=None, password=PASSWORD, scopes=["sales:*"]))
    with pytest.raises(ConflictError):
        run(service.create_user(email="A@x.com", full_name=None, password=PASSWORD, scopes=[]))


def test_api_key_roundtrip_and_revocation():
    service, _ = _service()
    api_key, key = run(service.create_api_key(name="landing", scopes=[SALES_INTAKE], created_by=None))
    assert key.startswith("mb2b_") and api_key.prefix in key
    principal = run(service.authenticate_api_key(key))
    assert principal.kind == "api_key" and SALES_INTAKE in principal.scopes
    with pytest.raises(InvalidTokenError):
        run(service.authenticate_api_key(key[:-1] + ("A" if key[-1] != "A" else "B")))
    with pytest.raises(InvalidTokenError):
        run(service.authenticate_api_key("not-a-key"))
    run(service.revoke_api_key(api_key.api_key_id))
    with pytest.raises(InvalidTokenError):
        run(service.authenticate_api_key(key))


def test_audit_never_raises():
    class Broken(FakeIdentityRepository):
        async def record_audit(self, **row):
            raise RuntimeError("db down")

    run(AuditService(Broken()).record(actor=None, action="x", entity_type="y", entity_id=None))
