from __future__ import annotations

from pathlib import Path
from typing import Any, cast

from fastapi.testclient import TestClient

from api.launch import create_deployment_app
from api.main import create_app
from application.authentication import AuthCredential, build_authentication_service_from_environment
from domain import DeploymentMode
from providers import FakeOCRProvider


def _json(response: Any) -> dict[str, Any]:
    return cast(dict[str, Any], response.json())


def test_local_development_session_returns_dev_current_user(tmp_path: Path) -> None:
    app = create_app(
        data_dir=tmp_path / "data",
        ocr_provider=FakeOCRProvider(responses=[]),
    )
    client = TestClient(app)

    response = client.get("/v1/auth/session")

    assert response.status_code == 200
    payload = _json(response)
    assert payload["auth_mode"] == "dev"
    assert payload["tenant_id"] == "local-development"
    assert payload["roles"] == ["OWNER"]
    assert payload["current_user"] == {
        "user_id": "local-development-user",
        "display_name": "Local development user",
        "email": "local-development-user@example.test",
        "tenant_id": "local-development",
        "roles": ["OWNER"],
        "auth_mode": "dev",
    }


def test_configured_identity_session_from_deployment_app(tmp_path: Path) -> None:
    configured_identity = ":".join(
        [
            "secret-token",
            "user-1",
            "User One",
            "user@example.test",
            "tenant-a",
            "OWNER|ADMIN",
        ]
    )
    app = create_deployment_app(
        data_dir=tmp_path / "deployment-data",
        environment={
            "BID_AGENT_DEPLOYMENT_MODE": "PUBLIC_DEMO",
            "BID_AGENT_OCR_PROVIDER_KIND": "fake",
            "BID_AGENT_AUTH_MODE": "required",
            "BID_AGENT_AUTH_IDENTITIES": configured_identity,
        },
    )
    client = TestClient(app)

    missing = client.get("/v1/auth/session")
    authenticated = client.get(
        "/v1/auth/session",
        headers={"Authorization": "Bearer secret-token"},
    )

    assert missing.status_code == 401
    assert _json(missing)["code"] == "AUTHENTICATION_REQUIRED"
    assert authenticated.status_code == 200
    payload = _json(authenticated)
    assert payload["current_user"] == {
        "user_id": "user-1",
        "display_name": "User One",
        "email": "user@example.test",
        "tenant_id": "tenant-a",
        "roles": ["OWNER", "ADMIN"],
        "auth_mode": "configured",
    }
    assert payload["authentication_method"] == "bearer-token"


def test_configured_identity_keeps_legacy_environment_format() -> None:
    service = build_authentication_service_from_environment(
        deployment_mode=DeploymentMode.PUBLIC_DEMO,
        environment={
            "BID_AGENT_AUTH_MODE": "required",
            "BID_AGENT_AUTH_IDENTITIES": "legacy-token:legacy-user:Legacy User",
            "BID_AGENT_AUTH_DEFAULT_TENANT_ID": "tenant-default",
        },
    )

    current_user = service.authenticate(credential=AuthCredential("legacy-token"))

    assert current_user.user_id == "legacy-user"
    assert current_user.display_name == "Legacy User"
    assert current_user.email is None
    assert current_user.tenant_id == "tenant-default"
    assert current_user.roles == ()
    assert current_user.auth_mode == "configured"
