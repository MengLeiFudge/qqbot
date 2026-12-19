"""云栖本机产物服务的命令行入口。"""
from __future__ import annotations

import argparse
import hashlib
from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
import sys


class _Once(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not None:
            parser.error(f"{option_string} 只能指定一次")
        setattr(namespace, self.dest, values)


def _request(path: str, body: dict | None = None) -> dict:
    # 固定回环地址，忽略代理配置，也不跟随重定向。
    conn = HTTPConnection("127.0.0.1", 8080, timeout=950 if body else 35)
    try:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body else None
        conn.request("POST" if body else "GET", "/admin/api/artifacts/" + path, data,
                     {"Content-Type": "application/json; charset=utf-8"})
        response = conn.getresponse()
        result = json.loads(response.read().decode("utf-8"))
        if not isinstance(result, dict):
            raise ValueError("服务回执格式异常")
        if response.status != 200 or (body and result.get("ok") is not True):
            raise ValueError(result.get("detail") or f"HTTP {response.status}")
        return result
    finally:
        conn.close()


def _folder_id(group: int, folder: str) -> str:
    if folder == "/":
        return folder
    listing = _request(f"group-folders?group_id={group}")
    if listing.get("group_id") != group or not isinstance(listing.get("folders"), list):
        raise ValueError("群文件夹查询回执不匹配")
    matches = [entry.get("folder_id") for entry in listing["folders"] if isinstance(entry, dict)
               and folder in (entry.get("folder_name"), entry.get("folder_id"))]
    if len(matches) != 1 or not isinstance(matches[0], str) or matches[0].strip() in ("", "/"):
        raise ValueError("找不到唯一的目标文件夹，请核对群号和目录名称或指定目录 ID")
    return matches[0]


def _publish(args: argparse.Namespace) -> None:
    if not args.group.isascii() or not args.group.isdecimal() or int(args.group) <= 0:
        raise ValueError("--group 必须是正整数群号")
    group = int(args.group)
    folder = args.folder.strip()
    if not folder:
        raise ValueError("--folder 不能为空，根目录请填 /")
    files = [path.resolve(strict=True) for path in args.files]
    if any(not path.is_file() or path.suffix.lower() not in {".zip", ".apk"} for path in files):
        raise ValueError("只支持本机 ZIP 或 APK 文件")
    if len({path.name for path in files}) != len(files):
        raise ValueError("同一批次存在同名文件")
    folder_id = _folder_id(group, folder)
    hashes = {}
    for path in files:
        with path.open("rb") as stream:
            hashes[path.name] = hashlib.file_digest(stream, "sha256").hexdigest()
    payload = {
        "files": [{"path": str(path), "sha256": hashes[path.name]} for path in files],
        "group_id": group,
        "folder_id": folder_id,
        "message": args.message or "",
    }
    result = _request("publish-local", payload)
    remaining = {path.name for path in files}
    confirmed = []
    for field, label in (("uploaded", "已上传"), ("skipped", "内容未变")):
        entries = result.get(field)
        if not isinstance(entries, list):
            raise ValueError("缺少发布回执")
        for entry in entries:
            if (not isinstance(entry, dict) or entry.get("group_id") != group
                    or entry.get("folder_id") != ("" if folder_id == "/" else folder_id)
                    or not isinstance(entry.get("name"), str) or entry["name"] not in remaining
                    or entry.get("sha256") != hashes[entry["name"]] or not entry.get("content_sha256")):
                raise ValueError("回执与发布目标不符")
            remaining.remove(entry["name"])
            confirmed.append(f"{label} {entry['name']} content_sha256={entry['content_sha256']}")
    if remaining:
        raise ValueError("群文件回执不完整")
    print(f"群 {group} · {folder} ({folder_id})")
    print("\n".join(confirmed))


def main() -> int:
    parser = argparse.ArgumentParser(prog="qqbot", allow_abbrev=False)
    commands = parser.add_subparsers(required=True)
    publish = commands.add_parser("publish", help="向指定群文件夹发布产物", allow_abbrev=False)
    publish.add_argument("files", nargs="+", type=Path, help="ZIP 或 APK 文件")
    publish.add_argument("--group", required=True, action=_Once, help="目标群号")
    publish.add_argument("--folder", required=True, action=_Once, help="已有文件夹名称、ID 或 /（根目录）")
    publish.add_argument("--message", action=_Once, help="整批说明；省略时按文件所在仓库生成")
    try:
        _publish(parser.parse_args())
    except (ValueError, OSError, HTTPException) as exc:
        print(f"发布未确认：{exc}。如已提交请求，请先核对群文件和通知。", file=sys.stderr)
        return 1
    return 0
