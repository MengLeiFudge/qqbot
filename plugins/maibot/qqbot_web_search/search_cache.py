"""四个实例共享的短时官网搜索结果与并发单飞租约。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import time
from typing import Any
import unicodedata
from uuid import uuid4

DEFAULT_TTL_SECONDS = 600
POLL_INTERVAL_SECONDS = 0.35


def web_search_cache_key(model: str, reasoning_effort: str, query: str) -> str:
    """按模型、思考强度与归一化查询词生成共享搜索缓存键。"""
    normalized_query = " ".join(unicodedata.normalize("NFC", query).split()).casefold()
    payload = [model.strip(), reasoning_effort.strip(), normalized_query]
    return sha256(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


class WebSearchCache:
    """四台共用 SQLite WAL 短时缓存，仅持久化成功结果并支持并发单飞。"""

    def __init__(self, path: Path, logger: Any) -> None:
        self.path = path
        self.logger = logger

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn, conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS web_search_results (
                    cache_key TEXT PRIMARY KEY,
                    lease_token TEXT,
                    result_json TEXT,
                    expires_at REAL NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS web_search_expiry ON web_search_results (expires_at)")
            conn.execute("DELETE FROM web_search_results WHERE expires_at <= ?", (time.time(),))

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=2.0)

    def _read_or_claim(self, key: str, token: str, lease_seconds: float) -> tuple[str | None, bool]:
        with closing(self._connect()) as conn, conn:
            now = time.time()
            row = conn.execute(
                "SELECT result_json FROM web_search_results WHERE cache_key=? AND expires_at>? AND result_json IS NOT NULL",
                (key, now),
            ).fetchone()
            if row is not None:
                return row[0], False
            conn.execute("BEGIN IMMEDIATE")
            now = time.time()
            conn.execute("DELETE FROM web_search_results WHERE expires_at <= ?", (now,))
            inserted = conn.execute(
                "INSERT OR IGNORE INTO web_search_results VALUES (?, ?, NULL, ?)",
                (key, token, now + lease_seconds),
            ).rowcount
            if inserted == 1:
                return None, True
            row = conn.execute(
                "SELECT result_json FROM web_search_results WHERE cache_key=? AND expires_at>?",
                (key, now),
            ).fetchone()
            return (row[0] if row else None), False

    def _finish(self, key: str, token: str, payload_json: str | None, ttl_seconds: float) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if payload_json and ttl_seconds > 0:
                conn.execute(
                    "UPDATE web_search_results SET lease_token=NULL, result_json=?, expires_at=? "
                    "WHERE cache_key=? AND lease_token=?",
                    (payload_json, time.time() + ttl_seconds, key, token),
                )
            else:
                conn.execute(
                    "DELETE FROM web_search_results WHERE cache_key=? AND lease_token=?",
                    (key, token),
                )

    async def get_or_fetch(
        self,
        cache_key: str,
        *,
        ttl_seconds: int,
        lease_seconds: float,
        wait_seconds: float,
        fetcher: Callable[[], Awaitable[dict[str, object]]],
    ) -> dict[str, object]:
        """命中共享缓存则直接返回；并发未命中时单飞执行一次官网请求。"""
        if ttl_seconds <= 0:
            return await fetcher()

        token = uuid4().hex
        deadline = time.monotonic() + max(0.0, wait_seconds)
        while True:
            try:
                raw_json, claimed = await asyncio.to_thread(self._read_or_claim, cache_key, token, lease_seconds)
            except (sqlite3.Error, OSError) as exc:
                self.logger.warning("读取共享搜索缓存失败，降级直连官网: error_type=%s", type(exc).__name__)
                return await fetcher()

            if isinstance(raw_json, str) and raw_json:
                try:
                    cached = json.loads(raw_json)
                except ValueError:
                    cached = None
                if isinstance(cached, dict):
                    self.logger.info("命中跨实例共享联网搜索缓存")
                    return cached

            if claimed:
                payload_json: str | None = None
                try:
                    result = await fetcher()
                    if isinstance(result, dict) and result.get("success") is True:
                        payload_json = json.dumps(result, ensure_ascii=False)
                    return result
                finally:
                    try:
                        await asyncio.shield(
                            asyncio.to_thread(self._finish, cache_key, token, payload_json, float(ttl_seconds))
                        )
                    except (sqlite3.Error, OSError) as exc:
                        self.logger.warning("写回共享搜索缓存失败: error_type=%s", type(exc).__name__)

            if time.monotonic() >= deadline:
                self.logger.info("等待同词搜索租约超时，降级直连官网")
                return await fetcher()
            await asyncio.sleep(POLL_INTERVAL_SECONDS)
