from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import re
from typing import Any

from .models import ArtifactFile, ArtifactRequestError, PublishContext, PublishRequest


_WINDOWS_PATH_RE = re.compile(r"^([A-Za-z]):[\\/](.*)$")
_WSL_DRIVE_PATH_RE = re.compile(r"^/mnt/([A-Za-z])/(.*)$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ARCHIVE_SUFFIXES = {".zip", ".apk"}


def normalize_local_path(raw_path: str | Path) -> Path:
    """Resolve the client path using the host's Windows or WSL drive syntax."""

    text = str(raw_path).strip()
    if not text or "\x00" in text:
        raise ArtifactRequestError("Artifact path is required.")
    match = _WINDOWS_PATH_RE.fullmatch(text)
    if match and os.name != "nt":
        drive, tail = match.groups()
        normalized_tail = tail.replace("\\", "/")
        text = f"/mnt/{drive.lower()}/{normalized_tail}"
    elif os.name == "nt" and (wsl_path := _WSL_DRIVE_PATH_RE.fullmatch(text)):
        drive, tail = wsl_path.groups()
        text = f"{drive.upper()}:/{tail}"
    try:
        return Path(text).expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ArtifactRequestError("Artifact path cannot be resolved.") from exc


def validate_publish_request(
    payload: object,
    *,
    max_artifact_bytes: int,
    publish_max_age_seconds: int,
    now: datetime | None = None,
) -> PublishRequest:
    """Validate local artifacts and destinations, with optional release metadata."""

    if not isinstance(payload, dict):
        raise ArtifactRequestError("Invalid JSON payload.")
    files_payload = payload.get("files")
    if not isinstance(files_payload, list) or not files_payload:
        raise ArtifactRequestError("No artifact files to publish.")
    timestamp = str(payload.get("timestamp") or "").strip()
    if timestamp:
        _validate_timestamp(timestamp, publish_max_age_seconds, now=now)
    branch = str(payload.get("branch") or "").strip()[:255]
    commit_hash = str(payload.get("commit_hash") or "").strip()[:64]
    commit_detail = str(payload.get("commit_detail") or "").strip()
    if len(commit_detail) > 10000:
        raise ArtifactRequestError("Publish commit detail is too long.")

    files = tuple(_validate_artifact_file(item, max_artifact_bytes=max_artifact_bytes) for item in files_payload)
    return PublishRequest(
        files=files,
        context=PublishContext(
            project_id=str(payload.get("project_id") or "").strip()[:255],
            branch=branch,
            commit_hash=commit_hash,
            commit_subject=str(payload.get("commit_subject") or "").strip()[:1000],
            commit_detail=commit_detail,
        ),
    )


def _validate_artifact_file(payload: Any, *, max_artifact_bytes: int) -> ArtifactFile:
    if not isinstance(payload, dict):
        raise ArtifactRequestError("Invalid artifact file payload.")
    targets = _positive_group_ids(payload.get("targets"))
    path = normalize_local_path(str(payload.get("path") or ""))
    suffix = path.suffix.lower()
    if suffix not in _ARCHIVE_SUFFIXES:
        raise ArtifactRequestError("Only zip and APK artifacts can be uploaded.")
    try:
        if not path.is_file():
            raise ArtifactRequestError("Artifact file does not exist or is not a regular file.", status=404)
        size = path.stat().st_size
    except OSError as exc:
        raise ArtifactRequestError("Artifact file cannot be read.", status=404) from exc
    if size <= 0 or size > max_artifact_bytes:
        raise ArtifactRequestError("Artifact file size is outside the configured limit.")

    raw_name = str(payload.get("name") or "").strip() or path.name
    name = Path(raw_name.replace("\\", "/")).name
    name_suffix = Path(name).suffix.lower()
    if name != raw_name or name_suffix not in _ARCHIVE_SUFFIXES or name_suffix != suffix or len(name) > 255:
        raise ArtifactRequestError("Invalid artifact upload name.")
    expected_sha256 = _optional_sha256(payload.get("sha256"), "sha256")
    content_sha256 = _optional_sha256(payload.get("content_sha256"), "content_sha256")
    message = str(payload.get("message") or "").strip()
    if len(message) > 4000:
        raise ArtifactRequestError("Artifact message is too long.")
    folder_id = payload.get("folder_id", "")
    if not isinstance(folder_id, str) or len(folder_id) > 256 or any(ord(char) < 32 for char in folder_id):
        raise ArtifactRequestError("Artifact folder_id must be a QQ folder id string.")
    folder_id = folder_id.strip()
    if folder_id == "/":
        folder_id = ""
    return ArtifactFile(
        path=path,
        name=name,
        targets=targets,
        sha256=expected_sha256,
        content_sha256=content_sha256,
        message=message,
        folder_id=folder_id,
    )


def _validate_timestamp(text: str, max_age_seconds: int, *, now: datetime | None) -> None:
    try:
        normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
        published_at = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ArtifactRequestError("Invalid publish timestamp.") from exc
    if published_at.tzinfo is None:
        published_at = published_at.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    age = abs((current - published_at.astimezone(timezone.utc)).total_seconds())
    if age > max_age_seconds:
        raise ArtifactRequestError("Publish request timestamp is stale.")


def _positive_group_ids(value: Any) -> tuple[int, ...]:
    if not isinstance(value, list):
        raise ArtifactRequestError("Artifact targets must be an array of group ids.")
    targets: list[int] = []
    for raw_group_id in value:
        if type(raw_group_id) is not int and not (
            isinstance(raw_group_id, str) and raw_group_id.strip().isascii() and raw_group_id.strip().isdecimal()
        ):
            raise ArtifactRequestError("Artifact targets must be positive integer group ids.")
        try:
            group_id = int(raw_group_id)
        except (TypeError, ValueError) as exc:
            raise ArtifactRequestError("Artifact targets must be positive integer group ids.") from exc
        if group_id <= 0:
            raise ArtifactRequestError("Artifact targets must be positive integer group ids.")
        if group_id not in targets:
            targets.append(group_id)
    if not targets:
        raise ArtifactRequestError("Artifact targets must include at least one group id.")
    return tuple(targets)


def _optional_sha256(value: Any, field_name: str) -> str:
    text = str(value or "").strip().lower()
    if text and not _SHA256_RE.fullmatch(text):
        raise ArtifactRequestError(f"Artifact {field_name} must be a SHA-256 hex digest.")
    return text
