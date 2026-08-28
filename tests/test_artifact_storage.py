from __future__ import annotations

from pathlib import Path

import pytest

from infrastructure import LocalArtifactStorageProvider, S3ArtifactStorageProvider, StorageError


def test_local_artifact_storage_is_atomic_and_project_scoped(tmp_path: Path) -> None:
    storage = LocalArtifactStorageProvider(tmp_path)
    key = "exports/project-1/artifact.json"

    metadata = storage.put(storage_key=key, content=b'{"ok":true}')

    assert metadata.size_bytes == 11
    assert storage.exists(storage_key=key)
    assert storage.open_download(storage_key=key) == b'{"ok":true}'
    assert storage.list_project_objects(project_id="project-1") == (key,)

    storage.delete(storage_key=key)
    assert not storage.exists(storage_key=key)


@pytest.mark.parametrize(
    "storage_key",
    ("../outside", "/absolute", "exports/project-1/../../outside"),
)
def test_local_artifact_storage_rejects_escape_keys(tmp_path: Path, storage_key: str) -> None:
    storage = LocalArtifactStorageProvider(tmp_path)

    with pytest.raises(StorageError):
        storage.put(storage_key=storage_key, content=b"blocked")


def test_s3_storage_validates_production_configuration() -> None:
    with pytest.raises(ValueError, match="bucket and region"):
        S3ArtifactStorageProvider(bucket="", region="us-east-1")

    with pytest.raises(ValueError, match="presign seconds"):
        S3ArtifactStorageProvider(
            bucket="artifacts",
            region="us-east-1",
            presign_seconds=0,
        )
