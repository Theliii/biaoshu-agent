"""Storage providers for generated export artifacts."""

from __future__ import annotations

import hashlib
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast


class StorageError(RuntimeError):
    """Safe, provider-independent storage failure."""


@dataclass(frozen=True, slots=True)
class StorageObjectMetadata:
    storage_key: str
    size_bytes: int
    sha256: str | None = None


class ArtifactStorageProvider:
    """Minimal artifact storage contract used by the application layer."""

    def put(self, *, storage_key: str, content: bytes) -> StorageObjectMetadata:
        raise NotImplementedError

    def open_download(self, *, storage_key: str) -> bytes:
        raise NotImplementedError

    def delete(self, *, storage_key: str) -> None:
        raise NotImplementedError

    def exists(self, *, storage_key: str) -> bool:
        raise NotImplementedError

    def stat(self, *, storage_key: str) -> StorageObjectMetadata | None:
        raise NotImplementedError

    def generate_download_url(self, *, storage_key: str, expires_in: int) -> str | None:
        raise NotImplementedError

    def list_project_objects(self, *, project_id: str) -> tuple[str, ...]:
        raise NotImplementedError


@dataclass(frozen=True, slots=True)
class LocalArtifactStorageProvider(ArtifactStorageProvider):
    root: Path

    def put(self, *, storage_key: str, content: bytes) -> StorageObjectMetadata:
        path = self._path(storage_key)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=f".{path.name}.", delete=False
            ) as temporary:
                temporary_path = Path(temporary.name)
                temporary.write(content)
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, path)
        except OSError as exc:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
            raise StorageError("artifact could not be stored") from exc
        return StorageObjectMetadata(storage_key, len(content), hashlib.sha256(content).hexdigest())

    def open_download(self, *, storage_key: str) -> bytes:
        try:
            return self._path(storage_key).read_bytes()
        except OSError as exc:
            raise StorageError("artifact could not be read") from exc

    def delete(self, *, storage_key: str) -> None:
        try:
            self._path(storage_key).unlink(missing_ok=True)
        except OSError as exc:
            raise StorageError("artifact could not be deleted") from exc

    def exists(self, *, storage_key: str) -> bool:
        path = self._path(storage_key)
        return path.is_file() and not path.is_symlink()

    def stat(self, *, storage_key: str) -> StorageObjectMetadata | None:
        if not self.exists(storage_key=storage_key):
            return None
        try:
            content = self._path(storage_key).read_bytes()
        except OSError as exc:
            raise StorageError("artifact could not be read") from exc
        return StorageObjectMetadata(storage_key, len(content), hashlib.sha256(content).hexdigest())

    def generate_download_url(self, *, storage_key: str, expires_in: int) -> str | None:
        return None

    def list_project_objects(self, *, project_id: str) -> tuple[str, ...]:
        project_root = self._path(f"exports/{project_id}")
        if not project_root.is_dir():
            return ()
        result: list[str] = []
        for candidate in project_root.iterdir():
            if candidate.is_file() and not candidate.is_symlink():
                result.append(candidate.relative_to(self.root).as_posix())
        return tuple(sorted(result))

    def _path(self, storage_key: str) -> Path:
        if not storage_key or Path(storage_key).is_absolute() or ".." in Path(storage_key).parts:
            raise StorageError("invalid storage key")
        candidate = (self.root / storage_key).resolve(strict=False)
        root = self.root.resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise StorageError("invalid storage key") from exc
        return candidate


@dataclass(slots=True)
class S3ArtifactStorageProvider(ArtifactStorageProvider):
    bucket: str
    region: str
    prefix: str = ""
    endpoint_url: str | None = None
    access_key_id: str | None = None
    secret_access_key: str | None = None
    presign_seconds: int = 300
    connect_timeout_seconds: float = 5.0
    read_timeout_seconds: float = 30.0
    max_attempts: int = 3
    _client: Any = None

    def __post_init__(self) -> None:
        if not self.bucket or not self.region:
            raise ValueError("S3 bucket and region are required")
        if self.presign_seconds <= 0 or self.presign_seconds > 86400:
            raise ValueError("S3 presign seconds must be between 1 and 86400")
        if self.connect_timeout_seconds <= 0 or self.read_timeout_seconds <= 0:
            raise ValueError("S3 timeouts must be positive")
        if self.max_attempts < 1 or self.max_attempts > 10:
            raise ValueError("S3 max attempts must be between 1 and 10")

    def put(self, *, storage_key: str, content: bytes) -> StorageObjectMetadata:
        response = self._call(
            "put_object",
            Bucket=self.bucket,
            Key=self._key(storage_key),
            Body=content,
        )
        del response
        return StorageObjectMetadata(storage_key, len(content), hashlib.sha256(content).hexdigest())

    def open_download(self, *, storage_key: str) -> bytes:
        response = self._call("get_object", Bucket=self.bucket, Key=self._key(storage_key))
        body = response["Body"]
        try:
            return cast(bytes, body.read())
        finally:
            body.close()

    def delete(self, *, storage_key: str) -> None:
        self._call("delete_object", Bucket=self.bucket, Key=self._key(storage_key))

    def exists(self, *, storage_key: str) -> bool:
        return self.stat(storage_key=storage_key) is not None

    def stat(self, *, storage_key: str) -> StorageObjectMetadata | None:
        try:
            response = self._call("head_object", Bucket=self.bucket, Key=self._key(storage_key))
        except StorageError as exc:
            if "not found" in str(exc).lower() or "404" in str(exc):
                return None
            raise
        return StorageObjectMetadata(storage_key, int(response["ContentLength"]))

    def generate_download_url(self, *, storage_key: str, expires_in: int) -> str | None:
        if expires_in <= 0:
            raise ValueError("expires_in must be positive")
        try:
            return str(
                self._client_or_create().generate_presigned_url(
                    "get_object",
                    Params={"Bucket": self.bucket, "Key": self._key(storage_key)},
                    ExpiresIn=expires_in,
                )
            )
        except Exception as exc:
            raise StorageError("download URL could not be generated") from exc

    def list_project_objects(self, *, project_id: str) -> tuple[str, ...]:
        prefix = self._key(f"exports/{project_id}/")
        try:
            paginator = self._client_or_create().get_paginator("list_objects_v2")
            objects: list[str] = []
            object_prefix = f"{self.prefix.strip('/')}/" if self.prefix.strip("/") else ""
            for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
                for item in page.get("Contents", []):
                    key = item.get("Key")
                    if not isinstance(key, str) or not key.startswith(prefix):
                        continue
                    if object_prefix:
                        if not key.startswith(object_prefix):
                            continue
                        relative_key = key[len(object_prefix) :]
                    else:
                        relative_key = key
                    if not relative_key or ".." in Path(relative_key).parts:
                        continue
                    objects.append(relative_key)
            return tuple(sorted(objects))
        except Exception as exc:
            raise StorageError("artifact listing failed") from exc

    def _key(self, storage_key: str) -> str:
        if not storage_key or Path(storage_key).is_absolute() or ".." in Path(storage_key).parts:
            raise StorageError("invalid storage key")
        normalized = storage_key.lstrip("/")
        prefix = self.prefix.strip("/")
        return f"{prefix}/{normalized}" if prefix else normalized

    def _client_or_create(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            import boto3  # type: ignore[import-untyped]
            from botocore.config import Config  # type: ignore[import-untyped]
        except ImportError as exc:
            raise StorageError("S3 storage dependency is unavailable") from exc
        self._client = boto3.client(
            "s3",
            region_name=self.region,
            endpoint_url=self.endpoint_url,
            aws_access_key_id=self.access_key_id,
            aws_secret_access_key=self.secret_access_key,
            config=Config(
                connect_timeout=self.connect_timeout_seconds,
                read_timeout=self.read_timeout_seconds,
                retries={"max_attempts": self.max_attempts, "mode": "standard"},
            ),
        )
        return self._client

    def _call(self, operation: str, **kwargs: Any) -> Any:
        try:
            return getattr(self._client_or_create(), operation)(**kwargs)
        except Exception as exc:
            raise StorageError("artifact storage operation failed") from exc
