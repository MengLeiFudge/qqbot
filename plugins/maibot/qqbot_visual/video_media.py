"""从已核验的 QQ 会话查找视频文件及原消息附件。"""
from __future__ import annotations

from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
import re
from typing import Any

from .video_reader import MAX_BYTES, VIDEO_SUFFIXES, VideoError, VideoSource

QQ_RESOLVE_TIMEOUT = 90
FILE_COUNT = 10000
FOLDER_SCAN_LIMIT = 32
FILE_FIELDS = ("file_name", "file_id", "busid", "file_size", "uploader", "uploader_name", "upload_time")
FOLDER_FIELDS = ("folder_id", "folder_name", "creator", "creator_name", "create_time", "total_file_count")
NapCatCall = Callable[..., Awaitable[Any]]


def _integer(value: object) -> int:
    try:
        return int(str(value))
    except (ValueError, TypeError):
        return 0


def _video_name(name: object) -> bool:
    return isinstance(name, str) and Path(name).suffix.lower() in VIDEO_SUFFIXES


def _payload(result: object) -> Mapping[str, Any]:
    if not isinstance(result, Mapping) or result.get("status", "ok") != "ok" or result.get("retcode", 0) != 0:
        return {}
    data = result.get("data", result)
    return data if isinstance(data, Mapping) else {}


async def group_files(call: NapCatCall, group_id: str, folder_id: str = "") -> tuple[list[dict], list[dict], bool]:
    """根目录或指定文件夹。每项返回的群号须和宿主提供的群号一致。"""
    params: dict[str, object] = {"group_id": group_id, "file_count": FILE_COUNT}
    action = "get_group_root_files"
    if folder_id and folder_id != "/":
        action = "get_group_files_by_folder"
        params["folder_id"] = folder_id
    data = _payload(await call("adapter.napcat.file." + action, version="1", params=params))
    files, folders = data.get("files"), data.get("folders", [])
    if not isinstance(files, list) or not isinstance(folders, list):
        raise VideoError("QQ 未返回当前群的文件列表")
    if any(not isinstance(row, Mapping) or str(row.get("group_id", group_id)) != group_id for row in [*files, *folders]):
        raise VideoError("QQ 返回的文件列表与当前群不一致")
    return ([{key: row.get(key) for key in FILE_FIELDS} for row in files if _video_name(row.get("file_name"))],
            [{key: row.get(key) for key in FOLDER_FIELDS} for row in folders], len(files) + len(folders) >= FILE_COUNT)


def _source(data: Mapping[str, Any], key: str, title: str, *, allow_local: bool = False) -> VideoSource | None:
    size = _integer(data.get("file_size"))
    if size > MAX_BYTES:
        raise VideoError("QQ 视频超过 150 MiB 上限")
    # 文件消息里的 file 是上传者提供的文件名。本机路径只采信 get_file 的下载结果。
    if allow_local:
        path = Path(str(data.get("file") or ""))
        if path.is_absolute() and not str(path).startswith("\\\\") and path.is_file():
            if path.stat().st_size > MAX_BYTES:
                raise VideoError("QQ 视频超过 150 MiB 上限")
            return VideoSource("QQ 视频附件", direct=True, local_path=path, cache_id=key, title=title)
    url = data.get("url")
    if isinstance(url, str) and url.startswith(("http://", "https://")):
        return VideoSource(url, direct=True, cache_id=key, title=title)
    return None


async def _file_source(call: NapCatCall, *, file_id: str, group_id: str, user_id: str,
                       busid: int, key: str, title: str) -> VideoSource:
    # QQ 消息 UUID 及群文件临时 ID 是不透明标识，路径、URL 和文件名不作为下载参数。
    if not re.fullmatch(r"[a-zA-Z0-9_+=/-]{1,256}", file_id) or file_id.startswith(("//", "/./")):
        raise VideoError("QQ 未提供有效的视频文件标识")
    params = {"file_id": file_id}
    action = "get_group_file_url" if group_id else "get_private_file_url"
    scope = {"group_id": group_id, "busid": busid} if group_id else {"user_id": user_id}
    try:
        data = _payload(await call("adapter.napcat.file." + action, version="1", params={**params, **scope}))
    except Exception:
        data = {}
    source = _source(data, key, title)
    if source is not None:
        return source
    data = _payload(await call("adapter.napcat.file.get_file", version="1", params=params))
    source = _source(data, key, title, allow_local=True)
    if source is None:
        raise VideoError("QQ 没有返回可读取的视频地址或文件，请重新上传原视频")
    return source


async def resolve_group_video(call: NapCatCall, group_id: str, file_id: str, file_name: str, busid: int | None) -> VideoSource:
    """先从当前群目录验证文件归属和后缀，再调用下载接口。"""
    pending = deque([""])
    visited = set()
    matches = []
    partial = False
    while pending and len(visited) < FOLDER_SCAN_LIMIT:
        folder = pending.popleft()
        if folder in visited:
            continue
        visited.add(folder)
        files, folders, truncated = await group_files(call, group_id, folder)
        partial |= truncated
        matches.extend(row for row in files if (row["file_id"] == file_id if file_id
                       else str(row["file_name"]).casefold() == file_name.casefold()))
        if file_id and matches:
            break
        pending.extend(row["folder_id"] for row in folders if isinstance(row["folder_id"], str) and row["folder_id"])
    if not matches:
        suffix = "。搜索已达到目录范围上限，请指定文件 ID 或转发文件消息" if partial or pending else ""
        raise VideoError("当前群文件中未找到这个视频" + suffix)
    if len(matches) != 1 or not file_id and (partial or pending):
        raise VideoError("无法唯一确定同名视频，请用列表返回的 file_id 指定文件")
    match = matches[0]
    file_id = str(match["file_id"] or "")
    actual_busid = _integer(match["busid"])
    if busid is not None and actual_busid and busid != actual_busid:
        raise VideoError("busid 与当前群文件信息不符，请重新查询列表")
    if _integer(match["file_size"]) > MAX_BYTES:
        raise VideoError("QQ 视频超过 150 MiB 上限")
    return await _file_source(call, file_id=file_id, group_id=group_id, user_id="", busid=actual_busid or busid or 0,
                              key=f"group:{group_id}:{file_id}", title=str(match["file_name"]))


async def resolve_qq_video(call: NapCatCall, source: Mapping[str, Any], group_id: str) -> VideoSource | None:
    """从同会话原消息解析视频、文件和有界的嵌套转发。"""
    info = source["message_info"]
    group = info.get("group_info")
    expected = str(group.get("group_id", "")) if isinstance(group, Mapping) else ""
    if expected != group_id:
        raise VideoError("QQ 原消息不属于当前会话")
    user_id = str(info["user_info"]["user_id"])
    message_id = str(source["message_id"])
    detail = _payload(await call("adapter.napcat.message.get_msg", version="1", message_id=message_id))
    sender = detail.get("sender")
    if (str(detail.get("message_id")) != message_id or detail.get("message_type") != ("group" if group_id else "private")
            or str(detail.get("group_id") or "") != group_id or not isinstance(sender, Mapping)
            or str(sender.get("user_id")) != user_id):
        raise VideoError("QQ 原消息与当前会话或原发送者不符")
    raw = detail.get("message")
    if not isinstance(raw, list):
        raise VideoError("QQ 未返回结构化原消息")
    pending = deque([(raw, 0)])
    visited: set[str] = set()
    count = 0
    while pending:
        segments, depth = pending.popleft()
        for part in segments:
            count += 1
            if count > 256:
                raise VideoError("转发内容超过 256 个消息段，请单独发送要看的视频")
            if not isinstance(part, Mapping) or not isinstance(part.get("data"), Mapping):
                continue
            data = part["data"]
            kind = part.get("type")
            name = data.get("file_name") or data.get("name") or data.get("file")
            if kind == "video" or kind == "file" and _video_name(name):
                title = str(name) if _video_name(name) else "QQ 视频附件"
                key = f"message:{source['session_id']}:{message_id}:{count}"
                video = _source(data, key, title)
                if video is not None:
                    return video
                file_id = data.get("file_id") or (data.get("file") if kind == "video" else "")
                return await _file_source(call, file_id=str(file_id or ""), group_id=group_id,
                                          user_id=user_id, busid=_integer(data.get("busid")), key=key, title=title)
            if kind != "forward":
                continue
            if depth >= 3:
                raise VideoError("合并转发超过 3 层，请单独发送要看的视频")
            nodes = data.get("messages") or data.get("content")
            if not isinstance(nodes, list):
                forward_id = str(data.get("id") or "")
                if not forward_id or forward_id in visited:
                    continue
                if len(visited) >= 4:
                    raise VideoError("合并转发超过 4 次查询，请单独发送要看的视频")
                visited.add(forward_id)
                forwarded = _payload(await call("adapter.napcat.message.get_forward_msg", version="1", id=forward_id))
                nodes = forwarded.get("messages") or forwarded.get("content")
            if not isinstance(nodes, list) or len(nodes) > 64:
                raise VideoError("转发节点不可读或超过 64 条，请单独发送要看的视频")
            for node in nodes:
                if not isinstance(node, Mapping):
                    continue
                entry = node.get("data")
                if not isinstance(entry, Mapping):
                    entry = node
                content = entry.get("content") or entry.get("message")
                if isinstance(content, list):
                    pending.append((content, depth + 1))
    return None
