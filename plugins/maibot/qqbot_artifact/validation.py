from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import os
from pathlib import Path
import re
from typing import Any

from .models import ArtifactFile, ArtifactRequestError, PublishRequest
from .notices import find_repository, latest_notice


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
    items = []
    for entry in files_payload:
        if isinstance(entry, str):
            entry = {"path": entry}
        if not isinstance(entry, dict):
            raise ArtifactRequestError("Invalid artifact file payload.")
        items.append(entry)

    message = _message(payload.get("message"))
    if not message:
        # 兼容旧客户端的文件级 message，但一批只能有一份自定义说明。
        messages = {_message(item.get("message")) for item in items} - {""}
        if len(messages) > 1:
            raise ArtifactRequestError("同批文件只能指定一份自定义说明。")
        message = next(iter(messages), "")

    defaults = {k: payload[k] for k in ("group_id", "targets", "folder_id") if k in payload}
    notices: dict[Path, str] = {}
    destinations: set[tuple[int, str, str]] = set()
    files = []
    for item in items:
        if defaults and {"group_id", "targets", "folder_id"}.intersection(item):
            raise ArtifactRequestError("请在批次或文件中指定目标，避免重复或冲突。")
        settings = {**defaults, **item}
        if not {"group_id", "targets"}.intersection(settings):
            raise ArtifactRequestError("请显式指定目标群号。")
        if (defaults or "group_id" in settings) and not str(settings.get("folder_id", "")).strip():
            raise ArtifactRequestError("请显式指定文件夹，群根目录填 /。")
        path = normalize_local_path(str(item.get("path") or ""))
        artifact = _validate_artifact_file(settings, path=path, max_artifact_bytes=max_artifact_bytes)
        for group in artifact.targets:
            destination = (group, artifact.folder_id, artifact.name)
            if destination in destinations:
                raise ArtifactRequestError("同一群目录的上传文件名重复。")
            destinations.add(destination)
        repo = None if message else find_repository(path)
        if repo is not None and repo not in notices:
            notices[repo] = _message(latest_notice(repo))
        files.append(replace(artifact, message=message if repo is None else notices[repo], repository=repo))
    return PublishRequest(files=tuple(files))


def _message(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > 4000 or "\ufffd" in value or "\x00" in value:
        raise ArtifactRequestError("请提供有效的 UTF-8 发布说明，最多 4000 字。")
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise ArtifactRequestError("发布说明含无效 Unicode 字符。") from exc
    return value.strip()


def _validate_artifact_file(payload: dict[str, Any], *, path: Path, max_artifact_bytes: int) -> ArtifactFile:
    if "group_id" in payload and "targets" in payload:
        raise ArtifactRequestError("请只指定 group_id 或 targets 之一。")
    targets = _positive_group_ids(payload.get("targets", [payload.get("group_id")]))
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
