"""Small authentication boundary; token verification belongs to a provider."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

import jwt
from jwt.algorithms import RSAAlgorithm

from domain import (
    ANONYMOUS_PRINCIPAL,
    AuthenticationMethod,
    AuthPrincipal,
    DeploymentMode,
)

_SUPPORTED_OIDC_RSA_ALGORITHMS = frozenset({"RS256", "RS384", "RS512"})


class AuthMode(StrEnum):
    DEVELOPMENT = "development"
    OIDC = "oidc"
    REQUIRED = "required"


class AuthenticationError(RuntimeError):
    code = "AUTHENTICATION_FAILED"


class MissingCredentialsError(AuthenticationError):
    code = "AUTHENTICATION_REQUIRED"


class InvalidCredentialsError(AuthenticationError):
    code = "INVALID_CREDENTIALS"


@dataclass(frozen=True, slots=True)
class AuthCredential:
    token: str


class CurrentUserProvider(Protocol):
    def resolve(self, credential: AuthCredential) -> AuthPrincipal | None: ...


class UserDirectory(Protocol):
    def upsert_user(self, *, user_id: str, display_name: str) -> None: ...


@dataclass(frozen=True, slots=True)
class ConfiguredIdentityProvider:
    identities: tuple[tuple[str, str, str], ...] = ()

    def resolve(self, credential: AuthCredential) -> AuthPrincipal | None:
        digest = hashlib.sha256(credential.token.encode()).hexdigest()
        for configured_digest, user_id, display_name in self.identities:
            if hmac.compare_digest(digest, configured_digest):
                return AuthPrincipal(
                    user_id=user_id,
                    display_name=display_name,
                    is_authenticated=True,
                    authentication_method=AuthenticationMethod.BEARER_TOKEN,
                )
        return None


@dataclass(frozen=True, slots=True)
class OidcJwtConfig:
    issuer_url: str
    jwks_url: str
    audience: str
    algorithms: tuple[str, ...] = ("RS256",)
    clock_skew_seconds: int = 30
    timeout_seconds: float = 5.0

    def __post_init__(self) -> None:
        if not self.issuer_url or not self.jwks_url or not self.audience:
            raise ValueError("OIDC issuer, JWKS URL, and audience are required")
        if not self.algorithms:
            raise ValueError("OIDC algorithms must not be empty")
        unsupported_algorithms = set(self.algorithms) - _SUPPORTED_OIDC_RSA_ALGORITHMS
        if unsupported_algorithms:
            raise ValueError(
                "OIDC algorithms must be RSA algorithms: "
                + ", ".join(sorted(unsupported_algorithms))
            )
        if self.clock_skew_seconds < 0 or self.clock_skew_seconds > 300:
            raise ValueError("OIDC clock skew must be between 0 and 300 seconds")
        if self.timeout_seconds <= 0 or self.timeout_seconds > 30:
            raise ValueError("OIDC timeout must be between 0 and 30 seconds")


@dataclass(slots=True)
class OidcJwtAuthProvider:
    config: OidcJwtConfig
    _keys: dict[str, Any] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def resolve(self, credential: AuthCredential) -> AuthPrincipal | None:
        token = credential.token
        try:
            header = jwt.get_unverified_header(token)
            algorithm = header.get("alg")
            key_id = header.get("kid")
            if algorithm not in self.config.algorithms or not isinstance(key_id, str):
                return None
            key = self._key_for(key_id)
            claims = jwt.decode(
                token,
                key=key,
                algorithms=list(self.config.algorithms),
                audience=self.config.audience,
                issuer=self.config.issuer_url,
                leeway=self.config.clock_skew_seconds,
                options={"require": ["exp", "iss", "sub"]},
            )
        except (jwt.PyJWTError, ValueError, KeyError, OSError, TimeoutError):
            return None
        return self._principal(claims)

    def _key_for(self, key_id: str) -> Any:
        keys = self._keys or {}
        if key_id not in keys:
            keys = self._fetch_keys(force=True)
        if key_id not in keys:
            raise ValueError("signing key is not configured")
        return keys[key_id]

    def _fetch_keys(self, *, force: bool = False) -> dict[str, Any]:
        with self._lock:
            if self._keys is not None and not force:
                return self._keys
            request = urllib.request.Request(
                self.config.jwks_url,
                headers={"Accept": "application/json"},
            )
            with urllib.request.urlopen(request, timeout=self.config.timeout_seconds) as response:
                payload = json.load(response)
            raw_keys = payload.get("keys")
            if not isinstance(raw_keys, list):
                raise ValueError("invalid JWKS")
            keys: dict[str, Any] = {}
            for item in raw_keys:
                if not isinstance(item, dict) or item.get("kty") != "RSA":
                    continue
                item_key_id = item.get("kid")
                if isinstance(item_key_id, str):
                    keys[item_key_id] = RSAAlgorithm.from_jwk(json.dumps(item))
            if not keys:
                raise ValueError("JWKS has no RSA keys")
            self._keys = keys
            return keys

    def _principal(self, claims: dict[str, Any]) -> AuthPrincipal:
        issuer = str(claims["iss"])
        subject = str(claims["sub"])
        user_id = "oidc_" + hashlib.sha256(f"{issuer}\x00{subject}".encode()).hexdigest()[:32]
        email = claims.get("email")
        display_name = claims.get("preferred_username") or claims.get("name") or email or subject
        return AuthPrincipal(
            user_id=user_id,
            display_name=str(display_name)[:200],
            is_authenticated=True,
            authentication_method=AuthenticationMethod.OIDC_JWT,
            issuer=issuer,
            subject=subject,
            email=str(email)[:320] if isinstance(email, str) else None,
        )


@dataclass(frozen=True, slots=True)
class AuthConfig:
    mode: AuthMode
    deployment_mode: DeploymentMode
    allow_anonymous_read: bool = False

    def __post_init__(self) -> None:
        if self.deployment_mode is DeploymentMode.PRIVATE and self.mode not in {
            AuthMode.REQUIRED,
            AuthMode.OIDC,
        }:
            raise ValueError("PRIVATE deployments require required or OIDC authentication")
        if self.deployment_mode is DeploymentMode.PRIVATE and self.allow_anonymous_read:
            raise ValueError("PRIVATE deployments cannot allow anonymous access")


@dataclass(frozen=True, slots=True)
class AuthenticationService:
    config: AuthConfig
    provider: CurrentUserProvider
    user_directory: UserDirectory | None = None

    def authenticate(self, *, credential: AuthCredential | None) -> AuthPrincipal:
        if credential is None:
            if self.config.mode is AuthMode.DEVELOPMENT:
                return AuthPrincipal(
                    "local-development-user",
                    "Local development user",
                    True,
                    AuthenticationMethod.LOCAL_DEVELOPMENT,
                    is_local_development_identity=True,
                )
            if self.config.allow_anonymous_read:
                return ANONYMOUS_PRINCIPAL
            raise MissingCredentialsError("authentication is required")
        principal = self.provider.resolve(credential)
        if principal is None:
            raise InvalidCredentialsError("invalid credentials")
        if self.user_directory is not None and principal.is_authenticated:
            self.user_directory.upsert_user(
                user_id=principal.user_id,
                display_name=principal.display_name,
            )
        return principal


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def build_authentication_service_from_environment(
    *, deployment_mode: DeploymentMode, environment: Mapping[str, str] | None = None
) -> AuthenticationService:
    env = os.environ if environment is None else environment
    default_mode = "required" if deployment_mode is DeploymentMode.PRIVATE else "development"
    raw_mode = env.get("BID_AGENT_AUTH_MODE", default_mode).strip().lower()
    mode = AuthMode(raw_mode)
    if mode is AuthMode.OIDC:
        config = OidcJwtConfig(
            issuer_url=env.get("BID_AGENT_OIDC_ISSUER_URL", "").strip(),
            jwks_url=env.get("BID_AGENT_OIDC_JWKS_URL", "").strip(),
            audience=env.get("BID_AGENT_OIDC_AUDIENCE", "").strip(),
            algorithms=tuple(
                item.strip()
                for item in env.get("BID_AGENT_OIDC_ALGORITHMS", "RS256").split(",")
                if item.strip()
            ),
            clock_skew_seconds=int(env.get("BID_AGENT_OIDC_CLOCK_SKEW_SECONDS", "30")),
            timeout_seconds=float(env.get("BID_AGENT_OIDC_TIMEOUT_SECONDS", "5")),
        )
        return AuthenticationService(AuthConfig(mode, deployment_mode), OidcJwtAuthProvider(config))
    allow = env.get("BID_AGENT_AUTH_ALLOW_ANONYMOUS_READ", "").lower() in {"1", "true", "yes", "on"}
    entries: list[tuple[str, str, str]] = []
    for entry in env.get("BID_AGENT_AUTH_IDENTITIES", "").split(","):
        if not entry.strip():
            continue
        parts = entry.split(":", 2)
        if len(parts) < 2 or not parts[0] or not parts[1]:
            raise ValueError("invalid configured identity")
        entries.append(
            (hash_token(parts[0]), parts[1], parts[2] if len(parts) == 3 and parts[2] else parts[1])
        )
    return AuthenticationService(
        AuthConfig(mode, deployment_mode, allow), ConfiguredIdentityProvider(tuple(entries))
    )
