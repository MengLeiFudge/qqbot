"""四个实例共享的非会话识图结果与租约。"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable, Sequence
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import time
from typing import Any
import unicodedata
from uuid import uuid4

from src.llm_models.payload_content.context_item import (
    ContextImagePart,
    ContextItem,
    ContextTextPart,
    SystemMessageItem,
    UserMessageItem,
    build_portable_output_items,
)
from src.llm_models.payload_content.context_snapshot import serialize_context_items_snapshot

LEASE_SECONDS = 60
WAIT_SECONDS = 25
TTL_SECONDS = 7 * 86400


def vision_cache_key(request: dict[str, Any], items: Sequence[ContextItem]) -> str | None:
    """按角色和片段顺序散列文本及图片实际字节。"""
    messages = []
    has_image = False
    for item in items:
        if not isinstance(item, (SystemMessageItem, UserMessageItem)):
            return None
        parts = []
        for part in item.parts:
            if isinstance(part, ContextTextPart):
                text = unicodedata.normalize("NFC", part.text.replace("\r\n", "\n").replace("\r", "\n"))
                parts.append(("text", text))
            elif isinstance(part, ContextImagePart):
                try:
                    raw = base64.b64decode("".join(part.image_base64.split()), validate=True)
                except ValueError:
                    return None
                if not raw:
                    return None
                has_image = True
                parts.append(("image", part.normalized_image_format, sha256(raw).hexdigest()))
            else:
                return None
        messages.append((type(item).__name__, parts))
    if not has_image:
        return None
    model = request["model_info"].get("model_identifier")
    if not isinstance(model, str) or not model:
        return None
    payload = [model, request["response_format"], messages]
    return sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class VisionCache:
    """完成项只存识图文本，进行中由带过期时间的随机令牌持有。"""

    def __init__(self, path: Path, logger: Any) -> None:
        self.path = path
        self.logger = logger

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn, conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS vlm_results (
                    cache_key TEXT PRIMARY KEY,
                    lease_token TEXT,
                    result_text TEXT,
                    expires_at REAL NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS vlm_expiry ON vlm_results (expires_at)")
            conn.execute("DELETE FROM vlm_results WHERE expires_at <= ?", (time.time(),))

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=2.0)

    def _read_or_claim(self, key: str, token: str) -> tuple[str | None, bool]:
        with closing(self._connect()) as conn, conn:
            now = time.time()
            row = conn.execute(
                "SELECT result_text FROM vlm_results WHERE cache_key=? AND expires_at>?", (key, now),
            ).fetchone()
            if row is not None:
                return row[0], False
            conn.execute("BEGIN IMMEDIATE")
            now = time.time()
            conn.execute("DELETE FROM vlm_results WHERE expires_at <= ?", (now,))
            inserted = conn.execute(
                "INSERT INTO vlm_results VALUES (?, ?, NULL, ?) ON CONFLICT(cache_key) DO NOTHING",
                (key, token, now + LEASE_SECONDS),
            ).rowcount
            if inserted:
                return None, True
            row = conn.execute("SELECT result_text FROM vlm_results WHERE cache_key=?", (key,)).fetchone()
            return row[0] if row else None, False

    def _finish(self, key: str, token: str, text: str) -> None:
        with closing(self._connect()) as conn, conn:
            if text:
                conn.execute(
                    "UPDATE vlm_results SET lease_token=NULL, result_text=?, expires_at=? "
                    "WHERE cache_key=? AND lease_token=?",
                    (text, time.time() + TTL_SECONDS, key, token),
                )
            else:
                conn.execute("DELETE FROM vlm_results WHERE cache_key=? AND lease_token=?", (key, token))

    async def generate(
        self, key: str, logical_turn_id: str,
        upstream: Callable[[], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        token = uuid4().hex
        deadline = time.monotonic() + WAIT_SECONDS
        while True:
            probe = asyncio.create_task(asyncio.to_thread(self._read_or_claim, key, token))
            try:
                text, claimed = await asyncio.shield(probe)
            except asyncio.CancelledError:
                outcome = (await asyncio.gather(probe, return_exceptions=True))[0]
                if isinstance(outcome, tuple) and outcome[1]:
                    await self._save(key, token, "")
                raise
            except (OSError, sqlite3.Error) as exc:
                self.logger.warning("共享识图缓存暂不可用，沿用原生请求: error_type=%s", type(exc).__name__)
                return await upstream()
            if text:
                return _hit_response(text, logical_turn_id)
            if claimed:
                text = ""
                try:
                    response = await upstream()
                    if response.get("status") == "completed":
                        content = "".join(
                            part["text"]
                            for item in response["output_items"] if item["item_type"] == "AssistantMessageItem"
                            for part in item["parts"] if part.get("type") == "text"
                        )
                        if content.strip():
                            text = content
                    return response
                finally:
                    await self._save(key, token, text)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return await upstream()
            await asyncio.sleep(min(0.4, remaining))

    async def _save(self, key: str, token: str, text: str) -> None:
        try:
            await asyncio.to_thread(self._finish, key, token, text)
        except (OSError, sqlite3.Error) as exc:
            self.logger.warning("共享识图缓存无法更新: error_type=%s", type(exc).__name__)


def _hit_response(text: str, logical_turn_id: str) -> dict[str, Any]:
    items = build_portable_output_items(content=text, logical_turn_id=logical_turn_id)
    return {
        "item_schema_version": 1,
        "output_items": serialize_context_items_snapshot(items),
        "response_id": None,
        "status": "completed",
        "usage": {name: 0 for name in (
            "prompt_tokens", "completion_tokens", "total_tokens", "prompt_cache_hit_tokens", "prompt_cache_miss_tokens",
        )},
        "raw_data": {"shared_vision_cache_hit": True},
    }
