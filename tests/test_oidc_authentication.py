from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from application.authentication import (
    AuthCredential,
    AuthenticationService,
    AuthMode,
    OidcJwtAuthProvider,
    OidcJwtConfig,
    build_authentication_service_from_environment,
)
from domain import AuthenticationMethod, DeploymentMode


class _JwksResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    def __enter__(self) -> _JwksResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps(self.payload).encode()


def _key_pair() -> tuple[rsa.RSAPrivateKey, dict[str, str]]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    public_jwk["kid"] = "key-1"
    return private_key, public_jwk


def _token(private_key: rsa.RSAPrivateKey, **overrides: Any) -> str:
    claims = {
        "iss": "https://issuer.example",
        "sub": "subject-1",
        "aud": "bid-agent",
        "exp": datetime.now(UTC) + timedelta(minutes=5),
        "name": "OIDC User",
        "email": "user@example.test",
        "role": "OWNER",
        **overrides,
    }
    return jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": "key-1"})


def test_oidc_provider_validates_claims_and_maps_stable_identity(monkeypatch: Any) -> None:
    private_key, public_jwk = _key_pair()
    monkeypatch.setattr(
        "application.authentication.urllib.request.urlopen",
        lambda *_args, **_kwargs: _JwksResponse({"keys": [public_jwk]}),
    )
    provider = OidcJwtAuthProvider(
        OidcJwtConfig(
            issuer_url="https://issuer.example",
            jwks_url="https://issuer.example/.well-known/jwks.json",
            audience="bid-agent",
        )
    )

    first = provider.resolve(AuthCredential(_token(private_key)))
    second = provider.resolve(AuthCredential(_token(private_key)))

    assert first is not None and second is not None
    assert first.user_id == second.user_id
    assert first.user_id.startswith("oidc_")
    assert first.issuer == "https://issuer.example"
    assert first.subject == "subject-1"
    assert first.email == "user@example.test"
    assert first.tenant_id == "default"
    assert first.roles == ("OWNER",)
    assert first.auth_mode == "oidc"
    assert first.authentication_method is AuthenticationMethod.OIDC_JWT


def test_oidc_provider_rejects_wrong_issuer_audience_and_expiry(monkeypatch: Any) -> None:
    private_key, public_jwk = _key_pair()
    monkeypatch.setattr(
        "application.authentication.urllib.request.urlopen",
        lambda *_args, **_kwargs: _JwksResponse({"keys": [public_jwk]}),
    )
    provider = OidcJwtAuthProvider(
        OidcJwtConfig("https://issuer.example", "https://issuer.example/jwks", "bid-agent")
    )

    assert (
        provider.resolve(AuthCredential(_token(private_key, iss="https://other.example"))) is None
    )
    assert provider.resolve(AuthCredential(_token(private_key, aud="other"))) is None
    assert (
        provider.resolve(
            AuthCredential(_token(private_key, exp=datetime.now(UTC) - timedelta(minutes=1)))
        )
        is None
    )


def test_oidc_mode_requires_credentials_and_environment_configuration() -> None:
    service = build_authentication_service_from_environment(
        deployment_mode=DeploymentMode.PUBLIC_DEMO,
        environment={
            "BID_AGENT_AUTH_MODE": "oidc",
            "BID_AGENT_OIDC_ISSUER_URL": "https://issuer.example",
            "BID_AGENT_OIDC_JWKS_URL": "https://issuer.example/jwks",
            "BID_AGENT_OIDC_AUDIENCE": "bid-agent",
        },
    )
    assert service.config.mode is AuthMode.OIDC
    assert isinstance(service, AuthenticationService)


def test_oidc_config_rejects_algorithms_not_supported_by_rsa_jwks() -> None:
    with pytest.raises(ValueError, match="must be RSA algorithms"):
        OidcJwtConfig(
            issuer_url="https://issuer.example",
            jwks_url="https://issuer.example/jwks",
            audience="bid-agent",
            algorithms=("HS256",),
        )
