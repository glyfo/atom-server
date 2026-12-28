"""Bounded, hash-checked binary transfer for authenticated remote media Skills."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from typing import BinaryIO

MAX_ARTIFACT_BYTES = 256 * 1024 * 1024
ARTIFACT_TTL_SECONDS = 24 * 60 * 60
CHUNK_BYTES = 1024 * 1024
ARTIFACT_ID = re.compile(r"^[a-f0-9]{32}$")
ALLOWED_EXTENSIONS = {".bin", ".mp4", ".wav", ".mp3", ".m4a"}


class MediaArtifactError(ValueError):
    def __init__(self, message: str, status: int = 400, code: str = "media_artifact_invalid") -> None:
        super().__init__(message)
        self.status, self.code = status, code


class MediaArtifactStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.sweep_expired()

    def path(self, artifact_id: str) -> Path:
        if not ARTIFACT_ID.fullmatch(artifact_id):
            raise MediaArtifactError("Media artifact id is invalid", 404, "media_artifact_not_found")
        matches = [self.root / f"{artifact_id}{extension}" for extension in ALLOWED_EXTENSIONS if (self.root / f"{artifact_id}{extension}").is_file()]
        if len(matches) != 1:
            raise MediaArtifactError("Media artifact was not found or has expired", 404, "media_artifact_not_found")
        return matches[0]

    def store(self, source: BinaryIO, length: int, expected_sha256: str | None, extension: str = ".bin") -> dict[str, str | int]:
        if not 1 <= length <= MAX_ARTIFACT_BYTES:
            raise MediaArtifactError(f"Media artifact must not exceed {MAX_ARTIFACT_BYTES // (1024 * 1024)} MiB", 413, "media_artifact_too_large")
        extension = extension.lower()
        if extension not in ALLOWED_EXTENSIONS:
            raise MediaArtifactError("Media artifact extension must be mp4, wav, mp3, or m4a")
        if expected_sha256 and not re.fullmatch(r"[a-fA-F0-9]{64}", expected_sha256):
            raise MediaArtifactError("X-Artifact-SHA256 must contain 64 hexadecimal characters")
        artifact_id = uuid.uuid4().hex
        destination = self.root / f"{artifact_id}{extension}"
        fd, temporary_name = tempfile.mkstemp(prefix=".upload-", suffix=".tmp", dir=self.root)
        digest = hashlib.sha256()
        received = 0
        try:
            with os.fdopen(fd, "wb") as target:
                while received < length:
                    chunk = source.read(min(CHUNK_BYTES, length - received))
                    if not chunk:
                        raise MediaArtifactError("Media artifact upload ended before Content-Length", 400, "media_upload_incomplete")
                    target.write(chunk)
                    digest.update(chunk)
                    received += len(chunk)
            actual = digest.hexdigest()
            if expected_sha256 and actual.lower() != expected_sha256.lower():
                raise MediaArtifactError("Uploaded media artifact does not match X-Artifact-SHA256", 422, "media_artifact_hash_mismatch")
            os.replace(temporary_name, destination)
        except Exception:
            Path(temporary_name).unlink(missing_ok=True)
            raise
        return {"id": artifact_id, "bytes": received, "sha256": actual, "extension": extension}

    def sweep_expired(self, now: float | None = None) -> int:
        cutoff = (time.time() if now is None else now) - ARTIFACT_TTL_SECONDS
        removed = 0
        for path in self.root.iterdir():
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
        return removed

    def delete(self, artifact_id: str) -> bool:
        path = self.path(artifact_id)
        path.unlink(missing_ok=True)
        return True
